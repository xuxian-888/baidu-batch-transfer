"""转存后的全量对账，以及空壳目录清理。

对账是这套流程里不可省的一步：转存接口返回 success 并不代表文件真的落到了
你以为的位置。这里递归扫描目标盘，和清单逐条比对。

关于目录数差异：源分享里的**空目录不会被转存创建**（里面本来也没文件），
所以对账时要把它们单列出来，否则会误报缺失。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from .client import BaiduClient
from .crawler import ScanResult

logger = logging.getLogger(__name__)


def empty_dirs(scan: ScanResult) -> set[str]:
    """清单中不含任何文件（含子孙）的目录。"""
    nonempty: set[str] = set()
    for f in scan.files:
        parts = f.rel.split("/")
        for i in range(1, len(parts)):
            nonempty.add("/".join(parts[:i]))
    return {d.rel for d in scan.dirs if d.rel not in nonempty}


@dataclass
class ReconcileResult:
    expected_files: int = 0
    found_files: int = 0
    expected_dirs: int = 0
    found_dirs: int = 0
    source_empty_dirs: int = 0
    missing_files: list[str] = field(default_factory=list)
    extra_files: list[str] = field(default_factory=list)
    missing_dirs: list[str] = field(default_factory=list)
    extra_dirs: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def consistent(self) -> bool:
        return not self.missing_files and not self.extra_files

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["consistent"] = self.consistent
        return d


def reconcile(client: BaiduClient, scan: ScanResult, save_root: str,
              on_progress=None) -> ReconcileResult:
    """扫描网盘目标目录，与清单比对。"""
    result = ReconcileResult()
    expected_files = {f.rel for f in scan.files}
    expected_dirs = {d.rel for d in scan.dirs}
    empties = empty_dirs(scan)
    result.source_empty_dirs = len(empties)

    found_dirs, found_files = client.list_own_recursive(
        save_root, on_progress=on_progress)

    result.expected_files = len(expected_files)
    result.found_files = len(found_files)
    result.expected_dirs = len(expected_dirs)
    result.found_dirs = len(found_dirs)
    result.missing_files = sorted(expected_files - found_files)
    result.extra_files = sorted(found_files - expected_files)
    # 源端的空目录本来就不会被创建，排除后再算缺失
    result.missing_dirs = sorted(expected_dirs - found_dirs - empties)
    result.extra_dirs = sorted(found_dirs - expected_dirs)
    return result


def find_stray_dirs(client: BaiduClient, scan: ScanResult, save_root: str,
                    extra_roots: list[str] | None = None,
                    on_progress=None) -> list[str]:
    """找出目标盘里不在清单中的目录（通常是百度重名自动新建的空壳）。"""
    expected = {d.rel for d in scan.dirs}
    found_dirs, _ = client.list_own_recursive(save_root, on_progress=on_progress)
    strays = [f"{save_root.rstrip('/')}/{rel}" for rel in (found_dirs - expected)]

    for root in extra_roots or []:
        try:
            items = client.list_own(root)
        except Exception:  # noqa: BLE001
            continue
        for it in items:
            if it.get("isdir"):
                strays.append(root.rstrip("/") + "/" + it["server_filename"])
    return sorted(set(strays))


def count_subtree(client: BaiduClient, path: str, max_depth: int = 40,
                  _depth: int = 0) -> tuple[int, int]:
    """统计子树里的 (文件数, 目录数)。"""
    files = 0
    dirs = 0
    if _depth > max_depth:
        return 0, 0
    for it in client.list_own(path):
        if it.get("isdir"):
            dirs += 1
            sub_files, sub_dirs = count_subtree(
                client, path.rstrip("/") + "/" + it["server_filename"],
                max_depth, _depth + 1)
            files += sub_files
            dirs += sub_dirs
        else:
            files += 1
    return files, dirs


def purge_empty_dirs(client: BaiduClient, paths: list[str], bdstoken: str,
                     on_log=None) -> tuple[list[str], list[tuple[str, str]]]:
    """删除目录，但**只在确认整棵子树里没有任何文件后才删**。

    注意要递归判断，不能只看一层：转存失败留下的空壳是嵌套的
    （父目录里有子目录、子目录里还有子目录，但全都空着），
    只看一层会把它们当成「非空」全部跳过。

    返回 (已删除, [(跳过路径, 原因)])。含任何文件的目录一律跳过，绝不误删。
    """
    deleted: list[str] = []
    skipped: list[tuple[str, str]] = []

    for path in paths:
        try:
            files, dirs = count_subtree(client, path)
        except Exception as exc:  # noqa: BLE001
            skipped.append((path, f"无法读取：{exc}"))
            continue

        if files:
            skipped.append((path, f"子树含 {files} 个文件，跳过"))
            continue

        try:
            client.delete([path], bdstoken)
        except Exception as exc:  # noqa: BLE001
            skipped.append((path, f"删除失败：{exc}"))
            continue

        deleted.append(path)
        if on_log:
            extra = f"（含 {dirs} 层空目录）" if dirs else ""
            on_log(f"已删除空目录 {path}{extra}")

    return deleted, skipped
