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
