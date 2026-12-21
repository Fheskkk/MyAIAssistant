"""llm/setup.py ——首次安装的配置就绪状态（只读、零网络、零密钥输出）。

我是：`GET /config/setup-status` 的唯一数据面——判断运行所需模型是否已经
配置好，并把「缺什么、为什么、怎么补」整理成客户端可直接渲染的结构。我不是：
配置写入（设置页/管理桥负责），也不是模型可用性探测（这里不发任何请求）。

判定口径与真正装配一致：
  - 文档来源 = `llm.providers.effective_document`（tracked ⊕ 本机覆盖层，或
    ASSISTANT_MODELS_YAML 指名文件整体装载）；
  - 角色绑定 = "provider/model" 显式绑定，或裸模型名经 default_provider /
    唯一 provider 解析；
  - 渠道必须存在（墓碑剔除后）、base_url 非空、api_key 可解析：`${ENV_VAR}`
    引用要求环境变量非空（进程环境，启动时已并入 `.env`），`api_key_ref:
    runtime:...` 要求 `secrets.local.yaml` 里有该键，字面值（本地端点哨兵）
    直接视为已配置。

状态语义：
  - `ready`：所有 required 项（对话模型、向量模型）都已就绪；
  - `missing`：未就绪项清单（含 optional 项，逐项带 `optional: true`；停用项也
    计入未就绪，`state: "disabled"`）；
  - `items`：固定用途全集（chat / embedding / rerank / vision），顺序稳定；
  - 每项字段：role / label / required / optional / state / code / reason /
    provider / model / fix。只出现渠道名、模型名与环境变量名，绝不出现密钥值。
  - 绑定渠道或模型显式停用（enabled: false）时 `state: "disabled"`，`code` 为
    `provider_disabled` / `model_disabled`，`reason` 点名停用对象；`enabled` 非
    布尔值按 `config_invalid` 报告（不静默转换）。

完全空配置（providers 为空、roles 为空、文件损坏）也必须能调用：此时每一项
都是 `missing`，`ready=false`，不抛异常。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping

from src.common import config_sources as _config_sources
from src.common import paths as _paths
from src.common import runtime_secrets as _runtime_secrets

_ENV_REF = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
SCHEMA_VERSION = 1


@dataclass(frozen=True)
class RoleSpec:
    """一个客户端可见的模型用途（required=False 即 optional）。"""

    role: str
    label: str
    required: bool
    fix: str


# 顺序固定 = 客户端渲染顺序；required 项缺失会阻塞对话，optional 项只影响增强能力。
ROLE_SPECS: tuple[RoleSpec, ...] = (
    RoleSpec(
        "chat", "对话模型", True,
        "在设置页绑定对话模型（渠道 + 模型名），并填写该渠道的 API Key",
    ),
    RoleSpec(
        "embedding", "向量模型", True,
        "在设置页绑定向量模型（embedding），用于知识库与记忆检索",
    ),
    RoleSpec(
        "rerank", "重排模型", False,
        "可选：绑定重排模型以启用检索精排；不绑定只影响精排，不影响对话",
    ),
    RoleSpec(
        "vision", "图片理解模型", False,
        "可选：绑定图片理解模型以支持图片上传识别；不绑定不影响文字对话",
    ),
)

_CODE_ROLE_NOT_CONFIGURED = "role_not_configured"
_CODE_PROVIDER_NOT_FOUND = "provider_not_found"
_CODE_PROVIDER_INCOMPLETE = "provider_incomplete"
_CODE_API_KEY_MISSING = "api_key_missing"
_CODE_API_KEY_INVALID = "api_key_invalid"
_CODE_ROLE_INVALID = "role_invalid"
_CODE_PROVIDER_AMBIGUOUS = "provider_ambiguous"
_CODE_CONFIG_UNAVAILABLE = "config_unavailable"
_CODE_CONFIG_INVALID = "config_invalid"
_CODE_PROVIDER_DISABLED = "provider_disabled"
_CODE_MODEL_DISABLED = "model_disabled"
_CODE_OK = "ok"
_DISABLED_FIX = "在设置页重新启用该渠道或模型，或在用途配置改绑其他可用模型"


def _source_label(sources) -> str:
    if sources.explicit is not None:
        return "explicit"
    if sources.local is not None and sources.local.is_file():
        return "local"
    if sources.tracked is not None and sources.tracked.is_file():
        return "tracked"
    return "missing"


def _providers(doc: Mapping) -> dict[str, Mapping]:
    """可用渠道表（墓碑 {deleted: true} 剔除；非映射条目保留给逐项报错）。"""
    raw = doc.get("providers")
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, Mapping] = {}
    for name, body in raw.items():
        if isinstance(body, Mapping) and body.get("deleted"):
            continue
        out[str(name)] = body  # type: ignore[assignment]
    return out


def _roles(doc: Mapping) -> dict:
    raw = doc.get("roles")
    return dict(raw) if isinstance(raw, Mapping) else {}


def _missing_item(spec: RoleSpec, code: str, reason: str, *,
                  provider: str | None = None, model: str | None = None,
                  state: str = "missing", fix: str | None = None) -> dict:
    return {
        "role": spec.role,
        "label": spec.label,
        "required": spec.required,
        "optional": not spec.required,
        "state": state,
        "code": code,
        "reason": reason,
        "provider": provider,
        "model": model,
        "fix": spec.fix if fix is None else fix,
    }


def _disabled_item(spec: RoleSpec, code: str, reason: str, *,
                   provider: str, model: str) -> dict:
    return _missing_item(
        spec, code, reason, provider=provider, model=model,
        state="disabled", fix=_DISABLED_FIX,
    )


def _enabled_issue(enabled: object, where: str) -> tuple[str, str] | None:
    """enabled 字段校验 → (code, reason)；None = 合法（缺省 true）。"""
    if not isinstance(enabled, bool):
        return (_CODE_CONFIG_INVALID, f"{where} 的 enabled 必须是布尔值（true/false）")
    return None


def _ready_item(spec: RoleSpec, provider: str, model: str, reason: str = "已就绪") -> dict:
    return {
        "role": spec.role,
        "label": spec.label,
        "required": spec.required,
        "optional": not spec.required,
        "state": "ready",
        "code": _CODE_OK,
        "reason": reason,
        "provider": provider,
        "model": model,
        "fix": "",
    }


def _resolve_binding(ref: object, provider_table: Mapping[str, Mapping],
                     default_provider: object) -> tuple[str | None, str | None, tuple[str, str] | None]:
    """角色值 → (provider, model, 错误)。错误 = (code, reason)。"""
    if isinstance(ref, Mapping):
        return None, None, (
            _CODE_ROLE_INVALID,
            "角色绑定必须是 'provider/模型名' 字符串（渠道维度绑定不受支持）",
        )
    text = str(ref or "").strip()
    if not text:
        return None, None, (_CODE_ROLE_NOT_CONFIGURED, "未绑定模型")
    head, sep, rest = text.partition("/")
    if sep:
        if not rest.strip():
            return None, None, (_CODE_ROLE_INVALID, "模型引用缺少模型名")
        provider = head.strip()
        if provider not in provider_table:
            return None, None, (
                _CODE_PROVIDER_NOT_FOUND,
                f"绑定的渠道 {provider or '（空）'} 不在渠道列表中（可能已被删除）",
            )
        return provider, rest.strip(), None
    default = None if default_provider is None else str(default_provider).strip()
    if default:
        if default not in provider_table:
            return None, None, (
                _CODE_PROVIDER_NOT_FOUND,
                f"default_provider={default} 不在渠道列表中",
            )
        return default, text, None
    if len(provider_table) == 1:
        provider = next(iter(provider_table))
        return provider, text, None
    return None, None, (
        _CODE_PROVIDER_AMBIGUOUS,
        "模型名未写渠道前缀，且存在多个渠道、没有 default_provider",
    )


def _provider_key_issue(body: object, provider: str, environ: Mapping[str, str],
                        secret_store) -> tuple[str, str] | None:
    """渠道密钥就绪判定 → 错误 (code, reason)；None = 已配置。

    只看「引用是否可解析」，从不返回密钥值；reason 只含变量名或 runtime 引用名。
    """
    if not isinstance(body, Mapping):
        return (_CODE_PROVIDER_INCOMPLETE, f"渠道 {provider} 的配置必须是映射")
    base_url = str(body.get("base_url") or "").strip()
    if not base_url:
        return (_CODE_PROVIDER_INCOMPLETE, f"渠道 {provider} 缺少 base_url")
    try:
        runtime_ref = _runtime_secrets.api_key_ref(body)
    except _runtime_secrets.SecretReferenceError as exc:
        return (_CODE_API_KEY_INVALID, f"渠道 {provider} 的密钥引用非法：{exc}")
    if runtime_ref:
        try:
            present = bool(secret_store.get(runtime_ref))
        except _runtime_secrets.SecretStoreError:
            return (_CODE_API_KEY_MISSING, "运行时密钥文件不可读，请重新保存 API Key")
        if not present:
            return (_CODE_API_KEY_MISSING, f"缺少运行时密钥 {runtime_ref}")
        return None
    raw = str(body.get("api_key") or "").strip()
    if not raw:
        return (_CODE_API_KEY_MISSING, f"渠道 {provider} 未配置 API Key")
    match = _ENV_REF.fullmatch(raw)
    if match:
        name = match.group(1)
        if not str(environ.get(name) or "").strip():
            return (_CODE_API_KEY_MISSING, f"缺少环境变量 {name}")
    return None


def _role_item(spec: RoleSpec, *, roles: Mapping, providers: Mapping,
               model_library: Mapping, default_provider: object,
               environ: Mapping[str, str], secret_store) -> dict:
    if spec.role not in roles or roles.get(spec.role) in (None, ""):
        return _missing_item(
            spec, _CODE_ROLE_NOT_CONFIGURED,
            f"未绑定{spec.label}（roles.{spec.role} 缺席）",
        )
    provider, model, issue = _resolve_binding(roles.get(spec.role), providers, default_provider)
    if issue is not None:
        return _missing_item(spec, issue[0], issue[1], provider=provider, model=model)
    if provider is None or model is None:
        return _missing_item(
            spec, _CODE_ROLE_INVALID, "模型绑定无法解析（请写成 provider/模型名）")
    body = providers.get(provider)
    if isinstance(body, Mapping) and "enabled" in body:
        enabled_issue = _enabled_issue(body.get("enabled"), f"渠道 {provider}")
        if enabled_issue is not None:
            return _missing_item(
                spec, enabled_issue[0], enabled_issue[1], provider=provider, model=model)
        if body.get("enabled") is False:
            return _disabled_item(
                spec, _CODE_PROVIDER_DISABLED, f"绑定的渠道 {provider} 已停用",
                provider=provider, model=model)
    lib_entry = model_library.get(f"{provider}/{model}")
    if isinstance(lib_entry, Mapping) and "enabled" in lib_entry:
        enabled_issue = _enabled_issue(lib_entry.get("enabled"), f"模型 {provider}/{model}")
        if enabled_issue is not None:
            return _missing_item(
                spec, enabled_issue[0], enabled_issue[1], provider=provider, model=model)
        if lib_entry.get("enabled") is False:
            return _disabled_item(
                spec, _CODE_MODEL_DISABLED, f"绑定的模型 {provider}/{model} 已停用",
                provider=provider, model=model)
    key_issue = _provider_key_issue(providers.get(provider), provider, environ, secret_store)
    if key_issue is not None:
        return _missing_item(spec, key_issue[0], key_issue[1], provider=provider, model=model)
    return _ready_item(spec, provider, model)


def build_setup_status(*, doc: Mapping | None = None, environ: Mapping[str, str] | None = None,
                       path: str | None = None) -> dict:
    """配置就绪状态（只读；doc 在场 = 管理桥合并视图，否则按运行时装载口径）。

    `path` 仅用于测试/维护脚本指名配置文件；`doc` 与 `path` 同时给出时以 doc 为准。
    """
    env = os.environ if environ is None else environ
    sources = _config_sources.models(env)
    source = "merged" if doc is not None else (
        "explicit" if path is not None else _source_label(sources))
    load_error: str | None = None
    if doc is None:
        try:
            from src.llm import providers as _llm_providers

            doc = _llm_providers.effective_document(path)
        except Exception as exc:  # noqa: BLE001 — 空/坏配置是合法状态，状态接口不炸
            doc = {}
            load_error = exc.__class__.__name__

    providers = _providers(doc if isinstance(doc, Mapping) else {})
    roles = _roles(doc if isinstance(doc, Mapping) else {})
    raw_library = doc.get("model_library") if isinstance(doc, Mapping) else None
    model_library: Mapping = raw_library if isinstance(raw_library, Mapping) else {}
    library_invalid = raw_library is not None and not isinstance(raw_library, Mapping)
    default_provider = (doc or {}).get("default_provider") if isinstance(doc, Mapping) else None
    secret_store = _runtime_secrets.RuntimeSecretStore(
        _paths.local_config_dir(env) / "secrets.local.yaml")

    items: list[dict] = []
    for spec in ROLE_SPECS:
        if load_error is not None:
            items.append(_missing_item(
                spec, _CODE_CONFIG_INVALID,
                f"模型配置文件不可用或格式错误（{load_error}）",
            ))
        elif library_invalid:
            items.append(_missing_item(
                spec, _CODE_CONFIG_INVALID,
                "模型配置格式错误（model_library 段必须是映射）",
            ))
        elif not providers:
            items.append(_missing_item(
                spec, _CODE_CONFIG_UNAVAILABLE,
                "还没有可用渠道（providers 为空），请先添加模型渠道",
            ))
        else:
            items.append(_role_item(
                spec, roles=roles, providers=providers,
                model_library=model_library,
                default_provider=default_provider, environ=env,
                secret_store=secret_store,
            ))

    missing = [item for item in items if item["state"] != "ready"]
    required_missing = [item["role"] for item in missing if item["required"]]
    ready = not required_missing
    if ready and missing:
        summary = "必需模型已就绪；可选能力尚未配置：" + "、".join(
            item["label"] for item in missing)
    elif ready:
        summary = "配置已就绪"
    else:
        summary = "还缺：" + "、".join(item["label"] for item in missing if item["required"])

    return {
        "schema_version": SCHEMA_VERSION,
        "ready": ready,
        "summary": summary,
        "missing": missing,
        "required_missing": required_missing,
        "items": items,
        "config": {
            "source": source,
            "providers": sorted(providers),
            "roles": {
                role: ref for role, ref in roles.items()
                if isinstance(ref, str) and ref.strip()
            },
        },
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


__all__ = ["ROLE_SPECS", "SCHEMA_VERSION", "build_setup_status"]
