from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

PANORAMA_SOURCE = "outputs/panorama_report.md"
MAX_BYTES = 512 * 1024
MAX_BLOCKS = 3000

CN_TZ = timezone(timedelta(hours=8), "Asia/Shanghai")

_HEADING_RE = re.compile(r"^(#{1,4})\s+(.*)$")
_UL_RE = re.compile(r"^[-*]\s+(.*)$")
_OL_RE = re.compile(r"^\d+\.\s+(.*)$")
_HR_RE = re.compile(r"^-{3,}$")
_SEP_CELL_RE = re.compile(r"^:?-+:?$")


def split_table_row(line: str) -> list[str]:
    s = str(line or "").strip()
    cells: list[str] = []
    current: list[str] = []
    in_code = False
    i = 0
    n = len(s)

    while i < n:
        ch = s[i]

        if in_code:
            if ch == "`":
                in_code = False
            current.append(ch)
            i += 1
            continue

        if ch == "\\" and i + 1 < n and s[i + 1] == "|":
            current.append("|")
            i += 2
            continue

        if ch == "`":
            in_code = True
            current.append(ch)
            i += 1
            continue

        if ch == "|":
            cells.append("".join(current).strip())
            current = []
            i += 1
            continue

        current.append(ch)
        i += 1

    cells.append("".join(current).strip())

    if s.startswith("|") and cells and cells[0] == "":
        cells = cells[1:]
    if s.endswith("|") and cells and cells[-1] == "":
        cells = cells[:-1]

    return cells


def _is_table_separator(line: str) -> bool:
    s = str(line or "").strip()
    if not s or "|" not in s:
        return False
    cells = split_table_row(s)
    if not cells:
        return False
    return all(_SEP_CELL_RE.match(cell) for cell in cells)


def parse_markdown(text: str) -> list[dict]:
    blocks: list[dict] = []
    if text is None:
        return blocks

    lines = str(text).splitlines()
    para: list[str] = []
    quote: list[str] = []
    list_type: str | None = None
    items: list[str] = []

    def flush_para() -> None:
        nonlocal para
        if para:
            blocks.append({"type": "p", "text": " ".join(para).strip()})
            para = []

    def flush_quote() -> None:
        nonlocal quote
        if quote:
            blocks.append({"type": "quote", "text": " ".join(x for x in quote if x).strip()})
            quote = []

    def flush_list() -> None:
        nonlocal list_type, items
        if list_type and items:
            blocks.append({"type": list_type, "items": items})
        list_type = None
        items = []

    def flush_all() -> None:
        flush_para()
        flush_quote()
        flush_list()

    i = 0
    n = len(lines)

    while i < n:
        stripped = lines[i].strip()

        if not stripped:
            flush_all()
            i += 1
            continue

        heading = _HEADING_RE.match(stripped)
        if heading:
            flush_all()
            level = len(heading.group(1))
            blocks.append({"type": f"h{level}", "text": heading.group(2).strip()})
            i += 1
            continue

        if _HR_RE.match(stripped):
            flush_all()
            i += 1
            continue

        if stripped.startswith(">"):
            flush_para()
            flush_list()
            content = stripped[1:].lstrip()
            quote.append(content)
            i += 1
            continue

        ul = _UL_RE.match(stripped)
        if ul:
            flush_para()
            flush_quote()
            if list_type != "ul":
                flush_list()
                list_type = "ul"
                items = []
            items.append(ul.group(1).strip())
            i += 1
            continue

        ol = _OL_RE.match(stripped)
        if ol:
            flush_para()
            flush_quote()
            if list_type != "ol":
                flush_list()
                list_type = "ol"
                items = []
            items.append(ol.group(1).strip())
            i += 1
            continue

        if "|" in stripped and i + 1 < n and _is_table_separator(lines[i + 1]):
            header = split_table_row(stripped)
            separator = split_table_row(lines[i + 1])
            if header and len(separator) == len(header):
                flush_all()
                col_count = len(header)
                i += 2
                rows: list[list[str]] = []

                while i < n:
                    row_text = lines[i].strip()
                    if not row_text or "|" not in row_text:
                        break
                    if _HR_RE.match(row_text):
                        break
                    if (
                        row_text.startswith("#")
                        or row_text.startswith(">")
                        or row_text.startswith("- ")
                        or row_text.startswith("* ")
                        or _OL_RE.match(row_text)
                    ):
                        break

                    cells = split_table_row(row_text)
                    if len(cells) < col_count:
                        cells.extend([""] * (col_count - len(cells)))
                    elif len(cells) > col_count:
                        cells = cells[:col_count]
                    rows.append(cells)
                    i += 1

                blocks.append({"type": "table", "header": header, "rows": rows})
                continue

        flush_quote()
        flush_list()
        para.append(stripped)
        i += 1

    flush_all()
    return blocks


def build_panorama(dash, now) -> dict:
    try:
        published = dash._published_file(PANORAMA_SOURCE)
        try:
            st = published.stat()
        except Exception:
            return {"available": False, "error": "report_missing"}

        if int(getattr(st, "st_size", 0)) > MAX_BYTES:
            return {"available": False, "error": "report_too_large"}

        raw = dash._read_file(PANORAMA_SOURCE, True)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        if raw is None or not str(raw).strip():
            return {"available": False, "error": "report_missing"}

        blocks = parse_markdown(str(raw))
        truncated = False
        if len(blocks) > MAX_BLOCKS:
            blocks = blocks[:MAX_BLOCKS]
            truncated = True

        title = "全景规划报告"
        first_h1_index = None
        for idx, block in enumerate(blocks):
            if block.get("type") == "h1":
                title = block.get("text") or title
                first_h1_index = idx
                break

        sections: list[dict] = []
        intro: list[dict] = []
        current: dict | None = None

        for idx, block in enumerate(blocks):
            if block.get("type") == "h2":
                current = {
                    "id": f"s{len(sections) + 1}",
                    "title": block.get("text", ""),
                    "blocks": [],
                }
                sections.append(current)
                continue

            if current is None:
                if idx == first_h1_index:
                    continue
                intro.append(block)
            else:
                current["blocks"].append(block)

        updated_dt = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
        result = {
            "available": True,
            "title": title,
            "updated_at": updated_dt.isoformat(timespec="seconds"),
            "updated_at_cn": updated_dt.astimezone(CN_TZ).strftime("%m-%d %H:%M"),
            "sections": sections,
            "intro": intro,
        }
        if truncated:
            result["truncated"] = True
        return result
    except Exception:
        return {"available": False, "error": "report_missing"}
