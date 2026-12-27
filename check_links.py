#!/usr/bin/env python3
"""批量检测百度网盘分享链接是否有效。

只用 /share/verify：不需要登录 Cookie。
返回码语义（实测）：
  0    有效，提取码正确（公开链接同样返回 0）
  105  分享不存在/已失效
  -7   分享已过期
  110  分享已失效
  -9   链接有效，但提取码错误
  -12  链接有效，但需要提取码
  -62  触发风控，本次结果不确定
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

try:
    import requests
except ModuleNotFoundError:
    requests = None  # type: ignore[assignment]

ALLOWED_BAIDU_HOSTS = {"pan.baidu.com", "yun.baidu.com"}
VALID_SURL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
BASE = "https://pan.baidu.com/share/verify"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://pan.baidu.com/",
    "Origin": "https://pan.baidu.com",
    "X-Requested-With": "XMLHttpRequest",
}


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def extract_surl(url: str) -> str:
    parsed = urlparse((url or "").strip())
    if parsed.scheme and (parsed.hostname or "").lower() not in ALLOWED_BAIDU_HOSTS:
        raise ValueError(f"非百度网盘分享域名: {url}")
    match = re.search(r"/s/([A-Za-z0-9_-]+)", url)
    if match:
        token = match.group(1)
    else:
        from urllib.parse import parse_qs
        values = parse_qs(parsed.query).get("surl")
        if not values:
            raise ValueError(f"无法解析 surl: {url}")
        token = values[0].strip("/")
    if not VALID_SURL_RE.fullmatch(token):
        raise ValueError(f"surl 包含非法字符: {token!r}")
    # /s/1xxxx 的分享 token 在 verify 接口里要去掉开头这个 1
    if token.startswith("1") and len(token) > 20:
        token = token[1:]
    return token


def classify(errno: int | None) -> str:
    if errno == 0:
        return "valid"
    if errno in (105, 110, -7, -1):
        return "invalid"
    if errno == -9:
        return "wrong_pwd"
    if errno == -12:
        return "need_pwd"
    if errno == -62:
        return "risk"
    return "other"


class RateLimiter:
    def __init__(self, interval: float):
        self.interval = interval
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            if now < self.next_at:
                delay = self.next_at - now
            else:
                delay = 0.0
            self.next_at = max(now, self.next_at) + self.interval
        if delay > 0:
            time.sleep(delay)


class Cooldown:
    def __init__(self):
        self.lock = threading.Lock()
        self.until = 0.0

    def wait(self) -> None:
        while True:
            with self.lock:
                remaining = self.until - time.time()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 2.0))

    def trigger(self, seconds: float) -> None:
        with self.lock:
            self.until = max(self.until, time.time() + seconds)


def load_done(path: Path) -> set[str]:
    done: set[str] = set()
    if not path.exists():
        return done
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            if row.get("key") and row.get("status") in ("valid", "invalid", "wrong_pwd", "need_pwd"):
                done.add(row["key"])
    return done


def main() -> int:
    parser = argparse.ArgumentParser(description="百度网盘分享链接失效检测（无需登录）")
    parser.add_argument("input", type=Path, help="links.cleaned.csv")
    parser.add_argument("--out", type=Path, default=Path("check_results.csv"))
    parser.add_argument("--summary", type=Path, default=Path("check_summary.json"))
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--interval", type=float, default=0.12, help="全局请求间隔秒数")
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--risk-sleep", type=float, default=30.0)
    parser.add_argument("--max-risk-streak", type=int, default=8)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if requests is None:
        print("缺少运行依赖 requests，请先安装：pip install -r requirements.txt", file=sys.stderr)
        return 2

    with args.input.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    rows = [r for r in rows if r.get("url")]
    for row in rows:
        if not row.get("key"):
            row["key"] = extract_surl(row["url"])
    if args.limit:
        rows = rows[:args.limit]
    done = load_done(args.out) if args.resume else set()
    rows = [r for r in rows if r.get("key") not in done]

    if not rows:
        print("没有待检测链接。")
        return 0

    limiter = RateLimiter(args.interval)
    cooldown = Cooldown()
    local = threading.local()
    write_lock = threading.Lock()
    risk_streak = 0
    stop_event = threading.Event()
    counters: dict[str, int] = {}
    checked = 0
    start = time.time()

    fields = [
        "key", "status", "errno", "http_status", "pwd_used", "pwd_source",
        "source_rows", "url", "err_msg", "checked_at",
    ]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("a" if args.resume else "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        if not args.resume or fh.tell() == 0:
            writer.writeheader()
            fh.flush()

        def session() -> requests.Session:
            sess = getattr(local, "session", None)
            if sess is None:
                sess = requests.Session()
                sess.headers.update(HEADERS)
                local.session = sess
            return sess

        def check_one(row: dict) -> dict:
            surl = extract_surl(row["url"])
            primary = (row.get("pwd") or "").strip()
            alts = [p for p in re.split(r"[|,;，；]+", row.get("alt_pwd") or "") if p]
            candidates = [p for p in [primary, *alts] if p]
            if not candidates:
                candidates = [""]
            last: dict | None = None
            for pwd in candidates:
                for attempt in range(3):
                    if stop_event.is_set():
                        return last or {
                            "key": row.get("key", ""), "status": "stopped", "errno": "",
                            "http_status": "", "pwd_used": pwd, "pwd_source": row.get("pwd_source", ""),
                            "source_rows": row.get("source_rows", ""), "url": row.get("url", ""),
                            "err_msg": "", "checked_at": now_iso(),
                        }
                    limiter.wait()
                    cooldown.wait()
                    try:
                        resp = session().post(
                            BASE,
                            params={
                                "surl": surl,
                                "t": str(int(time.time() * 1000)),
                                "channel": "chunlei",
                                "web": "1",
                                "app_id": "250528",
                                "clienttype": "0",
                            },
                            data={"pwd": pwd, "vcode": "", "vcode_str": ""},
                            timeout=args.timeout,
                        )
                    except requests.RequestException as exc:
                        last = {
                            "key": row.get("key", ""), "status": "error", "errno": "",
                            "http_status": "", "pwd_used": pwd, "pwd_source": row.get("pwd_source", ""),
                            "source_rows": row.get("source_rows", ""), "url": row.get("url", ""),
                            "err_msg": str(exc)[:200], "checked_at": now_iso(),
                        }
                        time.sleep(min(2 ** attempt, 8))
                        continue
                    if resp.status_code != 200:
                        last = {
                            "key": row.get("key", ""), "status": "error", "errno": "",
                            "http_status": resp.status_code, "pwd_used": pwd,
                            "pwd_source": row.get("pwd_source", ""),
                            "source_rows": row.get("source_rows", ""), "url": row.get("url", ""),
                            "err_msg": resp.text[:200], "checked_at": now_iso(),
                        }
                        time.sleep(min(2 ** attempt, 8))
                        continue
                    try:
                        data = resp.json()
                    except ValueError:
                        last = {
                            "key": row.get("key", ""), "status": "error", "errno": "",
                            "http_status": resp.status_code, "pwd_used": pwd,
                            "pwd_source": row.get("pwd_source", ""),
                            "source_rows": row.get("source_rows", ""), "url": row.get("url", ""),
                            "err_msg": "响应不是 JSON: " + resp.text[:150],
                            "checked_at": now_iso(),
                        }
                        time.sleep(min(2 ** attempt, 8))
                        continue
                    errno = data.get("errno")
                    result = {
                        "key": row.get("key", ""),
                        "status": classify(errno),
                        "errno": errno if errno is not None else "",
                        "http_status": resp.status_code,
                        "pwd_used": pwd,
                        "pwd_source": row.get("pwd_source", ""),
                        "source_rows": row.get("source_rows", ""),
                        "url": row.get("url", ""),
                        "err_msg": (data.get("err_msg") or data.get("show_msg") or "")[:200],
                        "checked_at": now_iso(),
                    }
                    if errno == -62:
                        cooldown.trigger(args.risk_sleep)
                        last = result
                        if attempt < 2:
                            time.sleep(args.risk_sleep)
                            continue
                        return result
                    if errno == -9 and pwd != candidates[-1]:
                        last = result
                        break
                    if errno == -12 and pwd != candidates[-1]:
                        last = result
                        break
                    return result
            return last or {
                "key": row.get("key", ""), "status": "error", "errno": "",
                "http_status": "", "pwd_used": candidates[-1], "pwd_source": row.get("pwd_source", ""),
                "source_rows": row.get("source_rows", ""), "url": row.get("url", ""),
                "err_msg": "无结果", "checked_at": now_iso(),
            }

        def worker(row: dict) -> dict:
            return check_one(row)

        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = {pool.submit(worker, row): row for row in rows}
            for future in as_completed(futures):
                row = futures[future]
                try:
                    result = future.result()
                except Exception as exc:  # noqa: BLE001
                    result = {
                        "key": row.get("key", ""), "status": "error", "errno": "",
                        "http_status": "", "pwd_used": "", "pwd_source": row.get("pwd_source", ""),
                        "source_rows": row.get("source_rows", ""), "url": row.get("url", ""),
                        "err_msg": f"线程异常: {exc}", "checked_at": now_iso(),
                    }
                with write_lock:
                    writer.writerow(result)
                    fh.flush()
                    counters[result["status"]] = counters.get(result["status"], 0) + 1
                    checked += 1
                    if result["status"] in ("risk", "error"):
                        risk_streak += 1
                        if risk_streak >= args.max_risk_streak:
                            stop_event.set()
                    else:
                        risk_streak = 0
                    if checked % 100 == 0 or checked == len(rows):
                        elapsed = time.time() - start
                        rate = checked / elapsed if elapsed else 0
                        print(f"{checked}/{len(rows)}  {rate:.1f}/s  {counters}", flush=True)
    summary = {
        "started_at": datetime.fromtimestamp(start).astimezone().isoformat(timespec="seconds"),
        "finished_at": now_iso(),
        "input": str(args.input),
        "output": str(args.out),
        "checked": checked,
        "total_input": len(rows),
        "counts": counters,
        "workers": args.workers,
        "interval": args.interval,
    }
    args.summary.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
