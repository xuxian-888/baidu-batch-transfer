"""浏览器登录后的百度网盘登录态校验。"""
from __future__ import annotations

import re
from http.cookies import SimpleCookie

import requests

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "Referer": "https://pan.baidu.com/",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
BDSTOKEN_RE = re.compile(r"bdstoken\s*[\"']?\s*[:=]\s*[\"']?([0-9a-fA-F]{32})")
LOGIN_PAGE_RE = re.compile(r"请登录|登录百度账号|扫码登录|短信登录|账号登录")


def _validate_session(session: requests.Session) -> tuple[bool, dict]:
    """访问网盘首页，能提取到 32 位 bdstoken 即说明登录态有效。"""
    try:
        resp = session.get(
            "https://pan.baidu.com/disk/home",
            timeout=20,
            headers={"User-Agent": USER_AGENT, "Referer": "https://pan.baidu.com/"},
        )
        html = resp.text or ""
    except Exception as exc:  # noqa: BLE001
        return False, {"error": str(exc)}
    match = BDSTOKEN_RE.search(html)
    if match:
        return True, {
            "bdstoken": match.group(1)[:8] + "...",
            "url": resp.url,
            "html_len": len(html),
        }
    if LOGIN_PAGE_RE.search(html):
        return False, {
            "errno": -6,
            "errmsg": "未登录（首页返回登录页）",
            "url": resp.url,
            "html_len": len(html),
        }
    return False, {
        "errno": -6,
        "errmsg": "首页未找到 bdstoken",
        "url": resp.url,
        "html_len": len(html),
    }


def verify_login_session(session: requests.Session) -> tuple[bool, dict]:
    return _validate_session(session)


def verify_login(cookie: str) -> tuple[bool, dict]:
    """用完整 Cookie 访问网盘首页，返回 (是否通过, 诊断信息)。"""
    session = requests.Session()
    session.headers.update(HEADERS)
    parsed = SimpleCookie()
    parsed.load(cookie)
    for key, morsel in parsed.items():
        session.cookies.set(key, morsel.value, domain=".baidu.com", path="/")
    try:
        return _validate_session(session)
    finally:
        session.close()
