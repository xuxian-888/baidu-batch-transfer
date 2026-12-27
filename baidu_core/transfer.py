"""批量转存引擎。

两条硬约束决定了这里的分组策略：

1. **单次转存有文件数上限**（非会员 500 / 会员 2000），所以必须分批。
2. **``share/transfer`` 的 ``path`` 是单值**，一批文件只能落到同一个目标目录，
   因此不能把所有文件混在一起切批——必须先按源目录分组，组内再分批。

断点续传依赖于调用方传入已完成 fs_id 集合；每批结束后通过 ``on_event`` 回传，
由上层负责落盘。
"""

from __future__ import annotations

import logging
import posixpath
import time
from dataclasses import dataclass

from .client import (TRANSFER_FATAL_ERRNO, TRANSFER_RETRY_ERRNO, BaiduClient,
                     ShareInfo, TransferOutcome)
from .crawler import FileEntry
from .errors import TaskCancelled

logger = logging.getLogger(__name__)

LINK_INVALID_PHRASES = (
    "分享链接已失效", "分享链接无效或已过期", "分享已过期", "链接不存在",
    "分享不存在", "分享页解析失败", "分享的文件已经被取消",
    "文件不存在或已删除", "分享文件不存在或已失效", "敏感违规", "禁止分享",
)


@dataclass
class TransferOptions:
    save_root: str = "/我的资源"
    batch_size: int = 480        # 非会员单次上限 500，留 20 余量
    ondup: str = "fail"          # fail 保证重跑不产生副本
    batch_sleep: float = 1.5
    mkdir_sleep: float = 0.25
    max_retry: int = 4
    limit_dirs: int = 0          # 只处理前 N 个目录（试跑）


@dataclass
class TransferStats:
    total_dirs: int = 0
    total_files: int = 0
    total_batches: int = 0
    batches_done: int = 0
    files_ok: int = 0
    files_failed: int = 0
    # 内容本账号已有、百度拒绝重复保存的数量。
    # 不算成功（文件没到目标目录），也不算失败（内容确实已在网盘里）。
    files_exists: int = 0
    dirs_created: int = 0
    dirs_failed: int = 0
    retries: int = 0

    def to_dict(self) -> dict:
        return dict(self.__dict__)


class TransferEngine:
    def __init__(self, client: BaiduClient, info: ShareInfo,
                 options: TransferOptions, on_event=None, should_stop=None,
                 on_flush=None):
        self.client = client
        self.info = info
        self.options = options
        self.on_event = on_event or (lambda e: None)
        self.should_stop = should_stop or (lambda: False)
        # 每批成功后回调，用于把进度落盘（断点续传的关键）
        self.on_flush = on_flush
        self.stats = TransferStats()
        self._created_dirs: set[str] = set()
        self._sleep = options.batch_sleep
        self._exists_batches = 0
        self.last_dir_error = ""

    # ---------- 内部工具 ----------
    def _emit(self, event: dict) -> None:
        try:
            self.on_event(event)
        except Exception:  # noqa: BLE001 回调异常不应中断转存
            logger.exception("事件回调异常")

    def _log(self, msg: str, level: str = "info") -> None:
        self._emit({"type": "log", "level": level, "msg": msg})

    def _check_stop(self) -> None:
        if self.should_stop():
            raise TaskCancelled("任务已取消")

    def _sleep_interruptible(self, seconds: float) -> None:
        if seconds <= 0:
            return
        deadline = time.monotonic() + seconds
        while True:
            self._check_stop()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 0.5))

    def _backoff(self, attempt: int, errno: int | None) -> None:
        wait = min(2 ** attempt, 30)
        if errno in TRANSFER_RETRY_ERRNO:
            wait = max(wait, 10)
            self._sleep = min(self._sleep * 1.5, 20)   # 自适应降速
        self.stats.retries += 1
        self._log(f"第 {attempt} 次失败，{wait:.0f}s 后重试", "warn")
        self._sleep_interruptible(wait)

    def _relax(self) -> None:
        """连续成功后缓慢恢复速度。"""
        self._sleep = max(self.options.batch_sleep, self._sleep * 0.9)

    def _flush(self, done: set[int], dirs: set[str]) -> None:
        if not self.on_flush:
            return
        try:
            self.on_flush(done, dirs)
        except Exception:  # noqa: BLE001 落盘失败不应中断转存
            logger.exception("进度落盘失败")

    # ---------- 目录 ----------
    def ensure_dir(self, path: str) -> bool:
        parts = [p for p in path.strip("/").split("/") if p]
        cur = ""
        for part in parts:
            cur = f"{cur}/{part}"
            if cur in self._created_dirs:
                continue
            ok, why = self.client.mkdir(cur, self.info.bdstoken)
            if ok:
                self._created_dirs.add(cur)
                self.stats.dirs_created += 1
                self._log(f"建目录 {cur}")
            else:
                self.stats.dirs_failed += 1
                self.last_dir_error = f"{cur}: {why}"
                self._log(f"建目录失败 {cur}：{why}", "error")
                return False
            time.sleep(self.options.mkdir_sleep)
        return True

    # ---------- 主流程 ----------
    def run(self, files: list[FileEntry], done_fsids: set[int] | None = None,
            done_dirs: set[str] | None = None) -> TransferStats:
        # 注意：这里必须复用调用方传入的集合，不能 set(...) 拷贝——
        # 引擎会把新完成的 fsid 写回这个集合，调用方据此落盘。拷贝会导致
        # 转存结束后的最终落盘用原始空集合覆盖掉真实进度。
        done = done_fsids if done_fsids is not None else set()
        created = done_dirs if done_dirs is not None else set()
        self._created_dirs.update(created)

        groups: dict[str, list[FileEntry]] = {}
        for f in files:
            groups.setdefault(f.parent, []).append(f)
        ordered = sorted(groups.items(), key=lambda kv: kv[0] or "")
        if self.options.limit_dirs:
            ordered = ordered[:self.options.limit_dirs]

        todo_groups = []
        for parent, items in ordered:
            rest = [f for f in items if f.fs_id not in done]
            if rest:
                todo_groups.append((parent, rest))

        self.stats.total_dirs = len(todo_groups)
        self.stats.total_files = sum(len(v) for _, v in todo_groups)
        self.stats.total_batches = sum(
            (len(v) + self.options.batch_size - 1) // self.options.batch_size
            for _, v in todo_groups)

        self._log(f"待处理 {self.stats.total_dirs} 个目录 / "
                  f"{self.stats.total_files} 个文件 / "
                  f"预计 {self.stats.total_batches} 批")

        if not self.client.dir_exists(self.options.save_root):
            self._log(f"目标根目录不存在，尝试创建：{self.options.save_root}")
            if not self.ensure_dir(self.options.save_root):
                self._log(
                    f"目标根目录创建失败，终止：{self.last_dir_error}", "error")
                self.stats.files_failed += self.stats.total_files
                return self.stats
        else:
            self._created_dirs.add(self.options.save_root)

        for gi, (parent, items) in enumerate(todo_groups, 1):
            self._check_stop()
            dest = (posixpath.join(self.options.save_root, parent)
                    if parent else self.options.save_root)

            self._emit({"type": "dir_start", "index": gi,
                        "total": len(todo_groups), "path": dest,
                        "files": len(items)})

            if parent and dest not in created:
                if not self.ensure_dir(dest):
                    self._log(f"目录不可用，跳过整组：{dest}：{self.last_dir_error}", "error")
                    self.stats.files_failed += len(items)
                    self._emit({"type": "dir_failed", "path": dest,
                                "error": f"建目录失败: {self.last_dir_error}"})
                    continue
                created.add(dest)

            self._transfer_group(dest, items, done, created)

            self._emit({"type": "dir_done", "index": gi,
                        "total": len(todo_groups), "path": dest,
                        "stats": self.stats.to_dict()})

        return self.stats

    def _transfer_group(self, dest: str, items: list[FileEntry],
                        done: set[int], created: set[str]) -> None:
        batch_size = self.options.batch_size
        total_batches = (len(items) + batch_size - 1) // batch_size

        for bi in range(0, len(items), batch_size):
            self._check_stop()
            chunk = items[bi:bi + batch_size]
            fsids = [f.fs_id for f in chunk]
            seq = bi // batch_size + 1

            outcome: TransferOutcome | None = None
            for attempt in range(1, self.options.max_retry + 1):
                self._check_stop()
                outcome = self.client.transfer_batch(
                    self.info, fsids, dest, self.options.ondup)
                if outcome.ok:
                    break
                # 内容本账号已有：重试多少次结果都一样，直接跳出，
                # 否则每个批次都要白等 max_retry 次退避（470 批 × 40s ≈ 5 小时）。
                if outcome.already_exists:
                    break
                if outcome.errno in TRANSFER_FATAL_ERRNO:
                    break
                if any(phrase in outcome.desc for phrase in LINK_INVALID_PHRASES):
                    break
                self._log(f"批次 {seq}/{total_batches} "
                          f"{outcome.desc}", "warn")
                if attempt < self.options.max_retry:
                    self._backoff(attempt, outcome.errno)

            self.stats.batches_done += 1
            exists = bool(outcome and outcome.already_exists)

            if exists:
                # 内容已在网盘里：记为「已存在」，同时当作已处理，
                # 这样断点续传不会反复重试注定失败的文件。
                self.stats.files_exists += len(chunk)
                done.update(f.fs_id for f in chunk)
                self._exists_batches += 1
                if self._exists_batches == 1:
                    self._log("这些内容本账号网盘中已经有了，百度按内容（MD5）去重，"
                              "拒绝重复保存 —— 与 ondup 设置无关，重试也不会成功", "warn")
                    self._log("如需确认位置，可在网盘里搜索文件名；"
                              "这批文件将标记为「已存在」并跳过", "warn")
                elif self._exists_batches % 20 == 0:
                    self._log(f"已有 {self.stats.files_exists} 个文件因内容重复被跳过",
                              "warn")
                self._flush(done, created)
                self._emit({"type": "batch_done", "ok": True, "exists": True,
                            "seq": seq, "total": total_batches,
                            "count": len(chunk),
                            "stats": self.stats.to_dict()})
                self._sleep_interruptible(self._sleep)
                continue

            if outcome and outcome.ok:
                self.stats.files_ok += len(chunk)
                done.update(f.fs_id for f in chunk)
                self._log(f"批次 {seq}/{total_batches} 完成，{len(chunk)} 个文件")
                self._relax()
                self._flush(done, created)
                self._emit({"type": "batch_done", "ok": True, "seq": seq,
                            "total": total_batches, "count": len(chunk),
                            "stats": self.stats.to_dict()})
            else:
                self.stats.files_failed += len(chunk)
                msg = outcome.desc if outcome else "未知错误"
                self._log(f"批次 {seq}/{total_batches} 最终失败：{msg}", "error")
                self._emit({"type": "batch_done", "ok": False, "seq": seq,
                            "total": total_batches, "count": len(chunk),
                            "failed": [f.to_dict() for f in chunk],
                            "error": msg, "stats": self.stats.to_dict()})

            self._sleep_interruptible(self._sleep)
