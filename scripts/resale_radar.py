"""One-shot resale radar collectors and structured mail preparation."""

import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from html import unescape
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

if __package__:
    from .vault_paths import vault_dir as configured_vault
else:
    from vault_paths import vault_dir as configured_vault

if __package__:
    from .host_memory import InsufficientMemory, require_host_memory
else:
    from host_memory import InsufficientMemory, require_host_memory

CST = timezone(timedelta(hours=8))
PROBES = (
    ("Mac mini M4",),
    ("RTX 4070", "RTX 5070"),
    ("Switch OLED", "PS5"),
    ("索尼 A7M4", "索尼 FE 镜头"),
    ("群晖 NAS",),
)
DEAL_QUERIES = ("数码", "家电", "游戏主机", "户外", "国补")
RISK = re.compile(
    r"captcha|baxia|x5sec|user_validate|token_expir|session_expir|"
    r"need_login|login_required|access_denied|rgv587|滑块|访问受限|访问过于频繁",
    re.I,
)
BLOCK_CODES = {401, 403, 407, 429, 451}


class Paused(Exception):
    """A platform decision requiring operator review before another attempt."""


def safe_link(value, hosts):
    parts = urlsplit(value or "")
    if parts.scheme != "https" or parts.netloc not in hosts:
        return None
    return parts._replace(query="", fragment="").geturl()


def title(value):
    plain = re.sub(r"<[^>]*>", "", unescape(str(value or "")))
    plain = re.sub(r"(?<![0-9])1[3-9][0-9]{9}(?![0-9])|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}",
                   "[联系方式已隐去]", plain)
    return " ".join(plain.split())[:250]


def get_url(url):
    try:
        with urlopen(Request(url, headers={"User-Agent": "ai-hub-resale-radar/1.0"}),
                     timeout=20) as response:
            data = response.read(4_000_001)
    except HTTPError as error:
        if error.code in BLOCK_CODES:
            raise Paused(f"HTTP {error.code}") from None
        raise
    if len(data) > 4_000_000:
        raise ValueError("response_too_large")
    return data


class BuyLink(HTMLParser):
    def __init__(self):
        super().__init__()
        self.link = None

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "a" and "detail-buy-steps__buy-btn" in (fields.get("class") or "").split():
            self.link = self.link or safe_link(fields.get("href"), {"go.smzdm.com"})


def smzdm_rows(payload, now):
    if RISK.search(str(payload.get("error_msg", ""))):
        raise Paused("SMZDM risk control")
    rows = payload.get("data", {}).get("rows")
    if str(payload.get("error_code")) != "0" or not isinstance(rows, list):
        raise ValueError("unexpected_smzdm_response")
    for row in rows:
        try:
            votes, against, comments = (int(row[key]) for key in
                                        ("article_worthy", "article_unworthy", "article_comment"))
            published = datetime.fromtimestamp(int(row["publish_date_lt"]), CST)
            link = safe_link(row["article_url"], {"www.smzdm.com", "post.smzdm.com"})
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            continue
        price = title(row.get("article_price"))
        name = title(row.get("article_title"))
        if (row.get("article_channel_id") != "2" or not link or not price or not name
                or row.get("article_is_sold_out") == "1" or row.get("article_is_timeout") == "1"
                or not now - timedelta(days=1) <= published <= now
                or min(votes, against, comments) < 0 or votes <= 4 * against):
            continue
        yield {
            "title": name, "price_cny_text": price, "worth_percent": round(100 * votes / (votes + against), 2),
            "worth_votes": votes, "unworthy_votes": against, "comments": comments,
            "source_url": link, "direct_url": None, "platform": title(row.get("article_mall")) or None,
            "published_at": published.isoformat(),
        }


def scan_smzdm(now, check):
    found = {}
    for keyword in DEAL_QUERIES:
        query = urlencode({"keyword": keyword, "order": "time", "limit": 50, "offset": 0})
        rows = check(keyword, lambda: list(smzdm_rows(
            json.loads(get_url("https://api.smzdm.com/v1/list?" + query)), now)))
        if rows is None:
            break
        for row in rows:
            found.setdefault(row["source_url"], row)
    top = sorted(found.values(), key=lambda row: (
        row["worth_percent"], row["worth_votes"], row["comments"]), reverse=True)[:30]
    for row in top:
        def direct():
            parser = BuyLink()
            parser.feed(get_url(row["source_url"]).decode("utf-8", errors="replace"))
            if not parser.link:
                raise ValueError("direct_link_unavailable")
            return parser.link

        if check.paused:
            break
        row["direct_url"] = check("direct:" + row["source_url"], direct)
    return {"items": top}


def goofish_rows(payload, now):
    ret = str(payload.get("ret") or "")
    if RISK.search(ret) or any(marker in ret for marker in ("FAIL_SYS", "FAIL_USER")):
        raise Paused("Goofish session or access rejected")
    rows = payload.get("data", {}).get("resultList")
    if not isinstance(rows, list):
        raise ValueError("unexpected_goofish_response")
    if ret and "SUCCESS" not in ret:
        raise ValueError("goofish_search_failed")
    items = {}
    for row in rows:
        try:
            main = row["data"]["item"]["main"]
            fields = main["exContent"]
            stamp = int(main["clickParam"]["args"]["publishTime"])
            published = datetime.fromtimestamp(stamp / 1000, CST)
            item_id = str(fields["itemId"])
            price = "".join(part["text"] for part in fields["price"]).replace("当前价", "").strip()
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            continue
        money = re.fullmatch(r"[¥￥]?\s*(\d+(?:\.\d{1,2})?)\s*(万)?", price)
        name = title(fields.get("title"))
        if not (item_id.isascii() and item_id.isdigit() and money and name
                and now - timedelta(days=1) <= published <= now):
            continue
        amount = Decimal(money[1]) * (10000 if money[2] else 1)
        if amount <= 0:
            continue
        tags = fields.get("fishTags") or {}
        flags = {title(tag.get("data", {}).get("content")) for group in tags.values()
                 if isinstance(group, dict) for tag in group.get("tagList", [])}
        signals = sorted(flags & {"验货宝", "个人闲置", "个人卖家", "商家", "企业卖家", "信用极好", "信用优秀", "信用良好"})
        if {"商家", "企业卖家"} & set(signals):
            continue
        items[item_id] = {
            "title": name, "price_cny": str(amount), "published_at": published.isoformat(),
            "seller_signals": signals or None, "region": title(fields.get("area")) or None,
            "url": f"https://www.goofish.com/item?id={item_id}",
        }
    return sorted(items.values(), key=lambda row: row["published_at"], reverse=True)[:20]


class Checks:
    def __init__(self, interval):
        self.interval = interval
        self.attempts = []
        self.paused = False

    def __call__(self, name, action):
        if self.attempts:
            time.sleep(self.interval)
        try:
            result = action()
        except Paused as error:
            self.paused = True
            self.attempts.append({"name": name, "status": "paused", "reason": str(error)})
        except (OSError, ValueError, TypeError, AttributeError, KeyError) as error:
            self.attempts.append({"name": name, "status": "error", "reason": type(error).__name__})
        else:
            self.attempts.append({"name": name, "status": "ok"})
            return result
        return None

    def report(self):
        total = len(self.attempts)
        success = sum(row["status"] == "ok" for row in self.attempts)
        return {"attempts": self.attempts, "success_rate": success / total if total else None,
                "paused": self.paused}


def inspect_page(page):
    url = urlsplit(page.url)
    if (RISK.search(url.path) or "login" in url.netloc or "/login" in url.path
            or page.locator(".baxia-dialog-mask, .J_MIDDLEWARE_FRAME_WIDGET").first.is_visible()
            or page.get_by_text(re.compile(
                "请完成安全验证|请先登录|拖动滑块|访问受限|访问过于频繁|Access Denied", re.I
            )).first.is_visible()):
        raise Paused("Browser login, challenge or IP restriction")


def browser_search(page, url, timeout_error, *, goofish):
    blocked = []

    def observe(response):
        host = urlsplit(response.url).hostname or ""
        if (response.request.resource_type in {"document", "xhr", "fetch"}
                and host.endswith((".goofish.com", ".taobao.com", ".mercari.com"))
                and response.status in BLOCK_CODES):
            blocked.append(response.status)

    def inspect():
        if blocked:
            raise Paused(f"HTTP {blocked[0]}")
        inspect_page(page)

    page.on("response", observe)
    try:
        if goofish:
            try:
                with page.expect_response(
                    lambda r: urlsplit(r.url).hostname == "h5api.m.goofish.com"
                    and "/h5/mtop.taobao.idlemtopsearch.pc.search/1.0/" in urlsplit(r.url).path
                    and r.request.method == "POST",
                    timeout=30_000,
                ) as response:
                    page.goto(url, wait_until="domcontentloaded", timeout=25_000)
                    inspect()
            except timeout_error:
                inspect()
                raise Paused("Search response unavailable; session or IP access unconfirmed") from None
            inspect()
            return response.value.json()

        page.goto(url, wait_until="domcontentloaded", timeout=25_000)
        inspect()
        cards = page.locator('a[href^="/item/m"]')
        cards.first.wait_for(timeout=10_000)
        inspect()
        return len(set(cards.evaluate_all("(links) => links.map(link => link.pathname)")))
    except timeout_error:
        inspect()
        raise ValueError("search_timed_out") from None
    finally:
        page.remove_listener("response", observe)


def load_anchors(path):
    if not path.exists():
        return {}
    rows = json.loads(path.read_text(encoding="utf-8"))
    results = {}
    kinds = {
        "新机补贴价": {"www.jd.com", "item.jd.com", "detail.tmall.com", "www.apple.com",
                       "www.sony.com.cn", "www.smzdm.com", "post.smzdm.com"},
        "爱回收保底参考价": {"www.aihuishou.com", "m.aihuishou.com"},
        "转转保底参考价": {"www.zhuanzhuan.com", "m.zhuanzhuan.com"},
    }
    for row in rows:
        probe, kind = row["probe"], row["kind"]
        model, price = title(row["model"]), str(row["price_cny"])
        url = safe_link(row["url"], kinds[kind])
        observed = datetime.fromisoformat(row["observed_at"])
        if (probe not in {keyword for group in PROBES for keyword in group}
                or not url or not model or observed.utcoffset() is None
                or observed > datetime.now(CST)
                or not re.fullmatch(r"\d{1,8}(\.\d{1,2})?", price) or Decimal(price) <= 0):
            raise ValueError("invalid_anchor")
        results.setdefault(probe, []).append({
            "model": model, "kind": kind, "price_cny": price, "url": url,
            "observed_at": observed.isoformat(),
        })
    return results


def scan_browser(platform, now, check, directory):
    require_host_memory("浏览器采集")
    from playwright.sync_api import Error, TimeoutError, sync_playwright

    if platform == "goofish":
        anchors = load_anchors(directory / "anchors.json")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page()
            if platform == "mercari":
                count = check("中古カメラ", lambda: browser_search(
                    page, "https://jp.mercari.com/search?" + urlencode({"keyword": "中古カメラ"}),
                    TimeoutError, goofish=False))
                return {"visible_item_links": count, "feasibility": (
                    "public_results_visible" if count else "unconfirmed")}

            groups = []
            for keywords in PROBES:
                probes = []
                for keyword in keywords:
                    items = None
                    if not check.paused:
                        url = "https://www.goofish.com/search?" + urlencode({"q": keyword})
                        try:
                            items = check(keyword, lambda: goofish_rows(
                                browser_search(page, url, TimeoutError, goofish=True), now))
                        except Error:
                            check.paused = True
                            check.attempts.append({
                                "name": keyword, "status": "paused", "reason": "Browser response unconfirmed",
                            })
                    probes.append({"keyword": keyword, "items": items, "anchors": anchors.get(keyword)})
                groups.append(probes)
            return {"probe_groups": groups, "seller_identity": "public_signals_only"}
        finally:
            browser.close()


def write_report(path, report):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False) as file:
        temp = Path(file.name)
        try:
            file.write(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
            file.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def collect(platform, directory, now):
    import fcntl

    path = directory / f"{platform}.json"
    with (directory / f"{platform}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if path.exists() and json.loads(path.read_text(encoding="utf-8"))["paused"]:
            print(f"{platform}: paused; operator review required")
            return 2
        if platform == "goofish" and path.exists():
            last = json.loads(path.read_text(encoding="utf-8"))["collected_at"]
            if now < datetime.fromisoformat(last) + timedelta(hours=24):
                print("goofish: daily interval has not elapsed")
                return 0
        check = Checks(3 if platform == "smzdm" else 60)
        data = scan_smzdm(now, check) if platform == "smzdm" else scan_browser(platform, now, check, directory)
        report = {"schema": "resale_radar_v1", "platform": platform,
                  "collected_at": now.isoformat(), **check.report(), **data}
        write_report(path, report)
    print(f"{platform}: {len(check.attempts)} checks, success_rate={report['success_rate']}, paused={check.paused}")
    return 2 if check.paused else int(report["success_rate"] != 1)


def mail_report(directory, now, feedback, send):
    reports = {}
    for platform in ("smzdm", "goofish", "mercari"):
        path = directory / f"{platform}.json"
        if not path.is_file():
            reports[platform] = None
            continue
        report = json.loads(path.read_text(encoding="utf-8"))
        collected = datetime.fromisoformat(report["collected_at"])
        reports[platform] = report if (
            now - timedelta(hours=24) <= collected <= now or report["paused"]) else None
    if not any(reports.values()):
        raise ValueError("no_collection_reports")
    subject = (f"[Jarvis-Feedback] Grok｜转卖选品雷达首批实测 {now:%Y-%m-%d}" if feedback
               else f"[Jarvis-Sync] Grok｜转卖商机扫描 {now:%Y-%m-%d}")
    body = json.dumps(reports, ensure_ascii=False, indent=2, allow_nan=False)
    if send:
        import sys

        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops" / "scripts"))
        from jarvis_mail_sync import send_digest

        env_file = directory.parent.parent / ".env"
        if env_file.stat().st_mode & 0o077:
            raise ValueError("mail_env_must_be_private")
        recipient = os.environ["RESALE_RADAR_MAIL_TO"].strip()
        if not re.fullmatch(r"[^\s@,;<>]+@[^\s@,;<>]+", recipient):
            raise ValueError("mail_recipient_required")
        send_digest(subject, body, recipient=recipient, env_file=env_file)
    else:
        print(f"{subject}\n\n{body}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    for platform in ("smzdm", "goofish", "mercari"):
        commands.add_parser(platform)
    mail = commands.add_parser("mail")
    mail.add_argument("--feedback", action="store_true")
    mail.add_argument("--send", action="store_true")
    args = parser.parse_args(argv)
    args.vault = args.vault or configured_vault()
    directory = (args.vault / "outputs" / "resale-radar").resolve()
    if directory.is_relative_to(Path(__file__).resolve().parents[1]):
        parser.error("The radar output directory must be outside the repository")
    os.umask(0o077)
    now = datetime.now(CST)
    try:
        if args.command == "mail":
            return mail_report(directory, now, args.feedback, args.send)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        return collect(args.command, directory, now)
    except InsufficientMemory as error:
        parser.exit(1, f"{args.command}: {error}\n")
    except (OSError, ValueError, ImportError, KeyError, TypeError) as error:
        parser.exit(1, f"{args.command}: {type(error).__name__}\n")


if __name__ == "__main__":
    raise SystemExit(main())
