"""核心引擎：API 客户端、递归枚举、批量转存、对账。"""

from .client import (BaiduClient, ClientConfig, ShareInfo, TransferOutcome,
                     extract_surl, redact)
from .crawler import DirEntry, FileEntry, ScanResult, walk_share
from .errors import (BaiduAPIError, BaiduTransferError, CredentialError,
                     TaskCancelled)
from .reconcile import (ReconcileResult, empty_dirs, find_stray_dirs,
                        purge_empty_dirs, reconcile)
from .transfer import TransferEngine, TransferOptions, TransferStats

__all__ = [
    "BaiduClient", "ClientConfig", "ShareInfo", "TransferOutcome",
    "extract_surl", "redact",
    "DirEntry", "FileEntry", "ScanResult", "walk_share",
    "BaiduAPIError", "BaiduTransferError", "CredentialError", "TaskCancelled",
    "ReconcileResult", "empty_dirs", "find_stray_dirs", "purge_empty_dirs",
    "reconcile",
    "TransferEngine", "TransferOptions", "TransferStats",
]
