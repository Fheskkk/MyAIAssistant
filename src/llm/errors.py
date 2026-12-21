"""llm/errors.py ——llm 单元的异常类型定义点。

异常类型在这里定义，src.llm.providers 原样重新导出（`from
src.llm.providers import UnknownRoleError` 仍可用），模块重载时类型身份不变。
"""

from __future__ import annotations


class UnknownRoleError(RuntimeError):
    """roles 段缺失或目标角色不存在（"角色缺失"语义的专用类型）。

    load_role_config 只在捕获本异常时回退；绑定悬空/密钥缺失等配置错误
    （普通 RuntimeError）原样上抛。继承 RuntimeError，保持“配置装载失败一律是
    RuntimeError”的统一口径。
    """


class ModelDisabledError(RuntimeError):
    """绑定的渠道或模型被用户停用（enabled: false），不是配置损坏。

    `role` 为受影响的用途，`provider` / `model` 为解析后的绑定，`reason` 是面向
    用户的短说明（只含渠道名、模型名，绝不含密钥）。停用是显式配置：解析/装配
    失败关闭，不回退到其他渠道或模型；重新启用后按新绑定恢复。
    """

    def __init__(self, role: str, provider: str, model: str, reason: str = "") -> None:
        self.role = str(role or "")
        self.provider = str(provider or "")
        self.model = str(model or "")
        self.reason = str(reason or "")
        super().__init__(
            f"模型已停用（role={self.role or 'unknown'}）："
            f"{self.reason or '渠道或模型已停用'}（{self.provider}/{self.model}）"
        )


class ModelNotConfiguredError(RuntimeError):
    """运行所需模型尚未配置（首次安装的合法状态，不是配置损坏）。

    `role` 为缺失的用途（chat / embedding / …），`reason` 是面向用户的短说明
    （只含角色、渠道、环境变量名，绝不含密钥值）。由未配置占位客户端在真正
    发起调用时抛出；HTTP 层在入站前就会把它转成 503 `model_not_configured`。
    """

    def __init__(self, role: str, reason: str = "") -> None:
        self.role = str(role or "")
        self.reason = str(reason or "")
        super().__init__(
            f"模型未配置（role={self.role or 'unknown'}）："
            f"{self.reason or '请先在设置中完成模型配置'}"
        )
