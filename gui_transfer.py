"""GUI 后台转存线程。"""
from __future__ import annotations

import json
import os
import posixpath
import re
import threading
import time
from pathlib import Path
from queue import Queue

from baidu_core.client import BaiduClient, ClientConfig
from baidu_core.crawler import walk_share
from baidu_core.errors import BaiduAPIError, BaiduTransferError, CredentialError, TaskCancelled
from baidu_core.transfer import TransferEngine, TransferOptions

import gui_state

TERMINAL = gui_state.TERMINAL
VALID_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
IP_BLOCK_WORDS = (
    "风控", "验证码", "访问次数过多", "请求过于频繁", "操作过于频繁",
    "errno=-62", "HTTP 403", "HTTP 429", "hitrisk",
)
INVALID_WORDS = (
    "失效", "过期", "不存在", "已删除", "已被取消",
    "分享页解析失败", "未能从页面提取 shareid/uk",
    "errno=-7", "errno=-21", "errno=105", "errno=110", "errno=115",
    "敏感违规", "禁止分享", "分享文件不存在或已失效",
)
LINK_INVALID_PHRASES = (
    "分享链接已失效", "分享已过期", "链接不存在",
    "分享页解析失败", "分享的文件已经被取消", "文件不存在或已删除",
    "敏感违规", "禁止分享", "分享文件不存在或已失效",
    "分享链接无效或已过期", "分享不存在或已失效",
)


def is_ip_block(text: str) -> bool:
    return any(word in text for word in IP_BLOCK_WORDS)


def safe_component(text: str, fallback: str) -> str:
    text = re.sub(r'[<>|*?":\\]+', "_", (text or "").strip())
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text[:120] or fallback


def safe_target(path: str) -> str:
    value = (path or "").replace("\\", "/").strip()
    parts = []
    for part in value.split("/"):
        part = part.strip()
        if not part or part in (".", ".."):
            continue
        parts.append(safe_component(part, "未命名"))
    return "/".join(parts[:20])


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
        "updated_at": gui_state.now_iso(),
    }, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


class TransferWorker(threading.Thread):
    def __init__(
        self,
        cookie: str,
        db_path: str,
        base_dir: str = "/批量转存",
        batch_size: int = 480,
        root_batch_size: int = 500,
        page_sleep: float = 0.2,
        batch_sleep: float = 1.2,
        stop_event: threading.Event | None = None,
        skip_event: threading.Event | None = None,
        event_queue: Queue | None = None,
    ):
        super().__init__(daemon=True)
        self.cookie = cookie
        self.db_path = db_path
        cleaned_base = "/" + (base_dir or "").strip("/")
        self.base_dir = cleaned_base if cleaned_base != "/" else "/批量转存"
        self.batch_size = max(1, min(int(batch_size), 2000))
        self.root_batch_size = max(1, int(root_batch_size))
        self.page_sleep = page_sleep
        self.batch_sleep = batch_sleep
        self.stop_event = stop_event or threading.Event()
        self.skip_event = skip_event or threading.Event()
        self.event_queue = event_queue or Queue()
        self.user_bdstoken = ""
        self.token_refresh_seconds = 1800

    def emit(self, **event) -> None:
        self.event_queue.put(event)

    def root_for_index(self, input_index: int) -> str:
        """第 1-500 条用 /批量转存，501-1000 用 /批量转存2，以此类推。"""
        root_no = (max(1, input_index) - 1) // self.root_batch_size + 1
        return self.base_dir if root_no == 1 else f"{self.base_dir}{root_no}"

    def trigger_abnormal_stop(self, key: str, message: str) -> None:
        self.stop_event.set()
        self.emit(type="abnormal_stop", key=key, message=message[:300])

    def refresh_bdstoken(self) -> None:
        """长时间运行时 bdstoken 会失效，定期换一个新的。"""
        probe = BaiduClient(ClientConfig(cookie=self.cookie, page_sleep=self.page_sleep))
        try:
            for _ in range(2):
                token = probe.get_user_bdstoken()
                if token:
                    self.user_bdstoken = token
                    return
                time.sleep(1)
        finally:
            probe.close()

    def run(self) -> None:
        conn = gui_state.connect(self.db_path)
        try:
            progress_dir = Path(self.db_path).with_suffix("").parent / "progress"
            progress_dir.mkdir(parents=True, exist_ok=True)
            all_rows = gui_state.load_items(conn)
            rows = [r for r in all_rows if r["status"] not in TERMINAL]
            total = len(rows)
            probe = BaiduClient(ClientConfig(cookie=self.cookie, page_sleep=self.page_sleep))
            try:
                for _ in range(3):
                    self.user_bdstoken = probe.get_user_bdstoken()
                    if self.user_bdstoken:
                        break
                    time.sleep(2)
            finally:
                probe.close()
            if not self.user_bdstoken:
                self.emit(type="fatal", message="无法获取登录用户的 bdstoken，登录态可能已失效，请重新登录")
                return
            self.emit(type="started", total=total)
            processed = 0
            last_token_refresh = time.time()
            for input_index, row in enumerate(all_rows, 1):
                if row["status"] in TERMINAL:
                    continue
                if self.stop_event.is_set():
                    break
                if time.time() - last_token_refresh > self.token_refresh_seconds:
                    self.refresh_bdstoken()
                    last_token_refresh = time.time()
                processed += 1
                key = row["key"]
                root = self.root_for_index(input_index)
                self.emit(type="progress", index=processed, total=total,
                          key=key, root=root)
                self._process(conn, row, progress_dir, root)
                self.skip_event.clear()
        except Exception as exc:  # noqa: BLE001
            self.emit(type="fatal", message=f"后台转存线程异常: {exc}")
        finally:
            try:
                summary_counts = gui_state.counts(conn)
            except Exception:  # noqa: BLE001
                summary_counts = {}
            self.emit(type="finished", counts=summary_counts)
            conn.close()

    def _process(self, conn, row: dict, progress_dir: Path,
                 root_base: str | None = None) -> None:
        key = row["key"]
        url = row["url"]
        pwd = row.get("pwd") or ""
        if not VALID_KEY_RE.fullmatch(key or ""):
            detail = f"非法分享 Key: {key!r}"
            gui_state.update_item(conn, key, status="失败", detail=detail[:250])
            self.emit(type="item", key=key, status="失败", detail=detail[:250])
            return
        dest_tail = safe_target(row.get("target") or "") or key
        dest = f"{root_base or self.base_dir}/{dest_tail}"
        progress_path = progress_dir / f"{key}.json"
        done, done_dirs = load_progress(progress_path)
        ip_blocked = {"value": False}
        client: BaiduClient | None = None
        if self.skip_event.is_set():
            gui_state.update_item(conn, key, status="已跳过", detail="用户跳过")
            self.emit(type="item", key=key, status="已跳过", detail="用户跳过")
            return
        if pwd and not re.fullmatch(r"[A-Za-z0-9]{4}", pwd):
            detail = f"提取码不完整: {pwd!r}"
            gui_state.update_item(conn, key, status="提取码不完整", detail=detail)
            self.emit(type="item", key=key, status="提取码不完整", detail=detail)
            return
        try:
            gui_state.update_item(conn, key, status="检测中", detail="解析分享链接", dest=dest)
            self.emit(type="item", key=key, status="检测中", detail="解析分享链接")
            client = BaiduClient(ClientConfig(cookie=self.cookie, page_sleep=self.page_sleep))
            if self.user_bdstoken:
                client.user_bdstoken = self.user_bdstoken
            info = client.init_share(key)
            if self.stop_event.is_set():
                raise TaskCancelled("用户停止")
            if self.skip_event.is_set():
                gui_state.update_item(conn, key, status="已跳过", detail="用户跳过")
                self.emit(type="item", key=key, status="已跳过", detail="用户跳过")
                return
            client.ensure_session(info, pwd)
            if self.stop_event.is_set():
                raise TaskCancelled("用户停止")
            if self.skip_event.is_set():
                gui_state.update_item(conn, key, status="已跳过", detail="用户跳过")
                self.emit(type="item", key=key, status="已跳过", detail="用户跳过")
                return
            gui_state.update_item(conn, key, status="检测中", detail="扫描目录")
            self.emit(type="item", key=key, status="检测中", detail="扫描目录")
            scan = walk_share(
                client, info, dir_sleep=self.page_sleep,
                should_stop=lambda: self.stop_event.is_set() or self.skip_event.is_set(),
            )
            if self.stop_event.is_set():
                raise TaskCancelled("用户停止")
            if self.skip_event.is_set():
                gui_state.update_item(conn, key, status="已跳过", detail="用户跳过")
                self.emit(type="item", key=key, status="已跳过", detail="用户跳过")
                return
            if not scan.files:
                gui_state.update_item(conn, key, status="空分享", detail="没有文件")
                self.emit(type="item", key=key, status="空分享", detail="没有文件")
                return
            remaining = [f for f in scan.files if f.fs_id not in done]
            if not remaining:
                gui_state.update_item(
                    conn, key, status="转存成功", detail="断点已完成",
                    files_ok=len(scan.files), files_exists=0, files_failed=0,
                )
                self.emit(type="item", key=key, status="转存成功", detail="断点已完成")
                if progress_path.exists():
                    progress_path.unlink()
                return

            gui_state.update_item(
                conn, key, status="转存中",
                detail=f"文件 {len(scan.files)} / 待续传 {len(remaining)}",
            )
            self.emit(type="item", key=key, status="转存中", detail=f"文件 {len(scan.files)}")

            last_error = {"value": ""}

            def on_event(event: dict) -> None:
                text = str(event.get("msg") or event.get("error") or "")
                if text and (event.get("level") == "error" or event.get("error")):
                    last_error["value"] = text[:250]
                if is_ip_block(text):
                    ip_blocked["value"] = True
                    self.stop_event.set()

            def on_flush(fsids: set[int], dirs: set[str]) -> None:
                save_progress(progress_path, fsids, dirs)

            engine = TransferEngine(
                client, info,
                TransferOptions(
                    save_root=dest,
                    batch_size=self.batch_size,
                    ondup="fail",
                    batch_sleep=self.batch_sleep,
                    mkdir_sleep=0.2,
                    max_retry=4,
                ),
                on_event=on_event,
                should_stop=lambda: self.stop_event.is_set() or self.skip_event.is_set(),
                on_flush=on_flush,
            )
            stats = engine.run(scan.files, done, done_dirs)
            missing = [f for f in scan.files if f.fs_id not in done]
            if ip_blocked["value"]:
                gui_state.update_item(
                    conn, key, status="IP被屏蔽", detail="转存批次触发风控",
                    files_ok=stats.files_ok, files_exists=stats.files_exists,
                    files_failed=stats.files_failed,
                )
                self.emit(type="item", key=key, status="IP被屏蔽", detail="转存批次触发风控")
                self.emit(type="ip_blocked", key=key)
                return
            invalid_link_error = any(
                phrase in last_error["value"] for phrase in LINK_INVALID_PHRASES)
            if (stats.files_ok == 0 and stats.files_exists == 0
                    and invalid_link_error):
                detail = last_error["value"][:250] or "分享链接已失效"
                gui_state.update_item(conn, key, status="链接失效", detail=detail)
                self.emit(type="item", key=key, status="链接失效", detail=detail)
                return
            if not missing and stats.files_failed == 0:
                gui_state.update_item(
                    conn, key, status="转存成功", detail="",
                    files_ok=stats.files_ok, files_exists=stats.files_exists,
                    files_failed=0,
                )
                self.emit(type="item", key=key, status="转存成功", detail="",
                          files_ok=stats.files_ok)
                if progress_path.exists():
                    progress_path.unlink()
            else:
                detail = f"成功 {stats.files_ok} / 已存在 {stats.files_exists} / 未完成 {len(missing)}"
                if last_error["value"]:
                    detail += f" | {last_error['value']}"
                gui_state.update_item(
                    conn, key, status="部分成功", detail=detail,
                    files_ok=stats.files_ok, files_exists=stats.files_exists,
                    files_failed=stats.files_failed,
                )
                self.emit(type="item", key=key, status="部分成功", detail=detail)
                self.trigger_abnormal_stop(key, detail)
        except TaskCancelled:
            if ip_blocked["value"]:
                gui_state.update_item(conn, key, status="IP被屏蔽", detail="转存触发风控")
                self.emit(type="item", key=key, status="IP被屏蔽", detail="转存触发风控")
                self.emit(type="ip_blocked", key=key)
            elif self.skip_event.is_set():
                gui_state.update_item(conn, key, status="已跳过", detail="用户跳过")
                self.emit(type="item", key=key, status="已跳过", detail="用户跳过")
            else:
                gui_state.update_item(conn, key, status="已停止", detail="用户停止")
                self.emit(type="item", key=key, status="已停止", detail="用户停止")
        except CredentialError as exc:
            text = str(exc)
            if is_ip_block(text):
                status, detail = "IP被屏蔽", "验证接口触发风控"
                self.stop_event.set()
                self.emit(type="ip_blocked", key=key)
            elif "提取码" in text or "errno=-9" in text or "errno=-12" in text:
                status, detail = "密码错误", text
            elif "登录态" in text:
                status, detail = "登录失效", text
                self.stop_event.set()
            elif any(word in text for word in INVALID_WORDS):
                status, detail = "链接失效", text
            else:
                status, detail = "失败", text
            gui_state.update_item(conn, key, status=status, detail=detail[:250])
            self.emit(type="item", key=key, status=status, detail=detail[:250],
                      ip_blocked=status == "IP被屏蔽")
            if status in ("失败", "登录失效"):
                self.trigger_abnormal_stop(key, detail)
        except BaiduAPIError as exc:
            text = str(exc)
            if is_ip_block(text):
                status, detail = "IP被屏蔽", text
                self.stop_event.set()
                self.emit(type="ip_blocked", key=key)
            elif "提取码" in text or "errno=-12" in text or "errno=-9" in text:
                status, detail = "密码错误", text
            elif "登录态" in text:
                status, detail = "登录失效", text
                self.stop_event.set()
            elif any(word in text for word in INVALID_WORDS):
                status, detail = "链接失效", text
            else:
                status, detail = "失败", text
            gui_state.update_item(conn, key, status=status, detail=detail[:250])
            self.emit(type="item", key=key, status=status, detail=detail[:250],
                      ip_blocked=status == "IP被屏蔽")
            if status == "失败":
                self.trigger_abnormal_stop(key, detail)
        except BaiduTransferError as exc:
            text = str(exc)
            gui_state.update_item(conn, key, status="失败", detail=text[:250])
            self.emit(type="item", key=key, status="失败", detail=text[:250])
            self.trigger_abnormal_stop(key, text)
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            if is_ip_block(text):
                status, detail = "IP被屏蔽", text
                self.stop_event.set()
                self.emit(type="ip_blocked", key=key)
            else:
                status, detail = "失败", text
            gui_state.update_item(conn, key, status=status, detail=detail[:250])
            self.emit(type="item", key=key, status=status, detail=detail[:250],
                      ip_blocked=status == "IP被屏蔽")
            if status == "失败":
                self.trigger_abnormal_stop(key, detail)
        finally:
            if client is not None:
                client.close()
