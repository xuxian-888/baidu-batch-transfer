#!/usr/bin/env python3
"""批量转存大量百度网盘分享链接。

输入：CSV 或纯文本，每行一个分享链接（可带提取码、备注名、目标子目录）。
核心：复用 baidu_core 的递归扫描 + 按目录分批转存逻辑，逐链接串行执行，
      JSONL 记录结果、按链接保存断点，支持中断续跑和失败重试。

用法：
  set BAIDU_COOKIE=<完整 Cookie>
  python batch_transfer.py links.csv --dry-run
  python batch_transfer.py links.csv --limit 10
  python batch_transfer.py links.csv --base-dir /批量转存 --batch-size 480

只把结果写到工作目录，不保存 Cookie。
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qs, urlparse

try:
    from baidu_core.client import BaiduClient, ClientConfig, ShareInfo
    from baidu_core.crawler import walk_share
    from baidu_core.errors import BaiduTransferError, CredentialError
    from baidu_core.transfer import TransferEngine, TransferOptions
except ModuleNotFoundError:
    BaiduClient = ClientConfig = ShareInfo = None  # type: ignore[assignment]
    walk_share = TransferEngine = TransferOptions = None  # type: ignore[assignment]
    BaiduTransferError = CredentialError = Exception  # type: ignore[assignment]

ALLOWED_BAIDU_HOSTS = {"pan.baidu.com", "yun.baidu.com"}
URL_RE = re.compile(r"https?://(?:pan|yun)\.baidu\.com/[^\s,，;；、]+", re.I)
PWD_TEXT_RE = re.compile(
    r"(?:提取码|密码|\b(?:pwd|code|extract_code)\b)\s*[:：=]?\s*([A-Za-z0-9_-]+)", re.I
)
PWD_QUERY_RE = re.compile(r"[?&]pwd=([A-Za-z0-9_-]+)", re.I)
TRAILING_PWD_RE = re.compile(r"(?:^|\s)([A-Za-z0-9]{4})\s*$")
SHARE_ID_RE = re.compile(r"/(?:s|share/init)\?.*?\bsurl=([A-Za-z0-9_-]+)|/s/([A-Za-z0-9_-]+)", re.I)
ILLEGAL = re.compile(r'[<>|*?":\\]+')


@dataclass
class LinkItem:
    key: str
    url: str
    pwd: str = ""
    name: str = ""
    target: str = ""
    alt_pwds: list[str] = field(default_factory=list)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def human_bytes(n: int) -> str:
    value = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f}{unit}" if unit != "B" else f"{int(value)}B"
        value /= 1024
    return f"{value:.1f}TB"


def safe_component(text: str, fallback: str) -> str:
    text = ILLEGAL.sub("_", (text or "").strip())
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text[:120] or fallback


def safe_target(path: str) -> str:
    value = (path or "").replace("\\", "/").strip()
    parts = []
    for part in value.split("/"):
        part = part.strip()
        if not part or part == ".":
            continue
        if part == "..":
            continue
        parts.append(safe_component(part, "未命名"))
    return "/".join(parts[:20])


def parse_share_url(raw: str) -> tuple[str, str]:
    """返回 (规范化 URL, 规范化 surl/key)。只接受百度网盘 /s/ 或 share/init。"""
    raw = (raw or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme and (parsed.hostname or "").lower() not in ALLOWED_BAIDU_HOSTS:
        raise ValueError(f"非百度网盘分享域名: {parsed.hostname}")
    query = parse_qs(parsed.query)
    if "/share/init" in parsed.path and query.get("surl"):
        surl = query["surl"][0]
    else:
        match = re.search(r"/s/([A-Za-z0-9_-]+)", raw)
        if not match:
            raise ValueError("不是可识别的百度网盘分享链接")
        surl = match.group(1)
    surl = surl.strip("/")
    if not surl or re.search(r"[^A-Za-z0-9_-]", surl):
        raise ValueError(f"surl 不合法: {surl!r}")
    key = surl[1:] if surl.startswith("1") and len(surl) > 20 else surl
    feature = surl if surl.startswith("1") else ("1" + surl if len(surl) >= 20 else surl)
    return f"https://pan.baidu.com/s/{feature}", key


def extract_pwd(text: str, url: str, allow_trailing: bool = True) -> str:
    match = PWD_QUERY_RE.search(url)
    if match:
        return match.group(1)
    match = PWD_TEXT_RE.search(text)
    if match:
        return match.group(1)
    if allow_trailing:
        match = TRAILING_PWD_RE.search(text)
        return match.group(1) if match else ""
    return ""


def parse_text_line(line: str) -> LinkItem | None:
    line = line.strip().lstrip("\ufeff")
    if not line or line.startswith("#"):
        return None
    match = URL_RE.search(line)
    if not match:
        raise ValueError(f"行内没有可识别的分享链接: {line[:80]}")
    raw_url = match.group(0).rstrip(").,，。；;]")
    url, key = parse_share_url(raw_url)
    pwd = extract_pwd(line, raw_url)
    name = line[:match.start()].strip(" \t-—:：|")[:120]
    return LinkItem(key=key, url=url, pwd=pwd, name=name)


def first_value(row: dict, names: Iterable[str]) -> str:
    lowered = {
        str(k).strip().lower(): str(v if v is not None else "").strip()
        for k, v in row.items() if k is not None
    }
    for name in names:
        value = lowered.get(name)
        if value:
            return value
    return ""


def parse_table_row(row: dict, row_no: int, items: list[LinkItem],
                    errors: list[str]) -> None:
    raw_url = first_value(row, ("url", "link", "share_url", "链接"))
    if not raw_url:
        errors.append(f"第 {row_no} 行: 缺少 url 列")
        return
    try:
        url, key = parse_share_url(raw_url)
    except ValueError as exc:
        errors.append(f"第 {row_no} 行: {exc}")
        return
    # URL 里的 pwd 优先级最高：Excel 会把 13e1 这类提取码当成数字，
    # 也可能出现列值与链接不一致的情况。
    pwd = extract_pwd("", raw_url, allow_trailing=False)
    if not pwd:
        pwd = first_value(row, ("pwd", "password", "code", "extract_code", "提取码"))
    if not pwd:
        pwd = extract_pwd(" ".join(str(v or "") for v in row.values()), raw_url,
                          allow_trailing=False)
    name = first_value(row, ("name", "title", "备注", "名称"))
    target = first_value(row, ("target", "save_to", "目录", "目标目录"))
    alt_text = first_value(row, ("alt_pwd", "alternate_pwd", "备用提取码"))
    alt_pwds = [p for p in re.split(r"[|,;，；]+", alt_text) if p]
    items.append(LinkItem(key=key, url=url, pwd=pwd, name=name, target=target,
                          alt_pwds=alt_pwds))


def read_items(path: Path) -> tuple[list[LinkItem], list[str]]:
    items: list[LinkItem] = []
    errors: list[str] = []
    suffix = path.suffix.lower()

    if suffix in (".xlsx", ".xlsm"):
        try:
            from openpyxl import load_workbook
        except ImportError:
            raise RuntimeError("读取 Excel 需要 openpyxl：py -3 -m pip install openpyxl")
        wb = load_workbook(path, read_only=True, data_only=True)
        try:
            ws = wb.active
            iterator = ws.iter_rows(values_only=True)
            try:
                header_values = next(iterator)
            except StopIteration:
                errors.append("工作表为空")
                return items, errors
            headers = [str(h).strip() if h is not None else "" for h in header_values]
            for row_no, values in enumerate(iterator, 2):
                row = {headers[i]: (values[i] if i < len(values) else None)
                       for i in range(len(headers)) if headers[i]}
                if any(str(v or "").strip() for v in row.values()):
                    parse_table_row(row, row_no, items, errors)
        finally:
            wb.close()
    elif suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            for row_no, row in enumerate(reader, 2):
                if not row:
                    continue
                parse_table_row(row, row_no, items, errors)
    else:
        raw_lines = path.read_text(encoding="utf-8-sig").splitlines()
        for line_no, line in enumerate(raw_lines, 1):
            try:
                item = parse_text_line(line)
                if item:
                    items.append(item)
            except ValueError as exc:
                if line.strip() and not line.strip().startswith("#"):
                    errors.append(f"第 {line_no} 行: {exc}")

    deduped: dict[str, LinkItem] = {}
    for item in items:
        old = deduped.get(item.key)
        if old is None:
            deduped[item.key] = item
            continue
        if not old.pwd and item.pwd:
            old.pwd = item.pwd
        elif item.pwd and old.pwd and item.pwd != old.pwd and item.pwd not in old.alt_pwds:
            old.alt_pwds.append(item.pwd)
        for alt in item.alt_pwds:
            if alt and alt != old.pwd and alt not in old.alt_pwds:
                old.alt_pwds.append(alt)
        if not old.name and item.name:
            old.name = item.name
        if not old.target and item.target:
            old.target = item.target
    return list(deduped.values()), errors


def append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def load_state(path: Path) -> dict[str, dict]:
    latest: dict[str, dict] = {}
    if not path.exists():
        return latest
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        key = record.get("key")
        if key:
            latest[key] = record
    return latest


def write_results_csv(path: Path, items: list[LinkItem], state: dict[str, dict]) -> None:
    tmp = path.with_suffix(".tmp")
    columns = [
        "key", "name", "status", "url", "dest", "files_total", "files_ok",
        "files_exists", "files_failed", "files_missing", "bytes_total",
        "error", "updated_at",
    ]
    with tmp.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for item in items:
            record = state.get(item.key, {})
            row = {name: record.get(name, "") for name in columns}
            row["key"] = item.key
            row["name"] = record.get("name") or item.name
            row["url"] = item.url
            writer.writerow(row)
    os.replace(tmp, path)


def load_progress(path: Path) -> tuple[set[int], set[str]]:
    if not path.exists():
        return set(), set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return set(), set()
    return set(int(v) for v in data.get("done_fsids", [])), set(data.get("done_dirs", []))


def save_progress(path: Path, done: set[int], dirs: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({
        "done_fsids": sorted(done),
        "done_dirs": sorted(dirs),
        "updated_at": now_iso(),
    }, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def build_client(cookie: str, page_sleep: float) -> BaiduClient:
    if BaiduClient is None or ClientConfig is None:
        raise RuntimeError("缺少运行依赖 requests，请先安装：pip install -r requirements.txt")
    return BaiduClient(ClientConfig(cookie=cookie, page_sleep=page_sleep))


def open_share_client(cookie: str, page_sleep: float, item: LinkItem
                      ) -> tuple[BaiduClient, ShareInfo]:
    """按主提取码、备用提取码依次建立分享会话。"""
    candidates = [p for p in [item.pwd, *item.alt_pwds] if p]
    if not candidates:
        candidates = [""]
    last_error: Exception | None = None
    for index, pwd in enumerate(candidates):
        client = build_client(cookie, page_sleep)
        try:
            info = client.init_share(item.key)
            client.ensure_session(info, pwd)
            return client, info
        except CredentialError as exc:
            client.close()
            last_error = exc
            text = str(exc)
            has_more = index < len(candidates) - 1
            if has_more and ("提取码" in text or "errno=-9" in text or "errno=-12" in text):
                log(f"    提取码失败，尝试备用提取码（{index + 2}/{len(candidates)}）", False)
                continue
            raise
        except Exception:
            client.close()
            raise
    raise last_error if last_error else CredentialError("提取码验证失败")


def log(message: str, quiet: bool = False) -> None:
    if not quiet:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="百度网盘分享链接批量转存（串行、可续跑）")
    parser.add_argument("input", type=Path, help="CSV 或每行一个链接的 txt")
    parser.add_argument("--work-dir", type=Path, default=Path("./.batch-work"), help="状态/断点目录")
    parser.add_argument("--base-dir", default="/批量转存", help="网盘目标根目录")
    parser.add_argument("--batch-size", type=int, default=480, help="单批文件数，非会员 480，会员可 2000")
    parser.add_argument("--batch-sleep", type=float, default=1.2, help="每批转存后的等待秒数")
    parser.add_argument("--scan-sleep", type=float, default=0.15, help="列目录间隔秒数")
    parser.add_argument("--mkdir-sleep", type=float, default=0.2, help="建目录间隔秒数")
    parser.add_argument("--link-sleep", type=float, default=0.8, help="每个链接之间的等待秒数")
    parser.add_argument("--risk-sleep", type=float, default=300.0, help="命中风控时等待秒数")
    parser.add_argument("--max-retry", type=int, default=4, help="单批最大重试次数")
    parser.add_argument("--max-depth", type=int, default=30, help="分享目录递归深度")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 个未完成链接")
    parser.add_argument("--start", type=int, default=0, help="从第 N 个链接开始（0-based）")
    parser.add_argument("--max-consecutive-failures", type=int, default=8, help="连续失败达到次数就停")
    parser.add_argument("--scan-only", action="store_true", help="只扫描统计，不转存")
    parser.add_argument("--dry-run", action="store_true", help="只解析输入，不联网")
    parser.add_argument("--quiet", action="store_true", help="少输出")
    args = parser.parse_args()

    args.base_dir = "/" + args.base_dir.strip("/")
    if not args.base_dir or args.base_dir == "/":
        print("base-dir 不能是根目录，请指定一个子目录。", file=sys.stderr)
        return 2
    if args.batch_size < 1 or args.batch_size > 2000:
        print("batch-size 需在 1..2000。", file=sys.stderr)
        return 2

    if not args.input.exists():
        print(f"输入文件不存在：{args.input}", file=sys.stderr)
        return 2

    items, parse_errors = read_items(args.input)
    if parse_errors:
        print(f"有 {len(parse_errors)} 行无法解析：", file=sys.stderr)
        for line in parse_errors[:20]:
            print("  " + line, file=sys.stderr)
    if not items:
        print("没有可用链接。", file=sys.stderr)
        return 2
    for item in items:
        dest_tail = safe_target(item.target) or item.key
        item.target = dest_tail

    print(f"有效链接（去重后）：{len(items)}；目标根目录：{args.base_dir}")
    log(f"未解析行：{len(parse_errors)}", args.quiet)

    if args.dry_run:
        for idx, item in enumerate(items[:10], 1):
            print(f"{idx:>5}  {item.key}  pwd={'有' if item.pwd else '无'}  "
                  f"name={item.name or '-'}  target={args.base_dir}/{item.target}")
        if len(items) > 10:
            print(f"... 其余 {len(items) - 10} 条")
        return 0

    cookie = os.environ.get("BAIDU_COOKIE", "").strip()
    cookie_file = os.environ.get("BAIDU_COOKIE_FILE", "").strip()
    if not cookie and cookie_file:
        cookie = Path(cookie_file).read_text(encoding="utf-8").strip()
    if not cookie:
        print("需要环境变量 BAIDU_COOKIE，或设置 BAIDU_COOKIE_FILE 指向保存 Cookie 的文件。", file=sys.stderr)
        return 2
    if "BDUSS" not in cookie:
        print("Cookie 中未找到 BDUSS，需要从 pan.baidu.com 的请求头复制完整 Cookie。", file=sys.stderr)
        return 2

    args.work_dir.mkdir(parents=True, exist_ok=True)
    state_path = args.work_dir / "state.jsonl"
    results_path = args.work_dir / "results.csv"
    progress_dir = args.work_dir / "progress"
    progress_dir.mkdir(parents=True, exist_ok=True)
    state = load_state(state_path)

    probe = build_client(cookie, args.scan_sleep)
    try:
        if not probe.login_ok():
            print("登录态无效：BDUSS 过期或被顶下线，请重新复制 Cookie。", file=sys.stderr)
            return 3
    finally:
        probe.close()

    todo = [item for item in items if state.get(item.key, {}).get("status") != "done"]
    if args.start:
        todo = todo[args.start:]
    if args.limit:
        todo = todo[:args.limit]
    print(f"待处理：{len(todo)}；已完成：{len(items) - len(todo)}（含本次过滤）")

    consecutive_failures = 0
    processed_since_flush = 0
    for index, item in enumerate(todo, 1):
        record = dict(state.get(item.key, {}))
        dest = f"{args.base_dir}/{item.target}" if item.target else f"{args.base_dir}/{item.key}"
        record.update({
            "key": item.key,
            "url": item.url,
            "name": item.name,
            "dest": dest,
            "updated_at": now_iso(),
        })
        progress_path = progress_dir / f"{item.key}.json"
        done, done_dirs = load_progress(progress_path)
        client: BaiduClient | None = None
        try:
            log(f"[{index}/{len(todo)}] {item.key} {item.name or item.target} -> {dest}", args.quiet)
            client, info = open_share_client(cookie, args.scan_sleep, item)
            scan = walk_share(client, info, max_depth=args.max_depth,
                              dir_sleep=args.scan_sleep)
            record.update({
                "files_total": len(scan.files),
                "bytes_total": scan.total_size,
                "dirs_total": len(scan.dirs),
            })
            log(f"    扫描：{len(scan.files)} 文件 / {len(scan.dirs)} 目录 / "
                f"{human_bytes(scan.total_size)}", args.quiet)

            if args.scan_only:
                record.update({"status": "scanned", "error": ""})
                state[item.key] = record
                append_jsonl(state_path, record)
                consecutive_failures = 0
                processed_since_flush += 1
                time.sleep(args.link_sleep)
                continue

            if not scan.files:
                record.update({
                    "status": "done", "files_ok": 0, "files_exists": 0,
                    "files_failed": 0, "files_missing": 0, "error": "空分享（无文件）",
                })
                state[item.key] = record
                append_jsonl(state_path, record)
                if progress_path.exists():
                    progress_path.unlink()
                consecutive_failures = 0
                time.sleep(args.link_sleep)
                continue

            remaining_before = [f for f in scan.files if f.fs_id not in done]
            if not remaining_before:
                record.update({
                    "status": "done", "files_ok": len(scan.files),
                    "files_exists": 0, "files_failed": 0, "files_missing": 0,
                    "error": "",
                })
                state[item.key] = record
                append_jsonl(state_path, record)
                if progress_path.exists():
                    progress_path.unlink()
                log("    已全部在断点中，标记完成", args.quiet)
                consecutive_failures = 0
                time.sleep(args.link_sleep)
                continue

            def on_flush(fsids: set[int], dirs: set[str]) -> None:
                save_progress(progress_path, fsids, dirs)

            engine = TransferEngine(
                client, info,
                TransferOptions(
                    save_root=dest,
                    batch_size=args.batch_size,
                    ondup="fail",
                    batch_sleep=args.batch_sleep,
                    mkdir_sleep=args.mkdir_sleep,
                    max_retry=args.max_retry,
                ),
                on_flush=on_flush,
            )
            stats = engine.run(scan.files, done, done_dirs)
            missing = [f for f in scan.files if f.fs_id not in done]
            status = "done" if not missing and stats.files_failed == 0 else "partial"
            record.update({
                "status": status,
                "files_ok": stats.files_ok,
                "files_exists": stats.files_exists,
                "files_failed": stats.files_failed,
                "files_missing": len(missing),
                "error": "" if status == "done" else "存在未完成文件，可重跑续传",
            })
            state[item.key] = record
            append_jsonl(state_path, record)
            if status == "done":
                if progress_path.exists():
                    progress_path.unlink()
                consecutive_failures = 0
            else:
                consecutive_failures += 1
            log(f"    结果：{status}  成功 {stats.files_ok} / 已存在 {stats.files_exists} / "
                f"失败 {stats.files_failed} / 未完成 {len(missing)}", args.quiet)
        except CredentialError as exc:
            status = "failed"
            record.update({"status": status, "error": str(exc), "updated_at": now_iso()})
            state[item.key] = record
            append_jsonl(state_path, record)
            consecutive_failures += 1
            log(f"    凭证/提取码错误：{exc}", args.quiet)
            if "登录态已失效" in str(exc):
                print("账号登录态失效，停止。", file=sys.stderr)
                break
        except (BaiduTransferError, ValueError, OSError) as exc:
            status = "failed"
            record.update({"status": status, "error": str(exc), "updated_at": now_iso()})
            state[item.key] = record
            append_jsonl(state_path, record)
            consecutive_failures += 1
            log(f"    失败：{exc}", args.quiet)
        except KeyboardInterrupt:
            print("\n收到中断，保存后退出。", file=sys.stderr)
            break
        finally:
            if client is not None:
                client.close()

        processed_since_flush += 1
        if processed_since_flush >= 20:
            write_results_csv(results_path, items, state)
            processed_since_flush = 0

        if record.get("status") == "failed":
            err = str(record.get("error", ""))
            if "-62" in err or "风控" in err or "验证码" in err:
                log(f"命中风控，等待 {args.risk_sleep:.0f}s", args.quiet)
                time.sleep(args.risk_sleep)
        time.sleep(args.link_sleep)

        if consecutive_failures >= args.max_consecutive_failures:
            print(f"连续失败 {consecutive_failures} 次，停止。换出口 IP 或检查 Cookie 后重跑即可续传。",
                  file=sys.stderr)
            break

    write_results_csv(results_path, items, state)
    counts: dict[str, int] = {}
    for item in items:
        status = state.get(item.key, {}).get("status", "pending")
        counts[status] = counts.get(status, 0) + 1
    print("汇总：" + "，".join(f"{k}={v}" for k, v in sorted(counts.items())))
    print(f"结果文件：{results_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
