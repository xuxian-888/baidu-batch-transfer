#!/usr/bin/env python3
"""将 Excel 分享链接表清洗为 CSV，并输出异常审计表。"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter, OrderedDict
from pathlib import Path

import batch_transfer as bt


def prepare_xlsx(src: Path, out_dir: Path) -> dict[str, int]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise RuntimeError("读取 Excel 需要 openpyxl：pip install openpyxl") from exc

    out_dir.mkdir(parents=True, exist_ok=True)
    wb = load_workbook(src, read_only=True, data_only=True)
    issues: list[dict] = []
    by_key: OrderedDict[str, dict] = OrderedDict()
    total_rows = 0

    def add_issue(row, key, url, cell_type, cell_value, issue, detail, used_source):
        issues.append({
            "row": row,
            "key": key,
            "url": url,
            "cell_type": cell_type,
            "cell_value": "" if cell_value is None else str(cell_value),
            "issue": issue,
            "detail": detail,
            "used_source": used_source,
        })

    try:
        ws = wb.active
        rows = ws.iter_rows(values_only=True)
        try:
            header_row = next(rows)
        except StopIteration:
            raise ValueError("工作表为空")
        headers = [str(h).strip() if h is not None else "" for h in header_row]
        if "url" not in headers:
            raise ValueError("缺少 url 列")
        url_idx = headers.index("url")
        if "extract_code" in headers:
            pwd_idx = headers.index("extract_code")
        elif "pwd" in headers:
            pwd_idx = headers.index("pwd")
        else:
            raise ValueError("缺少 extract_code 或 pwd 列")

        for row_no, row in enumerate(rows, 2):
            total_rows += 1
            raw_url = str(row[url_idx] or "").strip() if url_idx < len(row) else ""
            if not raw_url:
                add_issue(row_no, "", "", "empty", "", "missing_url", "url 列为空", "")
                continue
            try:
                url, key = bt.parse_share_url(raw_url)
            except ValueError as exc:
                add_issue(row_no, "", raw_url, "invalid", "", "invalid_url", str(exc), "")
                continue

            cell = row[pwd_idx] if pwd_idx < len(row) else None
            cell_type = type(cell).__name__
            cell_str = "" if cell is None else str(cell).strip()
            url_pwd = bt.extract_pwd("", raw_url, allow_trailing=False)

            pwd = ""
            source = ""
            needs_check = False

            if url_pwd:
                pwd = url_pwd
                source = "url"
                if cell_str and cell_str != url_pwd:
                    add_issue(row_no, key, raw_url, cell_type, cell_str, "column_mismatch",
                              f"extract_code 与 URL 不一致，采用 URL 中的 {url_pwd}", source)
            elif isinstance(cell, str) and cell_str:
                pwd = cell_str
                source = "column_str"
            elif isinstance(cell, int) and 1000 <= cell <= 9999:
                pwd = str(cell)
                source = "column_int4"
            elif cell is None or cell_str == "":
                pwd = ""
                source = "missing"
                needs_check = True
                add_issue(row_no, key, raw_url, cell_type, cell_str, "missing_pwd",
                          "URL 和 extract_code 都没有提取码；可能是公开链接，也可能缺数据", source)
            else:
                # Excel 将 3e34 变成 3e+34、将 0430 变成 430、将日期样字符串变成 datetime 等
                pwd = cell_str
                source = "column_suspect"
                needs_check = True
                add_issue(row_no, key, raw_url, cell_type, cell_str, "pwd_cell_suspect",
                          "提取码列被 Excel 转成数值/日期，原值可能已丢失，转存可能失败", source)

            rec = {
                "url": raw_url,
                "pwd": pwd,
                "pwd_source": source,
                "alt_pwd": "",
                "source_rows": str(row_no),
                "needs_check": "TRUE" if needs_check else "",
            }
            old = by_key.get(key)
            if old is None:
                by_key[key] = rec
                continue
            old["source_rows"] += f"|{row_no}"
            add_issue(row_no, key, raw_url, cell_type, cell_str, "duplicate",
                      f"与第 {old['source_rows'].split('|')[0]} 行重复", source)
            alts = [p for p in old["alt_pwd"].split("|") if p]
            if not old["pwd"] and pwd:
                old["pwd"] = pwd
                old["pwd_source"] = source
                old["needs_check"] = "TRUE" if needs_check else ""
            elif pwd and pwd != old["pwd"] and pwd not in alts:
                alts.append(pwd)
            old["alt_pwd"] = "|".join(alts)
            if needs_check:
                old["needs_check"] = "TRUE"
    finally:
        wb.close()

    clean_path = out_dir / "links.cleaned.csv"
    with clean_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=[
            "url", "pwd", "pwd_source", "alt_pwd", "source_rows", "needs_check",
        ])
        writer.writeheader()
        writer.writerows(by_key.values())

    audit_path = out_dir / "input.audit.csv"
    with audit_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=[
            "row", "key", "url", "cell_type", "cell_value", "issue", "detail", "used_source",
        ])
        writer.writeheader()
        writer.writerows(issues)

    counts = {
        "total_rows": total_rows,
        "unique_links": len(by_key),
        "duplicates": sum(1 for x in issues if x["issue"] == "duplicate"),
        "missing_pwd_unique": sum(1 for x in by_key.values() if not x["pwd"]),
        "suspect_pwd_unique": sum(1 for x in by_key.values() if x["pwd_source"] == "column_suspect"),
        "column_mismatch": sum(1 for x in issues if x["issue"] == "column_mismatch"),
    }
    print("counts:", counts)
    print("clean:", clean_path)
    print("audit:", audit_path)
    print("issues by type:")
    for k, v in Counter(x["issue"] for x in issues).items():
        print(" ", k, v)
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="将 Excel 链接表清洗为 CSV 并输出审计表")
    parser.add_argument("src", type=Path, help="输入 .xlsx 文件路径")
    parser.add_argument("out_dir", type=Path, nargs="?", default=Path("."), help="输出目录（默认当前目录）")
    args = parser.parse_args(argv)
    if not args.src.exists():
        print(f"输入文件不存在：{args.src}", file=sys.stderr)
        return 2
    prepare_xlsx(args.src, args.out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
