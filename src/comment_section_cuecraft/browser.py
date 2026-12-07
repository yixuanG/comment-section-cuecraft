"""纯标准库 Chromium CDP 驱动：打开真实浏览器窗口、读取页面状态与接口响应。

设计沿用姐妹项目 social-listening-pipeline/browser.py：
- 仅使用 Python 标准库与 Chromium 调试协议（Chrome / ego lite / Chromium / Edge 均可）。
- 使用独立 user-data-dir 隔离登录态，与日常浏览器互不干扰。
- 自选空闲调试端口（不传 0），避免暴露 navigator.webdriver=true。
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import runner
from .errors import BrowserError, ToolMissing

_IS_WINDOWS = sys.platform == "win32"


def _windows_candidates() -> tuple[str, ...]:
    import winreg

    roots = [
        p
        for p in (
            os.environ.get("LOCALAPPDATA"),
            os.environ.get("PROGRAMFILES"),
            os.environ.get("PROGRAMFILES(X86)"),
        )
        if p
    ]
    found: list[str] = []

    def add(path: str) -> None:
        cleaned = path.strip().strip('"')
        if cleaned and cleaned not in found:
            found.append(cleaned)

    def add_app_paths(exe: str) -> None:
        subkey = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}"
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    value, _ = winreg.QueryValueEx(key, None)
            except OSError:
                continue
            if isinstance(value, str):
                add(value)

    specs = (
        (r"ego lite\ego lite.exe", ""),
        (r"Google\Chrome\Application\chrome.exe", "chrome.exe"),
        (r"Chromium\Application\chrome.exe", ""),
        (r"Microsoft\Edge\Application\msedge.exe", "msedge.exe"),
    )
    for rel, reg_exe in specs:
        for root in roots:
            add(str(Path(root) / rel))
        if reg_exe:
            add_app_paths(reg_exe)
    return tuple(found)


CANDIDATES: tuple[str, ...] = (
    _windows_candidates()
    if _IS_WINDOWS
    else (
        "/Applications/ego lite.app/Contents/MacOS/ego lite",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    )
)
ON_PATH = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "chrome",
    "msedge",
)
POLL = 0.2
STOP_PATIENCE = (10, 5)


def find_browser(configured: str = "") -> str:
    if configured:
        path = Path(configured).expanduser()
        if path.is_file():
            return str(path)
        raise ToolMissing(f"配置里的浏览器不存在：{path}")
    for path in CANDIDATES:
        if Path(path).is_file():
            return path
    for name in ON_PATH:
        found = shutil.which(name)
        if found:
            return found
    raise ToolMissing(
        "没有找到可用的浏览器。请安装 Chrome（或 ego lite、Chromium、Edge），"
        "或在配置的 [browser] 里用 path 指定位置。"
    )


class WebSocket:
    """RFC 6455 最小客户端实现，仅覆盖 CDP 所需的文本帧与心跳。"""

    def __init__(self, url: str, timeout: float = 10) -> None:
        u = urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=timeout)
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            self.sock.sendall(
                f"GET {u.path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode()
            )
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise BrowserError("浏览器的调试接口没有回应")
                head += chunk
            head, _, rest = head.partition(b"\r\n\r\n")
            if b" 101 " not in head.split(b"\r\n", 1)[0]:
                raise BrowserError("浏览器的调试接口拒绝了连接")
            self._buf = rest
            self._parts: list[bytes] = []
        except BaseException:
            self.close()
            raise

    def send(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        n = len(payload)
        if n < 126:
            head = struct.pack("!BB", 0x80 | opcode, 0x80 | n)
        elif n < 65536:
            head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, n)
        else:
            head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, n)
        mask = os.urandom(4)
        key = (mask * (n // 4 + 1))[:n]
        masked = (int.from_bytes(payload, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")
        try:
            self.sock.sendall(head + mask + masked)
        except OSError as e:
            raise BrowserError(f"和浏览器的连接断了（窗口被关掉了？）：{e}") from e

    def _frame(self) -> tuple[bool, int, bytes] | None:
        buf = self._buf
        if len(buf) < 2:
            return None
        n = buf[1] & 0x7F
        at = 2
        if n == 126:
            if len(buf) < 4:
                return None
            n, at = struct.unpack("!H", buf[2:4])[0], 4
        elif n == 127:
            if len(buf) < 10:
                return None
            n, at = struct.unpack("!Q", buf[2:10])[0], 10
        if len(buf) < at + n:
            return None
        self._buf = buf[at + n :]
        return bool(buf[0] & 0x80), buf[0] & 0x0F, buf[at : at + n]

    def recv(self, timeout: float) -> str | None:
        deadline = time.monotonic() + timeout
        while True:
            frame = self._frame()
            if frame is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.sock.settimeout(remaining)
                try:
                    chunk = self.sock.recv(65536)
                except TimeoutError:
                    return None
                except OSError as e:
                    raise BrowserError(f"和浏览器的连接断了（窗口被关掉了？）：{e}") from e
                if not chunk:
                    raise BrowserError("和浏览器的连接断了（窗口被关掉了？）")
                self._buf += chunk
                continue
            fin, opcode, payload = frame
            if opcode == 0x9:
                self._send_frame(0xA, payload)
            elif opcode == 0x8:
                raise BrowserError("浏览器关闭了连接（窗口被关掉了？）")
            elif opcode in (0x0, 0x1, 0x2):
                self._parts.append(payload)
                if fin:
                    text = b"".join(self._parts).decode("utf-8", "replace")
                    self._parts = []
                    return text

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class Page:
    """一个浏览器标签页。track：只监听地址包含该片段的接口响应。"""

    def __init__(self, ws: WebSocket, track: str = "/api/") -> None:
        self.ws = ws
        self.track = track
        self._id = 0
        self._requests: dict[str, dict[str, Any]] = {}
        self._finished: list[str] = []
        self._sent = 0
        self._nav_gen = 0
        self._newest: dict[str, int] = {}
        self._loaded = False
        self.call("Page.enable")
        self.call("Network.enable")

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 30) -> dict:
        self._id += 1
        mine = self._id
        self.ws.send(json.dumps({"id": mine, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            runner.check_stop()
            if time.monotonic() > deadline:
                raise BrowserError(f"浏览器 {timeout:g} 秒内没有回应（{method}）")
            raw = self.ws.recv(POLL)
            if raw is None:
                continue
            msg = json.loads(raw)
            if msg.get("id") == mine:
                if "error" in msg:
                    raise BrowserError(f"{method}：{msg['error'].get('message', '')}")
                return msg.get("result") or {}
            self._on_event(msg)

    def wait(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            runner.check_stop()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            raw = self.ws.recv(min(POLL, remaining))
            if raw is not None:
                self._on_event(json.loads(raw))

    def _drain_pending(self) -> None:
        while (raw := self.ws.recv(0.01)) is not None:
            self._on_event(json.loads(raw))

    def clear_responses(self, part: str = "") -> None:
        """清空已捕获的历史接口响应，并把此刻仍在途的旧请求标为 pre_cutoff。"""
        self._drain_pending()
        if not part:
            for rid in list(self._finished):
                self._finished.remove(rid)
                self._requests.pop(rid, None)
            for info in self._requests.values():
                info["pre_cutoff"] = True
            return
        for rid in list(self._finished):
            info = self._requests.get(rid)
            if info is not None and part in info["url"]:
                self._finished.remove(rid)
                self._requests.pop(rid, None)
        for info in self._requests.values():
            if part in info["url"]:
                info["pre_cutoff"] = True

    def _on_event(self, msg: dict[str, Any]) -> None:
        method, p = msg.get("method"), msg.get("params") or {}
        rid = p.get("requestId")
        if method == "Page.loadEventFired":
            self._loaded = True
        elif method == "Network.requestWillBeSent":
            request = p.get("request") or {}
            if self.track in request.get("url", "") and request.get("method") != "OPTIONS":
                prev = self._requests.get(rid)
                self._sent += 1
                endpoint = request["url"].split("?", 1)[0]
                self._newest[endpoint] = self._sent
                entry: dict[str, Any] = {
                    "url": request["url"],
                    "method": request.get("method", "GET"),
                    "post_data": request.get("postData") or "",
                    "has_post_data": bool(request.get("hasPostData")),
                    "status": 0,
                    "sent": self._sent,
                    "nav_gen": prev["nav_gen"] if prev is not None else self._nav_gen,
                    "endpoint": endpoint,
                }
                if prev is not None and prev.get("pre_cutoff"):
                    entry["pre_cutoff"] = True
                self._requests[rid] = entry
        elif method == "Network.responseReceived" and rid in self._requests:
            response = p.get("response") or {}
            self._requests[rid]["status"] = response.get("status", 0)
            headers = {str(k).lower(): v for k, v in (response.get("headers") or {}).items()}
            verify = headers.get("verifytype") or headers.get("verifyuuid")
            if verify:
                self._requests[rid]["verify"] = str(verify)
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            if rid in self._requests and rid not in self._finished:
                if method == "Network.loadingFailed" and p.get("canceled"):
                    self._requests[rid]["canceled"] = True
                self._finished.append(rid)

    def goto(self, url: str, timeout: float = 45, settle: float = 2.0) -> str:
        self._drain_pending()
        self._nav_gen += 1
        self._loaded = False
        self._requests.clear()
        self._finished.clear()
        self._newest.clear()
        result = self.call("Page.navigate", {"url": url}, timeout)
        if result.get("errorText"):
            raise BrowserError(f"页面打不开：{result['errorText']}")
        deadline = time.monotonic() + timeout
        while not self._loaded:
            if time.monotonic() > deadline:
                raise BrowserError(f"页面 {timeout:g} 秒还没加载完")
            self.wait(POLL)
        self.wait(settle)
        return self.url()

    def evaluate(self, expression: str) -> Any:
        result = self.call(
            "Runtime.evaluate", {"expression": expression, "returnByValue": True}
        )
        if result.get("exceptionDetails"):
            text = (result["exceptionDetails"].get("exception") or {}).get("description", "")
            raise BrowserError(f"页面里的脚本出错：{text[:200]}")
        return (result.get("result") or {}).get("value")

    def eval_json(self, expression: str) -> Any:
        text = self.evaluate(f"JSON.stringify(({expression}) ?? null)")
        return json.loads(text) if isinstance(text, str) else None

    def url(self) -> str:
        return str(self.evaluate("location.href") or "")

    def text(self, limit: int = 3000) -> str:
        js = f"(document.body ? document.body.innerText : '').slice(0, {limit})"
        return str(self.evaluate(js) or "")

    def responses(
        self, part: str, settle: float = 0.5, wait: float = 0.0
    ) -> list[dict[str, Any]]:
        def mine(info: dict[str, Any] | None) -> bool:
            return info is not None and part in info["url"]

        deadline = time.monotonic() + wait
        while time.monotonic() < deadline and not any(
            mine(self._requests.get(rid)) for rid in self._finished
        ):
            self.wait(POLL)
        self.wait(settle)
        out = []
        for rid in list(self._finished):
            info = self._requests.get(rid)
            if not mine(info):
                continue
            self._finished.remove(rid)
            del self._requests[rid]
            body = None
            post_data = info.get("post_data") or ""
            if not post_data and info.get("has_post_data"):
                try:
                    got_post = self.call("Network.getRequestPostData", {"requestId": rid})
                    post_data = str(got_post.get("postData") or "")
                except BrowserError:
                    pass
            try:
                got = self.call("Network.getResponseBody", {"requestId": rid})
                raw = got.get("body") or ""
                if got.get("base64Encoded"):
                    raw = base64.b64decode(raw).decode("utf-8", "replace")
                body = json.loads(raw)
            except (BrowserError, ValueError):
                pass
            item: dict[str, Any] = {
                "url": info["url"],
                "method": info.get("method", "GET"),
                "post_data": post_data,
                "status": info["status"],
                "json": body,
                "nav_gen": info.get("nav_gen", self._nav_gen),
            }
            for extra in ("verify", "canceled", "pre_cutoff"):
                if info.get(extra):
                    item[extra] = info[extra]
            if info.get("nav_gen", self._nav_gen) != self._nav_gen:
                item["pre_cutoff"] = True
            if info["sent"] < self._newest.get(info["endpoint"], 0):
                item["superseded"] = True
            out.append(item)
        return out

    def scroll(self, selector: str = "", pixels: int = 1600) -> bool:
        target = f"document.querySelector({json.dumps(selector)})" if selector else "null"
        moved = self.evaluate(
            f"(() => {{ let e = {target}; const n = {int(pixels)};"
            " const canScroll = x => x && x.scrollHeight > x.clientHeight + 1;"
            " while (e && e !== document.body && !canScroll(e)) e = e.parentElement;"
            " if (!e || e === document.body || e === document.documentElement) {"
            "   e = null; const root = document.scrollingElement || document.documentElement;"
            f"   if ({'false' if selector else 'true'} && !canScroll(root)) {{ let best = 0;"
            "     for (const x of document.querySelectorAll('*')) {"
            "       const st = getComputedStyle(x).overflowY;"
            "       if ((st !== 'auto' && st !== 'scroll') || !canScroll(x)) continue;"
            "       const r = x.getBoundingClientRect();"
            "       const area = Math.max(0, Math.min(r.right, innerWidth) - Math.max(r.left, 0))"
            "         * Math.max(0, Math.min(r.bottom, innerHeight) - Math.max(r.top, 0));"
            "       if (area > best) { best = area; e = x; } } } }"
            " if (e) { const b = e.scrollTop; e.scrollBy({top: n, behavior: 'instant'});"
            "   return e.scrollTop !== b; }"
            " const b = window.scrollY; window.scrollBy({top: n, behavior: 'instant'});"
            " return window.scrollY !== b; })()"
        )
        return bool(moved)


def _pgid_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _stop(proc: subprocess.Popen, ws: WebSocket | None = None) -> None:
    try:
        sent_close = False
        if ws is not None:
            try:
                ws.send(json.dumps({"id": 0, "method": "Browser.close"}))
                sent_close = True
            except BrowserError:
                pass
            ws.close()
        if _IS_WINDOWS:
            if proc.poll() is None and sent_close:
                try:
                    proc.wait(timeout=STOP_PATIENCE[0])
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is None:
                runner._kill_group(proc)
                try:
                    proc.wait(timeout=STOP_PATIENCE[1])
                except subprocess.TimeoutExpired:
                    pass
            else:
                runner._kill_group(proc)
            return
        if sent_close and proc.poll() is None:
            try:
                proc.wait(timeout=min(2.0, float(STOP_PATIENCE[0])))
            except subprocess.TimeoutExpired:
                pass
        pgid = proc.pid
        for sig, patience in zip((signal.SIGTERM, signal.SIGKILL), STOP_PATIENCE, strict=True):
            if proc.poll() is not None and not _pgid_alive(pgid):
                return
            try:
                os.killpg(pgid, sig)
            except (ProcessLookupError, PermissionError):
                pass
            deadline = time.monotonic() + patience
            while time.monotonic() < deadline:
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=min(0.1, max(0.01, deadline - time.monotonic())))
                    except subprocess.TimeoutExpired:
                        pass
                elif not _pgid_alive(pgid):
                    return
                else:
                    time.sleep(min(0.1, max(0.01, deadline - time.monotonic())))
            if proc.poll() is not None and not _pgid_alive(pgid):
                return
    finally:
        runner.unregister_live(proc)
        runner._release_group(proc)


class Browser:
    def __init__(self, proc: subprocess.Popen, port: int, page: Page) -> None:
        self.proc = proc
        self.port = port
        self.page = page

    def close(self) -> None:
        _stop(self.proc, self.page.ws)

    def __enter__(self) -> Browser:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _get_json(port: int, path: str, method: str = "GET") -> Any:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method)
    with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
        return json.loads(resp.read())


def launch(
    binary: str,
    profile_dir: Path,
    headless: bool = False,
    track: str = "/api/",
    timeout: float = 40,
) -> Browser:
    profile_dir.mkdir(parents=True, exist_ok=True)
    if not _IS_WINDOWS:
        profile_dir.chmod(0o700)
    port = _free_port()
    args = [
        binary,
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if headless:
        args.append("--headless=new")
    proc = runner.spawn(
        [*args, "about:blank"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ws: WebSocket | None = None
    try:
        deadline = time.monotonic() + timeout
        started = time.monotonic()
        target = None
        while target is None:
            runner.check_stop()
            if proc.poll() is not None:
                raise BrowserError(
                    "浏览器刚启动就退出了。多半是这个资料目录已经被另一个浏览器窗口开着，"
                    "把那个窗口关掉再试。"
                )
            if time.monotonic() > deadline:
                raise BrowserError(f"浏览器 {timeout:g} 秒还没启动好")
            try:
                pages = [t for t in _get_json(port, "/json/list") if t.get("type") == "page"]
                if pages:
                    target = pages[0]
                elif time.monotonic() - started > 3:
                    target = _get_json(port, "/json/new?about:blank", "PUT")
            except (OSError, ValueError):
                target = None
            if target is None:
                time.sleep(POLL)
        ws = WebSocket(target["webSocketDebuggerUrl"])
        page = Page(ws, track)
        page.call("Page.bringToFront")
        return Browser(proc, port, page)
    except BaseException:
        _stop(proc, ws)
        raise
