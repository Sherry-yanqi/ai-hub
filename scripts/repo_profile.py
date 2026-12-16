#!/usr/bin/env python3
"""Deterministic public GitHub profile for one repository.

Facts come from the GitHub REST API. This module does not clone a repository,
execute its files, or call a model. Numeric claims in a README excerpt are
marked as unverified repository statements.
"""

from __future__ import annotations

import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, build_opener, HTTPRedirectHandler

if __package__:
    from .http_limits import read_http_body
else:
    from http_limits import read_http_body

API_ROOT = "https://api.github.com/"
USER_AGENT = "ai-hub-dashboard"
NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}")
REPO_RE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")
ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")
NUMBER_RE = re.compile(r"\d")
DEPENDENCY_FILES = (
    "requirements.txt",
    "pyproject.toml",
    "package.json",
    "go.mod",
    "Cargo.toml",
    "Gemfile",
    "pom.xml",
    "build.gradle",
)
TEST_DIRS = {"tests", "test", "spec", "__tests__"}
DOC_DIRS = {"docs", "doc", "documentation"}
EXAMPLE_DIRS = {"examples", "example"}
CI_NAMES = {".github", ".circleci", ".gitlab-ci.yml", ".travis.yml", "azure-pipelines.yml", "Jenkinsfile"}
SENSITIVE_NAME = re.compile(r"(?i)(^|[._-])(env|id_rsa|credentials|secret)|(?:^|[._-])(?:pem|key)$|\.pem$|\.key$")
README_LIMIT = 800
TREE_LIMIT = 40
DEP_LINES = 8
DEP_CHARS = 200


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def public_github_json(url: str, headers: dict | None = None, timeout: float = 5.0, token: str = ""):
    """GET one GitHub API URL. Redirects are refused. Token is optional and never logged."""
    if not isinstance(url, str) or not url.startswith(API_ROOT):
        raise OSError("refusing non-github host")
    request_headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }
    if headers:
        request_headers.update({key: value for key, value in headers.items() if isinstance(key, str) and isinstance(value, str)})
    opener = build_opener(_NoRedirect())
    request = Request(url, headers=request_headers)
    if token:
        request.add_unredirected_header("Authorization", "Bearer " + token)
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = read_http_body(response)
            status = getattr(response, "status", 200)
            header_map = {key: value for key, value in response.headers.items()}
    except HTTPError as error:
        header_map = {key: value for key, value in error.headers.items()} if error.headers else {}
        with error:
            raw = read_http_body(error) if error.fp is not None else b""
        status = error.code
    if status == 304:
        return 304, header_map, None
    text = raw.decode("utf-8", errors="replace") if raw else ""
    if not text:
        return status, header_map, None
    try:
        return status, header_map, json.loads(text)
    except json.JSONDecodeError:
        return status, header_map, text


def parse_github_url(value: object) -> tuple[str, str] | None:
    if not isinstance(value, str):
        return None
    match = REPO_RE.fullmatch(value.strip())
    if not match:
        return None
    owner, repo = match.group(1), match.group(2)
    if owner in {".", ".."} or repo in {".", ".."}:
        return None
    return owner, repo


def _fact(value, source: str, fetched_at: str | None, **extra) -> dict:
    item = {"value": value, "source": source, "fetched_at": fetched_at}
    item.update(extra)
    return item


def annotate_readme(text: str) -> tuple[str, str | None]:
    cleaned = re.sub(r"\s+\n", "\n", text).strip()
    cleaned = cleaned[:README_LIMIT]
    if not NUMBER_RE.search(cleaned):
        return cleaned, None
    parts = re.split(r"(?<=[。！？\n])", cleaned)
    marked = []
    for part in parts:
        if part and NUMBER_RE.search(part) and "仓库自述，未验证" not in part:
            marked.append(part.rstrip() + "（仓库自述，未验证）")
        else:
            marked.append(part)
    return "".join(marked).strip(), "unverified_repo_statement"


def _iso(value: object) -> str | None:
    return value if isinstance(value, str) and ISO_RE.fullmatch(value) else None


def _sensitive(name: str) -> bool:
    return bool(SENSITIVE_NAME.search(name))


class RepoProfiles:
    def __init__(self, transport=None, cache_path: Path | None = None, token: str = ""):
        self.transport = transport or public_github_json
        self.cache_path = cache_path
        self.token = token.strip()
        self.memory: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if self.cache_path is None or not self.cache_path.is_file():
            return
        try:
            loaded = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        entries = loaded.get("entries") if isinstance(loaded, dict) else None
        if isinstance(entries, dict):
            self.memory = {key: value for key, value in entries.items() if isinstance(value, dict)}

    def _save(self) -> None:
        if self.cache_path is None:
            return
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.cache_path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps({"entries": self.memory}, ensure_ascii=False),
                encoding="utf-8",
            )
            temporary.replace(self.cache_path)
        except OSError:
            return

    def _redact(self, value):
        if not self.token:
            return value
        if isinstance(value, str):
            return value.replace(self.token, "[redacted]")
        if isinstance(value, list):
            return [self._redact(item) for item in value]
        if isinstance(value, dict):
            return {key: self._redact(item) for key, item in value.items()}
        return value

    def _get(self, url: str, now: str, accept: str | None = None):
        cached = self.memory.get(url)
        headers = {}
        if accept:
            headers["Accept"] = accept
        etag = cached.get("etag") if isinstance(cached, dict) else None
        if isinstance(etag, str) and etag:
            headers["If-None-Match"] = etag
        status, response_headers, body = self.transport(url, headers, token=self.token)
        if status == 304 and isinstance(cached, dict) and "body" in cached:
            return cached.get("status", 200), cached.get("body"), cached.get("fetched_at")
        fetched_at = now
        body = self._redact(body)
        if isinstance(body, str) and len(body) > 20000:
            body = body[:20000]
        if status == 200:
            header_map = response_headers or {}
            tag = header_map.get("ETag") or header_map.get("Etag")
            self.memory[url] = {
                "etag": tag if isinstance(tag, str) else "",
                "status": 200,
                "body": body,
                "fetched_at": fetched_at,
            }
            self._save()
        return status, body, fetched_at if status == 200 else None

    def one(self, owner: str, repo: str, now: datetime | None = None) -> dict:
        if not NAME_RE.fullmatch(owner or "") or not NAME_RE.fullmatch(repo or ""):
            raise ValueError("invalid_repo")
        if owner in {".", ".."} or repo in {".", ".."}:
            raise ValueError("invalid_repo")
        moment = now or datetime.now(timezone.utc)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        stamp = moment.isoformat(timespec="seconds")
        base = f"https://api.github.com/repos/{owner}/{repo}"
        repo_status, repo_body, repo_time = self._get(base, stamp)
        if repo_status == 404:
            return self._empty(owner, repo, "missing")
        if repo_status != 200 or not isinstance(repo_body, dict):
            return self._empty(owner, repo, "unavailable")
        languages = self._languages(base, stamp)
        releases = self._release(base, stamp)
        readme = self._readme(base, stamp)
        tree = self._tree(base, stamp)
        dependencies = self._dependencies(base, stamp, tree["names"])
        facts = {
            "languages": languages["fact"],
            "topics": _fact(
                [item for item in repo_body.get("topics") or [] if isinstance(item, str)]
                if isinstance(repo_body.get("topics"), list) else None,
                f"/repos/{owner}/{repo}",
                repo_time,
            ),
            "license": _fact(_license(repo_body.get("license")), f"/repos/{owner}/{repo}", repo_time),
            "pushed_at": _fact(_iso(repo_body.get("pushed_at")), f"/repos/{owner}/{repo}", repo_time),
            "released_at": releases,
            "readme_excerpt": readme,
            "tree": tree["fact"],
            "signals": tree["signals"],
            "dependencies": dependencies,
        }
        return self._redact({
            "schema": "repo_profile_v1",
            "repo": f"{owner}/{repo}",
            "status": "ok",
            "facts": facts,
        })

    def _empty(self, owner: str, repo: str, status: str) -> dict:
        source = f"/repos/{owner}/{repo}"
        facts = {
            key: _fact(None, source, None)
            for key in (
                "languages", "topics", "license", "pushed_at", "released_at",
                "readme_excerpt", "tree", "signals", "dependencies",
            )
        }
        return {"schema": "repo_profile_v1", "repo": f"{owner}/{repo}", "status": status, "facts": facts}

    def _languages(self, base: str, stamp: str) -> dict:
        source = base.removeprefix("https://api.github.com") + "/languages"
        status, body, fetched = self._get(base + "/languages", stamp)
        if status != 200 or not isinstance(body, dict):
            return {"fact": _fact(None, source, fetched)}
        pairs = [(name, size) for name, size in body.items() if isinstance(name, str) and isinstance(size, int) and not isinstance(size, bool) and size >= 0]
        total = sum(size for _name, size in pairs)
        values = []
        for name, size in sorted(pairs, key=lambda item: item[1], reverse=True):
            share = None if total == 0 else round(size / total, 4)
            values.append({"language": name, "bytes": size, "share": share})
        return {"fact": _fact(values, source, fetched)}

    def _release(self, base: str, stamp: str) -> dict:
        source = base.removeprefix("https://api.github.com") + "/releases?per_page=1"
        status, body, fetched = self._get(base + "/releases?per_page=1", stamp)
        if status == 404:
            return _fact(None, source, fetched or stamp)
        if status != 200 or not isinstance(body, list):
            return _fact(None, source, fetched)
        if not body:
            return _fact(None, source, fetched)
        published = body[0].get("published_at") if isinstance(body[0], dict) else None
        return _fact(_iso(published), source, fetched)

    def _readme(self, base: str, stamp: str) -> dict:
        source = base.removeprefix("https://api.github.com") + "/readme"
        status, body, fetched = self._get(base + "/readme", stamp, accept="application/vnd.github.raw+json")
        if status != 200 or not isinstance(body, str):
            return _fact(None, source, fetched)
        text, verification = annotate_readme(body)
        extra = {}
        if verification:
            extra["verification"] = verification
        return _fact(text, source, fetched, **extra)

    def _tree(self, base: str, stamp: str) -> dict:
        source = base.removeprefix("https://api.github.com") + "/contents/"
        status, body, fetched = self._get(base + "/contents/", stamp)
        owner_repo = source.removeprefix("/repos/").split("/contents/", 1)[0]
        if status != 200 or not isinstance(body, list):
            return {
                "names": [],
                "fact": _fact(None, source, fetched),
                "signals": _fact(None, source, fetched),
            }
        entries = []
        names = []
        for item in body:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            kind = item.get("type")
            if not isinstance(name, str) or not isinstance(kind, str) or _sensitive(name):
                continue
            names.append((name, kind))
            if len(entries) < TREE_LIMIT:
                entries.append({"name": name, "type": kind})
        lowered = {name.lower(): kind for name, kind in names}
        signals = {
            "tests": any(name in TEST_DIRS and kind == "dir" for name, kind in lowered.items()),
            "docs": any(name in DOC_DIRS and kind == "dir" for name, kind in lowered.items()),
            "examples": any(name in EXAMPLE_DIRS and kind == "dir" for name, kind in lowered.items()),
            "ci": any(name in {item.lower() for item in CI_NAMES} for name in lowered),
        }
        return {
            "names": [name for name, _kind in names],
            "fact": _fact(entries, source, fetched),
            "signals": _fact(signals, f"/repos/{owner_repo}/contents/", fetched),
        }

    def _dependencies(self, base: str, stamp: str, names: list[str]) -> dict:
        source = base.removeprefix("https://api.github.com") + "/contents/"
        chosen = [name for name in DEPENDENCY_FILES if name in names]
        if not chosen:
            return _fact([], source, stamp)
        rows = []
        fetched = stamp
        for name in chosen[:3]:
            path = f"/repos{base.removeprefix('https://api.github.com/repos')}/contents/{name}"
            status, body, got = self._get(base + "/contents/" + name, stamp, accept="application/vnd.github.raw+json")
            fetched = got or fetched
            if status != 200 or not isinstance(body, str):
                rows.append({"path": name, "lines": None, "source": path, "fetched_at": got})
                continue
            lines = []
            for raw in body.splitlines():
                if not raw.strip():
                    continue
                lines.append(raw[:DEP_CHARS])
                if len(lines) >= DEP_LINES:
                    break
            rows.append({"path": name, "lines": lines, "source": path, "fetched_at": got})
        return _fact(rows, source, fetched)


def build_profile(url: str, transport=None, cache_path: Path | None = None, now: datetime | None = None, token: str = "") -> dict:
    parsed = parse_github_url(url)
    if parsed is None:
        raise ValueError("invalid_github_url")
    return RepoProfiles(transport=transport, cache_path=cache_path, token=token).one(*parsed, now)


def _license(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    for key in ("spdx_id", "name"):
        item = value.get(key)
        if isinstance(item, str) and item and item != "NOASSERTION":
            return item
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--cache", type=Path)
    args = parser.parse_args(argv)
    try:
        profile = build_profile(args.url, cache_path=args.cache)
    except ValueError as exc:
        print(f"repo_profile: {exc}", flush=True)
        return 2
    text = json.dumps(profile, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
