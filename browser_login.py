"""打开本机 Chrome/Edge，用户手动登录百度网盘后通过 CDP 自动取 Cookie。"""
from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from queue import Queue
from urllib.parse import urlparse

import requests
import websocket

from baidu_login_verify import verify_login

BDUSS_VALUE_RE = re.compile(r"(?:^|;\s*)BDUSS=[^;\s]+")

BROWSER_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

BROWSER_NAMES = [
    "google-chrome",
    "chromium",
    "chromium-browser",
    "microsoft-edge",
    "chrome",
    "msedge",
]


def _is_baidu_domain(domain: str) -> bool:
    host = (domain or "").strip().lower().lstrip(".")
    return host == "baidu.com" or host.endswith(".baidu.com")


def find_browser() -> str:
    for path in BROWSER_CANDIDATES:
        if Path(path).exists():
            return path
    for name in BROWSER_NAMES:
        found = shutil.which(name)
        if found:
            return found
    raise RuntimeError("未找到 Chrome 或 Edge 浏览器")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def cdp_call(ws, call_id: int, method: str, params: dict | None = None) -> dict:
    ws.send(json.dumps({"id": call_id, "method": method, "params": params or {}}))
    while True:
        message = json.loads(ws.recv())
        if message.get("id") == call_id:
            if message.get("error"):
                raise RuntimeError(f"CDP {method} 失败: {message['error']}")
            return message.get("result") or {}


def get_page_target(port: int) -> dict | None:
    try:
        data = requests.get(f"http://127.0.0.1:{port}/json", timeout=2).json()
    except Exception:
        return None
    pages = [item for item in data if item.get("type") == "page" and item.get("webSocketDebuggerUrl")]
    for page in pages:
        host = urlparse(page.get("url") or "").hostname or ""
        if _is_baidu_domain(host):
            return page
    return pages[0] if pages else None


def close_browser(port: int, process: subprocess.Popen | None) -> None:
    try:
        version = requests.get(f"http://127.0.0.1:{port}/json/version", timeout=2).json()
        ws_url = version.get("webSocketDebuggerUrl")
        if ws_url:
            ws = websocket.create_connection(
                ws_url, timeout=3, origin=f"http://127.0.0.1:{port}",
                http_no_proxy=["127.0.0.1", "localhost"],
            )
            try:
                cdp_call(ws, 9999, "Browser.close")
            finally:
                ws.close()
    except Exception:
        pass
    if process is not None:
        try:
            process.wait(timeout=5)
        except Exception:
            try:
                process.terminate()
            except Exception:
                pass


def cookies_to_string(cookies: list[dict]) -> str:
    jar: dict[str, str] = {}
    for cookie in cookies:
        domain = str(cookie.get("domain") or "").lower()
        name = cookie.get("name")
        value = cookie.get("value")
        if not _is_baidu_domain(domain) or not name or value is None:
            continue
        if name in ("BDCLND",):
            continue
        norm_domain = domain.lstrip(".")
        if name in jar and norm_domain != "pan.baidu.com" and not norm_domain.endswith(".pan.baidu.com"):
            continue
        jar[name] = str(value)
    return "; ".join(f"{key}={value}" for key, value in jar.items()) + (";" if jar else "")


def login_with_browser(event_queue: Queue, cancel_event: threading.Event) -> None:
    browser = find_browser()
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    profile = tempfile.mkdtemp(prefix="baidu_pan_login_")
    process = None
    ws = None
    try:
        event_queue.put(("status", "正在打开浏览器..."))
        args = [
            browser,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            f"--remote-allow-origins={origin}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-search-engine-choice-screen",
            "--new-window",
            "https://pan.baidu.com/",
        ]
        process = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        cdp_ready = False
        for _ in range(60):
            if cancel_event.is_set():
                return
            if process.poll() is not None:
                raise RuntimeError("浏览器已退出，未能完成登录")
            try:
                requests.get(f"http://127.0.0.1:{port}/json/version", timeout=1)
                cdp_ready = True
                break
            except Exception:
                time.sleep(0.25)
        if not cdp_ready:
            raise RuntimeError("浏览器调试端口未就绪")

        event_queue.put(("status", "请在浏览器中登录百度网盘（支持扫码）"))
        last_cookie = ""
        last_verify_at = 0.0
        while not cancel_event.is_set():
            if process.poll() is not None:
                raise RuntimeError("浏览器已关闭，登录已取消")
            page = get_page_target(port)
            if not page:
                time.sleep(1)
                continue
            if ws is None:
                ws = websocket.create_connection(
                    page["webSocketDebuggerUrl"], timeout=5, origin=origin,
                    http_no_proxy=["127.0.0.1", "localhost"],
                )
                cdp_call(ws, 1, "Network.enable")
            try:
                result = cdp_call(ws, 2, "Network.getAllCookies")
            except Exception:
                try:
                    ws.close()
                except Exception:
                    pass
                ws = None
                time.sleep(1)
                continue
            cookie = cookies_to_string(result.get("cookies") or [])
            if cookie and cookie != last_cookie and BDUSS_VALUE_RE.search(cookie):
                last_cookie = cookie
                now = time.monotonic()
                if now - last_verify_at > 2:
                    last_verify_at = now
                    ok, info = verify_login(cookie)
                    if ok:
                        event_queue.put(("status", "登录成功，正在关闭浏览器..."))
                        event_queue.put(("done", cookie))
                        close_browser(port, process)
                        process = None
                        return
                    event_queue.put(("status", "已检测到登录 Cookie，等待网盘首页完成初始化..."))
            time.sleep(1.5)
    except Exception as exc:  # noqa: BLE001
        event_queue.put(("error", str(exc)))
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        if process is not None:
            close_browser(port, process)
        shutil.rmtree(profile, ignore_errors=True)
