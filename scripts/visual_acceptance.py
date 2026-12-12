#!/usr/bin/env python3
"""驾驶舱可视化证据回传验收：本机无头打开页面、点击页签、截真实图并对照预期。

默认用脱敏夹具在 127.0.0.1 渲染 dashboard.html，不访问公网、不使用 basic auth、
不把令牌或公网 IP 写入记录。机器检查通过不等于已验收：还须单独记录人工抽检。

入口：
  python3 scripts/visual_acceptance.py            # 跑完整验收，失败非零退出
  python3 ops/scripts/visual_accept.py            # 同上
  python3 scripts/visual_acceptance.py --check-only --record docs/visual-acceptance/latest/record.json

退出码：0 通过；1 机器检查未通过；2 用法或环境错误（例如找不到 Chrome）。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HTML = ROOT / "dashboard.html"
DEFAULT_FIXTURES = ROOT / "tests" / "fixtures" / "visual-acceptance"
DEFAULT_OUT = ROOT / "docs" / "visual-acceptance" / "latest"
WATCHED_PATHS = (
    "dashboard.html",
    "dashboard-legacy.html",
)
FIXTURE_GLOB = "tests/fixtures/visual-acceptance/*.json"
SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")

CORE_STEPS = (
    {
        "id": "decision",
        "label": "业务决策",
        "selector": 'button.tab-btn[data-tab="decision"]',
        "panel": "#tab-decision",
        "screenshot": "screenshots/01-decision.png",
        "expected_texts": (
            "业务决策",
            "行动清单",
            "方法回测：不能证明有效",
            "产业现状",
            "股价与产业关联",
            "产业未来",
            "板块结论",
            "VISACCEPT-THESIS-SENTINEL",
            "VISACCEPT-FALSIFY-SENTINEL",
            "缺数据",
            "量化信号总览",
            "VISACCEPT-QUANT-SENTINEL",
            "VISACCEPT-OVERSEAS-SENTINEL",
            "VISACCEPT-OVERSEAS-FULL-SUMMARY",
            "VISACCEPT-RADAR-SENTINEL",
        ),
    },
    {
        "id": "tasks",
        "label": "任务与进展",
        "selector": 'button.tab-btn[data-tab="tasks"]',
        "panel": "#tab-tasks",
        "screenshot": "screenshots/02-tasks.png",
        "expected_texts": (
            "任务与进展",
            "升级路线真值",
            "VISACCEPT-ROADMAP-SENTINEL",
            "VISACCEPT-DELIVERY-SENTINEL",
            "VISACCEPT-MUSE-SENTINEL",
        ),
    },
    {
        "id": "architecture",
        "label": "系统架构",
        "selector": 'button.tab-btn[data-tab="architecture"]',
        "panel": "#tab-architecture",
        "screenshot": "screenshots/03-architecture.png",
        "expected_texts": (
            "系统架构",
            "VISACCEPT-ARCH-SENTINEL",
        ),
    },
    {
        "id": "ops",
        "label": "服务器与运维",
        "selector": 'button.tab-btn[data-tab="ops"]',
        "panel": "#tab-ops",
        "screenshot": "screenshots/04-ops.png",
        "expected_texts": (
            "服务器与运维",
            "VISACCEPT-SERVICE-SENTINEL",
            "日备最近成功时间",
            "12-03 04:25",
            "周归档最近时间",
            "硬锁告警摘要",
            "只读告警（不拦住合并）",
            "额度观测",
            "已核到",
        ),
    },
    {
        "id": "panorama",
        "label": "全景规划",
        "selector": 'button.tab-btn[data-tab="panorama"]',
        "panel": "#tab-panorama",
        "screenshot": "screenshots/05-panorama.png",
        "expected_texts": (
            "全景规划",
            "VISACCEPT-PANORAMA-SENTINEL",
        ),
    },
    {
        "id": "commander",
        "label": "指挥官简报",
        "selector": 'button.tab-btn[data-tab="commander"]',
        "panel": "#tab-commander",
        "screenshot": "screenshots/06-commander.png",
        "expected_texts": (
            "指挥官简报",
            "本地工单登记",
            "脱敏简报",
            "VISACCEPT-COMMANDER-SENTINEL",
            "缺测",
            "人工登录核看",
        ),
    },
    {
        "id": "sector_reports",
        "label": "11 板块研报",
        "selector": "#reports-tab",
        "panel": "#tab-sector_reports",
        "screenshot": "screenshots/07-sector-reports.png",
        "expected_texts": ("重点跟踪", "机器人研报样例", "恒生科技研报样例", "其他齐全板块", "待补齐：过期 1 · 空窗 7"),
    },
)

SECRET_RE = re.compile(
    r"(-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|"
    r"gh[pousr]_[A-Za-z0-9_]{20,}|"
    r"AKIA[0-9A-Z]{16}|"
    r"sk-[A-Za-z0-9]{16,}|"
    r"Bearer\s+[A-Za-z0-9\-._~+/]+=*)"
)
DOC_IP_NETS = (
    "192.0.2.0/24",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
)


def now_cn() -> datetime:
    return datetime.now(SHANGHAI)


def iso_cn(dt: datetime | None = None) -> str:
    dt = dt or now_cn()
    return dt.strftime("%Y-%m-%d %H:%M") + " (UTC+8)"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def find_chrome(explicit: str | None = None) -> str | None:
    if explicit:
        return explicit if Path(explicit).exists() or shutil.which(explicit) else None
    env = os.environ.get("CHROME_BIN") or os.environ.get("GOOGLE_CHROME_BIN")
    if env and (Path(env).exists() or shutil.which(env)):
        return env
    for name in (
        "google-chrome",
        "google-chrome-stable",
        "chromium-browser",
        "chromium",
        "chrome",
    ):
        found = shutil.which(name)
        if found:
            return found
    for path in (
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium-browser",
        "/usr/bin/chromium",
    ):
        if Path(path).exists():
            return path
    return None


def list_watched_hashes(root: Path = ROOT) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for rel in WATCHED_PATHS:
        path = root / rel
        if path.is_file():
            out[rel] = {"sha256": sha256_file(path), "size": path.stat().st_size}
    for path in sorted((root).glob(FIXTURE_GLOB)):
        rel = path.relative_to(root).as_posix()
        out[rel] = {"sha256": sha256_file(path), "size": path.stat().st_size}
    return out


def scan_text_for_leaks(text: str) -> list[str]:
    import ipaddress

    issues: list[str] = []
    if SECRET_RE.search(text):
        issues.append("possible_secret")
    for match in re.finditer(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text):
        try:
            ip = ipaddress.ip_address(match.group())
        except ValueError:
            continue
        if any(ip in ipaddress.ip_network(net) for net in DOC_IP_NETS):
            continue
        if ip.is_global:
            issues.append(f"public_ip:{ip}")
    return issues


def display_change_accepted(record: dict[str, Any]) -> bool:
    human = record.get("human_review") or {}
    return (
        record.get("machine_result") == "pass"
        and human.get("status") == "pass"
        and bool(str(human.get("reviewer") or "").strip())
        and bool(str(human.get("conclusion") or "").strip())
        and bool(human.get("reviewed_at"))
    )


# ---------- 夹具 HTTP 服务（仅 127.0.0.1） ----------


class FixtureHandler(http.server.BaseHTTPRequestHandler):
    root: Path
    html_path: Path
    fixture_dir: Path

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        if path.endswith("/api/dashboard"):
            qs = urllib.parse.parse_qs(parsed.query)
            source = (qs.get("source") or [""])[0]
            section = source.split(":", 1)[-1] if source else ""
            payload_path = self.fixture_dir / f"{section}.json"
            if not payload_path.is_file():
                body = json.dumps({"error": "unknown_section", "section": section}).encode()
                self._send(404, "application/json", body)
                return
            data = json.loads(payload_path.read_text(encoding="utf-8"))
            if section == "sector_reports":
                now = datetime.now(timezone.utc)
                for item in data["items"]:
                    age = item.pop("fixture_sync_age_hours", None)
                    if age is not None:
                        item["synced_at"] = (now - timedelta(hours=age)).isoformat()
            body = json.dumps({"data": data}, ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
            return
        if path in ("/", "/dashboard.html"):
            body = self.html_path.read_bytes()
            self._send(200, "text/html; charset=utf-8", body)
            return
        if path.endswith("/dashboard-legacy.html"):
            legacy = self.root / "dashboard-legacy.html"
            if legacy.is_file():
                self._send(200, "text/html; charset=utf-8", legacy.read_bytes())
                return
        self._send(404, "text/plain", b"not found")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        return

    def _send(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def start_fixture_server(
    html_path: Path,
    fixture_dir: Path,
    root: Path = ROOT,
    host: str = "127.0.0.1",
    port: int = 0,
) -> tuple[http.server.ThreadingHTTPServer, str]:
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("fixture server must bind to loopback only")

    class BoundHandler(FixtureHandler):
        pass

    BoundHandler.root = root
    BoundHandler.html_path = html_path
    BoundHandler.fixture_dir = fixture_dir
    server = http.server.ThreadingHTTPServer((host, port), BoundHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    bound_host, bound_port = server.server_address[:2]
    base = f"http://127.0.0.1:{bound_port}"
    return server, base


# ---------- 最小 WebSocket / CDP 客户端（标准库） ----------


class WebSocketClient:
    """足够用于 Chrome DevTools 文本帧的最小客户端。"""

    def __init__(self, url: str, timeout: float = 20.0) -> None:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("ws", "http"):
            raise ValueError(f"unsupported websocket url: {url}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        buffer = b""
        while b"\r\n\r\n" not in buffer:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("websocket handshake closed")
            buffer += chunk
        header, rest = buffer.split(b"\r\n\r\n", 1)
        if b"101" not in header.split(b"\r\n", 1)[0]:
            raise ConnectionError(f"websocket handshake failed: {header.splitlines()[0]!r}")
        self._pending = rest

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        self._send_frame(0x1, payload)

    def recv_text(self) -> str:
        while True:
            opcode, payload = self._recv_frame()
            if opcode == 0x1:
                return payload.decode("utf-8")
            if opcode == 0x2:
                return payload.decode("utf-8")
            if opcode == 0x8:
                raise ConnectionError("websocket closed")
            if opcode == 0x9:
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        header = bytearray()
        header.append(0x80 | (opcode & 0x0F))
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(header + masked)

    def _recv_exact(self, size: int) -> bytes:
        data = b""
        if self._pending:
            take = self._pending[:size]
            self._pending = self._pending[size:]
            data += take
        while len(data) < size:
            chunk = self._sock.recv(size - len(data))
            if not chunk:
                raise ConnectionError("websocket recv closed")
            data += chunk
        return data

    def _recv_frame(self) -> tuple[int, bytes]:
        b1, b2 = self._recv_exact(2)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", self._recv_exact(2))
        elif length == 127:
            (length,) = struct.unpack("!Q", self._recv_exact(8))
        mask = self._recv_exact(4) if masked else b""
        payload = self._recv_exact(length)
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return opcode, payload


class ChromeSession:
    def __init__(self, chrome_bin: str, width: int = 1440, height: int = 900) -> None:
        self.chrome_bin = chrome_bin
        self.width = width
        self.height = height
        self.proc: subprocess.Popen[bytes] | None = None
        self.user_data_dir: Path | None = None
        self.ws: WebSocketClient | None = None
        self._cmd_id = 0
        self._debug_port = 0

    def start(self) -> None:
        self.user_data_dir = Path(tempfile.mkdtemp(prefix="visual-accept-chrome-"))
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        self._debug_port = port
        cmd = [
            self.chrome_bin,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-translate",
            "--disable-features=Translate,MediaRouter",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--remote-allow-origins=*",
            f"--window-size={self.width},{self.height}",
            f"--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={self.user_data_dir}",
            "about:blank",
        ]
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        version = self._wait_devtools()
        ws_url = version.get("webSocketDebuggerUrl")
        if not ws_url:
            raise RuntimeError("chrome did not expose a DevTools websocket")
        browser_ws = WebSocketClient(ws_url)
        target = self._browser_call(browser_ws, "Target.createTarget", {"url": "about:blank"})
        target_id = target["result"]["targetId"]
        attached = self._browser_call(
            browser_ws,
            "Target.attachToTarget",
            {"targetId": target_id, "flatten": True},
        )
        session_id = attached["result"]["sessionId"]
        browser_ws.close()
        # Attach via page-level websocket for simpler messaging.
        page = self._http_json(f"http://127.0.0.1:{port}/json/list")
        page_url = None
        for item in page if isinstance(page, list) else []:
            if item.get("id") == target_id or item.get("type") == "page":
                page_url = item.get("webSocketDebuggerUrl")
                if item.get("id") == target_id:
                    break
        if not page_url:
            raise RuntimeError("could not find page websocket")
        self.ws = WebSocketClient(page_url)
        self.call("Page.enable")
        self.call("Runtime.enable")
        self.call("Emulation.setDeviceMetricsOverride", {
            "width": self.width,
            "height": self.height,
            "deviceScaleFactor": 1,
            "mobile": False,
        })
        _ = session_id

    def navigate(self, url: str, timeout: float = 20.0) -> None:
        self.call("Page.navigate", {"url": url})
        self._wait_event("Page.loadEventFired", timeout=timeout)

    def evaluate(self, expression: str) -> Any:
        result = self.call("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": True,
        })
        remote = result.get("result", {}).get("result", {})
        if remote.get("subtype") == "error" or result.get("result", {}).get("exceptionDetails"):
            details = result.get("result", {}).get("exceptionDetails") or remote
            raise RuntimeError(f"Runtime.evaluate failed: {details}")
        return remote.get("value")

    def screenshot(self) -> bytes:
        # 先滚到顶部，再按文档高度截整页，避免只留下首屏。
        metrics = self.evaluate(
            "({width: Math.max(document.documentElement.scrollWidth, document.body.scrollWidth, innerWidth),"
            " height: Math.max(document.documentElement.scrollHeight, document.body.scrollHeight, innerHeight)})"
        ) or {}
        width = max(int(metrics.get("width") or self.width), self.width)
        height = max(int(metrics.get("height") or self.height), self.height)
        height = min(height, 8000)
        self.call("Emulation.setDeviceMetricsOverride", {
            "width": width,
            "height": height,
            "deviceScaleFactor": 1,
            "mobile": False,
        })
        self.evaluate("window.scrollTo(0, 0)")
        time.sleep(0.15)
        result = self.call("Page.captureScreenshot", {
            "format": "png",
            "fromSurface": True,
            "captureBeyondViewport": True,
        })
        data = result["result"]["data"]
        self.call("Emulation.setDeviceMetricsOverride", {
            "width": self.width,
            "height": self.height,
            "deviceScaleFactor": 1,
            "mobile": False,
        })
        return base64.b64decode(data)

    def click_selector(self, selector: str) -> bool:
        js = f"""
        (function() {{
          const el = document.querySelector({json.dumps(selector)});
          if (!el || !el.getClientRects().length) return {{ok: false, reason: 'missing'}};
          el.click();
          return {{ok: true, reason: 'clicked'}};
        }})()
        """
        result = self.evaluate(js) or {}
        return bool(result.get("ok"))

    def close(self) -> None:
        if self.ws is not None:
            try:
                self.ws.close()
            except OSError:
                pass
            self.ws = None
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None
        if self.user_data_dir is not None:
            shutil.rmtree(self.user_data_dir, ignore_errors=True)
            self.user_data_dir = None

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
        if self.ws is None:
            raise RuntimeError("chrome session is not started")
        self._cmd_id += 1
        cmd_id = self._cmd_id
        payload = {"id": cmd_id, "method": method}
        if params:
            payload["params"] = params
        self.ws.send_text(json.dumps(payload))
        deadline = time.time() + timeout
        while time.time() < deadline:
            remaining = deadline - time.time()
            self.ws._sock.settimeout(max(remaining, 0.1))
            message = json.loads(self.ws.recv_text())
            if message.get("id") == cmd_id:
                if "error" in message:
                    raise RuntimeError(f"CDP {method} error: {message['error']}")
                return message
        raise TimeoutError(f"CDP {method} timed out")

    def _browser_call(self, ws: WebSocketClient, method: str, params: dict[str, Any], timeout: float = 20.0) -> dict[str, Any]:
        self._cmd_id += 1
        cmd_id = self._cmd_id
        ws.send_text(json.dumps({"id": cmd_id, "method": method, "params": params}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            ws._sock.settimeout(max(deadline - time.time(), 0.1))
            message = json.loads(ws.recv_text())
            if message.get("id") == cmd_id:
                if "error" in message:
                    raise RuntimeError(f"CDP {method} error: {message['error']}")
                return message
        raise TimeoutError(f"CDP {method} timed out")

    def _wait_event(self, method: str, timeout: float = 20.0) -> dict[str, Any]:
        if self.ws is None:
            raise RuntimeError("chrome session is not started")
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.ws._sock.settimeout(max(deadline - time.time(), 0.1))
            message = json.loads(self.ws.recv_text())
            if message.get("method") == method:
                return message
        raise TimeoutError(f"timeout waiting for {method}")

    def _wait_devtools(self, timeout: float = 15.0) -> dict[str, Any]:
        deadline = time.time() + timeout
        last_error = None
        url = f"http://127.0.0.1:{self._debug_port}/json/version"
        while time.time() < deadline:
            if self.proc and self.proc.poll() is not None:
                raise RuntimeError(f"chrome exited early with code {self.proc.returncode}")
            try:
                return self._http_json(url)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                time.sleep(0.1)
        raise RuntimeError(f"chrome DevTools not ready: {last_error}")

    def _http_json(self, url: str) -> Any:
        with urllib.request.urlopen(url, timeout=2) as resp:
            return json.loads(resp.read().decode("utf-8"))


# ---------- 收集实际结果并对照预期 ----------


PROBE_JS = r"""
(function(tabId) {
  const sticky = document.querySelector('.sticky-chrome');
  const stickyCs = sticky ? getComputedStyle(sticky) : null;
  const stickyRect = sticky ? sticky.getBoundingClientRect() : null;
  const btn = document.querySelector('button.tab-btn[data-tab="' + tabId + '"], #tabs [data-main-tab="' + tabId + '"]');
  const active = document.querySelector('#system-panel:not([hidden]) button[data-tab][aria-selected="true"]')
    || document.querySelector('#tabs [aria-selected="true"]');
  const panel = document.getElementById('tab-' + tabId);
  const topbar = document.querySelector('.sticky-chrome .topbar, header.topbar');
  const textOf = (node) => (node && (node.innerText || node.textContent) || '').replace(/\s+/g, ' ').trim();
  return {
    title: document.title || '',
    hash: location.hash || '',
    activeTab: active ? active.dataset.tab || active.dataset.mainTab : null,
    tabLabelPresent: !!(btn && textOf(btn)),
    tabAriaSelected: btn ? btn.getAttribute('aria-selected') : null,
    tabActiveClass: !!(btn && btn.classList.contains('active')),
    panelActive: !!(panel && panel.classList.contains('active')),
    panelText: textOf(panel),
    bodyText: textOf(document.body).slice(0, 4000),
    sticky: sticky ? {
      exists: true,
      position: stickyCs.position,
      cssTop: stickyCs.top,
      visible: stickyRect.width > 0 && stickyRect.height > 0,
      y: Math.round(stickyRect.y),
      height: Math.round(stickyRect.height)
    } : {exists: false},
    topbarVisible: !!(topbar && topbar.getBoundingClientRect().height > 0)
  };
})
"""


def probe_page(session: ChromeSession, tab_id: str) -> dict[str, Any]:
    return session.evaluate(f"({PROBE_JS})({json.dumps(tab_id)})") or {}


def _probe_blob(actual: dict[str, Any]) -> str:
    return (actual.get("panelText") or "") + "\n" + (actual.get("bodyText") or "")


def wait_for_text(session: ChromeSession, tab_id: str, needle: str, timeout: float = 8.0) -> dict[str, Any]:
    return wait_for_texts(session, tab_id, (needle,), timeout=timeout)


def wait_for_texts(session: ChromeSession, tab_id: str, needles: tuple[str, ...] | list[str], timeout: float = 8.0) -> dict[str, Any]:
    """等到页签正文里出现全部预期文字再返回。

    只等最后一条会在静态说明里提前命中（运维页介绍句含「已核到」），
    动态卡片尚未写入时就被当成已渲染。
    """
    deadline = time.time() + timeout
    last: dict[str, Any] = {}
    pending = tuple(needles)
    while time.time() < deadline:
        last = probe_page(session, tab_id)
        blob = _probe_blob(last)
        if pending and all(needle in blob for needle in pending):
            return last
        time.sleep(0.15)
    return last



def sticky_offset(value) -> int | None:
    """把吸顶元素的 y 转成整数；0 是合法值（贴在顶部）。"""
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def compare_step(step: dict[str, Any], actual: dict[str, Any], clicked: bool, screenshot_ok: bool) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    failures: list[str] = []

    def add(kind: str, expected: str, ok: bool, actual_value: Any = None) -> None:
        item = {"kind": kind, "expected": expected, "ok": ok, "actual": actual_value}
        checks.append(item)
        if not ok:
            failures.append(f"{kind}: 预期 {expected}，实际 {actual_value!r}")

    add("click", "关键点击已发生", clicked, "clicked" if clicked else "not_clicked")
    add("screenshot", "当次运行产生真实截图", screenshot_ok, "written" if screenshot_ok else "missing")

    sticky = actual.get("sticky") or {}
    try:
        sticky_y = int(sticky.get("y"))
    except (TypeError, ValueError):
        sticky_y = None
    sticky_ok = (
        bool(sticky.get("exists"))
        and sticky.get("position") == "sticky"
        and bool(sticky.get("visible"))
        and sticky_y is not None
        and abs(sticky_y) <= 2
    )
    add("sticky_chrome", "吸顶容器可见且贴在顶部", sticky_ok, sticky)
    add("topbar", "顶部状态栏可见", bool(actual.get("topbarVisible")), actual.get("topbarVisible"))
    add(
        "active_tab",
        f"当前页签为 {step['id']}",
        actual.get("activeTab") == step["id"] and actual.get("tabAriaSelected") == "true" and bool(actual.get("panelActive")),
        {
            "activeTab": actual.get("activeTab"),
            "aria": actual.get("tabAriaSelected"),
            "panelActive": actual.get("panelActive"),
        },
    )
    blob = (actual.get("panelText") or "") + "\n" + (actual.get("bodyText") or "")
    for text in step["expected_texts"]:
        add("text", text, text in blob, "present" if text in blob else "missing")

    result = "pass" if not failures else "fail"
    return {"checks": checks, "failures": failures, "result": result}


def render_record_markdown(record: dict[str, Any]) -> str:
    lines = [
        "# 可视化验收记录",
        "",
        f"- 生成时间：{record.get('generated_at_cn')}",
        f"- 页面范围：{record.get('page_scope')}",
        f"- 机器检查：{'通过' if record.get('machine_result') == 'pass' else '未通过'}",
        f"- 人工抽检：{(record.get('human_review') or {}).get('status') or 'pending'}（没有人看过的截图，不单独当作已验收）",
        f"- 展示改动已验收：{'是' if record.get('display_change_accepted') else '否'}",
        "",
        "## 人工抽检（单独记录）",
        "",
        "请打开下方截图，核对照片里是否出现「预期」列的文字和页签，并确认吸顶栏在滚动后仍固定在顶部。",
        "",
        f"- 抽检人：{(record.get('human_review') or {}).get('reviewer') or '（待填写）'}",
        f"- 抽检时间：{(record.get('human_review') or {}).get('reviewed_at') or '（待填写）'}",
        f"- 结论：{(record.get('human_review') or {}).get('conclusion') or '待抽检'}",
        "",
        "## 步骤对照（预期 vs 实际）",
        "",
    ]
    for step in record.get("steps") or []:
        lines.append(f"### {step.get('label') or step.get('id')}")
        lines.append("")
        lines.append(f"- 动作：{step.get('action')}")
        lines.append(f"- 截图：`{step.get('screenshot')}`")
        lines.append(f"- 步骤结果：{'通过' if step.get('result') == 'pass' else '未通过'}")
        lines.append("")
        lines.append("| 检查 | 预期 | 实际 | 结果 |")
        lines.append("| --- | --- | --- | --- |")
        for check in step.get("checks") or []:
            lines.append(
                f"| {check.get('kind')} | {check.get('expected')} | {json.dumps(check.get('actual'), ensure_ascii=False)} | "
                f"{'通过' if check.get('ok') else '未通过'} |"
            )
        lines.append("")
    if record.get("failures"):
        lines.append("## 失败摘要")
        lines.append("")
        for item in record["failures"]:
            lines.append(f"- {item}")
        lines.append("")
    lines.append("单测结果不写在本文件里，由 `python3 -m unittest` 单独记录。")
    lines.append("")
    return "\n".join(lines)


def empty_human_review() -> dict[str, Any]:
    return {
        "status": "pending",
        "reviewer": "",
        "conclusion": "",
        "reviewed_at": None,
        "note": "没有人看过的截图，不单独当作已验收",
    }


def run_acceptance(
    *,
    html_path: Path = DEFAULT_HTML,
    fixture_dir: Path = DEFAULT_FIXTURES,
    out_dir: Path = DEFAULT_OUT,
    chrome_bin: str | None = None,
    width: int = 1440,
    height: int = 900,
    root: Path = ROOT,
) -> dict[str, Any]:
    chrome = find_chrome(chrome_bin)
    if not chrome:
        raise EnvironmentError("找不到 Chrome / Chromium。请安装 google-chrome 或设置 CHROME_BIN。")
    if not html_path.is_file():
        raise FileNotFoundError(html_path)
    if not fixture_dir.is_dir():
        raise FileNotFoundError(fixture_dir)

    out_dir = out_dir.resolve()
    shot_dir = out_dir / "screenshots"
    if out_dir.exists():
        for old in out_dir.glob("record.*"):
            old.unlink()
        if shot_dir.exists():
            for old in shot_dir.glob("*.png"):
                old.unlink()
    shot_dir.mkdir(parents=True, exist_ok=True)

    server, base = start_fixture_server(html_path, fixture_dir, root=root)
    session = ChromeSession(chrome, width=width, height=height)
    steps_out: list[dict[str, Any]] = []
    failures: list[str] = []
    try:
        session.start()
        session.navigate(base + "/dashboard.html")
        wait_for_text(session, "sector_reports", "机器人研报样例", timeout=10)
        default_home = session.evaluate("""(
          document.querySelector('#tabs [aria-selected="true"]').id === 'reports-tab' &&
          document.querySelector('#tabs').querySelectorAll('[role="tab"]').length === 2 &&
          Array.from(document.querySelectorAll('.report-focus-grid .report-card strong'), el => el.textContent)
            .join(',') === '机器人研报样例,恒生科技研报样例' &&
          document.querySelectorAll('.report-focus-grid .report-red-line').length === 2 &&
          document.querySelectorAll('.report-list button.report-row').length === 1 &&
          document.querySelectorAll('#report-grid .report-new').length === 1 &&
          document.querySelector('.report-card .report-new')?.textContent === '新' &&
          !document.querySelector('.report-pending').open &&
          document.querySelector('#system-panel').hidden
        )""")
        opened_system = session.click_selector("#system-tab")
        opened_navigation = session.click_selector("#system-navigation summary")

        for index, step in enumerate(CORE_STEPS):
            clicked = session.click_selector(step["selector"])
            actual = wait_for_texts(session, step["id"], step["expected_texts"], timeout=8)
            # 滚动后再看吸顶是否仍贴顶
            session.evaluate("window.scrollTo(0, Math.min(400, document.body.scrollHeight))")
            time.sleep(0.2)
            sticky_after = session.evaluate(
                """({
                  y: document.querySelector('.sticky-chrome')
                    ? Math.round(document.querySelector('.sticky-chrome').getBoundingClientRect().y)
                    : null,
                  position: document.querySelector('.sticky-chrome')
                    ? getComputedStyle(document.querySelector('.sticky-chrome')).position
                    : null
                })"""
            ) or {}
            actual["stickyAfterScroll"] = sticky_after
            if sticky_after.get("position") == "sticky" and sticky_after.get("y") is not None:
                actual.setdefault("sticky", {})
                if isinstance(actual["sticky"], dict):
                    actual["sticky"]["yAfterScroll"] = sticky_after.get("y")
                    if (sticky_offset(sticky_after.get("y")) is None) or abs(sticky_offset(sticky_after.get("y"))) > 2:
                        actual["sticky"]["y"] = sticky_after.get("y")
            session.evaluate("window.scrollTo(0, 0)")
            time.sleep(0.1)
            png = session.screenshot()
            shot_rel = step["screenshot"]
            shot_path = out_dir / shot_rel
            shot_path.parent.mkdir(parents=True, exist_ok=True)
            shot_path.write_bytes(png)
            screenshot_ok = shot_path.is_file() and len(png) > 8000 and png[:8] == b"\x89PNG\r\n\x1a\n"
            compared = compare_step(step, actual, clicked, screenshot_ok)
            if step["id"] == "sector_reports":
                opened_report = session.click_selector(".report-list button.report-row")
                drawer = session.evaluate("""(
                  document.querySelector('#report-drawer').open &&
                  document.querySelector('#report-drawer-body').textContent === '研报正文样例' &&
                  document.querySelector('#report-drawer-red-line .report-red-line').textContent.includes('样例指标跌破阈值') &&
                  document.querySelector('#report-drawer-footer a')?.href === 'https://example.org/report' &&
                  document.querySelector('#report-drawer-footer a')?.target === '_blank' &&
                  document.querySelector('#report-drawer-footer').getBoundingClientRect().bottom <= innerHeight
                )""")
                (shot_dir / "08-report-drawer.png").write_bytes(session.screenshot())
                closed_report = session.click_selector(".report-drawer-close")
                drawer_closed = session.evaluate("!document.querySelector('#report-drawer').open")
                opened_pending = session.click_selector(".report-pending summary")
                pending = session.evaluate("""(
                  document.querySelector('.report-pending').open &&
                  document.querySelectorAll('.report-pending [data-status="过期"]').length === 1 &&
                  document.querySelectorAll('.report-pending [data-status="空窗"]').length === 7
                )""")
                (shot_dir / "09-report-pending.png").write_bytes(session.screenshot())
                opened_expired = session.click_selector(".report-pending button.report-row")
                no_source = session.evaluate("""(
                  document.querySelector('#report-drawer').open &&
                  document.querySelector('#report-drawer-footer button:disabled')?.textContent === '无一手链接'
                )""")
                session.click_selector(".report-drawer-close")
                fits = session.evaluate("document.documentElement.scrollWidth <= innerWidth")
                for kind, expected, ok in (
                    ("default_home", "默认展开两张重点研报，仅近期同步显示新角标，待补齐折叠", default_home),
                    ("system_navigation", "点击系统运维后可展开旧页面导航", opened_system and opened_navigation),
                    ("report_pending", "展开待补齐可见过期和空窗，过期详情无来源时按钮置灰", opened_pending and pending and opened_expired and no_source),
                    ("report_drawer", "点击打开正文和来源链接，关闭后返回首页", opened_report and drawer and closed_report and drawer_closed),
                    ("viewport_width", "研报首页无横向溢出", fits),
                ):
                    compared["checks"].append({"kind": kind, "expected": expected, "ok": bool(ok), "actual": bool(ok)})
                    if not ok:
                        compared["failures"].append(f"{kind}: {expected}")
                        compared["result"] = "fail"
            if sticky_after.get("position") != "sticky" or sticky_offset(sticky_after.get("y")) is None or abs(sticky_offset(sticky_after.get("y"))) > 2:
                compared["checks"].append({
                    "kind": "sticky_after_scroll",
                    "expected": "滚动后吸顶栏仍贴在顶部",
                    "ok": False,
                    "actual": sticky_after,
                })
                compared["failures"].append(f"sticky_after_scroll: {sticky_after!r}")
                compared["result"] = "fail"
            else:
                compared["checks"].append({
                    "kind": "sticky_after_scroll",
                    "expected": "滚动后吸顶栏仍贴在顶部",
                    "ok": True,
                    "actual": sticky_after,
                })
            step_record = {
                "id": step["id"],
                "label": step["label"],
                "action": "打开页面并点击页签" if index == 0 else "点击页签",
                "selector": step["selector"],
                "clicked": clicked,
                "screenshot": shot_rel,
                "sha256": sha256_bytes(png) if screenshot_ok else None,
                "bytes": len(png),
                "actual": {
                    "activeTab": actual.get("activeTab"),
                    "hash": actual.get("hash"),
                    "tabAriaSelected": actual.get("tabAriaSelected"),
                    "panelActive": actual.get("panelActive"),
                    "sticky": actual.get("sticky"),
                    "panelExcerpt": (actual.get("panelText") or "")[:400],
                },
                "checks": compared["checks"],
                "failures": compared["failures"],
                "result": compared["result"],
            }
            steps_out.append(step_record)
            if compared["result"] != "pass":
                failures.extend(f"{step['id']}: {item}" for item in compared["failures"])
    finally:
        session.close()
        server.shutdown()
        server.server_close()

    record = {
        "schema": "visual_acceptance_v1",
        "generated_at": now_cn().isoformat(),
        "generated_at_cn": iso_cn(),
        "page_scope": "驾驶舱研报首页、筛选、正文抽屉与系统运维收纳页切换。使用本机 127.0.0.1 脱敏样例数据渲染。",
        "html_files": list_watched_hashes(root),
        "fixture_dir": "tests/fixtures/visual-acceptance",
        "viewport": {"width": width, "height": height},
        "server": {
            "host": "127.0.0.1",
            "note": "仅绑定回环地址，无 basic auth，夹具为脱敏样例，不写入公网 IP 或令牌",
        },
        "chrome_bin": os.path.basename(chrome),
        "machine_result": "pass" if not failures else "fail",
        "human_review": empty_human_review(),
        "display_change_accepted": False,
        "steps": steps_out,
        "failures": failures,
        "unit_tests": "另计。请运行 python3 -m unittest discover -s tests -v，不与本记录混写。",
    }
    record["display_change_accepted"] = display_change_accepted(record)
    leaks = scan_text_for_leaks(json.dumps(record, ensure_ascii=False))
    if leaks:
        record["machine_result"] = "fail"
        record["failures"] = list(record["failures"]) + [f"记录含敏感信息：{item}" for item in leaks]
        record["display_change_accepted"] = False

    (out_dir / "record.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (out_dir / "record.md").write_text(render_record_markdown(record), encoding="utf-8")
    return record


def validate_record(
    record: dict[str, Any],
    *,
    root: Path = ROOT,
    record_dir: Path | None = None,
    require_current_hashes: bool = True,
) -> list[str]:
    issues: list[str] = []
    if record.get("schema") != "visual_acceptance_v1":
        issues.append("记录 schema 不是 visual_acceptance_v1")
    if require_current_hashes:
        current = list_watched_hashes(root)
        recorded = record.get("html_files") or {}
        for rel, meta in current.items():
            other = recorded.get(rel)
            if not other:
                issues.append(f"记录未收录当前文件哈希：{rel}")
            elif other.get("sha256") != meta["sha256"]:
                issues.append(f"记录哈希与当前文件不一致（需重跑验收）：{rel}")
    if record.get("machine_result") != "pass":
        issues.append("机器检查未通过，不能把这次展示改动记成已验收")
    steps = record.get("steps") or []
    if len(steps) < 4:
        issues.append("记录中的页签步骤不足 4 个")
    for step in steps:
        if not step.get("clicked"):
            issues.append(f"{step.get('id')}: 关键点击没有发生")
        if step.get("result") != "pass":
            issues.append(f"{step.get('id')}: 步骤未通过")
        shot = step.get("screenshot")
        if record_dir and shot:
            path = record_dir / shot
            if not path.is_file():
                issues.append(f"{step.get('id')}: 缺少截图 {shot}")
            else:
                data = path.read_bytes()
                if data[:8] != b"\x89PNG\r\n\x1a\n":
                    issues.append(f"{step.get('id')}: 截图不是 PNG")
                if step.get("sha256") and sha256_bytes(data) != step.get("sha256"):
                    issues.append(f"{step.get('id')}: 截图哈希与记录不一致")
        for check in step.get("checks") or []:
            if not check.get("ok"):
                issues.append(f"{step.get('id')}: 预期对不上（{check.get('expected')}）")
    if record.get("display_change_accepted") and not display_change_accepted(record):
        issues.append("展示改动被标为已验收，但人工抽检结论不完整")
    leaks = scan_text_for_leaks(json.dumps(record, ensure_ascii=False))
    if leaks:
        issues.append("记录疑似含公网 IP 或令牌：" + ", ".join(leaks))
    return issues


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="驾驶舱可视化证据回传验收")
    parser.add_argument("--html", default=str(DEFAULT_HTML), help="要打开的 HTML 文件")
    parser.add_argument("--fixtures", default=str(DEFAULT_FIXTURES), help="脱敏样例数据目录")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="截图与记录输出目录")
    parser.add_argument("--chrome", default=None, help="Chrome / Chromium 可执行文件路径")
    parser.add_argument("--width", type=int, default=1440)
    parser.add_argument("--height", type=int, default=900)
    parser.add_argument("--check-only", action="store_true", help="只核对已有记录，不启动浏览器")
    parser.add_argument("--record", default=None, help="--check-only 时要核对的 record.json")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.check_only:
        record_path = Path(args.record or (Path(args.out) / "record.json"))
        if not record_path.is_file():
            print(f"可视化验收：找不到记录 {record_path}", file=sys.stderr)
            return 1
        record = json.loads(record_path.read_text(encoding="utf-8"))
        issues = validate_record(record, record_dir=record_path.parent, require_current_hashes=True)
        if issues:
            print("可视化验收：记录核对未通过：", file=sys.stderr)
            for issue in issues:
                print(f"  - {issue}", file=sys.stderr)
            return 1
        print(f"可视化验收：记录核对通过（{record_path}），机器检查通过，人工抽检仍为 {(record.get('human_review') or {}).get('status')}。")
        return 0

    try:
        record = run_acceptance(
            html_path=Path(args.html),
            fixture_dir=Path(args.fixtures),
            out_dir=Path(args.out),
            chrome_bin=args.chrome,
            width=args.width,
            height=args.height,
        )
    except EnvironmentError as exc:
        print(f"可视化验收：环境错误：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"可视化验收：运行失败：{exc}", file=sys.stderr)
        return 1

    out = Path(args.out)
    print(f"可视化验收：机器检查={'通过' if record.get('machine_result') == 'pass' else '未通过'}。记录：{out / 'record.md'}")
    if record.get("failures"):
        for item in record["failures"]:
            print(f"  - {item}", file=sys.stderr)
        return 1
    print("人工抽检仍为 pending：截图须由人查看后再记抽检结论，不能单独当作已验收。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
