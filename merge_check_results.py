#!/usr/bin/env python3
"""合并 /share/verify 与分享页 HTML 两种失效检测结果。"""
from __future__ import annotations

import argparse
import csv
import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def key_from_url(url: str) -> str:
    match = re.search(r"/s/([A-Za-z0-9_-]+)", url)
    if match:
        token = match.group(1)
    else:
        token = (parse_qs(urlparse(url).query).get("surl") or [""])[0].strip("/")
    if token.startswith("1") and len(token) > 20:
        token = token[1:]
    return token


def load_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def merge_results(
    clean_path: Path = Path("links.cleaned.csv"),
    verify_path: Path = Path("check_results.csv"),
    page_path: Path = Path("check_page_results.csv"),
    out_dir: Path = Path("."),
) -> dict:
    clean = load_csv(clean_path)
    verify = load_csv(verify_path)
    page = load_csv(page_path)

    verify_map = {}
    for r in verify:
        if r.get("key") and r.get("status") in ("valid", "invalid", "wrong_pwd", "need_pwd"):
            verify_map[r["key"]] = r

    page_map = {}
    for r in page:
        if r.get("key"):
            page_map[r["key"]] = r

    merged = []
    for row in clean:
        key = row.get("key") or key_from_url(row["url"])
        if key in verify_map:
            r = verify_map[key]
            st = r["status"]
            if st == "valid":
                status = "valid"
            elif st == "invalid":
                status = "invalid"
            elif st == "wrong_pwd":
                status = "valid_wrong_pwd"
            else:
                status = "valid_need_pwd"
            reason = r.get("errno", "")
            checked_at = r.get("checked_at", "")
            source = "verify"
        elif key in page_map:
            r = page_map[key]
            st = r["status"]
            if st == "invalid":
                status = "invalid"
            elif st in ("valid", "valid_need_pwd"):
                status = "valid_unverified"
            else:
                status = "unknown"
            reason = r.get("reason", "")
            checked_at = r.get("checked_at", "")
            source = "page"
        else:
            status = "unknown"
            reason = "missing_result"
            checked_at = ""
            source = ""
        merged.append({
            "key": key,
            "status": status,
            "reason": reason,
            "source": source,
            "url": row["url"],
            "source_rows": row.get("source_rows", ""),
            "pwd_source": row.get("pwd_source", ""),
            "checked_at": checked_at,
        })

    out_dir.mkdir(parents=True, exist_ok=True)
    fields = ["key", "status", "reason", "source", "url", "source_rows", "pwd_source", "checked_at"]
    with (out_dir / "check_merged.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(merged)

    counts = Counter(r["status"] for r in merged)
    invalid = [r for r in merged if r["status"] == "invalid"]
    valid = [r for r in merged if r["status"] in ("valid", "valid_wrong_pwd", "valid_need_pwd", "valid_unverified")]
    wrong = [r for r in merged if r["status"] == "valid_wrong_pwd"]
    need = [r for r in merged if r["status"] == "valid_need_pwd"]

    for name, rows in [("invalid_links.csv", invalid), ("valid_links.csv", valid),
                       ("wrong_pwd_links.csv", wrong), ("need_pwd_links.csv", need)]:
        with (out_dir / name).open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)

    summary = {
        "finished_at": now_iso(),
        "total": len(merged),
        "counts": dict(counts),
        "valid_total": len(valid),
        "invalid_total": len(invalid),
        "valid_rate": round(len(valid) / len(merged) * 100, 2) if merged else 0,
        "invalid_rate": round(len(invalid) / len(merged) * 100, 2) if merged else 0,
    }
    (out_dir / "check_summary_final.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    report = f"""# 失效检测报告

- 检测时间：{summary['finished_at']}
- 输入链接：{len(merged)}
- 有效：{len(valid)}（{summary['valid_rate']}%）
- 失效：{len(invalid)}（{summary['invalid_rate']}%）

## 细分

| 状态 | 数量 | 含义 |
|---|---:|---|
| valid | {counts['valid']} | 密码验证通过，可直接转存 |
| valid_unverified | {counts['valid_unverified']} | 分享页存活，密码未逐条复核 |
| valid_wrong_pwd | {counts['valid_wrong_pwd']} | 链接存活，但提取码错误 |
| valid_need_pwd | {counts['valid_need_pwd']} | 链接存活，但缺少提取码 |
| invalid | {counts['invalid']} | 已失效/不存在/页面报错 |
| unknown | {counts['unknown']} | 未知/风控/网络异常 |

## 文件

- `check_merged.csv`：{len(merged):,} 条完整检测结果
- `invalid_links.csv`：{len(invalid)} 条失效链接
- `valid_links.csv`：{len(valid)} 条存活链接
- `wrong_pwd_links.csv`：{counts['valid_wrong_pwd']} 条存活但密码错误
- `need_pwd_links.csv`：{counts['valid_need_pwd']} 条存活但缺少密码
- `check_summary_final.json`：汇总数据
"""
    (out_dir / "check_report.md").write_text(report, encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="合并分享链接失效检测结果")
    parser.add_argument("--clean", type=Path, default=Path("links.cleaned.csv"), help="清洗后的链接 CSV")
    parser.add_argument("--verify", type=Path, default=Path("check_results.csv"), help="verify 检测结果 CSV")
    parser.add_argument("--page", type=Path, default=Path("check_page_results.csv"), help="分享页检测结果 CSV")
    parser.add_argument("--out-dir", type=Path, default=Path("."), help="输出目录")
    args = parser.parse_args(argv)
    summary = merge_results(args.clean, args.verify, args.page, args.out_dir)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
