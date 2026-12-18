"""llm/capabilities.py ——视觉能力判定（纯函数面）。

三层判定（逐层短路）：
  ① runtime_marks 命中（进程内降级标记集，键 = 模型名或 "provider/model" 绑定形态）
     → False。本模块只读消费；写入面 = 原生发送 400 自降级
     （RuntimeMarkStore，装配根经 set_runtime_marks_source 挂入，进程内不持久）。
  ② provider 覆盖键 vision：always → True / never → False / auto 或缺键 → 落 ③。
     配置形态 = models 配置 providers.<name>.vision（缺键 = auto）。
  ③ 服务商注册表能力位（configs/provider_registry.yaml 的 caps.vision，经
     llm/registry 装载；fnmatch 通配、大小写不敏感，声明 false 的条目先判）
     命中 true → True；未命中 → False（保守默认：未知 = 无视觉）。

消费方：装配根 main 的 chat 能力探针（POST /images 503 双缺面判定）、原生
content-part 通道。能力位的单一事实源是服务商注册表，本模块是薄门面。注册表
缺失/损坏 = RegistryError 上抛（不静默空表；装配根探针收敛为「按非视觉处理 +
日志」）。
"""

from __future__ import annotations

from collections.abc import Callable, Iterable

from src.llm import registry as _registry

# provider 覆盖键合法值（缺键 / None = auto）
VISION_OVERRIDES = ("auto", "always", "never")
# 运行时降级标记集缺省（来源钩子未挂 = 恒空； 写入面 = RuntimeMarkStore）
_RUNTIME_MARKS: frozenset[str] = frozenset()
# 运行时标记来源钩子（零参 callable → 可迭代标记集）。None = 读 _RUNTIME_MARKS 恒空；
# 装配根启动时挂入 RuntimeMarkStore.snapshot（的 400 自降级写入面），
# runtime_marks() 即读其快照（判定优先级 ① 层自动生效，消费方零改动）
_RUNTIME_MARKS_SOURCE: Callable[[], Iterable[str]] | None = None


def binding_key(provider: str, model: str) -> str:
    """运行时标记的绑定键形态（与 roles 显式绑定同形 provider/model）。"""
    return f"{provider}/{model}"


def set_runtime_marks_source(source: Callable[[], Iterable[str]] | None) -> None:
    """运行时标记来源挂接缝（定义； 装配根挂入 RuntimeMarkStore.snapshot）；
    None = 摘除回恒空。"""
    global _RUNTIME_MARKS_SOURCE
    _RUNTIME_MARKS_SOURCE = source


class RuntimeMarkStore:
    """进程内运行时降级标记集（写入面，  ①）。

    原生 content-part 发送遇 400（模型拒收图）→ 装配根经 mark(provider, model)
    写入绑定键；装配根启动时 set_runtime_marks_source(store.snapshot) 挂入，
    is_vision_capable 的 ① 层即读其快照。**只在内存**：零落盘、零事件——进程
    重启 = 新实例空集，重新按 ②③ 层判定（误判可自愈， 错误与边界）。
    """

    def __init__(self) -> None:
        self._marks: set[str] = set()

    def mark(self, provider: str | None, model: str) -> str:
        """登记一条降级标记并返回键：provider 在场 = "provider/model" 绑定键，
        缺席 = 模型名（与 is_vision_capable 的两种匹配形态同口径）。"""
        model = str(model or "").strip()
        if not model:
            raise ValueError("运行时标记需要模型名")
        key = binding_key(provider, model) if provider else model
        self._marks.add(key)
        return key

    def snapshot(self) -> frozenset[str]:
        """当前标记快照（set_runtime_marks_source 的来源钩子形态）。"""
        return frozenset(self._marks)


def runtime_marks() -> frozenset[str]:
    """进程内降级标记集只读面（写入归 RuntimeMarkStore——经来源钩子挂入）。
    来源钩子异常 = 空集（判定退回 ②③ 层，不拖垮调用方）。"""
    source = _RUNTIME_MARKS_SOURCE
    if source is None:
        return _RUNTIME_MARKS
    try:
        return frozenset(str(mark) for mark in source())
    except Exception:  # noqa: BLE001 — 标记源故障 = 无标记（保守降级到配置/注册表层）
        return _RUNTIME_MARKS


def known_vision_patterns() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """注册表视觉能力位 → (包含通配, 排除通配)，小写（签名； 数据源 =
    服务商注册表 caps.vision true / false 条目）。"""
    return _registry.get_registry().cap_patterns("vision")


def _registry_says_vision(model: str) -> bool:
    if not _registry.model_tail(model):
        return False
    return _registry.get_registry().model_caps(model).has("vision")


def _check_override(value: str | None) -> str | None:
    if value is None:
        return None
    if value not in VISION_OVERRIDES:
        raise ValueError(
            f"provider vision 覆盖键值非法：{value!r}（合法值 {'/'.join(VISION_OVERRIDES)}，缺键 = auto）")
    return value


def is_vision_capable(model: str, *, provider_vision: str | None = None,
                      runtime_marks: frozenset[str] = frozenset(),
                      provider: str | None = None) -> bool:
    """三层判定（见模块 docstring）。provider 仅用于匹配绑定形态的运行时标记。
    覆盖键非法值 = ValueError（配置错误要人看见，调用方定降级方向）。"""
    override = _check_override(provider_vision)
    if model in runtime_marks or (provider and binding_key(provider, model) in runtime_marks):
        return False
    if override == "always":
        return True
    if override == "never":
        return False
    return _registry_says_vision(model)


def provider_vision_override(doc: dict, provider: str) -> str | None:
    """models 配置文档 → providers.<provider>.vision 覆盖键（缺键/条目缺席 = None
    即 auto）；值非法 = ValueError。"""
    providers = doc.get("providers") if isinstance(doc, dict) else None
    entry = providers.get(provider) if isinstance(providers, dict) else None
    if not isinstance(entry, dict):
        return None
    return _check_override(entry.get("vision"))
