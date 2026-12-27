#!/usr/bin/env python3
"""用分享页 HTML 做失效检测，避开 /share/verify 的风控。

判定：
  404                        -> invalid
  200 + 请输入提取码         -> valid_need_pwd
  200 + 安全验证/wappass     -> risk
  200 + 页面不存在/已取消    -> invalid
  200 + 其他                 -> valid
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
from urllib.parse import parse_qs, urlparse

try:
    import requests
except ModuleNotFoundError:
    requests = None  # type: ignore[assignment]

ALLOWED_BAIDU_HOSTS = {"pan.baidu.com", "yun.baidu.com"}
VALID_SURL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
BASE = "https://pan.baidu.com/share/init"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/120.0.0.0 Safari/537.36",
    "Accept-Encoding": "identity",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
DEAD_WORDS = (
    "页面不存在", "链接不存在", "分享的文件已经被取消", "分享的文件已经被删除",
    "分享已失效", "链接已失效", "分享链接已过期", "文件已过期",
)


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
        values = parse_qs(parsed.query).get("surl")
        if not values:
            raise ValueError(f"无法解析 surl: {url}")
        token = values[0].strip("/")
    if not VALID_SURL_RE.fullmatch(token):
        raise ValueError(f"surl 包含非法字符: {token!r}")
    if token.startswith("1") and len(token) > 20:
        token = token[1:]
    return token


def classify(resp: requests.Response) -> tuple[str, str]:
    text = resp.text or ""
    if resp.status_code == 404:
        return "invalid", "http_404"
    if "安全验证" in text or "wappass" in text.lower():
        return "risk", "security_check"
    if any(word in text for word in DEAD_WORDS):
        return "invalid", "dead_page_text"
    if resp.status_code >= 500 or resp.status_code in (403, 429):
        return "risk", f"http_{resp.status_code}"
    if "请输入提取码" in text:
        return "valid_need_pwd", "password_required"
    if "shareid" in text or "server_filename" in text:
        return "valid", "share_page"
    if resp.status_code == 200:
        return "valid", "http_200"
    return "error", f"http_{resp.status_code}"


class RateLimiter:
    def __init__(self, interval: float):
        self.interval = interval
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self) -> None:
        with self.lock:
            now = time.monotonic()
            delay = max(0.0, self.next_at - now)
            self.next_at = max(now, self.next_at) + self.interval
        if delay:
            time.sleep(delay)


def main() -> int:
    parser = argparse.ArgumentParser(description="百度网盘分享页失效检测")
    parser.add_argument("input", type=Path, default=Path("links.cleaned.csv"), nargs="?")
    parser.add_argument("--verify-results", type=Path, default=Path("check_results.csv"))
    parser.add_argument("--out", type=Path, default=Path("check_page_results.csv"))
    parser.add_argument("--summary", type=Path, default=Path("check_page_summary.json"))
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument("--interval", type=float, default=0.06)
    parser.add_argument("--timeout", type=float, default=15.0)
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()
    if requests is None:
        print("缺少运行依赖 requests，请先安装：pip install -r requirements.txt", file=sys.stderr)
        return 2

    with args.input.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = [r for r in csv.DictReader(fh) if r.get("url")]
    for row in rows:
        if not row.get("key"):
            row["key"] = extract_surl(row["url"])

    done: set[str] = set()
    if args.verify_results.exists():
        with args.verify_results.open("r", encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                if r.get("key") and r.get("status") in ("valid", "invalid", "wrong_pwd", "need_pwd"):
                    done.add(r["key"])
    rows = [r for r in rows if r["key"] not in done]
    if args.limit:
        rows = rows[:args.limit]
    if not rows:
        print("没有待检测链接。")
        return 0

    limiter = RateLimiter(args.interval)
    local = threading.local()
    write_lock = threading.Lock()
    counts: dict[str, int] = {}
    checked = 0
    start = time.time()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    fields = ["key", "status", "reason", "http_status", "url", "checked_at"]
    with args.out.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()

        def session() -> requests.Session:
            sess = getattr(local, "session", None)
            if sess is None:
                sess = requests.Session()
                sess.headers.update(HEADERS)
                local.session = sess
            return sess

        def check_one(row: dict) -> dict:
            surl = extract_surl(row["url"])
            for attempt in range(3):
                limiter.wait()
                try:
                    resp = session().get(
                        BASE, params={"surl": surl}, timeout=args.timeout
                    )
                except requests.RequestException as exc:
                    if attempt == 2:
                        return {
                            "key": row["key"], "status": "error",
                            "reason": str(exc)[:200], "http_status": "",
                            "url": row["url"], "checked_at": now_iso(),
                        }
                    time.sleep(min(2 ** attempt, 8))
                    continue
                status, reason = classify(resp)
                if status == "risk" and attempt < 2:
                    time.sleep(min(10 * (attempt + 1), 30))
                    continue
                return {
                    "key": row["key"], "status": status, "reason": reason,
                    "http_status": resp.status_code, "url": row["url"],
                    "checked_at": now_iso(),
                }
            return {
                "key": row["key"], "status": "error", "reason": "no_result",
                "http_status": "", "url": row["url"], "checked_at": now_iso(),
            }

        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
            futures = {pool.submit(check_one, row): row for row in rows}
            for future in as_completed(futures):
                row = futures[future]
                try:
                    result = future.result()
                except Exception as exc:  # noqa: BLE001
                    result = {
                        "key": row.get("key", ""), "status": "error", "reason": f"thread: {exc}",
                        "http_status": "", "url": row.get("url", ""), "checked_at": now_iso(),
                    }
                with write_lock:
                    writer.writerow(result)
                    fh.flush()
                    counts[result["status"]] = counts.get(result["status"], 0) + 1
                    checked += 1
                    if checked % 100 == 0 or checked == len(rows):
                        elapsed = time.time() - start
                        rate = checked / elapsed if elapsed else 0
                        print(f"{checked}/{len(rows)}  {rate:.1f}/s  {counts}", flush=True)

    summary = {
        "started_at": datetime.fromtimestamp(start).astimezone().isoformat(timespec="seconds"),
        "finished_at": now_iso(),
        "input": str(args.input),
        "output": str(args.out),
        "checked": checked,
        "counts": counts,
        "workers": args.workers,
        "interval": args.interval,
    }
    args.summary.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
