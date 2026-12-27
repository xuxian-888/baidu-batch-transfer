"""百度网盘分享 API 客户端。

这里封装的三条规则全部来自实测踩坑，改动前请先读 README 的「设计细节」章节：

1. 提取码验证通过后，必须把响应里的 ``randsk`` 写回 ``BDCLND`` cookie。
   否则后续 ``share/list`` 一律返回 ``errno=-9``，伪装成「提取码错误」，极难排查。
2. 列子目录时 ``dir`` 参数必须使用条目返回的 ``path`` 字段，不能自己拼。
   分享根目录本身可能是多层的，自拼路径会导致 ``errno=2``。
3. 建目录必须显式传 ``rtype=3``。省略时百度对已存在目录会**自动重命名新建副本**
   （``开发`` -> ``开发_20260829_233127``），每次运行都留下一个空壳目录。

另外 cookie 必须通过 jar 管理，不能用 ``session.headers["Cookie"]`` 手动设置——
那样会绕过 jar 机制，导致响应里的 Set-Cookie 不被持久化。
"""

from __future__ import annotations

import json
import logging
import re
import time
import urllib.parse
from dataclasses import dataclass
from http.cookies import SimpleCookie
from typing import Iterable

import requests

from .errors import BaiduAPIError, CredentialError

logger = logging.getLogger(__name__)

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

SHAREID_RE = re.compile(r"shareid\D*?(\d+)")
UK_RE = re.compile(r"uk\D*?(\d+)")
BDSTOKEN_RE = re.compile(r"bdstoken\D*?([a-f0-9]{32})")
SURL_RE = re.compile(r"/s/([A-Za-z0-9_\-]+)")
VALID_SURL_RE = re.compile(r"^[A-Za-z0-9_\-]+$")
ALLOWED_BAIDU_HOSTS = {"pan.baidu.com", "yun.baidu.com"}

# 单页条数上限
PAGE_SIZE = 1000

# 只有 errno=0 才算真正成功。errno=12 是批量处理错误/部分失败，
# 之前当成成功会导致“只建了目录也显示转存成功”。
TRANSFER_OK_ERRNO = {0}
# errno=4 但提示「文件已转存」时文件其实已落盘（.pyc 等类型会命中）
TRANSFER_OK_BY_MSG = {4: ("文件已转存",)}

# errno=2 且提示「文件已存在」= 该内容本账号里已经有了。
# 注意这不是 ondup 能控制的行为：百度按内容（MD5）去重，
# 只要账号里已存在相同内容，无论 ondup 取 fail/skip/newcopy/overwrite 都同样拒绝。
# 实测：分享里的文件与网盘已有的文件 MD5 完全一致时必现。
# 必须单独归类——既不算成功（文件没落到目标目录），也不能重试（重试一万次也一样）。
TRANSFER_EXISTS_ERRNO = {2}
TRANSFER_EXISTS_MSG = ("文件已存在",)

# 需要退避重试的错误码（不含分享不存在/失效等不可恢复错误）
TRANSFER_RETRY_ERRNO = {2, 4, 12, -20, 1504}
# 不可恢复或不应立即重试的错误码（分享失效、提取码错误、风控等）
TRANSFER_FATAL_ERRNO = {-1, -7, -9, -21, -62, 105, 110, 115, 200025}

LIST_ERRNO_DESC = {
    -7: "分享链接已过期或被删除",
    -21: "分享文件不存在或已失效",
    -9: "提取码错误（若已验证过，多半是 BDCLND 没写回）",
    2: "参数或登录态异常",
    105: "分享不存在",
    110: "分享已失效",
    115: "文件涉及敏感违规，禁止分享",
}

TRANSFER_ERRNO_DESC = {
    0: "成功",
    2: "参数或登录态异常",
    4: "请求超时，请稍后再试",
    12: "批量处理错误/部分失败",
    105: "分享不存在或已失效",
    110: "分享已过期",
    115: "文件涉及敏感违规，禁止分享",
    1504: "请求超时，请稍后再试",
    -1: "文件不存在或已删除",
    -7: "分享链接无效或已过期",
    -9: "提取码错误",
    -20: "路径不存在",
    -21: "分享文件不存在或已失效",
    -62: "触发百度风控（需要验证码）",
    200025: "提取码凭证错误（BDCLND/sekey 不匹配）",
}


def extract_surl(share_url: str) -> str:
    """从分享链接里取出 surl（支持 /s/ 和 /share/init?surl=）。"""
    parsed = urllib.parse.urlparse((share_url or "").strip())
    if parsed.scheme and (parsed.hostname or "").lower() not in ALLOWED_BAIDU_HOSTS:
        raise ValueError(f"非百度网盘域名: {share_url}")
    query = urllib.parse.parse_qs(parsed.query)
    if "/share/init" in parsed.path and query.get("surl"):
        surl = query["surl"][0]
    else:
        m = SURL_RE.search(share_url or "")
        if not m:
            raise ValueError(f"无法从链接中提取 surl: {share_url}")
        surl = m.group(1)
    if not VALID_SURL_RE.fullmatch(surl):
        raise ValueError(f"surl 包含非法字符: {surl!r}")
    return surl


def redact(text: str, secrets: Iterable[str]) -> str:
    """日志脱敏：把凭证替换成 ***。"""
    out = text
    for s in secrets:
        if s and len(s) >= 8:
            out = out.replace(s, f"***{s[-4:]}")
    return out


@dataclass
class ShareInfo:
    """分享链接的元信息。"""

    shareid: str
    uk: str
    bdstoken: str
    surl_param: str
    share_bdstoken: str = ""


@dataclass
class TransferOutcome:
    ok: bool
    errno: int | None
    msg: str
    raw: str = ""

    @property
    def desc(self) -> str:
        if self.already_exists:
            base = "内容本账号已有，百度拒绝重复保存"
        elif self.errno is not None:
            base = TRANSFER_ERRNO_DESC.get(self.errno, "未知错误")
        else:
            base = "无 errno"
        return f"errno={self.errno} ({base}) {self.msg}".strip()

    @property
    def already_exists(self) -> bool:
        """内容本账号里已有，百度按 MD5 去重拒绝保存。

        既不是成功（文件没到目标目录），也不是可重试的失败。
        """
        return (self.errno in TRANSFER_EXISTS_ERRNO
                and any(k in self.msg for k in TRANSFER_EXISTS_MSG))


@dataclass
class ClientConfig:
    cookie: str
    stoken: str = ""
    timeout: int = 30
    page_sleep: float = 0.15

    @property
    def stoken_candidates(self) -> list[str]:
        """STOKEN 可能不止一个（浏览器不同作用域下会有多个值）。

        支持用逗号、分号、空白或换行分隔，服务端按顺序尝试。
        """
        if not self.stoken:
            return []
        return [s.strip() for s in re.split(r"[,;\s]+", self.stoken) if s.strip()]


class BaiduClient:
    """封装百度网盘分享相关 API。同步实现，由上层放进线程池调用。"""

    def __init__(self, config: ClientConfig):
        self.config = config
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": BROWSER_UA,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })
        # 分享页/提取码验证/列目录走匿名会话，避免登录 Cookie 与分享会话混用
        # 导致部分链接返回 errno=-9。
        self.share_session = requests.Session()
        self.share_session.headers.update({
            "User-Agent": BROWSER_UA,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })
        self.user_bdstoken = ""
        self.current_sekey = ""
        self.current_pwd = ""
        self._stoken_candidates = config.stoken_candidates
        self._stoken_index = 0
        self._load_cookies(config.cookie, self._current_stoken)
        self.request_count = 0
        self._mkdir_endpoint: str | None = None

    @property
    def _current_stoken(self) -> str:
        if not self._stoken_candidates:
            return ""
        return self._stoken_candidates[min(self._stoken_index,
                                           len(self._stoken_candidates) - 1)]

    def rotate_stoken(self) -> bool:
        """切换到下一个 STOKEN 候选值。返回 False 表示已无候选。"""
        if self._stoken_index + 1 >= len(self._stoken_candidates):
            return False
        self._stoken_index += 1
        self.session.cookies.set("STOKEN", self._current_stoken,
                                 domain=".baidu.com", path="/")
        logger.info("切换 STOKEN 到候选 #%d", self._stoken_index)
        return True

    # ---------- 凭证 ----------
    def _load_cookies(self, cookie_str: str, stoken: str) -> None:
        sc = SimpleCookie()
        sc.load(cookie_str)
        for key, morsel in sc.items():
            value = morsel.value
            # BDCLND 是单个分享的提取凭证，不能从登录 Cookie 带入
            if key == "BDCLND":
                continue
            # 允许 cookie 串里已经自带 STOKEN，避免重复
            if key == "STOKEN" and stoken:
                continue
            self.session.cookies.set(key, value, domain=".baidu.com", path="/")
        if stoken:
            self.session.cookies.set("STOKEN", stoken, domain=".baidu.com", path="/")

    @property
    def _secrets(self) -> list[str]:
        vals = []
        for jar in (self.session.cookies, self.share_session.cookies):
            for c in jar:
                if c.name in ("BDUSS", "BDUSS_BFESS", "STOKEN", "BDCLND") and c.value:
                    vals.append(c.value)
        for v in (self.user_bdstoken, self.current_sekey):
            if v:
                vals.append(v)
        return vals

    def _clear_cookie(self, name: str) -> None:
        """清除两个会话中所有域名/路径下的同名 Cookie，避免重复值。"""
        for jar in (self.share_session.cookies, self.session.cookies):
            targets = [(c.domain, c.path, c.name) for c in jar if c.name == name]
            for domain, path, cname in targets:
                try:
                    jar.clear(domain, path, cname)
                except KeyError:
                    pass

    def close(self) -> None:
        self.session.close()
        self.share_session.close()

    # ---------- 基础请求 ----------
    def _get(self, url: str, **headers) -> requests.Response:
        self.request_count += 1
        if "Accept-Encoding" not in headers:
            headers["Accept-Encoding"] = "identity"
        return self.session.get(url, timeout=self.config.timeout, headers=headers or None)

    def _post(self, url: str, data=None, **headers) -> requests.Response:
        self.request_count += 1
        if "Accept-Encoding" not in headers:
            headers["Accept-Encoding"] = "identity"
        return self.session.post(url, data=data, timeout=self.config.timeout,
                                 headers=headers or None)

    def _share_get(self, url: str, **headers) -> requests.Response:
        self.request_count += 1
        if "Accept-Encoding" not in headers:
            headers["Accept-Encoding"] = "identity"
        return self.share_session.get(
            url, timeout=self.config.timeout, headers=headers or None)

    def _share_post(self, url: str, data=None, **headers) -> requests.Response:
        self.request_count += 1
        if "Accept-Encoding" not in headers:
            headers["Accept-Encoding"] = "identity"
        return self.share_session.post(
            url, data=data, timeout=self.config.timeout, headers=headers or None)

    def login_ok(self) -> bool:
        """扫码登录凭证访问 /api/quota 可能误报 -6，用网盘首页 bdstoken 判断。"""
        try:
            html = self._get("https://pan.baidu.com/disk/home").text or ""
            return bool(re.search(r"bdstoken\s*[\"']?\s*[:=]\s*[\"']?([0-9a-fA-F]{32})", html))
        except Exception:  # noqa: BLE001
            return False

    def get_user_bdstoken(self, refresh: bool = False) -> str:
        if refresh:
            self.user_bdstoken = ""
        if self.user_bdstoken:
            return self.user_bdstoken
        # 优先用网盘前端自己的接口，和浏览器拿到的 bdstoken 保持一致
        try:
            resp = self._get(
                "https://pan.baidu.com/api/gettemplatevariable"
                "?fields=%5B%22bdstoken%22%5D")
            payload = resp.json()
            candidates = []
            data = payload.get("data")
            if isinstance(data, dict) and data.get("bdstoken"):
                candidates.append(data["bdstoken"])
            result = payload.get("result")
            if isinstance(result, dict) and result.get("bdstoken"):
                candidates.append(result["bdstoken"])
            elif isinstance(result, list):
                for item in result:
                    if isinstance(item, dict) and item.get("bdstoken"):
                        candidates.append(item["bdstoken"])
            if payload.get("bdstoken"):
                candidates.append(payload["bdstoken"])
            for token in candidates:
                if re.fullmatch(r"[0-9a-fA-F]{32}", str(token)):
                    self.user_bdstoken = str(token)
                    return self.user_bdstoken
        except Exception:  # noqa: BLE001
            pass
        # 备选：从网盘首页 HTML 提取
        try:
            html = self._get("https://pan.baidu.com/disk/home").text or ""
            match = re.search(r"bdstoken\s*[\"']?\s*[:=]\s*[\"']?([0-9a-fA-F]{32})", html)
            if match:
                self.user_bdstoken = match.group(1)
        except Exception:  # noqa: BLE001
            pass
        return self.user_bdstoken

    # ---------- 分享初始化 ----------
    def init_share(self, surl: str) -> ShareInfo:
        """访问分享页，提取 shareid / uk / bdstoken。接受 surl 或完整分享链接。"""
        raw = (surl or "").strip()
        if "://" in raw or "/" in raw:
            raw = extract_surl(raw)
        if not VALID_SURL_RE.fullmatch(raw):
            raise ValueError(f"无效的 surl: {raw!r}")
        surl = raw

        candidates = []
        stripped = surl[1:] if surl.startswith("1") else surl
        if stripped != surl:
            candidates.append(stripped)
        candidates.append(surl)

        last: Exception | None = None
        for cand in candidates:
            url = f"https://pan.baidu.com/share/init?surl={cand}"
            html: str | None = None
            status_code: int | None = None
            # 百度偶尔返回坏的 gzip 头；先按默认编码请求，解码失败降级为 identity 重试
            for extra in ({}, {"Accept-Encoding": "identity"}):
                try:
                    resp = self._share_get(url, **extra)
                    status_code = resp.status_code
                    html = resp.text
                except Exception as exc:  # noqa: BLE001
                    last = exc
                    logger.warning("分享页请求失败（%s），降级重试: %s",
                                   extra or "gzip", redact(str(exc), self._secrets))
                    time.sleep(0.5)
                    continue
                break
            if html is None:
                continue
            if status_code in (403, 429):
                last = RuntimeError(f"分享页被限流或屏蔽 (HTTP {status_code})")
                continue
            if ("安全验证" in html) or ("wappass" in html.lower()):
                last = RuntimeError("百度弹出安全验证（风控），请稍后再试或在浏览器完成验证")
                continue
            shareid = max(SHAREID_RE.findall(html), key=len, default=None)
            uk = max(UK_RE.findall(html), key=len, default=None)
            if not (shareid and uk):
                last = RuntimeError(f"未能从页面提取 shareid/uk (surl={cand}, HTTP {status_code})")
                continue
            m = BDSTOKEN_RE.search(html)
            share_bt = m.group(1) if m else "null"
            logger.debug("init_share shareid=%s uk=%s html=%d", shareid, uk, len(html))
            return ShareInfo(shareid=shareid, uk=uk, bdstoken=share_bt,
                             surl_param=cand, share_bdstoken=share_bt)
        # 提取失败时先区分「登录态失效」和「页面异常」，报错直指原因
        if not self.login_ok():
            raise CredentialError(
                "网盘登录态已失效（BDUSS 过期或被顶下线），请重新从浏览器复制完整 Cookie")
        raise BaiduAPIError(f"分享页解析失败: {last}")

    def verify_pwd(self, surl_param: str, pwd: str, bdstoken: str) -> None:
        """验证提取码，并把 randsk 写回 BDCLND cookie。"""
        if not pwd:
            return
        self.current_pwd = pwd
        feature = surl_param if surl_param.startswith("1") else "1" + surl_param
        result = {}
        for attempt in range(1, 4):
            ts = int(time.time() * 1000)
            url = (f"https://pan.baidu.com/share/verify?surl={surl_param}&t={ts}"
                   f"&channel=chunlei&web=1&app_id=250528&clienttype=0&bdstoken={bdstoken}")
            resp = self._share_post(
                url,
                data={"pwd": pwd, "vcode": "", "vcode_str": ""},
                Referer=f"https://pan.baidu.com/s/{feature}?pwd={pwd}",
                Origin="https://pan.baidu.com",
                **{"X-Requested-With": "XMLHttpRequest"},
            )
            body = resp.text
            try:
                result = json.loads(body)
            except Exception as exc:  # noqa: BLE001
                raise BaiduAPIError(
                    f"提取码验证响应不是 JSON (HTTP {resp.status_code}): {body[:200]}"
                ) from exc
            errno = result.get("errno")
            if errno in (14, 15, 16, 4) and attempt < 3:
                time.sleep(2 * attempt)
                continue
            break

        errno = result.get("errno")
        if errno != 0:
            hint = {
                -7: "分享链接已过期或被删除",
                -9: "提取码错误",
                -12: "提取码错误，或验证请求被风控/频控拒绝",
                -20: "验证次数过多，请稍后再试",
                14: "网络错误，请稍候重试（已自动重试）",
                15: "操作失败，请稍候重试（已自动重试）",
                16: "网络错误，请稍候重试（已自动重试）",
                105: "分享不存在或已失效",
                110: "分享已失效",
                -62: ("触发了百度风控（要求验证码）。这不是链接或提取码的问题。"
                      "请在浏览器里手动打开一次该分享链接并输入提取码，"
                      "等几分钟后再重试"),
            }.get(errno, "验证失败")
            raise CredentialError(
                f"{hint} (errno={errno}, err_msg={result.get('err_msg')})")

        # 关键：把 randsk 写回 BDCLND，否则后续列目录全部 -9
        randsk = result.get("randsk")
        if randsk:
            self.set_bdclnd(str(randsk))
            logger.debug("BDCLND 已写入 len=%d", len(str(randsk)))
        else:
            logger.warning("提取码响应缺少 randsk，后续列目录可能失败")

    def has_bdclnd(self) -> bool:
        """是否已有提取码验证得到的 BDCLND。"""
        return any(c.name == "BDCLND" and c.value
                   for c in self.share_session.cookies)

    def get_bdclnd(self) -> str:
        for c in self.share_session.cookies:
            if c.name == "BDCLND":
                return c.value
        return ""

    def set_bdclnd(self, value: str) -> None:
        """注入 BDCLND 并清理旧的同名值，避免 share/transfer 报 errno=200025。"""
        if not value:
            return
        self.current_sekey = value
        self._clear_cookie("BDCLND")
        self.share_session.cookies.set(
            "BDCLND", value, domain=".pan.baidu.com", path="/")
        self.session.cookies.set(
            "BDCLND", value, domain=".pan.baidu.com", path="/")

    def ensure_session(self, info: ShareInfo, pwd: str) -> bool:
        """确保会话可用，返回是否复用了已有会话。"""
        reused = False
        if self.has_bdclnd():
            try:
                self.list_dir(info, "/", True)
                logger.info("复用已有 BDCLND 会话，跳过提取码验证")
                reused = True
            except BaiduAPIError:
                logger.info("已有会话失效，重新验证提取码")
        if not reused and pwd:
            self.verify_pwd(info.surl_param, pwd, info.bdstoken)
        # 转存/建目录必须用登录用户自己的 bdstoken，不能沿用分享页里的值
        user_bt = self.get_user_bdstoken()
        if user_bt:
            info.bdstoken = user_bt
        return reused

    # ---------- 列目录 ----------
    def list_dir(self, info: ShareInfo, path: str, is_root: bool) -> list[dict]:
        """列出分享中某一目录的全部条目，自动翻页。"""
        referer = f"https://pan.baidu.com/share/init?surl={info.surl_param}"
        headers = {"Referer": referer, "X-Requested-With": "XMLHttpRequest"}
        items: list[dict] = []
        page = 1
        while True:
            url = (f"https://pan.baidu.com/share/list?shareid={info.shareid}"
                   f"&uk={info.uk}&shorturl={info.surl_param}"
                   f"&root={1 if is_root else 0}"
                   f"&dir={urllib.parse.quote(path)}&page={page}&num={PAGE_SIZE}"
                   f"&order=name&desc=1&showempty=0&web=1&channel=chunlei"
                   f"&clienttype=0&bdstoken={info.bdstoken}")
            resp = self._share_get(url, **headers)
            try:
                payload = resp.json()
            except Exception as exc:  # noqa: BLE001
                raise BaiduAPIError(
                    f"list 响应不是 JSON path={path} (HTTP {resp.status_code}): {resp.text[:200]}"
                ) from exc

            errno = payload.get("errno")
            if errno != 0:
                raise BaiduAPIError(
                    f"列目录失败 path={path} errno={errno} "
                    f"({LIST_ERRNO_DESC.get(errno, '未知')})")
            batch = payload.get("list") or []
            items.extend(batch)
            if len(batch) < PAGE_SIZE:
                break
            page += 1
            time.sleep(self.config.page_sleep)
        return items

    # ---------- 建目录 ----------
    def _mkdir_endpoints(self, bdstoken: str, path: str) -> list[tuple[str, str, dict]]:
        endpoints = [
            ("xpan",
             "https://pan.baidu.com/rest/2.0/xpan/file"
             f"?method=create&app_id=250528&bdstoken={bdstoken}",
             {"path": path, "isdir": "1", "size": "0",
              "block_list": "[]", "rtype": "3"}),
            ("api_create",
             "https://pan.baidu.com/api/create"
             f"?a=commit&channel=chunlei&web=1&app_id=250528&clienttype=0"
             f"&bdstoken={bdstoken}",
             # rtype=3：已存在则跳过。省略会自动重命名建副本。
             {"path": path, "isdir": "1", "size": "0",
              "block_list": "[]", "rtype": "3"}),
        ]
        if self._mkdir_endpoint:
            endpoints.sort(key=lambda e: 0 if e[0] == self._mkdir_endpoint else 1)
        return endpoints

    def _mkdir_once(self, path: str, bdstoken: str) -> tuple[bool, str]:
        last = "未知"
        for name, url, data in self._mkdir_endpoints(bdstoken, path):
            try:
                resp = self._post(
                    url, data=data,
                    Referer="https://pan.baidu.com/",
                    Origin="https://pan.baidu.com",
                    **{"Content-Type":
                       "application/x-www-form-urlencoded; charset=UTF-8"},
                )
                payload = resp.json()
            except Exception as exc:  # noqa: BLE001
                last = f"{name} 异常 {redact(str(exc), self._secrets)}"
                continue

            errno = payload.get("errno")
            # rtype=3 跳过已存在目录时返回 {"category":6}，没有 errno 字段
            if errno is None or errno in (0, -8):
                self._mkdir_endpoint = name
                return True, f"{name} errno={errno}"
            last = f"{name} errno={errno} " \
                   f"{payload.get('err_msg') or payload.get('show_msg') or ''}"
            if errno == -20:
                break
        return False, last

    def mkdir(self, path: str, bdstoken: str) -> tuple[bool, str]:
        """在网盘创建目录。返回 (是否成功, 说明)。"""
        last = "未知"
        for attempt in range(3):
            ok, last = self._mkdir_once(path, bdstoken)
            if ok:
                return ok, last
            # 9019 是百度接口临时异常；2/4 秒后刷新 token 重试
            if attempt < 2 and ("9019" in last or "errno=2" in last):
                time.sleep(2 * (attempt + 1))
                fresh = self.get_user_bdstoken(refresh=True)
                if fresh:
                    bdstoken = fresh
                continue
            break
        # 长时间运行后 bdstoken 可能失效，刷新一次再试
        fresh = self.get_user_bdstoken(refresh=True)
        if fresh and fresh != bdstoken:
            return self._mkdir_once(path, fresh)
        return False, last

    def dir_exists(self, path: str) -> bool:
        """检查网盘目录是否存在。"""
        url = ("https://pan.baidu.com/api/list?dir="
               f"{urllib.parse.quote(path)}&num=1&order=name&desc=0")
        try:
            return self._get(url).json().get("errno") == 0
        except Exception:  # noqa: BLE001
            return False

    def list_own(self, path: str, num: int = 1000) -> list[dict]:
        """列出自己网盘里的目录内容（自动翻页，用于目录树展示与对账）。"""
        items: list[dict] = []
        page = 1
        while True:
            url = ("https://pan.baidu.com/api/list?dir="
                   f"{urllib.parse.quote(path)}&page={page}&num={num}&order=name&desc=0")
            resp = self._get(url)
            try:
                payload = resp.json()
            except Exception as exc:  # noqa: BLE001
                raise BaiduAPIError(
                    f"api/list 响应不是 JSON (HTTP {resp.status_code}): {resp.text[:200]}"
                ) from exc
            if payload.get("errno") != 0:
                raise BaiduAPIError(
                    f"读取目录失败 path={path} errno={payload.get('errno')}")
            batch = payload.get("list") or []
            items.extend(batch)
            if len(batch) < num:
                break
            page += 1
            time.sleep(self.config.page_sleep)
        return items

    def delete(self, paths: list[str], bdstoken: str) -> list[dict]:
        """删除网盘文件/目录。调用方必须先确认目标为空。"""
        url = ("https://pan.baidu.com/api/filemanager?opera=delete&channel=chunlei"
               f"&web=1&app_id=250528&clienttype=0&bdstoken={bdstoken}")
        resp = self._post(
            url,
            data={"filelist": json.dumps(paths), "ondup": "fail"},
            Referer="https://pan.baidu.com/",
            Origin="https://pan.baidu.com",
            **{"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
        )
        try:
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise BaiduAPIError(f"删除响应不是 JSON: {resp.text[:200]}") from exc
        if payload.get("errno") not in (0, None):
            raise BaiduAPIError(f"删除失败 errno={payload.get('errno')}")
        return payload.get("info") or []

    def list_own_recursive(self, root: str, sleep: float = 0.05,
                           max_depth: int = 40,
                           on_progress=None) -> tuple[set[str], set[str]]:
        """递归扫描自己网盘的目录树，返回 (相对目录集合, 相对文件集合)。"""
        norm_root = root.rstrip("/") or "/"
        prefix = norm_root + "/" if norm_root != "/" else "/"
        files: set[str] = set()
        dirs: set[str] = set()
        queue: list[tuple[str, int]] = [(norm_root, 0)]
        while queue:
            path, depth = queue.pop(0)
            if depth > max_depth:
                continue
            items = self.list_own(path)
            for it in items:
                name = it.get("server_filename", "")
                full = path.rstrip("/") + "/" + name
                rel = full[len(prefix):] if full.startswith(prefix) else full.lstrip("/")
                if it.get("isdir"):
                    dirs.add(rel)
                    queue.append((full, depth + 1))
                else:
                    files.add(rel)
            if on_progress:
                on_progress(len(dirs), len(files))
            time.sleep(sleep)
        return dirs, files

    # ---------- 转存 ----------
    def transfer_batch(self, info: ShareInfo, fsids: list[int],
                       dest_dir: str, ondup: str = "fail") -> TransferOutcome:
        feature = info.surl_param if info.surl_param.startswith("1") \
            else "1" + info.surl_param
        referer = f"https://pan.baidu.com/s/{feature}"
        if self.current_pwd:
            referer += f"?pwd={self.current_pwd}"
        bdstokens = []
        for token in (info.bdstoken, info.share_bdstoken):
            if token and token not in bdstokens:
                bdstokens.append(token)
        if not bdstokens:
            bdstokens = [""]

        sekey_variants = [None]
        if self.current_sekey:
            sekey_variants.append(self.current_sekey)

        last: TransferOutcome | None = None
        for bdstoken in bdstokens:
            for sekey in sekey_variants:
                url = (f"https://pan.baidu.com/share/transfer?shareid={info.shareid}"
                       f"&from={info.uk}&ondup={ondup}&channel=chunlei&clienttype=0"
                       f"&web=1&app_id=250528&bdstoken={bdstoken}")
                if sekey:
                    url += f"&sekey={urllib.parse.quote(sekey, safe='')}"
                try:
                    resp = self._post(
                        url,
                        data={"fsidlist": json.dumps(fsids, separators=(",", ":")),
                              "path": dest_dir},
                        Referer=referer,
                        Origin="https://pan.baidu.com",
                        Host="pan.baidu.com",
                        Accept="application/json, text/javascript, */*; q=0.01",
                        **{"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                           "X-Requested-With": "XMLHttpRequest"},
                    )
                except Exception as exc:  # noqa: BLE001
                    last = TransferOutcome(
                        False, None, f"请求异常: {redact(str(exc), self._secrets)}")
                    continue

                body = resp.text
                try:
                    payload = json.loads(body)
                except Exception:  # noqa: BLE001
                    last = TransferOutcome(
                        False, None,
                        f"非 JSON 响应 (HTTP {resp.status_code}): {body[:200]}", body)
                    continue

                errno = payload.get("errno")
                msg = payload.get("show_msg") or payload.get("err_msg") or ""
                ok = errno in TRANSFER_OK_ERRNO
                if not ok and errno in TRANSFER_OK_BY_MSG:
                    ok = any(k in msg for k in TRANSFER_OK_BY_MSG[errno])
                last = TransferOutcome(ok, errno, msg, body)
                if ok or errno != 200025:
                    return last
        return last or TransferOutcome(False, None, "转存请求无结果")
