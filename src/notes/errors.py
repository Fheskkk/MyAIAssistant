"""notes/errors.py ——笔记域的错误家族（文案固定，不含绝对路径与 OS 异常类型）。

工具层把 ``NotesError`` 转成 ``ToolFailed``/``ToolRejected``（ok=false + 固定
文案）；HTTP 层把它映射成 ``notes_*`` 稳定错误码。两层都不把内部路径、errno
或异常类名透给调用方。

分型：
- ``InvalidPath``     路径不合规（越界/``..``/绝对/隐藏/超长/超深/符号链接）
- ``UnsupportedType`` 不是 ``.md``（或不是 UTF-8 文本）
- ``NotFound``        合法路径但目标不存在
- ``QuotaExceeded``   单次写入 / 单文件 / 总量 / 文件数 / 目录数超限
- ``Conflict``        目标已存在、目录需 recursive、子树过大等状态冲突
- ``Unavailable``     笔记区不可读写（IO 失败、未装配、锁占用超时）
"""

from __future__ import annotations

PATH_INVALID_TEXT = "笔记路径不合法"
NOT_FOUND_TEXT = "笔记不存在"
UNAVAILABLE_TEXT = "笔记区暂时不可用"
BUSY_TEXT = "笔记区正在被其他操作占用，请稍后重试"
UNSUPPORTED_TEXT = "只支持 Markdown 文件（.md）"
# 笔记工具只操作合规的 .md 文件与目录；以下固定文案不暴露路径、errno 或异常类型
NOT_MANAGED_TEXT = "目标不是笔记工具管理的条目（只操作合规的 .md 文件和目录）"
DIRTY_DIR_TEXT = "目录里含有不属于笔记工具管理的条目，无法操作"
RESTORE_BROKEN_TEXT = "回收站里的备份已损坏或不符合笔记规则，无法恢复"
RESTORE_MISMATCH_TEXT = "回收站记录的类型与路径不一致，无法恢复"
TRASH_UNAVAILABLE_TEXT = "回收站目录异常，无法使用"


class NotesError(Exception):
    """笔记域错误基类（消息是给模型/用户看的中文固定文案）。"""


class InvalidPath(NotesError):
    """路径不合规（含路径穿越、绝对路径、符号链接、挂载点、非法名字）。"""


class UnsupportedType(InvalidPath):
    """不是 Markdown 文件，或不是 UTF-8 文本（HTTP 415）。"""


class NotFound(NotesError):
    """合法路径但目标不存在。"""


class QuotaExceeded(NotesError):
    """超出大小/数量/深度上限（拒绝并说明当前用量，不静默截断）。"""


class Conflict(NotesError):
    """状态冲突（目标已存在、目录需 recursive、子树过大等）。"""


class Unavailable(NotesError):
    """笔记区不可用（目录不可读、IO 失败、未装配）。"""


class Busy(Unavailable):
    """跨进程写锁在预算内拿不到（不无限阻塞）。"""


__all__ = [
    "Busy",
    "Conflict",
    "InvalidPath",
    "NotFound",
    "NotesError",
    "QuotaExceeded",
    "Unavailable",
    "UnsupportedType",
    "BUSY_TEXT",
    "DIRTY_DIR_TEXT",
    "NOT_FOUND_TEXT",
    "NOT_MANAGED_TEXT",
    "PATH_INVALID_TEXT",
    "RESTORE_BROKEN_TEXT",
    "RESTORE_MISMATCH_TEXT",
    "TRASH_UNAVAILABLE_TEXT",
    "UNAVAILABLE_TEXT",
    "UNSUPPORTED_TEXT",
]
