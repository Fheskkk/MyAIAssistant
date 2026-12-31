"""llm/provider_admin.py ——模型与渠道自助管理桥。

我是：provider/key 写面 API 的领域桥——web 端点族（/config/providers|roles）经
鸭子面调本模块，全部 I/O 走注入缝（overlay_path / http_get / reload_hook /
client_factory / environ），web 适配器零 import 本单元（adapters 鸭子面消费，
装配根 main 接线）。我不是：装载器（装载语义归 llm/providers）、不是事件源
（写面零事件发射——密钥零泄漏由「无事件」结构性保证）、不是前端面板（归口）。

密钥纪律（红线，全模块最高红线）：
- yaml（含 overlay）只写 `${ENV_VAR}` 或 `runtime:providers/<name>` 引用；
  API 收到的明文 key 唯一落点 = 外置配置根的 `secrets.local.yaml`；
- `.env` 由管理员维护，本桥不创建、不更新、不删除其中任何行，也不把运行时
  Key 注入 environ；条目里已有的 `${ENV_VAR}` 引用继续有效，主动提交新 Key
  才改写为 runtime 引用；
- 密钥值永不进日志/响应体/事件流/异常报文——所有 4xx/5xx 报文只指名字段与
  provider 名，零回显。

tracked 纪律：tracked = `overlay_path` 同级 `models.yaml`（注入即
随注入走）。写面只落 overlay（configs/models.local.yaml）：tracked 声明的改删
以 local 同名覆盖条目 / 影删条目（`deleted: true`，MCP 同型）表达，tracked 文件
逐字不动。

热重载语义（接口契约）：写面成功 = 先 `client_factory`
（非 None 则按受影响角色新绑定重建，参数含 role/provider/model 痕迹）后
`reload_hook`（非 None 则尾随调）；序：secrets → overlay → 回调。任一
回调异常 → (500, 带说明) 且 overlay 已落盘（重启自愈）、旧客户端保留（装配根
语义）；两缝皆 None = 静默跳过仍 2xx。

运行时密钥不进入环境映射；热重载经 runtime 引用从 secrets 文件读取新值。

删除守卫：守卫覆盖**解析后引用全域三腿**（见 delete_provider /
_delete_guard_rejection）：①任一角色（合并 roles 视图全集）显式绑定首段 ==
name；②default_provider == name（裸名绑定的解析目标）；③存在裸名绑定 ∧
default_provider 缺席 ∧ 合并 providers 恰一个且 == name（单 provider 推断腿）
——删除不许产生悬空绑定：resolve_role 只回退**角色缺席**（UnknownRoleError），
悬空绑定是 RuntimeError 原样上抛，经 _pa_build_role_client 装配的角色失败即炸
启动（task_runner 降级 None、injection_guard 降级放行不炸）。已存在的悬空绑定
由装载脸诚实错误点名，修复 = 覆盖层手工改绑/摘墓碑，不自动改绑。

api_key_set 判定：字面量非空、环境引用可取或 runtime 密钥存在 → true；
引用缺失、损坏或双引用 → false（视图如实呈现，不回显秘密）。

模型库（加法面，元数据）：覆盖层 `model_library` 段持久化用户主动入库的
模型（ref = "provider/模型名"，模型名即调用参数名）与标签/价格（分类、输入/
输出模态、输入/输出/缓存写入/缓存命中 5m/1h 五档价格、币种 currency 与可选
谷时价 off_peak）。本段不参与角色绑定（装载器只读取其 `enabled` 启停字段；
顶层未知段其余内容忽略），写面仅在启停变化时触发热重载，但角色持久化改绑
要求完整 ref 已在本段内；渠道删除时连带清理该渠道条目。

渠道计费方式 `providers.<name>.billing`：api（按量，缺省）| plan（套餐）；
套餐渠道只在用量统计里计 plan_calls、不算花费。参考价查询（lookup_prices）
按渠道 base_url 从 models.dev 取公开目录（进程内缓存 6h），只读降级不阻塞。

启停（enabled，缺省 true 旧配置零迁移）：provider 条目与 model_library 条目
各支持布尔 `enabled`；写面只接受布尔（非布尔 400，不静默转换），缺省保留旧值；
允许停用仍被角色绑定的渠道/模型（运行期失败关闭、不回退其他渠道/模型，状态
接口/设置页给出停用原因），启用后恢复。`set_role` 拒绝绑定已停用的渠道或模型。

配置托管角色（CONFIG_MANAGED_ROLES = embedding / rerank）：向量与重排模型是
「稳定的基础设施」而非日常用途切换项——只在 models.yaml / 覆盖层 roles 段维护，
改绑 = 改配置文件 + 重启（启动对账发现向量空间身份与配置不符即清空重建，
见 storage/pg_embedding_spaces.EmbeddingSpaceService.reconcile_configured）。
`set_role` 对这两个角色一律 400（设置页只展示、不改绑）；启停闸仍覆盖它们
（停用其渠道/模型 = 运行期失败关闭，热载换出）。

余额探测（fetch_balance）为尽力而为的通用面：按常见端点序尝试并归一
OpenAI / DeepSeek / SiliconFlow / One-API 系响应，全部未命中 = 200
available=false（能力缺席不是错误）。

离线测试纪律：全部 I/O 缝可注入——单测注入 tmp_path 路径 + fake http_get +
隔离 environ 映射，CI 零网络零真实 configs 写入；缺省 environ = os.environ
仅真实装配（main）触达。
"""

from __future__ import annotations

import asyncio
import contextvars
import copy
import functools
import os
import re
import threading
import time
import unicodedata
from pathlib import Path

import yaml
from loguru import logger

from src.common import config_io as _config_io
from src.common import config_version as _config_version
from src.common import paths as _paths
from src.common import runtime_secrets as _runtime_secrets
from src.llm import dialects as _dialects
from src.llm import health as _health
from src.llm import pricing as _pricing
from src.llm import reference_prices as _reference_prices
from src.llm import registry as _registry

# provider 名规则（小写字母/数字/下划线）——**内部 ID**：创建后不可改，继续充当
# 配置键、密钥键、模型 ref 前缀、角色绑定、健康键、向量空间身份与 URL 路径。
_NAME_RE = re.compile(r"^[a-z0-9_]+$")
# 显示名（display_name）规则：可中文/空格/括号，去首尾空白后最长 40 字符，
# 拒绝控制字符；只进视图与 UI，绝不进任何键（改名不动 id、密钥、模型绑定、
# 健康与向量空间身份），重名允许（前端用 id 消歧）。
_DISPLAY_NAME_MAX = 40
# 环境变量引用形态（整值引用面——与 llm/providers._ENV_REF_PATTERN 同形约定）
_ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
# base_url 协议白名单（OpenAI 协议唯一形态：http(s) URL）
_URL_SCHEMES = ("http", "https")

# 渠道预设（数据层，零密钥）：首次接入的填表引导。与 provider_registry.yaml 的
# 「能力/方言知识」生命周期不同（后者 schema 冻结、随版本走），故独立成文件
# （configs/channel_presets.yaml）。自定义卡由前端固定排第一，不进本表；
# 按量 API 与 Coding Plan 套餐平铺同一数组（按文件顺序展示，不设推荐式字段）。
_PRESETS_NAME = "channel_presets.yaml"
_PRESETS_SCHEMA_VERSION = 1
_PRESET_MODEL_STRATEGIES = ("api", "manual", "none")

# 单次写操作的当前落盘阶段与“前一步已成功”标记（ContextVar 避免并发请求串状态）。
_WRITE_STAGE = contextvars.ContextVar("provider_write_stage", default="配置文件")
_WRITE_PARTIAL = contextvars.ContextVar("provider_write_partial", default=False)

# 角色白名单缺省（规格点名角色集；main 装配传实际装配角色集覆盖）
DEFAULT_KNOWN_ROLES = frozenset({
    "chat", "soul_refine", "soul_review", "compress",
    "injection_guard", "task_runner",
    "vision", #  第七角色（图片转写；缺席 = POST /images 走半面或 503）
    "embedding", #  第八角色（向量库；配置托管——set_role 拒绝，见 CONFIG_MANAGED_ROLES）
    "rerank", # 检索重排（配置托管——须绑定「重排」类模型；缺席 = 不重排，不回退聊天模型）
})

# 配置托管角色：只在配置文件维护（models.yaml / 覆盖层 roles 段），设置页写面
# 一律拒绝——向量/重排模型是稳定基础设施，改绑走「改文件 + 重启」，由启动对账
# 处理向量空间身份变化。启停闸不受此限（停用其渠道/模型仍即时生效）。
CONFIG_MANAGED_ROLES = frozenset({"embedding", "rerank"})
_CONFIG_MANAGED_MESSAGE = (
    "{role} 模型在配置文件里维护（models.yaml 或 models.local.yaml 的 roles.{role}），"
    "不在设置页改绑：请修改配置文件后重启服务；更换向量模型后启动时会自动清空"
    "旧向量并重新嵌入")

# overlay / tracked 固定文件名（tracked = overlay 同级）
_TRACKED_NAME = "models.yaml"

# 模型库段键与值域（标签/价格元数据；装载器不读此段——顶层未知段容忍）。
# 模型名即调用参数名（不做展示名映射）；ref = "provider/模型名"。
_LIBRARY_KEY = "model_library"
_MODEL_CATEGORIES = ("文本", "视觉", "语音", "向量", "重排", "其他")
_INPUT_MODALITIES = ("文本", "图片", "音频", "视频")
_OUTPUT_MODALITIES = ("文本", "图片", "音频", "视频", "向量")
_PRICE_KEYS = _pricing.PRICE_KEYS

# 通用余额探测端点（按序尽力尝试；命中任一可识别字段即返回。
# 覆盖 OpenAI / DeepSeek / SiliconFlow / One-API 系中转站的常见形态）
_BALANCE_ENDPOINTS = (
    ("/dashboard/billing/credit_grants", "OpenAI 赠金"),
    ("/user/balance", "通用余额"),
    ("/user/info", "通用账户"),
    ("/api/user/self", "One-API 账户"),
    ("/api/user/dashboard", "One-API 面板"),
)


def _enabled_flag(value: object) -> bool:
    """启停标志读取面：缺省/非布尔按 true（旧配置零迁移；非法值由装载器与
    config_lifecycle 拒绝，写面拒绝非布尔载荷，这里不静默改写落盘内容）。"""
    return value if isinstance(value, bool) else True


def _as_number(value: object) -> float | None:
    """余额/价格数值宽容解析：bool/None/不可解析字符串 → None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _parse_balance_body(body: object) -> dict | None:
    """余额响应归一：DeepSeek balance_infos / OpenAI credit_grants /
    SiliconFlow balance / One-API quota 四族；识别不到 → None。"""
    if not isinstance(body, dict):
        return None
    nodes: list[dict] = [body]
    data = body.get("data")
    if isinstance(data, dict):
        nodes.append(data)
    elif isinstance(data, list):
        nodes.extend(item for item in data if isinstance(item, dict))
    for node in nodes:
        infos = node.get("balance_infos")
        if isinstance(infos, list):
            for info in infos:
                if not isinstance(info, dict):
                    continue
                balance = _as_number(info.get("total_balance"))
                if balance is None:
                    continue
                parsed = {
                    "balance": balance,
                    "currency": str(info.get("currency") or "CNY"),
                }
                granted = _as_number(info.get("granted_balance"))
                topped_up = _as_number(info.get("topped_up_balance"))
                if granted is not None:
                    parsed["granted"] = granted
                if topped_up is not None:
                    parsed["topped_up"] = topped_up
                return parsed
        for key, currency in (
            ("total_available", "USD"),
            ("total_balance", "USD"),
            ("available_balance", "CNY"),
            ("balance", "CNY"),
            ("remaining", "CNY"),
            ("remain", "CNY"),
        ):
            balance = _as_number(node.get(key))
            if balance is None:
                continue
            parsed = {
                "balance": balance,
                "currency": str(node.get("currency") or currency),
            }
            used = _as_number(node.get("total_used"))
            if used is None:
                used = _as_number(node.get("used"))
            if used is not None:
                parsed["used"] = used
            return parsed
        quota = _as_number(node.get("quota"))
        if quota is not None:
            parsed = {
                "balance": round(quota / 500000, 6),
                "currency": "USD",
                "unit": "One-API quota（500000 quota = 1 USD）",
            }
            used_quota = _as_number(node.get("used_quota"))
            if used_quota is not None:
                parsed["used"] = round(used_quota / 500000, 6)
            return parsed
        hard_limit = _as_number(node.get("hard_limit_usd"))
        if hard_limit is not None:
            return {
                "limit": hard_limit,
                "currency": "USD",
                "note": "仅返回订阅上限，非剩余余额",
            }
    return None


# ----------------------------------------------------------------- 渠道预设校验

_PRESET_KEYS = frozenset({
    "id", "label", "vendor", "base_url", "auth", "model_list",
})
_PRESET_MODEL_LIST_KEYS = frozenset({
    "strategy", "endpoint", "models", "confirmed",
})
_VENDOR_RE = re.compile(r"^[a-z0-9_]+$")


def _preset_text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where} 须为非空字符串")
    return value.strip()


def _preset_https(value: object, where: str) -> str:
    """预设地址只收 https（避免明文降级；预设不是本机配置，不出现 http 端点）。"""
    text = _preset_text(value, where)
    if not text.startswith("https://"):
        raise ValueError(f"{where} 须为 https 地址：{text}")
    return text


def _preset_object(value: object, where: str, allowed: frozenset) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{where} 须为映射，实得 {type(value).__name__}")
    extra = sorted(str(key) for key in value if key not in allowed)
    if extra:
        raise ValueError(f"{where} 含 schema 外键 {extra}（键集冻结）")
    return value


def _parse_preset_model_list(value: object, where: str) -> dict:
    """模型清单事实声明：api = 官方已核实可直接拉取；manual = 需手填；
    none = 不提供。未核实（confirmed=false）的接口必须留空——预设不猜接口。"""
    body = _preset_object(value, where, _PRESET_MODEL_LIST_KEYS)
    strategy = _preset_text(body.get("strategy"), f"{where}.strategy")
    if strategy not in _PRESET_MODEL_STRATEGIES:
        raise ValueError(
            f"{where}.strategy 值域外：{strategy}（{'/'.join(_PRESET_MODEL_STRATEGIES)}）")
    endpoint = body.get("endpoint")
    if endpoint is not None:
        endpoint = _preset_text(endpoint, f"{where}.endpoint")
        if not endpoint.startswith("/"):
            raise ValueError(f"{where}.endpoint 须以 / 开头：{endpoint}")
    confirmed = body.get("confirmed")
    if not isinstance(confirmed, bool):
        raise ValueError(f"{where}.confirmed 须为布尔（模型列表接口是否已核实）")
    if endpoint is not None and not confirmed:
        raise ValueError(
            f"{where}：未核实的模型列表接口必须写 endpoint: null（预设不猜接口）")
    if strategy == "api" and endpoint is None:
        raise ValueError(f"{where}：strategy=api 时必须给出已核实的 endpoint")
    if strategy != "api" and endpoint is not None:
        raise ValueError(f"{where}：strategy={strategy} 时 endpoint 必须为 null")
    models = body.get("models") or []
    if not isinstance(models, list) or any(
            not isinstance(item, str) or not item.strip() for item in models):
        raise ValueError(f"{where}.models 须为字符串列表")
    return {
        "strategy": strategy,
        "endpoint": endpoint,
        "models": [item.strip() for item in models],
        "confirmed": confirmed,
    }


def _parse_channel_presets(doc: object) -> dict:
    """configs/channel_presets.yaml → {schema_version, presets}。

    预设平铺：按量 API 与 Coding Plan/套餐端点同数组、按文件顺序展示（套餐不置顶、
    不默认选中，只靠 `id`/`label` 陈述事实）。任何结构/值域违例 →
    ValueError（调用侧降级空表 + error 日志）。"""
    body = _preset_object(doc, "渠道预设顶层", frozenset({"schema_version", "presets"}))
    if body.get("schema_version") != _PRESETS_SCHEMA_VERSION:
        raise ValueError(
            f"渠道预设 schema_version 须为 {_PRESETS_SCHEMA_VERSION}，"
            f"实得 {body.get('schema_version')!r}")
    raw_presets = body.get("presets")
    if not isinstance(raw_presets, list) or not raw_presets:
        raise ValueError("渠道预设 presets 须为非空列表")
    presets: list[dict] = []
    seen: set[str] = set()
    for index, item in enumerate(raw_presets):
        where = f"presets[{index}]"
        entry = _preset_object(item, where, _PRESET_KEYS)
        preset_id = _preset_text(entry.get("id"), f"{where}.id")
        if not _NAME_RE.fullmatch(str(preset_id)):
            raise ValueError(f"{where}.id 非法（须匹配 ^[a-z0-9_]+$）：{preset_id}")
        if preset_id in seen:
            raise ValueError(f"{where}.id 重复：{preset_id}")
        seen.add(preset_id)
        vendor = _preset_text(entry.get("vendor"), f"{where}.vendor")
        if not _VENDOR_RE.fullmatch(str(vendor)):
            raise ValueError(f"{where}.vendor 非法（须匹配 ^[a-z0-9_]+$）：{vendor}")
        auth = _preset_text(entry.get("auth"), f"{where}.auth")
        if auth != "bearer":
            raise ValueError(f"{where}.auth 目前只支持 bearer，实得 {auth}")
        presets.append({
            "id": preset_id,
            "label": _preset_text(entry.get("label"), f"{where}.label"),
            "vendor": vendor,
            "base_url": _preset_https(entry.get("base_url"), f"{where}.base_url"),
            "auth": auth,
            "model_list": _parse_preset_model_list(
                entry.get("model_list"), f"{where}.model_list"),
        })
    return {"schema_version": _PRESETS_SCHEMA_VERSION, "presets": presets}


# ----------------------------------------------------------------- 解析缓存


class _YamlSnapshot:
    """单个 YAML 文件按原文缓存的解析结果（只读缓存，读面取副本）。"""

    __slots__ = ("doc", "healthy", "parse_error", "version_error")

    def __init__(self, doc: dict | None, healthy: bool, *,
                 parse_error: str | None = None,
                 version_error: _config_version.ConfigVersionError | None = None) -> None:
        self.doc = doc
        self.healthy = healthy
        self.parse_error = parse_error
        self.version_error = version_error


_MISSING_YAML = _YamlSnapshot(None, True)


# ----------------------------------------------------------------- 桥本体


class ProviderAdminBridge:
    """provider/key 自助管理桥（接口契约字面签名 + known_roles）。

    overlay_path：必注入（测试 tmp_path；真实装配 = 覆盖层根下的
    models.local.yaml）。tracked = overlay 同级 models.yaml。
    http_get：活拉取注入缝（fake transport，CI 零网络；缺省 None → list_models
    502 声明缺席）。reload_hook / client_factory：装配根热载缝（main 注入）。
    environ：环境映射缝（缺省 os.environ——真实装配用；测试注入隔离映射）。
    known_roles：set_role 白名单缝（缺省 = 规格点名角色集）。
    """

    def __init__(self, overlay_path, *, http_get=None,
                 reload_hook=None, client_factory=None, environ=None,
                 known_roles=None, tracked_path=None, secrets_path=None,
                 presets_path=None) -> None:
        self._overlay_path = Path(overlay_path)
        secrets_file = (Path(secrets_path) if secrets_path is not None
                        else self._overlay_path.parent / "secrets.local.yaml")
        self._secrets = _runtime_secrets.RuntimeSecretStore(secrets_file)
        # tracked 出厂默认：缺省 overlay 同级；覆盖层根外置
        # （ASSISTANT_LOCAL_CONFIG_DIR）时装配根显式注入代码目录下的 tracked 文件
        self._tracked_path = (Path(tracked_path) if tracked_path is not None
                              else self._overlay_path.parent / _TRACKED_NAME)
        # 渠道预设：数据层文件，永远取代码目录 configs/（不进覆盖层族）
        self._presets_path = (Path(presets_path) if presets_path is not None
                              else _paths.TRACKED_CONFIG_DIR / _PRESETS_NAME)
        self._http_get = http_get
        self._reload_hook = reload_hook
        self._client_factory = client_factory
        self._environ = os.environ if environ is None else environ
        self._known_roles = frozenset(
            known_roles) if known_roles is not None else DEFAULT_KNOWN_ROLES
        # models.dev 参考价进程内缓存（成功 TTL 6h / 失败 60s；不落盘）
        self._reference_cache: tuple[float, dict] | None = None
        self._reference_failure_until = 0.0
        # 配置文件解析缓存：路径 → (原文, 解析快照)。原文不变就复用解析结果，
        # 避免每次视图/合并都重新 yaml.safe_load（58KB 覆盖层一次约 200ms）。
        # 读面拿深拷贝，写面改自己的副本并在落盘后清缓存。
        self._yaml_cache: dict[Path, tuple[str, _YamlSnapshot]] = {}
        self._yaml_cache_guard = threading.Lock()

    # ------------------------------------------------------------- 写盘错误边界

    @staticmethod
    def _write_failure(exc: Exception, target: str, *, partial: bool = False) -> tuple[int, dict]:
        """配置写盘失败 → 安全 JSON（不回显路径、原始异常或任何配置值）。"""
        hint = _config_io.write_error_hint(exc)
        partial_note = "；此前的配置步骤可能已部分生效，请刷新渠道列表核对" if partial else ""
        message = f"{target}写入失败：{exc.__class__.__name__}；{hint}{partial_note}"
        logger.warning("provider 管理配置写盘失败：target={} error={!r}", target, exc)
        return 503, {"error": message, "code": "config_write_failed"}

    def _guard_writes(func):
        """写方法统一兜底 OSError；具体操作在各方法内用 _write_stage 标记。"""
        @functools.wraps(func)
        def wrapper(self, *args, **kwargs):
            stage_token = _WRITE_STAGE.set("配置文件")
            partial_token = _WRITE_PARTIAL.set(False)
            try:
                return func(self, *args, **kwargs)
            except _runtime_secrets.SecretReferenceError as exc:
                note = ("；此前的配置步骤可能已部分生效，请刷新渠道列表核对"
                        if _WRITE_PARTIAL.get() else "")
                return 400, {"error": f"密钥引用非法：{exc}{note}",
                             "code": "invalid_key_reference"}
            except (OSError, _runtime_secrets.SecretStoreError) as exc:
                return self._write_failure(
                    exc, _WRITE_STAGE.get(), partial=_WRITE_PARTIAL.get())
            finally:
                _WRITE_PARTIAL.reset(partial_token)
                _WRITE_STAGE.reset(stage_token)
        return wrapper

    # ------------------------------------------------------------- 配置读取

    def _yaml_snapshot(self, path: Path) -> _YamlSnapshot:
        """按文件原文缓存解析结果（线程安全；外部改文件后按原文变化自动重解析）。"""
        if not path.is_file():
            return _MISSING_YAML
        try:
            text = path.read_text(encoding="utf-8")
        except Exception as exc:  # noqa: BLE001 — 读失败按坏档（与解析失败同型）
            return _YamlSnapshot(None, False, parse_error=repr(exc))
        with self._yaml_cache_guard:
            cached = self._yaml_cache.get(path)
        if cached is not None and cached[0] == text:
            return cached[1]
        snapshot = self._parse_yaml(path, text)
        with self._yaml_cache_guard:
            current = self._yaml_cache.get(path)
            if current is not None and current[0] == text:
                snapshot = current[1]  # 并发下同内容只留一份解析结果
            else:
                self._yaml_cache[path] = (text, snapshot)
        return snapshot

    def _parse_yaml(self, path: Path, text: str) -> _YamlSnapshot:
        try:
            raw = yaml.safe_load(text)
        except Exception as exc:  # noqa: BLE001 — 坏档 = 健康位 False（不炸查询面）
            return _YamlSnapshot(None, False, parse_error=repr(exc))
        try:
            _config_version.ensure_supported(raw, path)
        except _config_version.ConfigVersionError as exc:  # 未来版本 = 坏档
            return _YamlSnapshot(None, False, version_error=exc)
        return _YamlSnapshot(raw if isinstance(raw, dict) else {}, True)

    def _read_yaml_doc(self, path: Path) -> tuple[dict | None, bool]:
        """yaml 文档读取：(doc, healthy)。缺席 → (None, True)（缺席容忍面）；
        解析失败 → (None, False)（坏档——查询面降级、写面拒绝的判别源）。
        返回副本：调用方（尤其写面）可自由修改，不会污染缓存。"""
        snapshot = self._yaml_snapshot(path)
        if not snapshot.healthy:
            if snapshot.version_error is not None:
                logger.warning("provider 管理配置版本不受支持（坏档降级）：{}", snapshot.version_error)
            else:
                logger.warning(
                    "provider 管理配置解析失败（坏档降级）：{}：{}",
                    path, snapshot.parse_error or "读取失败")
            return None, False
        if snapshot.doc is None:
            return None, True
        return copy.deepcopy(snapshot.doc), True

    def _ensure_supported_versions(self) -> None:
        """装载兜底面（merged_document）的版本闸：覆盖层/tracked 任一为未来或非法
        版本 → ConfigVersionError 上抛（查询面仍按坏档降级；装载面绝不把未来版本
        覆盖层当空表、静默回落 tracked 渠道）。YAML 损坏不在此拦截（坏档语义不变）。"""
        for path in (self._overlay_path, self._tracked_path):
            snapshot = self._yaml_snapshot(path)
            if snapshot.version_error is not None:
                error = snapshot.version_error
                raise type(error)(*error.args)  # 新实例：不复用缓存里的异常对象

    def _overlay_doc(self) -> tuple[dict, bool]:
        doc, healthy = self._read_yaml_doc(self._overlay_path)
        return (doc or {}), healthy

    def _tracked_doc(self) -> dict:
        doc, _ = self._read_yaml_doc(self._tracked_path)
        return doc or {}

    @staticmethod
    def _providers_section(doc: dict) -> dict:
        section = doc.get("providers")
        return section if isinstance(section, dict) else {}

    @staticmethod
    def _roles_section(doc: dict) -> dict:
        section = doc.get("roles")
        return section if isinstance(section, dict) else {}

    @staticmethod
    def _attached_section(doc: dict, key: str) -> dict:
        """写侧段引用：段缺席/形态坏时新建映射并挂载回文档（读侧 _*_section
        返回的可能是脱钩副本——写面必须经此保证变更落进 overlay 文档）。"""
        section = doc.get(key)
        if not isinstance(section, dict):
            section = {}
            doc[key] = section
        return section

    def _merged_providers(self, overlay: dict, tracked: dict) -> dict:
        """providers 段合并（local > tracked，影删条目吞掉 tracked 同名——
        MCP 桥 load_server_views 同型）。返回 name → (entry, source)。"""
        merged: dict[str, tuple[dict, str]] = {}
        for name, body in self._providers_section(tracked).items():
            if isinstance(body, dict):
                merged[str(name)] = (dict(body), "tracked")
        for name, body in self._providers_section(overlay).items():
            if not isinstance(body, dict):
                continue
            name = str(name)
            if body.get("deleted"):
                merged.pop(name, None)  # 影删：吞掉 tracked 同名
                continue
            merged[name] = (dict(body), "local")
        return merged

    def merged_document(self) -> dict:
        """tracked ⊕ 覆盖层合并装载视图（装配根热载/重启兜底装载的消费面；
        与 view_providers 同源合并语义）：providers 逐条合并（影删剔除），
        roles 逐键合并（local > tracked），其余顶层键（default_provider/
        model_caps/routing 等）overlay 值优先。坏档降级该层为空表（查询面
        不炸——返回值仅供装载兜底，坏档由 loader 优先路径先行暴露）。"""
        self._ensure_supported_versions()
        overlay, overlay_ok = self._overlay_doc()
        tracked = self._tracked_doc()
        doc: dict = dict(tracked)
        if overlay_ok:
            doc.update(overlay)  # 顶层键 overlay 优先（section 级覆盖）
        providers: dict = {}
        for name, (entry, _source) in self._merged_providers(overlay, tracked).items():
            providers[name] = entry
        doc["providers"] = providers
        roles: dict = {}
        roles.update({k: v for k, v in self._roles_section(tracked).items()
                      if isinstance(k, str)})
        if overlay_ok:
            roles.update({k: v for k, v in self._roles_section(overlay).items()
                          if isinstance(k, str)})
        doc["roles"] = roles
        return doc

    # ------------------------------------------------------------- 视图面

    def view_providers(self) -> list[dict]:
        """合并视图（零密钥值）：[{name, id, display_name, base_url,
        api_key_set, env_var, api_key_ref, source, enabled, health}]。`name` 保留为
        兼容别名、`id` 是同一值（内部标识创建后不可改）；`display_name` 缺席/空 =
        回落 id（旧配置零迁移）；`enabled` 缺省 true（仅显式 false = 停用，运行期
        不可用但不从台账隐藏）。overlay 坏档 → 降级空表 + warning（查询面不炸——
        错误与边界）。"""
        overlay, overlay_ok = self._overlay_doc()
        if not overlay_ok:
            logger.warning("provider 管理覆盖层坏档，视图降级空表（查询面不炸）：{}",
                           self._overlay_path)
            return []
        tracked = self._tracked_doc()
        rows: list[dict] = []
        for name, (entry, source) in self._merged_providers(overlay, tracked).items():
            raw = str(entry.get("api_key") or "")
            match = _ENV_REF_RE.fullmatch(raw.strip())
            row = {
                "name": name,
                # 内部 ID（= name）：密钥键/模型 ref/健康键/向量空间身份仍用它。
                "id": name,
                # 展示名：可中文、可改、可重名；空 = 回落到 id。
                "display_name": str(entry.get("display_name") or "").strip() or name,
                "base_url": str(entry.get("base_url") or ""),
                "api_key_set": self._api_key_set(entry, source),
                "env_var": match.group(1) if match else None,
                "api_key_ref": _runtime_secrets.display_api_key_ref(entry),
                "source": source,
                # 启停：缺省 true（旧配置零迁移）；显式 false = 停用（运行期拒绝调用）。
                "enabled": _enabled_flag(entry.get("enabled")),
                # 计费方式：api（按量，缺省）| plan（套餐；花费统计不计金额）。
                "billing": _pricing.normalize_billing(entry.get("billing")),
                # 运行期渠道/模型健康（错误码/冷却/下次探测）；无错误 = ok。
                "health": _health.provider_health(name),
            }
            rows.append(row)
        return rows

    def view_channel_presets(self) -> dict:
        """渠道预设清单（GET /config/channel-presets 数据源，零密钥）。

        数据源 = 代码目录 configs/channel_presets.yaml（tracked 数据层，不进覆盖层
        族、不参与装载）。返回 {schema_version, presets}：预设平铺（按量 API 与
        Coding Plan 套餐同数组，顺序即文件顺序；自定义卡由前端固定排第一，不在
        本表）。每项只含事实字段 id/label/vendor/base_url/auth/model_list（
        label 自带「API / Code」区分）；不设说明/推荐字段，套餐也不默认选中。
        文件缺失/坏档 → 空表 + error 日志（查询面不炸：预设只是填表引导）。"""
        try:
            doc = yaml.safe_load(self._presets_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            logger.error("渠道预设数据缺失（tracked 出厂数据，缺失 = 安装损坏）：{}",
                         self._presets_path)
            return {"schema_version": _PRESETS_SCHEMA_VERSION, "presets": []}
        except Exception as exc:  # noqa: BLE001 — 坏档降级空表（查询面不炸）
            logger.error("渠道预设数据不可读，视图降级空表：{!r}", exc)
            return {"schema_version": _PRESETS_SCHEMA_VERSION, "presets": []}
        try:
            return _parse_channel_presets(doc)
        except ValueError as exc:
            logger.error("渠道预设数据非法，视图降级空表：{}", exc)
            return {"schema_version": _PRESETS_SCHEMA_VERSION, "presets": []}

    def view_registry_vendors(self) -> list[dict]:
        """服务商注册表只读厂商清单（GET /config/providers 顶层加法字段
        `registry_vendors` 的数据源——语音 available_vendors 同型；数据源 =
        configs/provider_registry.yaml，零密钥）。注册表坏 = 空表 + error 日志
        （查询面不炸——拒绝装配归装配根，这里只是展示）。"""
        try:
            return _registry.get_registry().vendor_rows()
        except _registry.RegistryError as exc:
            logger.error("服务商注册表不可用，厂商清单视图降级空表：{}", exc)
            return []

    def view_roles(self) -> dict:
        """合并视图全角色绑定 {role: "provider/model"}（local > tracked；
        非标量值跳过；overlay 坏档时查询面使用 tracked）。"""
        overlay, overlay_ok = self._overlay_doc()
        if not overlay_ok:
            logger.warning("provider 管理覆盖层坏档，roles 视图降级 tracked 面：{}",
                           self._overlay_path)
            overlay = {}
        roles: dict = {}
        for key, value in self._roles_section(self._tracked_doc()).items():
            if isinstance(key, str) and isinstance(value, str):
                roles[key] = value
        for key, value in self._roles_section(overlay).items():
            if isinstance(key, str) and isinstance(value, str):
                roles[key] = value
        return roles

    # ------------------------------------------------------------- 模型库视图

    def view_models(self) -> list[dict]:
        """模型库合并视图（零密钥）：用户主动入库的模型 + 标签/价格。
        段 = 覆盖层 `model_library`（ref = "provider/模型名"→条目）；坏档/
        段缺席 → 空表（查询面不炸）。模型名即调用参数名，不做展示名映射。"""
        overlay, healthy = self._overlay_doc()
        if not healthy:
            logger.warning("模型库覆盖层坏档，视图降级空表（查询面不炸）：{}",
                           self._overlay_path)
            return []
        section = overlay.get(_LIBRARY_KEY)
        if not isinstance(section, dict):
            return []
        rows: list[dict] = []
        for ref, entry in section.items():
            if not isinstance(entry, dict):
                continue
            row = self._library_row(str(ref), entry)
            if row is not None:
                rows.append(row)
        return rows

    @staticmethod
    def _library_row(ref: str, entry: dict) -> dict | None:
        """单条模型库条目归一（ref 为唯一事实源；provider/模型名从 ref 解析）。"""
        provider, sep, model = ref.partition("/")
        if not sep or not provider or not model:
            return None
        category = str(entry.get("category") or "其他")
        if category not in _MODEL_CATEGORIES:
            category = "其他"
        input_modalities = [
            str(item) for item in (entry.get("input_modalities") or [])
            if str(item) in _INPUT_MODALITIES
        ]
        output_modalities = [
            str(item) for item in (entry.get("output_modalities") or [])
            if str(item) in _OUTPUT_MODALITIES
        ]
        price_raw = entry.get("price")
        price_raw = price_raw if isinstance(price_raw, dict) else {}
        price = {key: _as_number(price_raw.get(key)) for key in _PRICE_KEYS}
        price["currency"] = _pricing.normalize_currency(price_raw.get("currency"))
        off_raw = price_raw.get("off_peak")
        off_peak = None
        if isinstance(off_raw, dict):
            off = {key: _as_number(off_raw.get(key)) for key in _PRICE_KEYS}
            if any(value is not None for value in off.values()):
                off_peak = off
        price["off_peak"] = off_peak
        return {
            "ref": ref,
            "provider": provider,
            "model": model,
            "category": category,
            "input_modalities": input_modalities,
            "output_modalities": output_modalities,
            "price": price,
            # 启停：缺省 true（旧配置零迁移）；显式 false = 停用（运行期拒绝调用）。
            "enabled": _enabled_flag(entry.get("enabled")),
            # 模型级运行期健康（缺失 = ok；冷却/错误由调用侧写入）。
            "health": _health.model_state(provider, model),
        }

    def _api_key_set(self, entry: dict, source: str) -> bool:
        """只报告当前引用是否可解析；source 不再替代真实密钥存在性。"""
        del source
        try:
            if _runtime_secrets.api_key_ref(entry):
                return bool(_runtime_secrets.resolve_api_key(
                    entry, provider="view", environ=self._environ,
                    store=self._secrets, error_type=_runtime_secrets.SecretStoreError))
            raw = str(entry.get("api_key") or "")
            match = _ENV_REF_RE.fullmatch(raw.strip())
            if match is not None:
                return bool(self._environ.get(match.group(1)))
            return bool(raw)
        except (_runtime_secrets.SecretReferenceError, _runtime_secrets.SecretStoreError):
            return False

    # ------------------------------------------------------------- 校验面

    @staticmethod
    def _valid_base_url(value: object) -> bool:
        try:
            from urllib.parse import urlparse

            parsed = urlparse(str(value or ""))
        except Exception:  # noqa: BLE001 — 解析炸 = 非法
            return False
        return parsed.scheme in _URL_SCHEMES and bool(parsed.netloc)

    @staticmethod
    def _reject(message: str, status: int = 400) -> tuple[int, dict]:
        return status, {"error": message}

    def _validate_api_key(self, raw: object) -> str | None:
        """api_key 校验：非空、不含换行（secrets YAML 按单行字符串保存）。"""
        if not isinstance(raw, str) or not raw:
            return None
        if "\r" in raw or "\n" in raw:
            return None
        return raw

    @staticmethod
    def _clean_display_name(raw: object) -> tuple[str | None, tuple[int, dict] | None]:
        """display_name 归一：去首尾空白；空 = 回落 id（返回 ""）；拒绝控制字符
        （换行/制表等）与超长。允许中文/空格/括号；不查重（重名由前端用 id 消歧）。"""
        if raw is None:
            return "", None
        if not isinstance(raw, str):
            return None, (400, {"error": "display_name 须为字符串"})
        text = raw.strip()
        if any(unicodedata.category(char) == "Cc" for char in text):
            return None, (400, {"error": "display_name 不能包含控制字符（换行/制表等）"})
        if len(text) > _DISPLAY_NAME_MAX:
            return None, (400, {
                "error": f"display_name 过长（最多 {_DISPLAY_NAME_MAX} 个字符）"})
        return text, None

    # ------------------------------------------------------------- 热载缝

    def _fire_callbacks(self, affected: list[dict]) -> tuple[int, dict] | None:
        """尾随热载缝：先 client_factory（按受影响角色新绑定
        重建，参数含 role/provider/model 痕迹）后 reload_hook（尾随调恰一次）。
        任一异常 → (500, 带说明)（overlay 已落盘——重启自愈；旧客户端保留为
        装配根语义）。两缝皆 None = 静默跳过（仍 2xx）。"""
        try:
            if self._client_factory is not None:
                for item in affected:
                    self._client_factory(
                        role=item.get("role"), provider=item.get("provider"),
                        model=item.get("model"),
                    )
            if self._reload_hook is not None:
                self._reload_hook()
        except Exception as exc:  # noqa: BLE001 — 重载失败：500 带说明（盘面事实
            # 已落——重启自愈；旧客户端保留为装配根语义；异常报文零密钥：
            # 回调异常只携角色/绑定名与原因）
            logger.warning("provider 管理写面热重载失败（盘面已落盘，重启自愈）：{!r}", exc)
            return 500, {"error": f"配置已落盘，但热重载失败（旧客户端保留，重启后生效）：{exc}"}
        return None

    # ------------------------------------------------------------- 写面：add

    @_guard_writes
    def add_provider(self, payload: dict) -> tuple[int, dict]:
        """POST：校验（400 指名）→ 重名 409（合并视图内已存在且非影删）→
        落盘序 secrets.local.yaml（运行时密钥）→ overlay 条目（api_key_ref 恒为
        runtime 引用，非明文）→ 尾随 reload_hook。拒绝路径零落盘。可选 `enabled`
        （布尔，缺省 true；非布尔 400，不静默转换）。"""
        payload = payload or {}
        name = str(payload.get("name") or "").strip()
        if not name:
            return self._reject("缺必填字段：name")
        if not _NAME_RE.fullmatch(name):
            return self._reject(
                f"name 非法（须匹配 ^[a-z0-9_]+$，小写）：{name}")
        base_url = str(payload.get("base_url") or "").strip()
        if not base_url:
            return self._reject("缺必填字段：base_url")
        if not self._valid_base_url(base_url):
            return self._reject(
                f"base_url 非法（须为 http(s) URL）：{base_url}")
        api_key = self._validate_api_key(payload.get("api_key"))
        if api_key is None:
            raw = payload.get("api_key")
            if isinstance(raw, str) and ("\r" in raw or "\n" in raw):
                return self._reject(
                    "api_key 含换行符（运行时密钥按单行字符串保存）")
            return self._reject("缺必填字段：api_key（非空字符串）")
        if "enabled" in payload and not isinstance(payload.get("enabled"), bool):
            return self._reject("enabled 必须是布尔（true/false）")
        billing = None
        if "billing" in payload:
            if payload.get("billing") not in _pricing.BILLING_MODES:
                return self._reject("billing 非法（合法值 api/plan）")
            billing = str(payload["billing"])
        display_name, error = self._clean_display_name(payload.get("display_name"))
        if error is not None:
            return error

        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 models.local.yaml 后重试）", status=500)
        tracked = self._tracked_doc()
        if name in self._merged_providers(overlay, tracked):
            return self._reject(
                f"provider 重名（合并视图已存在且非影删）：{name}", status=409)

        runtime_ref = _runtime_secrets.reference("providers", name)
        # ① 运行时密钥文件（唯一明文落点，原子更新；不碰 .env/os.environ）
        _WRITE_STAGE.set("secrets.local.yaml")
        self._secrets.set("providers", name, api_key)
        # ② overlay 条目只保存 runtime 引用
        _WRITE_STAGE.set("models.local.yaml")
        _WRITE_PARTIAL.set(True)
        entry = {"base_url": base_url, "api_key_ref": runtime_ref}
        if display_name:
            # 显示名是纯附加键（装载器只读 base_url/api_key*），不影响任何键。
            entry["display_name"] = display_name
        if "enabled" in payload:
            entry["enabled"] = payload["enabled"]
        if billing is not None and billing != _pricing.DEFAULT_BILLING:
            entry["billing"] = billing
        self._write_overlay_providers(name, entry, overlay)
        logger.bind(provider=name).info(
            "provider 已添加（写覆盖层 models.local.yaml，密钥落运行时文件）")
        # ③ 尾随热载缝（add 无受影响角色——新 provider 尚无绑定，仅尾随 reload）
        failure = self._fire_callbacks([])
        if failure is not None:
            return failure
        return 201, {"name": name, "api_key_ref": runtime_ref, "status": "created"}

    # ------------------------------------------------------------- 写面：update

    @_guard_writes
    def update_provider(self, name: str, payload: dict) -> tuple[int, dict]:
        """PUT：base_url/api_key/display_name/enabled 皆可缺省（缺席 = 保留旧值）。
        改 key = 写运行时密钥文件并把条目改为 runtime 引用（摘除 api_key 字段）。
        对 tracked 声明的改配以 local 同名覆盖条目表达（tracked 逐字不动）。
        `enabled` 只接受布尔（非布尔 400，不静默转换）；允许停用仍被角色绑定的
        渠道（运行期失败关闭、不回退其他渠道，状态接口/设置页给出停用原因），启停变化
        触发热载并清健康状态。

        改名纪律：`name`/`id` 创建后不可修改（它们同时是配置键、密钥键、模型 ref
        前缀、健康键与向量空间身份），带变更意图 → 400 指路 display_name。只改
        display_name 时不触发热载、不清健康状态、不动绑定与向量空间。"""
        name = str(name or "").strip()
        payload = payload or {}
        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 models.local.yaml 后重试）", status=500)
        tracked = self._tracked_doc()
        merged = self._merged_providers(overlay, tracked)
        if name not in merged:
            return self._reject(f"未知 provider：{name}", status=404)
        for field in ("name", "id"):
            if field in payload and payload.get(field) is not None:
                if str(payload.get(field)).strip() != name:
                    return self._reject(
                        "渠道 ID 不可修改（它决定配置键、密钥键、模型引用、健康键与"
                        "向量空间身份）；要改用户看到的名字请改 display_name")
        if "enabled" in payload and not isinstance(payload.get("enabled"), bool):
            return self._reject("enabled 必须是布尔（true/false）")
        if "billing" in payload and payload.get("billing") not in _pricing.BILLING_MODES:
            return self._reject("billing 非法（合法值 api/plan）")

        entry, source = merged[name]
        # URL-only 更新不得保留双引用（api_key 与 api_key_ref 并存）；
        # 主动提交新 Key 则允许顺带修复。
        if payload.get("api_key") is None:
            _runtime_secrets.api_key_ref(entry)
        new_entry = dict(entry)
        affected_roles = self._referencing_roles(name)
        key_changed = False
        enabled_changed = False
        billing_changed = False
        if "base_url" in payload and payload.get("base_url") is not None:
            base_url = str(payload["base_url"]).strip()
            if not base_url:
                return self._reject("base_url 非法（空值）")
            if not self._valid_base_url(base_url):
                return self._reject(
                    f"base_url 非法（须为 http(s) URL）：{base_url}")
            new_entry["base_url"] = base_url
        if "display_name" in payload:
            display_name, error = self._clean_display_name(payload.get("display_name"))
            if error is not None:
                return error
            if display_name:
                new_entry["display_name"] = display_name
            else:
                # 空 = 回落 id（摘键，视图层默认取 id）
                new_entry.pop("display_name", None)
        if "enabled" in payload:
            new_enabled = payload["enabled"]
            enabled_changed = new_enabled is not _enabled_flag(entry.get("enabled"))
            new_entry["enabled"] = new_enabled
        if "billing" in payload:
            new_billing = str(payload["billing"])
            billing_changed = (
                new_billing != _pricing.normalize_billing(entry.get("billing")))
            if new_billing == _pricing.DEFAULT_BILLING:
                new_entry.pop("billing", None)  # 默认值不落键（旧配置形状）
            else:
                new_entry["billing"] = new_billing
        if payload.get("api_key") is not None:
            api_key = self._validate_api_key(payload["api_key"])
            if api_key is None:
                raw = payload.get("api_key")
                if isinstance(raw, str) and ("\r" in raw or "\n" in raw):
                    return self._reject(
                        "api_key 含换行符（运行时密钥按单行字符串保存）")
                return self._reject("api_key 非法（须为非空字符串）")
            runtime_ref = _runtime_secrets.reference("providers", name)
            # 条目原先引用环境变量时，仅在主动改 Key 时改写为 runtime 引用；
            # 环境变量本身不复制、不删除。
            _WRITE_STAGE.set("secrets.local.yaml")
            self._secrets.set("providers", name, api_key)
            new_entry.pop("api_key", None)
            new_entry["api_key_ref"] = runtime_ref
            key_changed = True
        _WRITE_STAGE.set("models.local.yaml")
        _WRITE_PARTIAL.set(key_changed)
        self._write_overlay_providers(name, new_entry, overlay)
        logger.bind(provider=name).info(
            "provider 已改配（写覆盖层 models.local.yaml；key_changed={}，enabled_changed={}，billing_changed={}）",
            key_changed, enabled_changed, billing_changed)
        if (("display_name" in payload or "billing" in payload)
                and payload.get("base_url") is None
                and not key_changed and not enabled_changed):
            # 只改显示名/计费方式：id 未变、运行期调用面不变 ⇒ 不触发热载、
            # 不清健康状态（展示/统计字段不制造运行期抖动）。
            logger.bind(provider=name).info("provider 展示/计费信息已更新（不触发热载）")
            return 200, {"name": name, "status": "ok"}
        failure = self._fire_callbacks([
            {"role": role, "provider": name, "model": ref.partition("/")[2]}
            for role, ref in affected_roles
        ])
        if failure is not None:
            return failure
        # 配置已变（地址/密钥/启停）：清掉旧渠道的冷却/错误状态，下一轮立即探测。
        _health.clear(name)
        return 200, {"name": name, "status": "ok"}

    # ------------------------------------------------------------- 写面：delete

    @_guard_writes
    def delete_provider(self, name: str) -> tuple[int, dict]:
        """DELETE：守卫（解析后引用全域三腿命中 → 409 + 引用角色清单/解析说明）→
        overlay 摘除（tracked 声明写影删条目 deleted: true）+ 该条目的运行时
        Key 摘除（仅 api_key_ref 条目；环境变量引用零触碰）。守卫拒绝零落盘；
        无引用 → 200。"""
        name = str(name or "").strip()
        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 models.local.yaml 后重试）", status=500)
        tracked = self._tracked_doc()
        merged = self._merged_providers(overlay, tracked)
        if name not in merged:
            return self._reject(f"未知 provider：{name}", status=404)

        guard = self._delete_guard_rejection(name, merged)
        if guard is not None:
            return guard

        entry, source = merged[name]
        tracked_providers = self._providers_section(tracked)
        providers = self._attached_section(overlay, "providers")
        providers.pop(name, None)
        if name in tracked_providers:
            # tracked 声明：影删条目（deleted: true——MCP 同型；写面不碰 tracked）
            providers[name] = {"deleted": True}
        # 模型库连带清理：该渠道下的入库条目随渠道删除（元数据不留悬空渠道）
        library = overlay.get(_LIBRARY_KEY)
        if isinstance(library, dict):
            for ref in list(library):
                if str(ref).partition("/")[0] == name:
                    library.pop(ref, None)
            if not library:
                overlay.pop(_LIBRARY_KEY, None)
        _WRITE_STAGE.set("models.local.yaml")
        self._persist_overlay(overlay)
        # 仅删除该渠道自己的运行时 Key；环境变量与其他 Provider 零触碰。
        _WRITE_STAGE.set("secrets.local.yaml")
        _WRITE_PARTIAL.set(True)
        if str((entry or {}).get("api_key_ref") or "").strip():
            self._secrets.delete("providers", name)
        logger.bind(provider=name).info(
            "provider 已删除（overlay 摘除/影删，运行时密钥同步摘除）")
        failure = self._fire_callbacks([])
        if failure is not None:
            return failure
        _health.clear(name)
        return 200, {"deleted": name, "status": "ok"}

    def _delete_guard_rejection(self, name: str, merged: dict) -> tuple[int, dict] | None:
        """删除守卫（解析后引用全域三腿）。

        ①任一角色（合并 roles 视图全集）显式绑定首段 == name → 409 引用角色
        清单；②default_provider == name（裸名绑定的解析目标）→ 409 附
        default_provider 说明；③存在裸名绑定 ∧ default_provider 缺席 ∧
        合并 providers 恰一个且 == name（单 provider 推断腿）→ 409 附推断说明。
        命中即拒、零落盘——删除不许产生悬空绑定。命中 None = 无引用，放行走
        影删/摘除分支。"""
        roles = self.view_roles()
        explicit_hits = sorted(role for role, ref in roles.items()
                               if str(ref).partition("/")[0] == name)
        if explicit_hits:
            return self._reject(
                f"provider 被角色绑定引用，拒绝删除：{name}"
                f"（引用角色：{', '.join(explicit_hits)}——先改绑再删）", status=409)
        bare_roles = sorted(role for role, ref in roles.items()
                            if "/" not in str(ref))
        # default_provider 取合并装载视图（overlay > tracked 顶层键优先序由
        # merged_document 统一裁定——解析后引用的裁定源即该视图，不另实现）
        default_provider = self.merged_document().get("default_provider")
        if default_provider is not None and str(default_provider) == name:
            listed = f"；裸名绑定角色：{', '.join(bare_roles)}" if bare_roles else ""
            return self._reject(
                f"provider 被角色绑定引用，拒绝删除：{name}"
                f"（default_provider={name}——裸名绑定经其解析，删除即悬空{listed}"
                "——先改绑或调整 default_provider 再删）", status=409)
        if (bare_roles and default_provider is None
                and len(merged) == 1 and name in merged):
            return self._reject(
                f"provider 被角色绑定引用，拒绝删除：{name}"
                f"（合并 providers 唯一渠道且存在裸名绑定——裸名绑定经单 provider"
                f" 推断解析，删除即悬空；引用角色：{', '.join(bare_roles)}"
                "——先改绑再删）", status=409)
        return None

    def _referencing_roles(self, name: str) -> list[tuple[str, str]]:
        """合并 roles 视图内引用该 provider 的 (role, ref) 清单（update 热载
        受影响面专用；删除守卫走 _delete_guard_rejection 全域三腿
        ——显式腿① + 裸名/default/单 provider 解析腿②③，非本 helper 职责）。"""
        hits: list[tuple[str, str]] = []
        for role, ref in self.view_roles().items():
            if str(ref).partition("/")[0] == name:
                hits.append((role, str(ref)))
        return hits

    # ------------------------------------------------------------- 写面：set_role

    @_guard_writes
    def set_role(self, role: str, ref: str) -> tuple[int, dict]:
        """角色持久化绑定（收口 「重启即失效」）：role ∈
        known_roles 白名单（未知 400）；ref 形态 provider/model（首个 / 前为
        provider、其余为 model——model 段可含 /；裸名一律 400，写面比装载面
        更严，不经 default_provider 兜底）；provider 须在合并视图内，且完整
        ref 必须已加入模型库（400 指名）——用途配置只能选择库内模型。直接编辑
        YAML 的既有绑定与删除模型库条目后的悬空引用不由本接口自动改写。
        配置托管角色（CONFIG_MANAGED_ROLES：embedding / rerank）一律 400——它们只在
        配置文件维护，改绑走「改文件 + 重启」。
        落 overlay roles 段 + 尾随热载缝。"""
        role = str(role or "").strip()
        ref = str(ref or "").strip()
        if role not in self._known_roles:
            return self._reject(
                f"未知 role：{role}（装配根已知角色：{', '.join(sorted(self._known_roles))}）")
        if role in CONFIG_MANAGED_ROLES:
            # 配置托管角色：向量/重排模型只在配置文件维护，写面一律拒绝（见模块 docstring）。
            return self._reject(_CONFIG_MANAGED_MESSAGE.format(role=role))
        provider_key, sep, model = ref.partition("/")
        if not sep or not provider_key or not model:
            return self._reject(
                f"ref 形态非法（写面强制显式绑定，应为 provider/model，裸模型名"
                f"不接受）：{ref}")
        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 models.local.yaml 后重试）", status=500)
        merged = self._merged_providers(overlay, self._tracked_doc())
        if provider_key not in merged:
            return self._reject(
                f"未知 provider：{provider_key}（合并视图内不存在或已影删）")
        library = overlay.get(_LIBRARY_KEY)
        library_entry = library.get(ref) if isinstance(library, dict) else None
        if not isinstance(library_entry, dict):
            return self._reject(
                f"模型 {ref} 不在模型库；用途配置只能选择已入库模型，"
                "请先在「模型库」添加，或在渠道拉取时勾选该模型")
        provider_entry = merged[provider_key][0]
        if isinstance(provider_entry, dict) and provider_entry.get("enabled") is False:
            return self._reject(
                f"渠道 {provider_key} 已停用，不能绑定用途 {role}："
                "请先在渠道管理启用该渠道，或改选其他渠道的模型")
        if _enabled_flag(library_entry.get("enabled")) is False:
            return self._reject(
                f"模型 {ref} 已停用，不能绑定用途 {role}："
                "请先启用该模型，或改选其他可用模型")
        roles = self._attached_section(overlay, "roles")
        roles[role] = ref
        self._persist_overlay(overlay)
        logger.bind(role=role).info(
            "角色绑定已持久化（写覆盖层 models.local.yaml）：{} → {}", role, ref)
        failure = self._fire_callbacks(
            [{"role": role, "provider": provider_key, "model": model}])
        if failure is not None:
            return failure
        return 200, {"role": role, "model": ref, "status": "ok"}

    # ------------------------------------------------------------- 写面：模型库

    @staticmethod
    def _modalities(value: object, allowed: tuple[str, ...], field: str,
                    default: tuple[str, ...]) -> tuple[list[str] | None, str | None]:
        """模态数组校验/去重（写入严格：未知值点名拒绝，空数组拒绝——
        模态标签至少在输入/输出各有一种）。缺席 = 出厂默认。"""
        if value is None:
            return list(default), None
        if not isinstance(value, list):
            return None, f"{field} 必须是数组"
        result: list[str] = []
        for item in value:
            text = str(item).strip()
            if text not in allowed:
                return None, f"{field} 含未知取值：{text}（合法值 {'/'.join(allowed)}）"
            if text not in result:
                result.append(text)
        if not result:
            return None, f"{field} 不能为空（至少选择一种模态）"
        return result, None

    @staticmethod
    def _price(value: object) -> tuple[dict | None, str | None]:
        """价格映射校验：币种（CNY/USD，缺省 CNY）+ 五键标准（峰时）价
        （输入/输出/缓存写入/命中 5m/命中 1h，非负数值或 null）+ 可选
        off_peak（同五键，谷时价；全空视为未填）。"""
        if value is None:
            value = {}
        if not isinstance(value, dict):
            return None, "price 必须是映射"
        currency_raw = value.get("currency")
        currency = _pricing.DEFAULT_CURRENCY
        if currency_raw is not None and currency_raw != "":
            currency_text = str(currency_raw).strip()
            if currency_text not in _pricing.CURRENCIES:
                return None, (
                    f"price.currency 非法：{currency_text}（合法值 CNY/USD）")
            currency = currency_text
        result: dict = {"currency": currency}
        for key in _PRICE_KEYS:
            raw = value.get(key)
            if raw is None or raw == "":
                result[key] = None
                continue
            number = _as_number(raw)
            if number is None or number < 0 or number != number:
                return None, f"price.{key} 必须是非负数或 null"
            result[key] = number
        off_raw = value.get("off_peak")
        off_peak = None
        if off_raw is not None:
            if not isinstance(off_raw, dict):
                return None, "price.off_peak 必须是映射"
            off: dict[str, float | None] = {}
            for key in _PRICE_KEYS:
                raw = off_raw.get(key)
                if raw is None or raw == "":
                    off[key] = None
                    continue
                number = _as_number(raw)
                if number is None or number < 0 or number != number:
                    return None, f"price.off_peak.{key} 必须是非负数或 null"
                off[key] = number
            if any(item is not None for item in off.values()):
                off_peak = off
        result["off_peak"] = off_peak
        return result, None

    @_guard_writes
    def upsert_model(self, payload: dict) -> tuple[int, dict]:
        """PUT /config/models：模型库新增/更新（模型名 = 调用参数名，无展示
        名映射）。校验 provider 在合并视图内、分类/模态/价格值域；可选 `enabled`
        只接受布尔（非布尔 400）；缺省时更新保留旧启停值、新建默认 true（不因
        编辑标签/价格悄悄重新启用停用模型）。落覆盖层 `model_library` 段
        （tracked 永不触碰）；启停变化触发热载并清该模型健康状态。"""
        payload = payload or {}
        provider = str(payload.get("provider") or "").strip()
        model = str(payload.get("model") or "").strip()
        ref_raw = str(payload.get("ref") or "").strip()
        if ref_raw and (not provider or not model):
            ref_provider, sep, ref_model = ref_raw.partition("/")
            if sep:
                provider = provider or ref_provider
                model = model or ref_model
        if not provider:
            return self._reject("缺必填字段：provider（模型所属渠道）")
        if not model:
            return self._reject("缺必填字段：model（调用参数名）")
        if "enabled" in payload and not isinstance(payload.get("enabled"), bool):
            return self._reject("enabled 必须是布尔（true/false）")
        category = str(payload.get("category") or "其他")
        if category not in _MODEL_CATEGORIES:
            return self._reject(
                f"category 非法：{category}（合法值 {'/'.join(_MODEL_CATEGORIES)}）")
        input_modalities, error = self._modalities(
            payload.get("input_modalities"), _INPUT_MODALITIES,
            "input_modalities", ("文本",))
        if error is not None:
            return self._reject(error)
        output_modalities, error = self._modalities(
            payload.get("output_modalities"), _OUTPUT_MODALITIES,
            "output_modalities", ("文本",))
        if error is not None:
            return self._reject(error)
        raw_price = payload.get("price") if isinstance(payload.get("price"), dict) else None
        price, error = self._price(payload.get("price"))
        if error is not None:
            return self._reject(error)
        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 models.local.yaml 后重试）", status=500)
        merged = self._merged_providers(overlay, self._tracked_doc())
        if provider not in merged:
            return self._reject(
                f"未知 provider：{provider}（先添加渠道再入库模型）")
        ref = f"{provider}/{model}"
        library = self._attached_section(overlay, _LIBRARY_KEY)
        existed = ref in library
        old_entry = library.get(ref) if isinstance(library.get(ref), dict) else None
        # 旧客户端（0.11.0）编辑价格时不带 currency/off_peak：保留已有值，
        # 新客户端要改/清空须显式提交对应键。
        if old_entry is not None and raw_price is not None:
            old_price = old_entry.get("price") if isinstance(old_entry.get("price"), dict) else {}
            old_currency = str(old_price.get("currency") or "")
            if "currency" not in raw_price and old_currency in _pricing.CURRENCIES:
                price["currency"] = old_currency
            if "off_peak" not in raw_price:
                old_off = old_price.get("off_peak")
                if isinstance(old_off, dict):
                    parsed_off = {key: _as_number(old_off.get(key)) for key in _PRICE_KEYS}
                    if any(value is not None for value in parsed_off.values()):
                        price["off_peak"] = parsed_off
        stored_price: dict = {"currency": price["currency"]}
        for key in _PRICE_KEYS:
            stored_price[key] = price[key]
        if price.get("off_peak") is not None:
            stored_price["off_peak"] = price["off_peak"]
        old_raw_enabled = old_entry.get("enabled") if old_entry is not None else None
        old_enabled = _enabled_flag(old_raw_enabled) if old_entry is not None else True
        if "enabled" in payload:
            stored_enabled = payload["enabled"]  # 显式写入（含 true，覆盖停用值）
        elif isinstance(old_raw_enabled, bool):
            stored_enabled = old_raw_enabled  # 编辑标签/价格保留旧启停状态
        else:
            stored_enabled = None  # 旧条目/新建缺省 = true（不写键，旧配置同形）
        entry = {
            "category": category,
            "input_modalities": input_modalities,
            "output_modalities": output_modalities,
            "price": stored_price,
        }
        if stored_enabled is not None:
            entry["enabled"] = stored_enabled
        new_enabled = _enabled_flag(stored_enabled)
        enabled_changed = new_enabled is not old_enabled
        library[ref] = entry
        self._persist_overlay(overlay)
        logger.bind(provider=provider).info(
            "模型库条目已写入（覆盖层 model_library）：{}（{}，enabled={}）", ref,
            "更新" if existed else "新增", _enabled_flag(entry.get("enabled")))
        if enabled_changed:
            # 启停影响运行期可用性：全角色重扫（含 embedding/rerank 增强换入换出）。
            failure = self._fire_callbacks([])
            if failure is not None:
                return failure
            _health.clear(provider, model)
        return (200 if existed else 201), {
            "model": self._library_row(ref, entry),
            "status": "ok",
        }

    @_guard_writes
    def delete_model(self, ref: str) -> tuple[int, dict]:
        """DELETE /config/models?ref=provider/model：仅摘模型库元数据
        （不触碰角色绑定；悬空引用由用途配置界面如实呈现）。"""
        ref = str(ref or "").strip()
        if not ref:
            return self._reject("缺必填参数：ref（provider/model）")
        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 models.local.yaml 后重试）", status=500)
        library = overlay.get(_LIBRARY_KEY)
        if not isinstance(library, dict) or ref not in library:
            return self._reject(f"模型库中不存在：{ref}", status=404)
        library.pop(ref, None)
        if not library:
            overlay.pop(_LIBRARY_KEY, None)
        self._persist_overlay(overlay)
        provider, _, model = ref.partition("/")
        if provider and model:
            _health.clear(provider, model)
        logger.info("模型库条目已删除（覆盖层 model_library）：{}", ref)
        return 200, {"deleted": ref, "status": "ok"}

    # ------------------------------------------------------------- 活拉取

    async def list_models(self, name: str) -> tuple[int, dict]:
        """活拉取模型清单（OpenAI 协议面）：GET {base_url}/models（Authorization:
        Bearer <展开后 key>）。http_get 返回面四形态归一：dict =
        2xx JSON body；(status, body) 元组 = 显式状态；status_code + json() 鸭子面
        = 显式状态；任何异常 = 传输失败。非 2xx/异常 → 502 带说明（不炸）；
        provider 不存在 404；空清单 200 {models: []}（正常面非错误）。"""
        name = str(name or "").strip()
        overlay, healthy = self._overlay_doc()
        merged = self._merged_providers(
            overlay if healthy else {}, self._tracked_doc())
        if name not in merged:
            return self._reject(f"未知 provider：{name}", status=404)
        if self._http_get is None:
            return self._reject(
                "活拉取 transport 未装配（http_get 注入缝缺席）", status=502)
        entry, _source = merged[name]
        base_url = str(entry.get("base_url") or "").rstrip("/")
        try:
            key = _runtime_secrets.resolve_api_key(
                entry, provider=name, environ=self._environ,
                store=self._secrets, error_type=RuntimeError)
        except (RuntimeError, _runtime_secrets.SecretReferenceError) as exc:
            return self._reject(str(exc), status=502)
        url = f"{base_url}/models"
        try: # 鉴权头经方言适配层（注册表对表；未命中 = Bearer 基线）
            dialect = _registry.get_registry().dialect_for_base_url(base_url)
        except _registry.RegistryError as exc:
            logger.bind(provider=name).error("模型清单活拉取：服务商注册表不可用：{}", exc)
            return self._reject(f"服务商注册表不可用（拒绝猜测鉴权方言）：{exc}", status=502)
        headers = _dialects.auth_headers(key, dialect)
        try:
            result = self._http_get(url, headers=headers, timeout=10.0)
        except Exception as exc:  # noqa: BLE001 — 传输失败 → 502（异常报文零密钥：
            # headers 不进异常链；fake/真实 transport 异常只携 URL 与原因）
            logger.bind(provider=name).warning("模型清单活拉取失败：{!r}", exc)
            return self._reject(f"模型清单活拉取失败（transport 异常）：{exc}",
                                status=502)
        status, body = self._normalize_http_result(result)
        if not 200 <= int(status) < 300:
            return self._reject(
                f"上游模型清单拉取失败（HTTP {status}）", status=502)
        models: list[str] = []
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, list):
            models = [str(item["id"]) for item in data
                      if isinstance(item, dict) and item.get("id")]
        # 模型名仍是字符串清单（旧客户端兼容）；顶层另附渠道启停状态（加法字段）。
        return 200, {"models": models, "enabled": _enabled_flag(entry.get("enabled"))}

    async def fetch_balance(self, name: str) -> tuple[int, dict]:
        """通用余额探测（非官方中转站尽力而为）：按 _BALANCE_ENDPOINTS 顺序
        GET，命中任一可识别字段即 200 available=true；全部未命中/请求失败 =
        200 available=false（能力缺席面，不是错误——「拉不到也没关系」）。
        未知 provider 404；transport 未装配/密钥引用缺席 = 200 available=false。
        报文零密钥（attempts 只含端点与状态码）。"""
        name = str(name or "").strip()
        overlay, healthy = self._overlay_doc()
        merged = self._merged_providers(
            overlay if healthy else {}, self._tracked_doc())
        if name not in merged:
            return self._reject(f"未知 provider：{name}", status=404)
        if self._http_get is None:
            return 200, {"available": False, "note": "活拉取 transport 未装配"}
        entry, _source = merged[name]
        base_url = str(entry.get("base_url") or "").rstrip("/")
        try:
            key = _runtime_secrets.resolve_api_key(
                entry, provider=name, environ=self._environ,
                store=self._secrets, error_type=RuntimeError)
        except (RuntimeError, _runtime_secrets.SecretReferenceError) as exc:
            return 200, {"available": False, "note": str(exc)}
        try:
            dialect = _registry.get_registry().dialect_for_base_url(base_url)
        except _registry.RegistryError as exc:
            return 200, {"available": False, "note": f"服务商注册表不可用：{exc}"}
        headers = _dialects.auth_headers(key, dialect)
        attempts: list[dict] = []
        for path, label in _BALANCE_ENDPOINTS:
            url = f"{base_url}{path}"
            try:
                # 同步 http_get 注入缝 → 线程池（避免多端点探测阻塞事件循环）
                result = await asyncio.to_thread(
                    self._http_get, url, headers=headers, timeout=4.0)
            except Exception as exc:  # noqa: BLE001 — 尽力而为：失败记一次尝试
                attempts.append({"endpoint": path, "status": 0,
                                 "note": f"请求失败：{exc}"})
                continue
            status, body = self._normalize_http_result(result)
            if not 200 <= int(status) < 300:
                attempts.append({"endpoint": path, "status": int(status)})
                continue
            parsed = _parse_balance_body(body)
            if parsed is not None:
                parsed.update({
                    "available": True,
                    "endpoint": path,
                    "source": label,
                    "attempts": attempts,
                })
                return 200, parsed
            attempts.append({"endpoint": path, "status": int(status),
                             "note": "未识别到余额字段"})
        return 200, {
            "available": False,
            "note": "通用余额接口均未返回可识别数据（该渠道可能不提供余额查询）",
            "attempts": attempts,
        }

    # ------------------------------------------------------------- 参考价与价目快照

    async def _reference_document(self) -> tuple[dict | None, str | None]:
        """获取 models.dev 目录（进程内缓存：成功 6h、失败 60s 不重试）。

        返回 (doc, note)：doc=None 表示不可用（note 为给用户的短说明）；参考价
        是辅助面，任何失败都不影响手填价格与保存模型。
        """
        now = time.monotonic()
        if self._reference_cache is not None:
            fetched_at, doc = self._reference_cache
            if now - fetched_at < _reference_prices.REFERENCE_TTL_SECONDS:
                return doc, None
        if now < self._reference_failure_until:
            return None, "参考价源暂时不可用，可手动填写价格"
        if self._http_get is None:
            return None, "参考价拉取 transport 未装配，可手动填写价格"
        try:
            result = await asyncio.to_thread(
                self._http_get, _reference_prices.MODELS_DEV_URL,
                headers={"Accept": "application/json"}, timeout=20.0)
        except Exception as exc:  # noqa: BLE001 — 辅助面失败降级
            self._reference_failure_until = (
                now + _reference_prices.REFERENCE_FAILURE_TTL_SECONDS)
            logger.warning("models.dev 参考价拉取失败（自动填价降级）：{!r}", exc)
            return None, "参考价源暂不可达，可手动填写价格"
        status, body = self._normalize_http_result(result)
        if not 200 <= int(status) < 300 or not isinstance(body, dict) or not body:
            self._reference_failure_until = (
                now + _reference_prices.REFERENCE_FAILURE_TTL_SECONDS)
            logger.warning("models.dev 参考价响应不可用（HTTP {}）", status)
            return None, "参考价源响应异常，可手动填写价格"
        self._reference_cache = (time.monotonic(), body)
        return body, None

    async def lookup_prices(self, payload: dict) -> tuple[int, dict]:
        """POST /config/models/lookup-prices：按渠道 base_url 查 models.dev 参考价。

        请求 {provider, models: [模型名...]}；只读、零密钥、落请求体。响应
        {source, available, matched_provider, prices: {模型名: {currency, price,
        off_peak}}, missing, note?}。参考价固定美元（不换算）；DeepSeek 同时
        给出峰时（price）与谷时（off_peak）。上游不可用/未匹配 = 200 降级
        （available=false 或 matched_provider=null），不阻塞添加模型。未知
        provider 404；payload 缺字段 400。
        """
        payload = payload or {}
        name = str(payload.get("provider") or "").strip()
        if not name:
            return self._reject("缺必填字段：provider")
        raw_models = payload.get("models")
        if raw_models is None:
            models: list[str] = []
        elif isinstance(raw_models, list):
            models = []
            for item in raw_models:
                text = str(item).strip() if item is not None else ""
                if text and text not in models:
                    models.append(text)
        else:
            return self._reject("models 必须是数组")
        overlay, healthy = self._overlay_doc()
        merged = self._merged_providers(
            overlay if healthy else {}, self._tracked_doc())
        if name not in merged:
            return self._reject(f"未知 provider：{name}", status=404)
        base_body: dict = {
            "source": _reference_prices.REFERENCE_SOURCE,
            "available": True,
            "matched_provider": None,
            "prices": {},
            "missing": list(models),
        }
        if not models:
            return 200, base_body
        doc, note = await self._reference_document()
        if doc is None:
            base_body["available"] = False
            base_body["note"] = note or "参考价暂不可用，可手动填写价格"
            return 200, base_body
        entry, _source = merged[name]
        lookup_result = _reference_prices.lookup_prices(
            doc, str(entry.get("base_url") or ""), models)
        result = {**base_body, **lookup_result}
        result["available"] = bool(lookup_result.get("available", True))
        result.setdefault("missing", [])
        if not result.get("matched_provider") and "note" not in result:
            result["note"] = "未匹配到该渠道地址对应的公开价目"
        return 200, result

    def pricing_snapshot(self) -> dict:
        """监测花费估算用的当前价目快照（零密钥、纯读）。

        返回 {providers: {name: {billing}}, models: {ref: price}}；price 即模型库
        视图里的价格（含 currency/off_peak）。坏档降级为空表（查询面不炸）。
        """
        providers: dict[str, dict] = {}
        for row in self.view_providers():
            key = str(row.get("id") or row.get("name") or "")
            if key:
                providers[key] = {
                    "billing": _pricing.normalize_billing(row.get("billing"))}
        models: dict[str, dict] = {}
        for row in self.view_models():
            ref = str(row.get("ref") or "")
            price = row.get("price")
            if ref and isinstance(price, dict):
                models[ref] = price
        return {"providers": providers, "models": models}

    @staticmethod
    def _normalize_http_result(result: object) -> tuple[int, object]:
        """http_get 返回面四形态归一：dict = 2xx JSON body；
        (status, body) 元组 = 显式状态；status_code + json() 鸭子面 = 显式状态；
        未知形态按 502 处理（异常分支已在调用侧归 502）。"""
        if isinstance(result, dict):
            return 200, result
        if isinstance(result, tuple) and len(result) == 2:
            return int(result[0]), result[1]
        status_code = getattr(result, "status_code", None)
        json_fn = getattr(result, "json", None)
        if status_code is not None and callable(json_fn):
            return int(status_code), json_fn()
        return 502, {"error": "http_get 返回形态不可识别"}

    # ------------------------------------------------------------- overlay 落盘

    def _write_overlay_providers(self, name: str, entry: dict, overlay: dict) -> None:
        """providers 段单条目落盘（键位保持——已有同名键原位覆盖，新键尾插；
        其余内容原样保留：覆盖层是用户/写面共管文档，非本写面独占）。"""
        providers = self._attached_section(overlay, "providers")
        providers[name] = entry
        self._persist_overlay(overlay)

    def _persist_overlay(self, overlay: dict) -> None:
        """覆盖层写回（写面唯一落盘点：models.local.yaml；tracked 永不触碰）。
        键插入序保持（文本序可对账）；写盘机械面经 storage/config_io
        （llm/ 零文件写原语——LLM 无文件写入能力，笔画归 storage）。"""
        _config_io.write_yaml_doc(self._overlay_path, overlay)
        with self._yaml_cache_guard:
            self._yaml_cache.pop(self._overlay_path, None)
