"""备份域的稳定错误类型。

HTTP 层只输出稳定错误码与给用户看的中文提示；底层异常文本（Git stderr、路径
细节等）不直接回显到响应。
"""

from __future__ import annotations


class BackupError(RuntimeError):
    """备份/恢复/设置操作的受控错误。"""

    def __init__(self, code: str, detail: str | None = None, *,
                 extra: dict | None = None) -> None:
        self.code = str(code or "backup_failed")
        self.detail = str(detail or "")
        self.extra = dict(extra or {})
        super().__init__(self.detail or self.code)


class BackupConfigError(BackupError):
    """备份配置装载/校验/写入失败。"""


class BackupPathError(BackupError):
    """备份目录路径/权限/挂载校验失败。"""


class BackupRepositoryError(BackupError):
    """Git 仓库初始化/状态/命令失败。"""


class BackupPackageError(BackupError):
    """备份包生成或校验失败。"""


class BackupRestoreError(BackupError):
    """恢复过程失败。"""


class BackupStartupBlocked(BackupError):
    """启动恢复失败且退回安全备份也失败：拒绝启动正常服务。"""