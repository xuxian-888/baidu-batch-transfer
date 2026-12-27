"""异常类型。"""


class BaiduTransferError(Exception):
    """所有业务异常的基类。"""


class BaiduAPIError(BaiduTransferError):
    """百度接口返回了非预期结果。"""


class CredentialError(BaiduTransferError):
    """凭证无效、过期，或提取码错误。"""


class TaskCancelled(BaiduTransferError):
    """任务被用户取消。"""
