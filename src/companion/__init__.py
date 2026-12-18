"""companion/ ——形象模块基座。

配置装载与形象 profile 校验（skins.py：SkinProfile / load_companion）+ 目录形象
注册表（avatar_store.py）+ 规则词典情绪分类器（emotion.py：classify）。模块门面
导出 SkinProfile / load_companion / classify / CompanionConfigError。

依赖方向：本单元只依赖 stdlib 与 events、common、brand；kernel 不 import companion，
落流与帧下发由装配层（web 适配器 + main.py）经鸭子面回调接线。

出厂关闭：companion.yaml enabled:false 出厂默认，缺席 = 503
声明式缺席（/audio 约定同型）；形象是增强面——任何装载/分类失败都降级，
永不连坐对话主干。
"""

from src.companion.emotion import classify
from src.companion.skins import (
    CompanionConfigError,
    SkinProfile,
    load_companion,
)

__all__ = [
    "SkinProfile",
    "load_companion",
    "classify",
    "CompanionConfigError",
]
