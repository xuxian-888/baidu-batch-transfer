"""离线单元测试（不联网、不使用真实 Cookie）。

使用标准库 unittest；当环境中未安装 requests/websocket 时自动注入轻量 stub，
仅用于离线 mock 测试，绝不发起真实网络请求。
"""
from __future__ import annotations

import csv
import json
import queue
import sys
import tempfile
import threading
import types
import unittest
import zipfile
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _ensure_offline_stubs() -> None:
    """在缺少第三方依赖的离线环境中提供最小化 requests/websocket stub。"""
    if "requests" not in sys.modules:
        try:
            import requests  # noqa: F401
        except ModuleNotFoundError:
            req_mod = types.ModuleType("requests")

            class RequestException(Exception):
                pass

            class DummyCookieJar(CookieJar):
                def set(self, name, value, domain="", path="/"):
                    c = Cookie(
                        version=0, name=name, value=str(value), port=None,
                        port_specified=False, domain=domain,
                        domain_specified=bool(domain),
                        domain_initial_dot=domain.startswith("."),
                        path=path, path_specified=True, secure=False,
                        expires=None, discard=True, comment=None,
                        comment_url=None, rest={}, rfc2109=False,
                    )
                    self.set_cookie(c)

            class DummySession:
                def __init__(self):
                    self.headers = {}
                    self.cookies = DummyCookieJar()
                    self.closed = False

                def get(self, *args, **kwargs):
                    raise AssertionError("离线测试禁止真实网络 GET 请求")

                def post(self, *args, **kwargs):
                    raise AssertionError("离线测试禁止真实网络 POST 请求")

                def close(self):
                    self.closed = True

            class DummyResponse:
                def __init__(self, status_code=200, text="", url=""):
                    self.status_code = status_code
                    self.text = text
                    self.url = url

                def json(self):
                    return json.loads(self.text)

            req_mod.RequestException = RequestException
            req_mod.Session = DummySession
            req_mod.Response = DummyResponse
            req_mod.get = lambda *a, **kw: (_ for _ in ()).throw(
                AssertionError("离线测试禁止真实网络请求")
            )
            sys.modules["requests"] = req_mod

    if "websocket" not in sys.modules:
        try:
            import websocket  # noqa: F401
        except ModuleNotFoundError:
            ws_mod = types.ModuleType("websocket")
            ws_mod.create_connection = lambda *a, **kw: (_ for _ in ()).throw(
                AssertionError("离线测试禁止真实 WebSocket 连接")
            )
            sys.modules["websocket"] = ws_mod


_ensure_offline_stubs()

import batch_transfer as bt  # noqa: E402
import browser_login  # noqa: E402
import check_links  # noqa: E402
import check_links_page  # noqa: E402
import gui_link_loader as gll  # noqa: E402
import gui_state  # noqa: E402
import gui_transfer  # noqa: E402
import merge_check_results  # noqa: E402
from baidu_core import client as bc_client  # noqa: E402
from baidu_core.crawler import DirEntry, FileEntry, ScanResult, walk_share  # noqa: E402
from baidu_core.errors import BaiduAPIError, CredentialError, TaskCancelled  # noqa: E402
from baidu_core.reconcile import empty_dirs, purge_empty_dirs, reconcile  # noqa: E402
from baidu_core.transfer import TransferEngine, TransferOptions  # noqa: E402


class FakeResponse:
    def __init__(self, payload=None, status_code: int = 200, text: str | None = None, url: str = ""):
        self.status_code = status_code
        self.url = url
        if text is not None:
            self.text = text
        elif isinstance(payload, (dict, list)):
            self.text = json.dumps(payload, ensure_ascii=False)
        else:
            self.text = "" if payload is None else str(payload)

    def json(self):
        return json.loads(self.text)


def _create_minimal_xlsx(path: Path, rows: list[list[str]]) -> None:
    """用标准库 zipfile 生成最小合法 .xlsx（含 sharedStrings 和 inlineStr）。"""
    shared: list[str] = []
    shared_index: dict[str, int] = {}

    def intern(val: str) -> int:
        if val not in shared_index:
            shared_index[val] = len(shared)
            shared.append(val)
        return shared_index[val]

    def col_letter(idx: int) -> str:
        out = ""
        n = idx + 1
        while n > 0:
            n, rem = divmod(n - 1, 26)
            out = chr(65 + rem) + out
        return out

    sheet_rows = []
    for r_idx, row in enumerate(rows, 1):
        cells = []
        for c_idx, val in enumerate(row):
            ref = f"{col_letter(c_idx)}{r_idx}"
            if r_idx % 2 == 1:
                si = intern(str(val))
                cells.append(f'<c r="{ref}" t="s"><v>{si}</v></c>')
            else:
                esc = (str(val).replace("&", "&amp;")
                       .replace("<", "&lt;").replace(">", "&gt;"))
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{esc}</t></is></c>')
        sheet_rows.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    ss_items = "".join(
        f"<si><t>{s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')}</t></si>"
        for s in shared
    )
    shared_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"{ss_items}</sst>"
    )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(sheet_rows)}</sheetData></worksheet>"
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/sharedStrings.xml", shared_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)


class TestParsingAndDedup(unittest.TestCase):
    def test_example_csv_and_txt(self):
        csv_items, csv_errs = bt.read_items(ROOT / "links.example.csv")
        self.assertEqual(csv_errs, [])
        self.assertEqual(len(csv_items), 2)
        self.assertEqual(csv_items[0].key, "AbCdEfGhIjKlMnOpQrStUv")
        self.assertEqual(csv_items[0].pwd, "abcd")
        self.assertEqual(csv_items[1].key, "1XyZ_12345-67890")

        txt_items, txt_errs = bt.read_items(ROOT / "links.example.txt")
        self.assertEqual(txt_errs, [])
        self.assertEqual(len(txt_items), 3)
        self.assertEqual([i.pwd for i in txt_items], ["abcd", "efgh", "1234"])
        self.assertEqual(txt_items[2].key, "QwErTyUiOpAsDfGhJkLzX")

    def test_dedup_s_and_share_init_same_key(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "dup.csv"
            p.write_text(
                "url,pwd,name,target\n"
                "https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv,abcd,资源1,dirA\n"
                "https://pan.baidu.com/share/init?surl=AbCdEfGhIjKlMnOpQrStUv,wxyz,资源2,dirB\n",
                encoding="utf-8",
            )
            items, errs = bt.read_items(p)
            self.assertEqual(errs, [])
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].key, "AbCdEfGhIjKlMnOpQrStUv")
            self.assertEqual(items[0].pwd, "abcd")
            self.assertEqual(items[0].alt_pwds, ["wxyz"])

            g_items, g_errs = gll.load_links(p)
            self.assertEqual(g_errs, [])
            self.assertEqual(len(g_items), 1)
            self.assertEqual(g_items[0]["key"], "AbCdEfGhIjKlMnOpQrStUv")
            self.assertEqual(g_items[0]["source_rows"], "2|3")

    def test_pwd_parsing_no_false_positive(self):
        # 表格行无提取码时，不得把 4 字符的 target/name 误当成提取码
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "public.csv"
            p.write_text(
                "url,pwd,name,target\n"
                "https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv,,vscode 教程,2026\n",
                encoding="utf-8",
            )
            items, errs = bt.read_items(p)
            self.assertEqual(errs, [])
            self.assertEqual(items[0].pwd, "")

            g_items, g_errs = gll.load_links(p)
            self.assertEqual(g_errs, [])
            self.assertEqual(g_items[0]["pwd"], "")

        # TXT 末尾 4 字符提取码仍应正常解析，但 vscode 不触发 code 关键字
        item1 = bt.parse_text_line("vscode 教程 https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv ab12")
        self.assertEqual(item1.pwd, "ab12")
        item2 = bt.parse_text_line("vscode 2026 https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv")
        self.assertEqual(item2.pwd, "")

    def test_xlsx_with_header_and_headerless(self):
        with tempfile.TemporaryDirectory() as td:
            p1 = Path(td) / "with_header.xlsx"
            _create_minimal_xlsx(p1, [
                ["url", "extract_code", "name"],
                ["https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv", "abcd", "A"],
                ["https://evil.com/s/1BadDomain1234567890123", "1111", "Bad"],
                ["https://pan.baidu.com/share/init?surl=AbCdEfGhIjKlMnOpQrStUv", "abcd", "Dup"],
            ])
            items, errs = gll.load_links(p1)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["key"], "AbCdEfGhIjKlMnOpQrStUv")
            self.assertEqual(items[0]["source_rows"], "2|4")
            self.assertEqual(len(errs), 1)  # 非法域名记入 errors 而不中断导入

            p2 = Path(td) / "headerless.xlsx"
            _create_minimal_xlsx(p2, [
                ["https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv", "efgh"],
                ["https://pan.baidu.com/s/1XyZ_12345-67890", "1234"],
            ])
            items2, errs2 = gll.load_links(p2)
            self.assertEqual(errs2, [])
            self.assertEqual(len(items2), 2)
            self.assertEqual([i["pwd"] for i in items2], ["efgh", "1234"])

    def test_security_ssrf_and_path_traversal_rejected(self):
        bad_urls = [
            "https://evil.com/s/1AbCdEfGhIjKlMnOpQrStUv",
            "https://pan.baidu.com.evil.org/s/1AbCdEfGhIjKlMnOpQrStUv",
            "https://pan.baidu.com/share/init?surl=../../etc/passwd",
            "https://pan.baidu.com/share/init?surl=abc%26injected=1",
        ]
        for u in bad_urls:
            with self.assertRaises(ValueError, msg=f"batch_transfer 应拒绝: {u}"):
                bt.parse_share_url(u)
            with self.assertRaises(ValueError, msg=f"gui_link_loader 应拒绝: {u}"):
                gll.extract_surl(u)
            with self.assertRaises(ValueError, msg=f"baidu_core 应拒绝: {u}"):
                bc_client.extract_surl(u)
            with self.assertRaises(ValueError, msg=f"check_links 应拒绝: {u}"):
                check_links.extract_surl(u)
            with self.assertRaises(ValueError, msg=f"check_links_page 应拒绝: {u}"):
                check_links_page.extract_surl(u)

        self.assertEqual(bt.safe_target("../../a\\..\\b/c"), "a/b/c")
        self.assertEqual(gui_transfer.safe_target("../secret/./sub"), "secret/sub")


class TestStateAndCheckpoint(unittest.TestCase):
    def test_gui_sqlite_state(self):
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "state.db")
            conn = gui_state.connect(db)
            try:
                gui_state.upsert_items(conn, [
                    {"key": "k1", "url": "https://pan.baidu.com/s/1k1", "pwd": "abcd", "name": "n1"},
                    {"key": "k2", "url": "https://pan.baidu.com/s/1k2", "pwd": "", "name": "n2"},
                ])
                # 再次导入空 pwd 不覆盖已有 pwd
                gui_state.upsert_items(conn, [
                    {"key": "k1", "url": "https://pan.baidu.com/s/1k1", "pwd": "", "name": ""},
                ])
                self.assertEqual(gui_state.get_item(conn, "k1")["pwd"], "abcd")

                gui_state.update_item(conn, "k1", status="转存成功", files_ok=10)
                gui_state.update_item(conn, "k2", status="失败", detail="timeout")
                self.assertEqual(gui_state.counts(conn), {"转存成功": 1, "失败": 1})

                # 非法列名被拒绝
                with self.assertRaises(ValueError):
                    gui_state.update_item(conn, "k1", **{"status='x'; DROP TABLE items; --": "1"})

                reset_n = gui_state.reset_items(conn, ("失败",))
                self.assertEqual(reset_n, 1)
                self.assertEqual(gui_state.get_item(conn, "k2")["status"], "已导入")
                self.assertEqual(gui_state.clear_items(conn), 2)
            finally:
                conn.close()

    def test_cli_jsonl_and_progress(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_path = root / "state.jsonl"
            bt.append_jsonl(state_path, {"key": "k1", "status": "partial"})
            state_path.write_text(state_path.read_text(encoding="utf-8") + "{corrupt\n", encoding="utf-8")
            bt.append_jsonl(state_path, {"key": "k1", "status": "done", "files_ok": 5})
            state = bt.load_state(state_path)
            self.assertEqual(state["k1"]["status"], "done")
            self.assertEqual(state["k1"]["files_ok"], 5)

            prog = root / "progress" / "k1.json"
            bt.save_progress(prog, {3, 1, 2}, {"/a/b"})
            fsids, dirs = bt.load_progress(prog)
            self.assertEqual(fsids, {1, 2, 3})
            self.assertEqual(dirs, {"/a/b"})

            out_csv = root / "results.csv"
            bt.write_results_csv(out_csv, [bt.LinkItem(key="k1", url="https://pan.baidu.com/s/1k1")], state)
            with out_csv.open("r", encoding="utf-8-sig", newline="") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(rows[0]["status"], "done")


class TestClientEngineAndMockedNetwork(unittest.TestCase):
    def _make_client(self):
        cfg = bc_client.ClientConfig(
            cookie="BDUSS=FAKE_BDUSS_1234567890; STOKEN=FAKE_STOKEN_1234567890; BDCLND=SHOULD_SKIP",
            page_sleep=0,
        )
        return bc_client.BaiduClient(cfg)

    def test_cookie_loading_and_bdclnd_dedup(self):
        c = self._make_client()
        try:
            # 登录 Cookie 中的 BDCLND 必须被跳过
            self.assertFalse(any(ck.name == "BDCLND" for ck in c.session.cookies))
            # 模拟不同 domain 已有旧 BDCLND，set_bdclnd 应清除后只保留一个
            c.session.cookies.set("BDCLND", "old_val_12345", domain="pan.baidu.com", path="/")
            c.share_session.cookies.set("BDCLND", "old_val_12345", domain=".baidu.com", path="/")
            c.set_bdclnd("new_randsk_99999")
            sess_bdclnds = [ck for ck in c.session.cookies if ck.name == "BDCLND"]
            share_bdclnds = [ck for ck in c.share_session.cookies if ck.name == "BDCLND"]
            self.assertEqual(len(sess_bdclnds), 1)
            self.assertEqual(sess_bdclnds[0].value, "new_randsk_99999")
            self.assertEqual(len(share_bdclnds), 1)
            self.assertEqual(share_bdclnds[0].value, "new_randsk_99999")
        finally:
            c.close()

    def test_init_share_accepts_full_url_and_surl(self):
        c = self._make_client()
        seen_urls = []

        def fake_share_get(url, **headers):
            seen_urls.append(url)
            return FakeResponse(
                text='{"shareid":12345678,"uk":87654321,"bdstoken":"0123456789abcdef0123456789abcdef"}'
            )

        c._share_get = fake_share_get
        try:
            info = c.init_share("https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv")
            self.assertEqual(info.shareid, "12345678")
            self.assertEqual(info.surl_param, "AbCdEfGhIjKlMnOpQrStUv")
            self.assertTrue(seen_urls[0].endswith("?surl=AbCdEfGhIjKlMnOpQrStUv"))
        finally:
            c.close()

    def test_redact_exception_in_transfer_batch(self):
        c = self._make_client()
        c.user_bdstoken = "abcdef0123456789abcdef0123456789"
        c.set_bdclnd("SECRET_SEKEY_XYZ987654")
        info = bc_client.ShareInfo("1", "2", c.user_bdstoken, "AbCd")

        def boom(url, data=None, **headers):
            raise RuntimeError(f"Connection error for url: {url}")

        c._post = boom
        try:
            outcome = c.transfer_batch(info, [101], "/dest")
            self.assertFalse(outcome.ok)
            self.assertNotIn("abcdef0123456789abcdef0123456789", outcome.msg)
            self.assertNotIn("SECRET_SEKEY_XYZ987654", outcome.msg)
            self.assertIn("***", outcome.msg)
        finally:
            c.close()

    def test_errno_classification_and_transfer_engine(self):
        c = self._make_client()
        info = bc_client.ShareInfo("1", "2", "0123456789abcdef0123456789abcdef", "AbCd")

        # 1) errno=12 不算成功；errno=4+"文件已转存" 算成功；errno=2+"文件已存在" 算 already_exists
        responses = [
            FakeResponse({"errno": 12, "show_msg": "批量处理错误"}),
            FakeResponse({"errno": 4, "show_msg": "文件已转存"}),
            FakeResponse({"errno": 2, "show_msg": "文件已存在"}),
            FakeResponse({"errno": 0}),
        ]
        c._post = lambda *a, **kw: responses.pop(0)
        try:
            o12 = c.transfer_batch(info, [1], "/d")
            self.assertFalse(o12.ok)
            self.assertEqual(o12.errno, 12)

            o4 = c.transfer_batch(info, [1], "/d")
            self.assertTrue(o4.ok)

            o2 = c.transfer_batch(info, [1], "/d")
            self.assertFalse(o2.ok)
            self.assertTrue(o2.already_exists)

            o0 = c.transfer_batch(info, [1], "/d")
            self.assertTrue(o0.ok)
        finally:
            c.close()

    def test_transfer_engine_no_retry_on_fatal_errno_and_resume(self):
        c = self._make_client()
        info = bc_client.ShareInfo("1", "2", "0123456789abcdef0123456789abcdef", "AbCd")
        c.dir_exists = lambda path: True
        c.mkdir = lambda path, bt: (True, "ok")

        # 永久失效 errno=105 不应重试
        calls = []
        c.transfer_batch = lambda *a, **kw: (
            calls.append(a) or bc_client.TransferOutcome(False, 105, "分享不存在")
        )
        engine = TransferEngine(
            c, info, TransferOptions(save_root="/t", batch_sleep=0, mkdir_sleep=0, max_retry=4)
        )
        files = [FileEntry(fs_id=1, rel="a.txt", name="a.txt", parent="", size=10, full_path="/a.txt")]
        stats = engine.run(files, set(), set())
        self.assertEqual(len(calls), 1)
        self.assertEqual(stats.files_failed, 1)

        # 断点续传：跳过已在 done 中的 fs_id=1，只转存 fs_id=2
        flushed = []
        calls.clear()
        c.transfer_batch = lambda _i, fsids, _d, _o: (
            calls.append(list(fsids)) or bc_client.TransferOutcome(True, 0, "")
        )
        done = {1}
        engine2 = TransferEngine(
            c, info, TransferOptions(save_root="/t", batch_sleep=0, mkdir_sleep=0),
            on_flush=lambda d, dirs: flushed.append(set(d)),
        )
        files2 = [
            FileEntry(fs_id=1, rel="a.txt", name="a.txt", parent="", size=10, full_path="/a.txt"),
            FileEntry(fs_id=2, rel="b.txt", name="b.txt", parent="", size=20, full_path="/b.txt"),
        ]
        stats2 = engine2.run(files2, done, set())
        self.assertEqual(calls, [[2]])
        self.assertEqual(stats2.files_ok, 1)
        self.assertEqual(done, {1, 2})
        self.assertEqual(flushed, [{1, 2}])
        c.close()

    def test_walk_share_and_reconcile(self):
        c = self._make_client()
        info = bc_client.ShareInfo("1", "2", "0123456789abcdef0123456789abcdef", "AbCd")

        def fake_list_dir(_info, path, is_root):
            if is_root:
                return [
                    {"fs_id": 10, "isdir": 1, "path": "/root/sub", "server_filename": "sub"},
                    {"fs_id": 11, "isdir": 1, "path": "/root/empty", "server_filename": "empty"},
                    {"fs_id": 12, "isdir": 0, "path": "/root/../escape.txt", "server_filename": "escape.txt", "size": 5},
                    {"fs_id": None, "isdir": 0, "path": "/root/bad", "server_filename": "bad"},
                ]
            if path == "/root/sub":
                return [
                    {"fs_id": 20, "isdir": 0, "path": "/root/sub/f.txt", "server_filename": "f.txt", "size": 100},
                ]
            return []

        c.list_dir = fake_list_dir
        scan = walk_share(c, info, dir_sleep=0)
        self.assertEqual(scan.share_root, "/root")
        self.assertEqual(empty_dirs(scan), {"empty"})
        # 确认 .. 已被清理
        rels = {f.rel for f in scan.files}
        self.assertNotIn("../escape.txt", rels)
        self.assertIn("sub/f.txt", rels)

        # 对账 + 空目录清理
        c.list_own_recursive = lambda root, on_progress=None: ({"sub"}, {"sub/f.txt", "escape.txt"})
        rec = reconcile(c, scan, "/dest")
        self.assertTrue(rec.consistent)
        self.assertEqual(rec.missing_dirs, [])

        deleted_paths = []
        c.list_own = lambda path: (
            [{"isdir": 1, "server_filename": "inner"}] if path == "/dest/stray_empty"
            else ([{"isdir": 0, "server_filename": "keep.txt"}] if path == "/dest/stray_nonempty" else [])
        )
        c.delete = lambda paths, bt: deleted_paths.extend(paths) or []
        deleted, skipped = purge_empty_dirs(c, ["/dest/stray_empty", "/dest/stray_nonempty"], "bt")
        self.assertEqual(deleted, ["/dest/stray_empty"])
        self.assertEqual(len(skipped), 1)
        self.assertEqual(deleted_paths, ["/dest/stray_empty"])
        c.close()


class TestGuiTransferAndHelpers(unittest.TestCase):
    def test_gui_worker_emits_finished_on_error_and_updates_db_before_emit(self):
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "gui_state.db")
            conn = gui_state.connect(db)
            gui_state.upsert_items(conn, [
                {"key": "bad_pwd", "url": "https://pan.baidu.com/s/1bad_pwd", "pwd": "123"},
                {"key": "../evil", "url": "https://pan.baidu.com/s/1evil", "pwd": ""},
                {"key": "AbCdEfGhIjKlMnOpQrStUv", "url": "https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv", "pwd": "abcd"},
            ])
            conn.close()

            q: queue.Queue = queue.Queue()
            worker = gui_transfer.TransferWorker(
                cookie="BDUSS=FAKE_1234567890",
                db_path=db,
                base_dir="/",  # 应安全回退为 /批量转存
                root_batch_size=500,
                page_sleep=0,
                batch_sleep=0,
                event_queue=q,
            )
            self.assertEqual(worker.base_dir, "/批量转存")
            self.assertEqual(worker.root_for_index(1), "/批量转存")
            self.assertEqual(worker.root_for_index(501), "/批量转存2")

            class MockClient:
                def __init__(self, cfg):
                    self.user_bdstoken = ""

                def get_user_bdstoken(self, refresh=False):
                    return "0123456789abcdef0123456789abcdef"

                def init_share(self, key):
                    return bc_client.ShareInfo("1", "2", "0123456789abcdef0123456789abcdef", key)

                def ensure_session(self, info, pwd):
                    raise CredentialError("触发风控 (errno=-62)")

                def close(self):
                    pass

            with mock.patch.object(gui_transfer, "BaiduClient", MockClient):
                worker.run()

            events = []
            while not q.empty():
                events.append(q.get_nowait())
            etypes = [e["type"] for e in events]
            self.assertIn("started", etypes)
            self.assertIn("ip_blocked", etypes)
            self.assertEqual(etypes[-1], "finished")
            prog_events = [e for e in events if e["type"] == "progress"]
            self.assertEqual(prog_events[0]["index"], 1)

            conn2 = gui_state.connect(db)
            try:
                self.assertEqual(gui_state.get_item(conn2, "bad_pwd")["status"], "提取码不完整")
                self.assertEqual(gui_state.get_item(conn2, "../evil")["status"], "失败")
                self.assertEqual(gui_state.get_item(conn2, "AbCdEfGhIjKlMnOpQrStUv")["status"], "IP被屏蔽")
            finally:
                conn2.close()

    def test_open_share_client_passes_key_not_full_url(self):
        called_with = []

        class FakeClient:
            def init_share(self, surl):
                called_with.append(surl)
                return bc_client.ShareInfo("1", "2", "bt", surl)

            def ensure_session(self, info, pwd):
                return False

            def close(self):
                pass

        item = bt.LinkItem(
            key="AbCdEfGhIjKlMnOpQrStUv",
            url="https://pan.baidu.com/s/1AbCdEfGhIjKlMnOpQrStUv",
            pwd="abcd",
        )
        with mock.patch.object(bt, "build_client", return_value=FakeClient()):
            client, info = bt.open_share_client("BDUSS=FAKE", 0, item)
            client.close()
        self.assertEqual(called_with, ["AbCdEfGhIjKlMnOpQrStUv"])
        self.assertEqual(info.surl_param, "AbCdEfGhIjKlMnOpQrStUv")

    def test_browser_login_domain_and_cookie_filtering(self):
        self.assertTrue(browser_login._is_baidu_domain("pan.baidu.com"))
        self.assertTrue(browser_login._is_baidu_domain(".baidu.com"))
        self.assertFalse(browser_login._is_baidu_domain("evil-baidu.com"))
        self.assertFalse(browser_login._is_baidu_domain("baidu.com.evil.org"))

        cookie_str = browser_login.cookies_to_string([
            {"domain": ".baidu.com", "name": "BDUSS", "value": "val_root"},
            {"domain": "pan.baidu.com", "name": "STOKEN", "value": "st_pan"},
            {"domain": ".baidu.com", "name": "STOKEN", "value": "st_root"},
            {"domain": ".pan.baidu.com", "name": "BDCLND", "value": "must_skip"},
            {"domain": "evil-baidu.com", "name": "EVIL", "value": "x"},
        ])
        self.assertIn("BDUSS=val_root", cookie_str)
        self.assertIn("STOKEN=st_pan", cookie_str)
        self.assertNotIn("BDCLND", cookie_str)
        self.assertNotIn("EVIL", cookie_str)

    def test_check_links_and_merge_results(self):
        self.assertEqual(check_links.classify(0), "valid")
        self.assertEqual(check_links.classify(105), "invalid")
        self.assertEqual(check_links.classify(-9), "wrong_pwd")
        self.assertEqual(check_links.classify(-12), "need_pwd")
        self.assertEqual(check_links.classify(-62), "risk")
        self.assertEqual(check_links.classify(9999), "other")

        self.assertEqual(check_links_page.classify(FakeResponse(status_code=404)), ("invalid", "http_404"))
        self.assertEqual(check_links_page.classify(FakeResponse(text="安全验证")), ("risk", "security_check"))
        self.assertEqual(check_links_page.classify(FakeResponse(text="请输入提取码")), ("valid_need_pwd", "password_required"))

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "clean.csv").write_text(
                "url,pwd_source,source_rows\n"
                "https://pan.baidu.com/s/1AAAAAAAAAAAAAAAAAAAAAA,url,2\n"
                "https://pan.baidu.com/s/1BBBBBBBBBBBBBBBBBBBBBB,url,3\n"
                "https://pan.baidu.com/s/1CCCCCCCCCCCCCCCCCCCCCC,url,4\n",
                encoding="utf-8",
            )
            (d / "verify.csv").write_text(
                "key,status,errno,checked_at\n"
                "AAAAAAAAAAAAAAAAAAAAAA,valid,0,2026-01-01\n",
                encoding="utf-8",
            )
            (d / "page.csv").write_text(
                "key,status,reason,checked_at\n"
                "BBBBBBBBBBBBBBBBBBBBBB,risk,security_check,2026-01-01\n"
                "CCCCCCCCCCCCCCCCCCCCCC,valid_need_pwd,password_required,2026-01-01\n",
                encoding="utf-8",
            )
            summary = merge_check_results.merge_results(
                d / "clean.csv", d / "verify.csv", d / "page.csv", d / "out"
            )
            self.assertEqual(summary["total"], 3)
            # page 的 risk 必须归为 unknown，而不是 valid_unverified
            self.assertEqual(summary["counts"].get("unknown"), 1)
            self.assertEqual(summary["counts"].get("valid"), 1)
            self.assertEqual(summary["counts"].get("valid_unverified"), 1)
            report = (d / "out" / "check_report.md").read_text(encoding="utf-8")
            self.assertNotIn("19,336", report)
            self.assertIn("3 条完整检测结果", report)


if __name__ == "__main__":
    unittest.main()
