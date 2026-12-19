"""llm/registry.py ——LLM 服务商注册表装载与校验。

configs/provider_registry.yaml（tracked 出厂默认**数据层**，非用户配置层）的唯一消费
入口：schema 校验 → 冻结的 Registry 只读对象。三个消费面：
  - 能力判定：llm/capabilities 的视觉第 ③ 层（以本表 caps 为数据源做通配判定）；
  - 工厂分派：llm/providers.make_client 按渠道 base_url 对表选协议 + 方言；
  - 展示面：provider_admin 只读厂商清单（GET /config/providers 加法字段）。

装载口径（channel_capabilities 同款）：get_registry() 首次调用读包锚定路径并进程内
冻结（不做运行时热更新）；表缺失/YAML 损坏/schema 非法 = RegistryError（RuntimeError
子类，装配期拒绝 + 日志——**不**静默降级为空表运行）。load_registry(path) 不经缓存
（测试与体检面显式指名文件）。

schema 冻结面见 configs/provider_registry.yaml 文件头；校验面：顶层键集、dialects 实测
注释三键必填（measured {vendor, version, why}——方言注释纪律的可扫描形态）、protocol
值域、能力位键集与布尔值、通配语法（小写、字符集、方括号配对、可编译）、同一通配全表
唯一、YAML 映射重复键（PyYAML 缺省静默取后者——本装载器拒绝）。

「不在表」口径：模型名不命中任何条目 = ModelCaps.known False、能力位
全部未声明（保守 = 无该能力）；告警归调用方（工厂面按模型去重落 warning）。本模块
从不建议/替换模型——禁静默 fallback（R3）。

依赖面：标准库 + yaml + src.common.paths（包锚定路径单点）。
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlsplit

import yaml

from src.common import paths as _paths

SCHEMA_VERSION = 1
# 协议值域（登记 ≠ 覆盖：工厂只覆盖 COVERED_PROTOCOLS，其余命中即显式报错）
# 重排协议（rerank_cohere = results/index/relevance_score 回包；rerank_tei = 裸数组
# 回包）登记给重排客户端消费面（llm/rerank），聊天工厂不覆盖。
RERANK_PROTOCOLS = ("rerank_cohere", "rerank_tei")
PROTOCOLS = ("openai_compatible", "anthropic_messages") + RERANK_PROTOCOLS
COVERED_PROTOCOLS = frozenset({"openai_compatible"})
# 能力位键集
CAPABILITY_KEYS = ("vision", "tool_use", "embedding", "tts", "asr")
AUTH_MODES = ("bearer", "header")
DEFAULT_DIALECT = "openai_strict"
# 未命中任何端点条目时的协议（models.yaml 渠道默认按 OpenAI 兼容处理）
DEFAULT_PROTOCOL = "openai_compatible"

_TOP_KEYS = frozenset({"schema_version", "dialects", "tiers", "providers"})
_DIALECT_KEYS = frozenset({"auth", "auth_header", "max_tokens_param", "extra_body", "measured"})
_MEASURED_KEYS = ("vendor", "version", "why")
_TIER_KEYS = frozenset({"roles", "requires"})
_PROVIDER_REQUIRED = ("display", "protocol", "base_url_shape", "notes_measured", "models")
_PROVIDER_KEYS = frozenset(_PROVIDER_REQUIRED) | {"extra_body_dialect"}
_MODEL_KEYS = frozenset({"caps"})
# extra_body 保留键：请求体骨架 + 预算 + 采样（R1 禁 temperature——方言层不得夹带）
RESERVED_BODY_KEYS = frozenset({
    "model", "messages", "stream", "tools", "tool_choice",
    "max_tokens", "max_completion_tokens", "temperature",
})
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
# 通配字符集：小写型号名字符 + fnmatch 元字符（* ? [ ]）；"!" 只允许出现在方括号内取反
_PATTERN_RE = re.compile(r"^[a-z0-9._:\-*?\[\]!]+$")


class RegistryError(RuntimeError):
    """注册表缺失/损坏/schema 非法——装配期拒绝的失败方向（不静默空表）。"""


@dataclass(frozen=True)
class Dialect:
    """一种 OpenAI 兼容方言（请求形态差异的数据化承载；适配逻辑唯一面在
    providers._dialect_* 族）。"""

    name: str
    auth: str
    auth_header: str | None
    max_tokens_param: str
    extra_body: Mapping
    measured: Mapping


@dataclass(frozen=True)
class ModelEntry:
    pattern: str
    caps: Mapping


@dataclass(frozen=True)
class ProviderEntry:
    name: str
    display: str
    protocol: str
    base_url_shape: str | None
    dialect: str
    notes_measured: str
    models: tuple[ModelEntry, ...]


@dataclass(frozen=True)
class Tier:
    name: str
    roles: tuple[str, ...]
    requires: tuple[str, ...]


@dataclass(frozen=True)
class ModelCaps:
    """模型名 → 能力声明汇总。known False = 不在表（能力位全部未声明）。"""

    model: str
    known: bool
    caps: Mapping = field(default_factory=dict)
    matched: tuple[str, ...] = ()

    def has(self, cap: str) -> bool:
        """能力位判定：声明 true 才算有（未声明 = 保守无）。"""
        return self.caps.get(cap) is True


def _endpoint_key(url: str | None) -> tuple[str, str] | None:
    """URL → (scheme, host) 对表键（小写；端口并入 host）。空/无 host = None。"""
    parts = urlsplit(str(url or "").strip())
    if not parts.scheme or not parts.netloc:
        return None
    return parts.scheme.lower(), parts.netloc.lower()


def model_tail(model: str) -> str:
    """匹配对象 = 模型名末段小写（"vendor/model" 路由器形态取最后一段； 同口径）。"""
    return str(model or "").strip().lower().rsplit("/", 1)[-1]


@dataclass(frozen=True)
class Registry:
    """校验后的冻结注册表（只读；进程内由 get_registry 缓存）。"""

    source: str
    dialects: Mapping
    tiers: Mapping
    providers: Mapping

    def entries(self):
        for provider in self.providers.values():
            yield from provider.models

    def model_caps(self, model: str) -> ModelCaps:
        """模型名 → 能力汇总：逐能力位「任一命中声明 false = false，否则任一声明
        true = true，否则未声明」。"""
        name = model_tail(model)
        if not name:
            return ModelCaps(model=str(model or ""), known=False)
        matched = [entry for entry in self.entries()
                   if fnmatch.fnmatchcase(name, entry.pattern)]
        caps: dict[str, bool] = {}
        for cap in CAPABILITY_KEYS:
            values = [entry.caps[cap] for entry in matched if cap in entry.caps]
            if values:
                caps[cap] = all(values)
        return ModelCaps(model=str(model), known=bool(matched),
                         caps=MappingProxyType(caps),
                         matched=tuple(entry.pattern for entry in matched))

    def cap_patterns(self, cap: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """某能力位的 (声明 true 通配, 声明 false 通配)——known_vision_patterns
        的 (包含, 排除) 形态。"""
        include = tuple(e.pattern for e in self.entries() if e.caps.get(cap) is True)
        exclude = tuple(e.pattern for e in self.entries() if e.caps.get(cap) is False)
        return include, exclude

    def provider_for_base_url(self, base_url: str | None) -> ProviderEntry | None:
        """渠道 base_url → 端点条目（scheme+host 对表；null 端点的模型族条目不参与）。"""
        key = _endpoint_key(base_url)
        if key is None:
            return None
        for provider in self.providers.values():
            if provider.base_url_shape and _endpoint_key(provider.base_url_shape) == key:
                return provider
        return None

    def dialect_for_base_url(self, base_url: str | None) -> Dialect:
        """渠道 base_url → 方言（端点条目的 extra_body_dialect；未命中 = 基线 openai_strict）。"""
        entry = self.provider_for_base_url(base_url)
        return self.dialects[entry.dialect if entry is not None else DEFAULT_DIALECT]

    def vendor_rows(self) -> list[dict]:
        """展示面只读行（provider_admin 厂商清单数据源；零密钥——本表本就零密钥）。"""
        return [{"id": p.name, "display": p.display, "protocol": p.protocol,
                 "base_url_shape": p.base_url_shape, "dialect": p.dialect,
                 "notes_measured": p.notes_measured}
                for p in self.providers.values()]

    def rerank_protocol_for_model(self, model: str) -> str | None:
        """模型名 → 注册表登记的重排协议（未命中 = None，由调用方按未配置处理）。

        只认 protocol 属于重排协议的条目（rerank_cohere / rerank_tei）——聊天模型
        永远不会命中，因此不可能把聊天模型当重排模型用（禁静默回退）。"""
        name = model_tail(model)
        if not name:
            return None
        for provider in self.providers.values():
            if provider.protocol not in RERANK_PROTOCOLS:
                continue
            if any(fnmatch.fnmatchcase(name, entry.pattern) for entry in provider.models):
                return provider.protocol
        return None

    def requirements_for_role(self, role: str) -> tuple[str, ...]:
        for tier in self.tiers.values():
            if role in tier.roles:
                return tier.requires
        return ()


# ------------------------------------------------------------------ 装载与校验


class _StrictLoader(yaml.SafeLoader):
    """拒绝映射重复键的 SafeLoader（PyYAML 缺省静默取后者 = 同名条目被吞）。"""


def _construct_mapping(loader, node, deep=False):
    seen: set = set()
    for key_node, _value in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise RegistryError(
                f"注册表映射重复键 {key!r}（第 {key_node.start_mark.line + 1} 行）")
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def default_registry_path() -> Path:
    """包锚定冻结路径（configs/，common/paths 单点）。"""
    return _paths.TRACKED_CONFIG_DIR / "provider_registry.yaml"


def _require_mapping(value, where: str) -> dict:
    if not isinstance(value, dict):
        raise RegistryError(f"{where} 须为映射，实得 {type(value).__name__}")
    return value


def _require_text(value, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RegistryError(f"{where} 须为非空字符串")
    return value.strip()


def _require_name(name, where: str) -> str:
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise RegistryError(f"{where} 名 {name!r} 非法（小写字母开头，仅 a-z0-9_）")
    return name


def _unknown_keys(body: dict, allowed: frozenset, where: str) -> None:
    extra = sorted(str(k) for k in body if k not in allowed)
    if extra:
        raise RegistryError(f"{where} 含 schema 外键 {extra}（键集冻结，演进 = 追加条目）")


def _check_pattern(pattern, where: str) -> str:
    if not isinstance(pattern, str) or not pattern:
        raise RegistryError(f"{where} 通配须为非空字符串")
    if pattern != pattern.lower():
        raise RegistryError(f"{where} 通配 {pattern!r} 须小写书写（匹配大小写不敏感）")
    if not _PATTERN_RE.fullmatch(pattern):
        raise RegistryError(f"{where} 通配 {pattern!r} 含非法字符")
    depth = 0
    for index, char in enumerate(pattern):
        if char == "[":
            if depth:
                raise RegistryError(f"{where} 通配 {pattern!r} 方括号嵌套")
            depth = 1
        elif char == "]" and depth:
            depth = 0
        elif char == "]":
            raise RegistryError(f"{where} 通配 {pattern!r} 方括号不配对")
        elif char == "!" and not (index and pattern[index - 1] == "[" and depth):
            raise RegistryError(
                f"{where} 通配 {pattern!r}：排除语义改写为 caps 能力位 false（'!' 仅限 [!...]）")
    if depth:
        raise RegistryError(f"{where} 通配 {pattern!r} 方括号不配对")
    try:
        re.compile(fnmatch.translate(pattern))
    except re.error as exc:
        raise RegistryError(f"{where} 通配 {pattern!r} 不可编译：{exc}") from None
    return pattern


def _parse_dialect(name, body) -> Dialect:
    where = f"dialects.{name}"
    _require_name(name, "dialects")
    body = _require_mapping(body, where)
    _unknown_keys(body, _DIALECT_KEYS, where)
    auth = body.get("auth")
    if auth not in AUTH_MODES:
        raise RegistryError(f"{where}.auth 值域外：{auth!r}（{'/'.join(AUTH_MODES)}）")
    header = body.get("auth_header")
    if auth == "header":
        header = _require_text(header, f"{where}.auth_header")
    elif header is not None:
        raise RegistryError(f"{where}.auth_header 仅 auth=header 时可写")
    extra_body = body.get("extra_body", {})
    extra_body = _require_mapping({} if extra_body is None else extra_body, f"{where}.extra_body")
    reserved = sorted(str(k) for k in extra_body if k in RESERVED_BODY_KEYS)
    if reserved:
        raise RegistryError(f"{where}.extra_body 含保留键 {reserved}（骨架/预算/采样不经方言层）")
    measured = _require_mapping(body.get("measured"), f"{where}.measured（实测注释必填）")
    _unknown_keys(measured, frozenset(_MEASURED_KEYS), f"{where}.measured")
    for key in _MEASURED_KEYS:
        _require_text(measured.get(key), f"{where}.measured.{key}")
    return Dialect(
        name=name, auth=auth, auth_header=header,
        max_tokens_param=_require_text(body.get("max_tokens_param"), f"{where}.max_tokens_param"),
        extra_body=MappingProxyType(dict(extra_body)),
        measured=MappingProxyType({k: str(measured[k]).strip() for k in _MEASURED_KEYS}),
    )


def _parse_caps(body, where: str) -> Mapping:
    caps = _require_mapping(body, where)
    if not caps:
        raise RegistryError(f"{where} 至少声明一个能力位")
    for key, value in caps.items():
        if key not in CAPABILITY_KEYS:
            raise RegistryError(f"{where} 能力位 {key!r} 不在键集 {list(CAPABILITY_KEYS)}")
        if not isinstance(value, bool):
            raise RegistryError(f"{where}.{key} 须为布尔，实得 {value!r}")
    return MappingProxyType(dict(caps))


def _parse_provider(name, body, dialects: Mapping) -> ProviderEntry:
    where = f"providers.{name}"
    _require_name(name, "providers")
    body = _require_mapping(body, where)
    _unknown_keys(body, _PROVIDER_KEYS, where)
    missing = [key for key in _PROVIDER_REQUIRED if key not in body]
    if missing:
        raise RegistryError(f"{where} 缺必填键 {missing}")
    protocol = body["protocol"]
    if protocol not in PROTOCOLS:
        raise RegistryError(f"{where}.protocol 值域外：{protocol!r}（{'/'.join(PROTOCOLS)}）")
    shape = body["base_url_shape"]
    if protocol in RERANK_PROTOCOLS and shape is not None:
        raise RegistryError(
            f"{where}.protocol={protocol} 时 base_url_shape 须为 null——重排条目不得参与"
            "端点对表（同一 host 可能同时是聊天与重排端点，对表会把聊天请求误判为协议未覆盖）")
    if shape is not None:
        shape = _require_text(shape, f"{where}.base_url_shape")
        if _endpoint_key(shape) is None:
            raise RegistryError(f"{where}.base_url_shape 须为含 scheme+host 的 URL 或 null")
        if "${" in shape:
            raise RegistryError(f"{where}.base_url_shape 禁环境变量引用（数据层零本机差异）")
    dialect = body.get("extra_body_dialect", DEFAULT_DIALECT)
    if dialect not in dialects:
        raise RegistryError(f"{where}.extra_body_dialect 引用未登记方言 {dialect!r}")
    models_raw = _require_mapping(body["models"], f"{where}.models")
    if not models_raw:
        raise RegistryError(f"{where}.models 不得为空（只收录已知模型）")
    models = []
    for pattern, entry in models_raw.items():
        mwhere = f"{where}.models[{pattern!r}]"
        _check_pattern(pattern, mwhere)
        entry = _require_mapping(entry, mwhere)
        _unknown_keys(entry, _MODEL_KEYS, mwhere)
        models.append(ModelEntry(pattern=pattern, caps=_parse_caps(entry.get("caps"), f"{mwhere}.caps")))
    return ProviderEntry(
        name=name, display=_require_text(body["display"], f"{where}.display"),
        protocol=protocol, base_url_shape=shape, dialect=dialect,
        notes_measured=_require_text(body["notes_measured"], f"{where}.notes_measured"),
        models=tuple(models),
    )


def _parse_tier(name, body) -> Tier:
    where = f"tiers.{name}"
    _require_name(name, "tiers")
    body = _require_mapping(body, where)
    _unknown_keys(body, _TIER_KEYS, where)
    roles = body.get("roles")
    requires = body.get("requires", [])
    if not isinstance(roles, list) or not roles or not all(isinstance(r, str) and r for r in roles):
        raise RegistryError(f"{where}.roles 须为非空角色名列表")
    if not isinstance(requires, list) or any(r not in CAPABILITY_KEYS for r in requires):
        raise RegistryError(f"{where}.requires 须为能力位列表（{list(CAPABILITY_KEYS)}）")
    return Tier(name=name, roles=tuple(roles), requires=tuple(requires))


def validate_registry(doc, source: str = "<memory>") -> Registry:
    """已解析文档 → Registry；任何结构/值域违例 = RegistryError（不部分接受）。"""
    doc = _require_mapping(doc, "注册表顶层")
    _unknown_keys(doc, _TOP_KEYS, "注册表顶层")
    version = doc.get("schema_version")
    if version != SCHEMA_VERSION:
        raise RegistryError(f"schema_version 须为 {SCHEMA_VERSION}，实得 {version!r}")
    dialects_raw = _require_mapping(doc.get("dialects"), "dialects")
    if DEFAULT_DIALECT not in dialects_raw:
        raise RegistryError(f"dialects 缺基线方言 {DEFAULT_DIALECT}")
    dialects = {name: _parse_dialect(name, body) for name, body in dialects_raw.items()}
    tiers = {name: _parse_tier(name, body)
             for name, body in _require_mapping(doc.get("tiers"), "tiers").items()}
    seen_roles: dict[str, str] = {}
    for tier in tiers.values():
        for role in tier.roles:
            if role in seen_roles:
                raise RegistryError(f"角色 {role!r} 同时属于 tiers.{seen_roles[role]} 与 tiers.{tier.name}")
            seen_roles[role] = tier.name
    providers_raw = _require_mapping(doc.get("providers"), "providers")
    if not providers_raw:
        raise RegistryError("providers 不得为空")
    providers = {name: _parse_provider(name, body, dialects)
                 for name, body in providers_raw.items()}
    owners: dict[str, str] = {}
    endpoints: dict[tuple[str, str], str] = {}
    for provider in providers.values():
        for entry in provider.models:
            if entry.pattern in owners:
                raise RegistryError(
                    f"通配 {entry.pattern!r} 重复登记（providers.{owners[entry.pattern]} 与 "
                    f"providers.{provider.name}）——同一通配全表唯一")
            owners[entry.pattern] = provider.name
        key = _endpoint_key(provider.base_url_shape)
        if key is not None:
            if key in endpoints:
                raise RegistryError(
                    f"端点 {provider.base_url_shape!r} 重复登记（providers.{endpoints[key]} 与 "
                    f"providers.{provider.name}）")
            endpoints[key] = provider.name
    return Registry(source=source, dialects=MappingProxyType(dialects),
                    tiers=MappingProxyType(tiers), providers=MappingProxyType(providers))


def load_registry(path: str | Path | None = None) -> Registry:
    """读表 + 校验（不经缓存）。文件缺失/不可读/YAML 损坏/schema 非法 = RegistryError。"""
    target = Path(path) if path is not None else default_registry_path()
    if not target.is_file():
        raise RegistryError(f"服务商注册表缺失：{target}（tracked 出厂数据，缺失 = 安装损坏）")
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RegistryError(f"服务商注册表不可读：{target}：{exc}") from None
    try:
        doc = yaml.load(text, Loader=_StrictLoader)  # noqa: S506 — SafeLoader 子类
    except yaml.YAMLError as exc:
        raise RegistryError(f"服务商注册表 YAML 损坏：{target}：{exc}") from None
    return validate_registry(doc, source=str(target))


_CACHE: Registry | None = None


def get_registry() -> Registry:
    """进程内冻结的注册表（首次调用读包锚定路径；失败不缓存——每次调用都重新
    拒绝，绝不以空表顶替）。"""
    global _CACHE
    if _CACHE is None:
        _CACHE = load_registry()
    return _CACHE


def reset_registry_cache() -> None:
    """测试缝：清进程缓存（生产面不调用——进程生命周期内冻结）。"""
    global _CACHE
    _CACHE = None
