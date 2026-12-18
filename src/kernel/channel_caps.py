"""kernel/channel_caps.py ——渠道能力声明表的装载、校验与注册校验。

渠道契约
从"纯生产者"补齐为显式双向契约——能力声明表（configs/channel_capabilities.yaml）
是全渠道能力的一等事实源，本模块是它的唯一消费入口 v1（注册校验 + 回执分派；
渲染形态分化是未来渠道卡的消费点，本实现不实现）。

三个消费者：
- 注册校验：CapabilityRegistry 在注册时读表，渠道缺席能力
  表 → 拒绝注册抛错；表内渠道判绿。落位 kernel 包（ChannelSink.registry
  的载体类型，同单元导入——零新边）；
- 回执分派：集中回执只对 delivery_receipt=kernel 的渠道落账
  （channel_sink.py ChannelSink.emit_kernel_receipt）；self 模式渠道的回执归适配器自写（平台 id 只有发送方
  拿得到），none 声明豁免；
- 表缺失/损坏：装配期拒绝注册 + 日志——渠道不可用的失败方向明确（不静默降级
  为无表运行）。

schema（接口契约冻结）：channels 下每渠道一行五键——text/audio/avatar/
interactive 布尔 + delivery_receipt ∈ {self, kernel, none}；新增渠道 = 追加一行。
注册时点读表、读后封存（进程生命周期内冻结，红线：不做运行时热更新）——
CapabilityRegistry 惰性装载，首次注册/查询触发，此后恒用内存表。

我是：渠道契约的装载与校验边界。我不是：渲染（注册表只存渠道 → 消费者映射，
不关心渲染形态）、不做运行时热更新、不做渠道业务策略（file_parser 归属消息
管道层——渠道层零业务）。

依赖面：标准库 + yaml + loguru，零 src.* 导入（kernel 包内模块被 kernel.py
同单元导入；events/common 契约面无需依赖——表结构自校验， 无涉）。
"""

from __future__ import annotations

from pathlib import Path

import yaml
from loguru import logger

from src.common import paths as _paths

# delivery_receipt 值域（回执写者分派的依据，漂移即行为破坏）
RECEIPT_MODES = frozenset({"self", "kernel", "none"})
# 渲染形态布尔键（值不锁死——schema 冻结指五键与值域，值漂移归 /gate 面）
_BOOL_KEYS = ("text", "audio", "avatar", "interactive")
# 每渠道行五键（schema 冻结面）
CAPABILITY_KEYS = ("text", "audio", "avatar", "interactive", "delivery_receipt")


def default_capabilities_path() -> Path:
    """能力表冻结路径（包锚定，web 感官 models.yaml 同款口径）：
    configs/（收口：取自 common/paths 单点）。"""
    return _paths.TRACKED_CONFIG_DIR / "channel_capabilities.yaml"


class ChannelCapabilitiesError(ValueError):
    """能力表结构非法（缺席/损坏/值域外）——渠道不可用的失败方向明确。"""


def _source_text(source: str | Path) -> str:
    """来源归一为 yaml 文本：存在文件读文件，否则原文当 yaml 文本解析
    （校验入口的 path / text 双形态容忍——未冻结校验入口形态）。"""
    if isinstance(source, Path):
        return source.read_text(encoding="utf-8")
    text = str(source)
    if "\n" not in text:  # 单行串先按路径试探（多行必是文本）
        try:
            candidate = Path(text)
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8")
        except OSError:
            pass  # 路径试探失败 → 当 yaml 文本解析
    return text


def validate_channel_capabilities(data) -> dict:
    """能力表结构校验：非法结构/键集/值域抛
    ChannelCapabilitiesError；合法返回解析后的表 dict。

    入参形态容忍：dict（已解析表）/ str（yaml 文本或存在的文件路径）/ Path
    （表文件路径）——缺席文件与值域外值同罪（结构非法），校验函数不因入参
    形态不同而双标。校验面：顶层 channels 映射非空、每行 mapping、五键齐全、
    四布尔键型合法、delivery_receipt ∈ RECEIPT_MODES（值域外判结构非法——
    值域是回执写者分派的依据）。
    """
    if isinstance(data, dict):
        table = data
    elif isinstance(data, (str, Path)):
        try:
            table = yaml.safe_load(_source_text(data))
        except yaml.YAMLError as exc:
            raise ChannelCapabilitiesError(f"能力表不是合法 YAML：{exc}") from exc
    else:
        raise ChannelCapabilitiesError(
            f"能力表来源形态不支持（dict/str/Path）：{data.__class__.__name__}"
        )
    if not isinstance(table, dict) or not isinstance(table.get("channels"), dict) \
            or not table["channels"]:
        raise ChannelCapabilitiesError(
            f"能力表顶层须含非空 channels 映射，实得：{table!r}"
        )
    for name, row in table["channels"].items():
        if not isinstance(row, dict):
            raise ChannelCapabilitiesError(
                f"渠道 {name!r} 行须为 mapping，实得 {row.__class__.__name__}"
            )
        missing = [key for key in CAPABILITY_KEYS if key not in row]
        if missing:
            raise ChannelCapabilitiesError(
                f"渠道 {name!r} 行缺五键之一/多键 {missing}（schema 本实现冻结）：{row!r}"
            )
        for key in _BOOL_KEYS:
            if not isinstance(row[key], bool):
                raise ChannelCapabilitiesError(
                    f"渠道 {name!r}.{key} 应为布尔，实得 {row[key]!r}"
                )
        if row["delivery_receipt"] not in RECEIPT_MODES:
            raise ChannelCapabilitiesError(
                f"渠道 {name!r}.delivery_receipt 值域外：{row['delivery_receipt']!r}"
                f"（值域 {sorted(RECEIPT_MODES)}）"
            )
    return table


def load_channel_capabilities(source=None) -> dict:
    """装载能力表（缺省 = 包锚定冻结路径；缺席/损坏抛 ChannelCapabilitiesError
    ——装配期拒绝注册的失败方向，不静默降级为无表运行）。"""
    if source is None:
        source = default_capabilities_path()
    return validate_channel_capabilities(source)


class CapabilityRegistry(dict):
    """渠道渲染注册表（kernel.renderer_registry 的载体）。

    dict 子类（冻结消费面：渠道名 → 渲染消费者，kernel 按事件
    session 的 channel 字段 get 路由；isinstance(reg, dict) 成立），
    注册通道带能力校验：未声明渠道注册 → 拒绝并抛
    ChannelCapabilitiesError；表内渠道判绿。三个变更通道（__setitem__ /
    update / setdefault）同走唯一校验点 _require_declared——不存在绕过校验
    把未声明渠道放进注册表的通道（的机械前提）。

    装配期读表（惰性：首次注册/查询触发装载，读后封存——进程生命周期内冻结，
    红线：不做运行时热更新）。capabilities= 注入已解析表（测试合成表面），
    path= 指定表路径，全缺省 = 包锚定冻结路径。表缺席/损坏在首次注册时抛错
    + 日志（渠道不可用的失败方向明确）。
    """

    def __init__(self, capabilities: dict | None = None, path: str | Path | None = None) -> None:
        super().__init__()
        if capabilities is not None:
            # 注入表同过结构校验（合成面无豁免——表损坏的拒绝方向与文件面一致）
            capabilities = validate_channel_capabilities(capabilities)
        self._table_data = capabilities
        self._source = path
        self._sealed = capabilities is not None

    # ------------------------------------------------------------- 表访问

    def _table(self) -> dict:
        """能力表（惰性装载一次，读后封存——装配期读表语义）。"""
        if not self._sealed:
            self._table_data = load_channel_capabilities(self._source)
            self._sealed = True
            logger.debug(
                "渠道能力表已装载（{} 渠道，注册校验/回执分派自此冻结）",
                len(self._table_data.get("channels", {})),
            )
        return self._table_data

    def delivery_receipt(self, channel: str) -> str:
        """渠道回执写者模式（kernel 集中回执的分派依据）：
        'kernel' | 'self' | 'none'；渠道未声明/表不可用 = 'none'（豁免方向——
        查询失败不炸渲染环，失败方向与注册校验相反：注册从严、查询从宽）。"""
        try:
            row = self._table().get("channels", {}).get(channel)
        except ChannelCapabilitiesError as exc:
            logger.warning("渠道能力表装载失败（按豁免处理，不落集中回执）：{}", exc)
            return "none"
        if not isinstance(row, dict):
            return "none"
        mode = row.get("delivery_receipt")
        return mode if mode in RECEIPT_MODES else "none"

    # ------------------------------------------------------------- 注册校验

    def _require_declared(self, channel) -> None:
        """渠道缺席能力表 → 拒绝注册抛错（行为半的唯一
        机械落点）。异常类型不冻结（规格字面『拒绝并抛错』）——语义对齐优先。"""
        table = self._table()
        if not isinstance(channel, str) or channel not in table.get("channels", {}):
            raise ChannelCapabilitiesError(
                f"渠道 {channel!r} 未在能力表声明（configs/channel_capabilities.yaml），"
                f"拒绝注册（renderer_registry 渠道 ⊆ 能力表；"
                f"已声明：{sorted(table.get('channels', {}))}）"
            )

    # ------------------------------------------------- 变更通道（全部过校验）

    def __setitem__(self, channel, consumer) -> None:
        self._require_declared(channel)
        dict.__setitem__(self, channel, consumer)

    def update(self, *args, **kwargs) -> None:
        for key, value in dict(*args, **kwargs).items():
            self[key] = value

    def setdefault(self, channel, default=None):
        if channel not in self:
            self[channel] = default
        return self[channel]
