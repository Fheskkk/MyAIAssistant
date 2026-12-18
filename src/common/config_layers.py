"""common/config_layers.py ——models/speech/image 两层配置合成（纯函数，零 I/O）。

我是：tracked 出厂默认（configs/models.yaml、speech.yaml、image.yaml）与本机
覆盖层（*.local.yaml）在运行时装载器、管理桥合并视图与 config_lifecycle 体检
三处共用的合成口径。我不是：读写文件（调用方读好文档再交给我——src/llm/ 等
禁写单元可安全导入），不做语义校验（装载器/体检自持）。

自动发现的覆盖层一律逐层继承 tracked：
  - providers 逐条合并（覆盖层同名整条取代；`{deleted: true}` 影删墓碑剔除
    tracked 同名，且墓碑本身不进结果）；
  - roles 逐键合并（覆盖层优先）；
  - speech params 按子段（tts）逐键合并；
  - 其余顶层键由覆盖层同名键整段取代（default_provider/model_caps/routing 等，
    与 ProviderAdminBridge.merged_document 同语义）；
  - tracked 后续新增的可选默认自动流入，不被覆盖层遮蔽。

显式指名文件仍由调用方整体装载，不经过本模块合成。
"""

from __future__ import annotations

from src.common import config_version as cv

LAYERED_FAMILIES = ("models", "speech", "image")
LAYERED = "layered"


def _section(doc: dict, key: str) -> dict:
    value = doc.get(key)
    return value if isinstance(value, dict) else {}


def _merge_providers(tracked: dict, local: dict) -> dict:
    providers: dict = {}
    for name, body in _section(tracked, "providers").items():
        if isinstance(body, dict) and not body.get("deleted"):
            providers[str(name)] = dict(body)
    for name, body in _section(local, "providers").items():
        if not isinstance(body, dict):
            providers[str(name)] = body  # 非映射原样交装载器严格拒绝（不静默吞）
            continue
        if body.get("deleted"):
            providers.pop(str(name), None)
            continue
        providers[str(name)] = dict(body)
    return providers


def merge_models(tracked: dict, local: dict) -> dict:
    """models 合成（与 ProviderAdminBridge.merged_document 同语义）。"""
    tracked = tracked if isinstance(tracked, dict) else {}
    local = local if isinstance(local, dict) else {}
    doc = {**tracked, **local}
    doc["providers"] = _merge_providers(tracked, local)
    roles = {k: v for k, v in _section(tracked, "roles").items() if isinstance(k, str)}
    roles.update({k: v for k, v in _section(local, "roles").items() if isinstance(k, str)})
    doc["roles"] = roles
    return doc


def merge_speech(tracked: dict, local: dict) -> dict:
    """speech 合成：providers/roles 同 models；params 按子段逐键合并。"""
    tracked = tracked if isinstance(tracked, dict) else {}
    local = local if isinstance(local, dict) else {}
    doc = merge_models(tracked, local)
    params: dict = {}
    for source in (tracked, local):
        raw = source.get("params")
        if not isinstance(raw, dict):
            continue
        for sub, body in raw.items():
            if isinstance(body, dict) and isinstance(params.get(sub), dict):
                params[sub] = {**params[sub], **body}
            else:
                params[sub] = dict(body) if isinstance(body, dict) else body
    if params or "params" in doc:
        doc["params"] = params
    return doc


def merge_image(tracked: dict, local: dict) -> dict:
    """image 合成：providers 逐条合并 + 墓碑剔除，generate 等其余顶层键
    覆盖层优先——与 models 同语义（image 无 roles 段：两侧都没有则不造空段）。"""
    doc = merge_models(tracked, local)
    if "roles" not in (tracked or {}) and "roles" not in (local or {}):
        doc.pop("roles", None)
    return doc


_MERGERS = {"models": merge_models, "speech": merge_speech, "image": merge_image}


def compose(family: str, tracked: dict | None, local: dict | None,
            source: object = "<覆盖层>") -> tuple[dict, str]:
    """→ (运行时生效文档, 来源)。local 为 None = 覆盖层缺席（来源 "tracked"）。"""
    if family not in _MERGERS:
        raise KeyError(family)
    if local is None:
        return (tracked if isinstance(tracked, dict) else {}), "tracked"
    cv.ensure_supported(local, source)
    return _MERGERS[family](tracked or {}, local), LAYERED
