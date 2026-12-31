"""common/config_version.py ——配置文档版本口径（纯函数，零 I/O）。

我是：configs/*.yaml 家族（tracked 出厂默认 + *.local.yaml 覆盖层）顶层
`config_version` 键的唯一解释面——各装载器读到文档后调用 ensure_supported，
版本不是当前支持版本即拒绝装载（ConfigVersionError），避免按错误语义误读配置。
我不是：写盘（归 src/common/config_lifecycle），也不做路径解析（归
src/common/paths）。本模块零文件操作——src/llm/ 等禁写单元可安全导入。

版本语义：
  - 键缺席 = 当前版本（空配置与部分覆盖层都按当前版本处理）；
  - 显式版本 = CURRENT_CONFIG_VERSION → 装载照常；
  - 高于当前版本 → 拒绝并提示升级程序，不自动降级改写；
  - 低于当前版本 → 拒绝，提示按当前格式更新配置；
  - 非整数 / 负数 / 布尔 → 拒绝（结构非法）。
"""

from __future__ import annotations

CONFIG_VERSION_KEY = "config_version"
CURRENT_CONFIG_VERSION = 1

# 受版本口径管理的配置家族：名 → (tracked 文件名, 覆盖层文件名)。
# 覆盖语义按各装载器自己的契约（不是统一深合并）：
#   models/speech/image = tracked ⊕ local 逐层继承（src/common/config_layers）；
#   backup = 自动发现的覆盖层 backup: 段逐键继承 tracked（显式 --config 除外）；
#   companion/mcp = 合并契约（companion 逐键叠加；mcp 按 name 合并 + 影删墓碑）；
#   memory/proactive/knowledge/maintenance = 各自配置段逐键继承 tracked。
MANAGED_FAMILIES: dict[str, tuple[str, str]] = {
    "models": ("models.yaml", "models.local.yaml"),
    "speech": ("speech.yaml", "speech.local.yaml"),
    "image": ("image.yaml", "image.local.yaml"),
    "companion": ("companion.yaml", "companion.local.yaml"),
    "mcp": ("mcp.yaml", "mcp.local.yaml"),
    "backup": ("backup.yaml", "backup.local.yaml"),
    "memory": ("memory.yaml", "memory.local.yaml"),
    "proactive": ("proactive.yaml", "proactive.local.yaml"),
    "knowledge": ("knowledge.yaml", "knowledge.local.yaml"),
    "maintenance": ("maintenance.yaml", "maintenance.local.yaml"),
}


class ConfigVersionError(RuntimeError):
    """配置版本不受支持（消息只含路径与版本号，不含任何配置值）。"""


def doc_version(doc: object, source: object = "<配置>") -> int:
    """文档 → 版本号（非映射/缺键按当前版本；非法值 → ConfigVersionError）。"""
    if not isinstance(doc, dict) or CONFIG_VERSION_KEY not in doc:
        return CURRENT_CONFIG_VERSION
    value = doc[CONFIG_VERSION_KEY]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigVersionError(
            f"{source}：{CONFIG_VERSION_KEY} 必须是非负整数（实得 {type(value).__name__}）"
        )
    return value


def ensure_supported(doc: object, source: object = "<配置>") -> int:
    """装载器入口校验：只接受当前版本，返回版本号。"""
    version = doc_version(doc, source)
    if version > CURRENT_CONFIG_VERSION:
        raise ConfigVersionError(
            f"{source}：{CONFIG_VERSION_KEY}={version} 高于本程序支持的 "
            f"{CURRENT_CONFIG_VERSION}——拒绝装载（请升级程序；不自动降级改写配置）"
        )
    if version < CURRENT_CONFIG_VERSION:
        raise ConfigVersionError(
            f"{source}：{CONFIG_VERSION_KEY}={version} 低于当前版本 "
            f"{CURRENT_CONFIG_VERSION}——不受支持，请按当前格式更新配置"
        )
    return version
