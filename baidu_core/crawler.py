"""递归枚举分享链接中的所有文件。

核心约束：子目录的 ``dir`` 参数必须用条目返回的 ``path`` 字段，不能自己拼。
分享根目录本身可能是多层的——例如分享根是 ``/A``，但根条目的 path 却是 ``/A/B``。
自拼路径会与服务端不一致，``share/list`` 直接返回 ``errno=2``。
"""

from __future__ import annotations

import logging
import posixpath
import time
from dataclasses import dataclass, field

from .client import BaiduClient, ShareInfo

logger = logging.getLogger(__name__)


@dataclass
class FileEntry:
    fs_id: int
    rel: str          # 相对分享根的路径
    name: str
    parent: str       # 所在目录（相对分享根，根目录为空串）
    size: int
    full_path: str    # 服务端返回的绝对路径，列子目录时要用

    def to_dict(self) -> dict:
        return {"fs_id": self.fs_id, "rel": self.rel, "name": self.name,
                "parent": self.parent, "size": self.size,
                "full_path": self.full_path}


@dataclass
class DirEntry:
    rel: str
    name: str
    fs_id: int
    full_path: str
    depth: int

    def to_dict(self) -> dict:
        return {"rel": self.rel, "name": self.name, "fs_id": self.fs_id,
                "full_path": self.full_path, "depth": self.depth}


@dataclass
class ScanResult:
    share_root: str
    files: list[FileEntry] = field(default_factory=list)
    dirs: list[DirEntry] = field(default_factory=list)

    @property
    def total_size(self) -> int:
        return sum(f.size for f in self.files)

    def to_dict(self) -> dict:
        return {
            "share_root": self.share_root,
            "files": [f.to_dict() for f in self.files],
            "dirs": [d.to_dict() for d in self.dirs],
        }


def walk_share(
    client: BaiduClient,
    info: ShareInfo,
    max_depth: int = 30,
    dir_sleep: float = 0.15,
    on_progress=None,
    should_stop=None,
) -> ScanResult:
    """广度优先遍历分享链接，返回全部文件与目录。

    :param on_progress: 回调 ``(dirs_scanned, files_found)``
    :param should_stop: 返回 True 时中断遍历
    """
    files: list[FileEntry] = []
    dirs: list[DirEntry] = []
    queue: list[tuple[str, bool, int]] = [("/", True, 0)]
    seen: set[str] = set()
    share_root: str | None = None

    while queue:
        if should_stop and should_stop():
            logger.info("遍历被中断")
            break

        dir_param, is_root, depth = queue.pop(0)
        if dir_param in seen:
            continue
        seen.add(dir_param)

        if depth > max_depth:
            logger.warning("超过最大深度，跳过 %s", dir_param[:80])
            continue

        items = client.list_dir(info, dir_param, is_root)

        # 首次拿到根内容后推断分享根的绝对路径
        if is_root and items:
            parents = [posixpath.dirname(it.get("path", "")) for it in items if it.get("path")]
            if parents:
                share_root = (posixpath.commonpath(parents) if len(parents) > 1
                              else parents[0]) or "/"
            else:
                share_root = "/"
            logger.info("分享根目录 = %s", share_root)

        prefix = (share_root.rstrip("/") + "/"
                  if share_root and share_root != "/" else "/")

        for it in items:
            full = it.get("path") or ""
            name = it.get("server_filename", "")
            raw_fsid = it.get("fs_id")
            if raw_fsid is None:
                continue
            fsid = int(raw_fsid)
            isdir = int(it.get("isdir", 0)) == 1
            if share_root and full.startswith(prefix):
                rel = full[len(prefix):]
            else:
                rel = full.lstrip("/")
            # 防止异常路径段（如 ..）逃逸目标根目录
            parts = [p for p in rel.split("/") if p and p not in (".", "..")]
            rel = "/".join(parts)
            if not rel:
                continue

            if isdir:
                dirs.append(DirEntry(rel=rel, name=name, fs_id=fsid,
                                     full_path=full, depth=rel.count("/") + 1))
                queue.append((full, False, depth + 1))
            else:
                files.append(FileEntry(
                    fs_id=fsid, rel=rel, name=name,
                    parent=posixpath.dirname(rel),
                    size=int(it.get("size") or 0),
                    full_path=full))

        if on_progress:
            on_progress(len(seen), len(files))
        time.sleep(dir_sleep)

    return ScanResult(share_root=share_root or "/", files=files, dirs=dirs)
