"""导入 CSV / TSV / TXT / XLSX 分享链接。"""
from __future__ import annotations

import csv
import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ALLOWED_BAIDU_HOSTS = {"pan.baidu.com", "yun.baidu.com"}
VALID_SURL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
URL_RE = re.compile(r"https?://(?:pan|yun)\.baidu\.com/[^\s,，;；、]+", re.I)
CLEAN_URL_RE = re.compile(r"https?://(?:pan|yun)\.baidu\.com/[A-Za-z0-9_/?=&.\-]+", re.I)
PWD_TEXT_RE = re.compile(
    r"(?:提取码|密码|\b(?:pwd|code|extract_code)\b)\s*[:：=]?\s*([A-Za-z0-9_-]+)", re.I
)
PWD_QUERY_RE = re.compile(r"[?&]pwd=([A-Za-z0-9_-]+)", re.I)
TRAILING_PWD_RE = re.compile(r"(?:^|\s)([A-Za-z0-9]{4})\s*$")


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


def extract_pwd(text: str, url: str = "", allow_trailing: bool = True) -> str:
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


def first_value(row: dict, names: tuple[str, ...]) -> str:
    lowered = {
        str(k).strip().lower(): str(v if v is not None else "").strip()
        for k, v in row.items() if k is not None
    }
    for name in names:
        value = lowered.get(name)
        if value:
            return value
    return ""


def parse_tabular_row(row: dict, row_no: int) -> dict | None:
    raw_url = first_value(row, ("url", "link", "share_url", "链接"))
    if not raw_url:
        return None
    clean = CLEAN_URL_RE.search(raw_url)
    url = clean.group(0).rstrip(".,;]") if clean else raw_url
    key = extract_surl(url)
    pwd = extract_pwd("", raw_url, allow_trailing=False)
    if not pwd:
        pwd = first_value(row, ("pwd", "password", "code", "extract_code", "提取码"))
    if not pwd:
        pwd = extract_pwd(" ".join(str(v or "") for v in row.values()), raw_url,
                          allow_trailing=False)
    name = first_value(row, ("name", "title", "备注", "名称"))
    target = first_value(row, ("target", "save_to", "目录", "目标目录"))
    return {
        "key": key,
        "url": url,
        "pwd": pwd,
        "name": name,
        "target": target,
        "source_rows": str(row_no),
        "status": "已导入",
        "detail": "",
    }


def parse_text_line(line: str) -> dict | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    match = URL_RE.search(line)
    if not match:
        return None
    raw_url = match.group(0).rstrip(").,，。；;]")
    url = raw_url
    key = extract_surl(raw_url)
    pwd = extract_pwd(line, raw_url)
    name = line[:match.start()].strip(" \t-—:：|")[:120]
    return {
        "key": key,
        "url": url,
        "pwd": pwd,
        "name": name,
        "target": "",
        "source_rows": "",
        "status": "已导入",
        "detail": "",
    }


def _cell_col(ref: str) -> int:
    letters = ""
    for ch in ref:
        if ch.isalpha():
            letters += ch.upper()
        else:
            break
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return max(0, n - 1)


def _xlsx_rows(path: Path) -> list[list[str]]:
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    rel_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    with zipfile.ZipFile(path) as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall(f"{ns}si"):
                shared.append("".join(t.text or "" for t in si.iter(f"{ns}t")))

        sheet_path = "xl/worksheets/sheet1.xml"
        try:
            wb = ET.fromstring(zf.read("xl/workbook.xml"))
            first_sheet = wb.find(f"{ns}sheets/{ns}sheet")
            rid = first_sheet.get(f"{rel_ns}id") if first_sheet is not None else None
            if rid:
                rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
                for rel in rels:
                    if rel.get("Id") == rid:
                        target = rel.get("Target", "")
                        if not target.startswith("xl/"):
                            target = "xl/" + target.lstrip("/")
                        sheet_path = target
                        break
        except (KeyError, ET.ParseError):
            pass

        root = ET.fromstring(zf.read(sheet_path))
        rows: list[list[str]] = []
        for row_el in root.findall(f".//{ns}sheetData/{ns}row"):
            values: dict[int, str] = {}
            for cell in row_el.findall(f"{ns}c"):
                ref = cell.get("r", "A1")
                idx = _cell_col(ref)
                cell_type = cell.get("t", "")
                v_el = cell.find(f"{ns}v")
                value = v_el.text if v_el is not None and v_el.text is not None else ""
                if cell_type == "s" and value:
                    try:
                        value = shared[int(value)]
                    except (ValueError, IndexError):
                        value = ""
                elif cell_type == "inlineStr":
                    is_el = cell.find(f"{ns}is")
                    value = "".join(t.text or "" for t in is_el.iter(f"{ns}t")) if is_el is not None else ""
                elif cell_type == "b":
                    value = "TRUE" if value == "1" else "FALSE"
                values[idx] = value
            if values:
                max_col = max(values)
                rows.append([values.get(i, "") for i in range(max_col + 1)])
        return rows


def load_links(path: str | Path) -> tuple[list[dict], list[str]]:
    path = Path(path)
    suffix = path.suffix.lower()
    items: list[dict] = []
    errors: list[str] = []

    if suffix in (".xlsx", ".xlsm"):
        rows = _xlsx_rows(path)
        if not rows:
            return [], ["工作表为空"]
        first_url_col = next(
            (i for i, value in enumerate(rows[0]) if URL_RE.search(str(value))),
            None,
        )
        if first_url_col is not None:
            # 无表头文件：第一行就是链接数据（常见是 链接 / 提取码 两列）
            max_cols = max(len(row) for row in rows)
            headers = [f"col{i}" for i in range(max_cols)]
            headers[first_url_col] = "url"
            if first_url_col + 1 < max_cols:
                headers[first_url_col + 1] = "pwd"
            data_rows = rows
            start_row = 1
        else:
            headers = [str(h).strip() for h in rows[0]]
            data_rows = rows[1:]
            start_row = 2
        for row_no, values in enumerate(data_rows, start_row):
            row = {headers[i]: (values[i] if i < len(values) else "") for i in range(len(headers)) if headers[i]}
            if any(str(v).strip() for v in row.values()):
                try:
                    item = parse_tabular_row(row, row_no)
                    if item:
                        items.append(item)
                except ValueError as exc:
                    errors.append(f"第 {row_no} 行: {exc}")
    elif suffix == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            sample = fh.read(4096)
            fh.seek(0)
            delimiter = "\t" if "\t" in sample and sample.count("\t") > sample.count(",") else ","
            for row_no, row in enumerate(csv.DictReader(fh, delimiter=delimiter), 2):
                try:
                    item = parse_tabular_row(row, row_no)
                    if item:
                        items.append(item)
                except ValueError as exc:
                    errors.append(f"第 {row_no} 行: {exc}")
    elif suffix == ".tsv":
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            for row_no, row in enumerate(csv.DictReader(fh, delimiter="\t"), 2):
                try:
                    item = parse_tabular_row(row, row_no)
                    if item:
                        items.append(item)
                except ValueError as exc:
                    errors.append(f"第 {row_no} 行: {exc}")
    else:
        for line_no, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
            try:
                item = parse_text_line(line)
                if item:
                    item["source_rows"] = str(line_no)
                    items.append(item)
            except ValueError as exc:
                errors.append(f"第 {line_no} 行: {exc}")

    deduped: dict[str, dict] = {}
    for item in items:
        old = deduped.get(item["key"])
        if old is None:
            deduped[item["key"]] = item
            continue
        if not old.get("pwd") and item.get("pwd"):
            old["pwd"] = item["pwd"]
        if not old.get("name") and item.get("name"):
            old["name"] = item["name"]
        if not old.get("target") and item.get("target"):
            old["target"] = item["target"]
        if old.get("source_rows") and item.get("source_rows"):
            old["source_rows"] += "|" + item["source_rows"]
    return list(deduped.values()), errors
