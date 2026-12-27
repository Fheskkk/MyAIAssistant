"""speech/admin.py ——语音渠道自助管理桥（与 llm/provider_admin 同构）。

我是：TTS/ASR provider 写面 API 的领域桥——web 端点族（/config/speech/*）经
鸭子面调本模块，全部 I/O 走注入缝（overlay_path / registry / reload_hook /
environ），web 适配器零 import 本单元（adapters 鸭子面消费，装配根 main
接线）。我不是：装载器（装载语义归 speech/providers）、不是客户端工厂本尊
（真实构造归 speech.providers 客户端类——本桥只在试听面按注册表构造）、
不是事件源（写面零事件发射——密钥零泄漏由「无事件」结构性保证）、不是前端
面板（归口）。

厂商注册表是代码面：语音供应商非 OpenAI 通用协议（换
厂商 = 加客户端类），前端可添加的 provider 限注册表内厂商键（当前 dashscope、
deepseek；name 即厂商键）；写面校验 name ∈ 注册表（400 指名可用清单），
注册表外键仅 view 只读呈现（vendor_ok=false 只读异常态），新厂商 = 在
speech.providers.speech_provider_registry 登记。

密钥纪律（红线，全模块最高红线）：
- yaml（含 overlay）只写 `${ENV_VAR}` 或 `runtime:speech/<name>` 引用；
  API 收到的明文 key 唯一落点 = `secrets.local.yaml` 的 `speech` 命名空间，
  与 LLM 的 `providers` 命名空间隔离；
- `.env` 由管理员维护，本桥不创建/更新/删除，也不把运行时 Key 注入 environ；
  条目里已有的 `${ENV_VAR}` 引用继续有效，主动提交新 Key 才改写为 runtime 引用；
- 密钥值永不进日志/响应体/事件流/异常报文——所有 4xx/5xx 报文只指名字段、
  provider 名与**变量名**（试听 502 点名缺席变量），零回显。

tracked 纪律：tracked = `overlay_path` 同级 `speech.yaml`（注入
即随注入走）。写面只落 overlay（configs/speech.local.yaml）：tracked 声明的
改删以 local 同名覆盖条目 / 影删条目（`deleted: true`，与 MCP 同型）表达，
tracked 文件逐字不动。

写盘机械层：secrets 原子读写与 overlay yaml 写回全部委托 common
（`runtime_secrets` / `config_io`），本模块不直接实现文件写原语。

热重载语义：写面成功（add/update/delete/
set_role/set_params）= 尾随 `reload_hook`（装配根注入：tts/asr 客户端重建并
换入活 web 适配器）；序：secrets → overlay → 回调。回调
异常 → (500, 带说明) 且 overlay 已落盘（重启自愈）、旧客户端保留（装配根
语义）；hook 缺席 = 静默跳过仍 2xx。

运行时密钥不进入环境映射；热重载经 runtime 引用从 secrets 文件读取新值。

api_key_set 判定：字面量非空、环境引用可取或 runtime 密钥存在 → true；
引用缺失、损坏或双引用 → false（视图如实呈现）。

试听面：`test_tts` 2xx = (200, 音频 bytes) 裸字节流（端点层
包 audio/* media_type，零信封）；绑定缺席 409 带说明；合成失败/密钥展开缺席
→ 502 且响应体点名缺失变量名（值永不出现）；空 text 400；超长截断 200 字符
+ 截断事实落 app 日志。构造期密钥展开（同源：展开后值达构造面）。

离线测试纪律：全部 I/O 缝可注入——单测注入 tmp_path 路径 + 注入注册表（假客户端
类，零网络）+ fake reload_hook + 隔离 environ 映射，CI 零网络零真实 configs
写入；缺省 environ = os.environ 仅真实装配（main）触达；缺省注册表路径零试听
调用（防真实出网）。
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import os
import re
from dataclasses import fields
from pathlib import Path

import yaml
from loguru import logger

from src.common import config_io as _config_io
from src.common import config_version as _config_version
from src.common import runtime_secrets as _runtime_secrets
from src.speech.providers import (
    AsrParams,
    SpeechConfigError,
    SpeechUpstreamError,
    TtsParams,
    describe_upstream_error,
    parse_streaming_params,
    upstream_diagnostic,
    voice_binding_issue,
)

# provider 名规则（小写字母/数字/下划线）
_NAME_RE = re.compile(r"^[a-z0-9_]+$")
# 环境变量引用形态（整值引用面——与 speech/providers._ENV_REF_PATTERN 同形约定）
_ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
# base_url 协议白名单（http(s) URL）
_URL_SCHEMES = ("http", "https")

# 角色集（契约冻结：role ∈ {tts, asr}，固定双角色）
_KNOWN_ROLES = frozenset({"tts", "asr"})

# params.tts 键白名单 = 已注册默认键（TtsParams 三键全带出厂默认——speech
# 装载纪律「新增键无默认 = 装载即拒」的写面延伸）
_TTS_PARAM_KEYS = frozenset(f.name for f in fields(TtsParams))

# overlay / tracked 固定文件名（tracked = overlay 同级）
_TRACKED_NAME = "speech.yaml"

# 试听面护栏（错误与边界：截断阈值 200 字符；合成超时 10s——与
# providers._TTS_TIMEOUT_S 同源口径，超时 = 合成失败支）
_TTS_TEST_MAX_CHARS = 200
_TTS_TEST_TIMEOUT_S = 10.0
_ASR_TEST_MAX_BYTES = 10 * 1024 * 1024  # 与 /audio 上传上限一致（10 MiB）
_ASR_TEST_EXTS = frozenset({"wav", "mp3", "m4a", "ogg", "opus"})
_ASR_TEST_TIMEOUT_S = 60.0  # 覆盖 DeepSeek ASR 55s 内部超时与百炼任务轮询

_WRITE_STAGE = contextvars.ContextVar("speech_write_stage", default="配置文件")
_WRITE_PARTIAL = contextvars.ContextVar("speech_write_partial", default=False)


def default_registry() -> dict:
    """缺省厂商注册表（注册表是代码面：dashscope、deepseek 两厂商；
    新厂商 = 加客户端类并在 speech.providers.speech_provider_registry 登记）。
    形态 = {provider键: {tts: 客户端类, asr: 客户端类}}。"""
    from src.speech.providers import speech_provider_registry

    return speech_provider_registry()


# ----------------------------------------------------------------- 桥本体


class SpeechAdminBridge:
    """语音 provider/角色/参数自助管理桥（接口契约字面签名）。

    overlay_path：必注入（测试 tmp_path；真实装配 = 覆盖层根下的
    speech.local.yaml）。tracked = overlay 同级 speech.yaml。
    registry：厂商注册表缝（缺省 = default_registry()，含 dashscope、deepseek）。
    reload_hook：装配根热载缝（main 注入——tts/asr 客户端重建换入活 web 适配器）。
    environ：环境映射缝（缺省 os.environ——真实装配用；测试注入隔离映射）。
    """

    def __init__(self, overlay_path, *, registry=None,
                 reload_hook=None, environ=None, tracked_path=None,
                 secrets_path=None) -> None:
        self._overlay_path = Path(overlay_path)
        secrets_file = (Path(secrets_path) if secrets_path is not None
                        else self._overlay_path.parent / "secrets.local.yaml")
        self._secrets = _runtime_secrets.RuntimeSecretStore(secrets_file)
        # tracked 出厂默认：缺省 overlay 同级；覆盖层根外置
        # （ASSISTANT_LOCAL_CONFIG_DIR）时装配根显式注入代码目录下的 tracked 文件
        self._tracked_path = (Path(tracked_path) if tracked_path is not None
                              else self._overlay_path.parent / _TRACKED_NAME)
        self._registry = default_registry() if registry is None else dict(registry)
        self._reload_hook = reload_hook
        self._environ = os.environ if environ is None else environ

    # ------------------------------------------------------------- 写盘错误边界

    @staticmethod
    def _write_failure(exc: Exception, target: str, *, partial: bool = False) -> tuple[int, dict]:
        hint = _config_io.write_error_hint(exc)
        note = "；此前的配置步骤可能已部分生效，请刷新后核对" if partial else ""
        message = f"{target}写入失败：{exc.__class__.__name__}；{hint}{note}"
        logger.warning("speech 管理配置写盘失败：target={} error={!r}", target, exc)
        return 503, {"error": message, "code": "config_write_failed"}

    def _guard_writes(func):
        @functools.wraps(func)
        def wrapper(self, *args, **kwargs):
            stage = _WRITE_STAGE.set("配置文件")
            partial = _WRITE_PARTIAL.set(False)
            try:
                return func(self, *args, **kwargs)
            except _runtime_secrets.SecretReferenceError as exc:
                note = "；此前的配置步骤可能已部分生效，请刷新后核对" if _WRITE_PARTIAL.get() else ""
                return 400, {"error": f"密钥引用非法：{exc}{note}",
                             "code": "invalid_key_reference"}
            except (OSError, _runtime_secrets.SecretStoreError) as exc:
                return self._write_failure(
                    exc, _WRITE_STAGE.get(), partial=_WRITE_PARTIAL.get())
            finally:
                _WRITE_PARTIAL.reset(partial)
                _WRITE_STAGE.reset(stage)
        return wrapper

    # ------------------------------------------------------------- 配置读取

    def _read_yaml_doc(self, path: Path) -> tuple[dict | None, bool]:
        """yaml 文档读取：(doc, healthy)。缺席 → (None, True)（缺席容忍面）；
        解析失败 → (None, False)（坏档——查询面降级、写面拒绝的判别源）。"""
        if not path.is_file():
            return None, True
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 — 坏档 = 健康位 False（不炸查询面）
            logger.warning("speech 管理配置解析失败（坏档降级）：{}：{!r}", path, exc)
            return None, False
        try:
            _config_version.ensure_supported(raw, path)
        except _config_version.ConfigVersionError as exc:  # 未来版本 = 坏档（查询降级、写面拒绝）
            logger.warning("speech 管理配置版本不受支持（坏档降级）：{}", exc)
            return None, False
        return (raw if isinstance(raw, dict) else {}), True

    def _ensure_supported_versions(self) -> None:
        """装载兜底面（merged_document）的版本闸：覆盖层/tracked 任一为未来或非法
        版本 → ConfigVersionError 上抛（查询面仍按坏档降级；装载面绝不把未来版本
        覆盖层当空表、静默回落 tracked 渠道）。YAML 损坏不在此拦截（坏档语义不变）。"""
        for path in (self._overlay_path, self._tracked_path):
            if not path.is_file():
                continue
            try:
                raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 — 坏档由既有降级语义处理
                continue
            _config_version.ensure_supported(raw, path)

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
         桥同型）。返回 name → (entry, source)。"""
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

    def _merged_params(self, overlay: dict, tracked: dict) -> dict:
        """params.tts 三层合并视图（出厂默认 ⊕ tracked ⊕ overlay，
        overlay 最优先——与 providers/roles 合并哲学同构）。"""
        merged = {f.name: getattr(TtsParams, f.name) for f in fields(TtsParams)}
        for doc in (tracked, overlay):
            params = doc.get("params")
            tts = params.get("tts") if isinstance(params, dict) else None
            if isinstance(tts, dict):
                merged.update({
                    str(k): v for k, v in tts.items()
                    if str(k) in _TTS_PARAM_KEYS
                })
        return merged

    def merged_document(self) -> dict:
        """tracked ⊕ 覆盖层合并装载视图（装配根热载钩子的消费面；与视图面同源
        合并语义）：providers 逐条合并（影删剔除）、roles 逐键合并（local >
        tracked）、params.tts 与 params.asr 三层合并（出厂默认 ⊕ tracked ⊕
        overlay）。坏档降级该层为 tracked/空表（查询面不炸）。"""
        self._ensure_supported_versions()
        overlay, overlay_ok = self._overlay_doc()
        tracked = self._tracked_doc()
        doc: dict = dict(tracked)
        if overlay_ok:
            doc.update(overlay)  # 顶层键 overlay 优先（section 级覆盖）
        doc["providers"] = {
            name: entry
            for name, (entry, _source) in self._merged_providers(overlay, tracked).items()
        }
        roles: dict = {}
        for source_doc in ([tracked, overlay] if overlay_ok else [tracked]):
            roles.update({
                k: v for k, v in self._roles_section(source_doc).items()
                if isinstance(k, str) and isinstance(v, str)
            })
        doc["roles"] = roles
        merged_overlay = overlay if overlay_ok else {}
        doc["params"] = {
            "tts": self._merged_params(merged_overlay, tracked),
            "asr": self._merged_asr_params(merged_overlay, tracked),
        }
        return doc

    # ------------------------------------------------------------- 视图面

    def view_providers(self) -> list[dict]:
        """合并视图（零密钥值）：[{name, vendor_ok, base_url, api_key_set,
        env_var, source}]。vendor_ok 如实呈现（注册表外键 = 只读异常态）。
        overlay 坏档 → 降级空表 + warning（查询面不炸——错误与边界）。"""
        overlay, overlay_ok = self._overlay_doc()
        if not overlay_ok:
            logger.warning("speech 管理覆盖层坏档，providers 视图降级空表（查询面不炸）：{}",
                           self._overlay_path)
            return []
        tracked = self._tracked_doc()
        rows: list[dict] = []
        for name, (entry, source) in self._merged_providers(overlay, tracked).items():
            raw = str(entry.get("api_key") or "")
            match = _ENV_REF_RE.fullmatch(raw.strip())
            rows.append({
                "name": name,
                "vendor_ok": name in self._registry,
                "base_url": str(entry.get("base_url") or ""),
                "api_key_set": self._api_key_set(entry),
                "env_var": match.group(1) if match else None,
                "api_key_ref": _runtime_secrets.display_api_key_ref(entry),
                "source": source,
            })
        return rows

    def view_registry_vendors(self) -> list[str]:
        """厂商注册表键只读清单（GET /config/speech/providers
        顶层 `available_vendors` 加法字段的数据源——前端厂商下拉候选；注册表是
        代码面，键序字典序稳定，零密钥零配置值泄漏面）。"""
        return sorted(self._registry)

    def view_roles(self) -> dict:
        """合并视图角色绑定 {role: "provider/model"}（local > tracked；缺席
        合法）。overlay 坏档 → 降级 tracked 面（查询面不炸）。"""
        overlay, overlay_ok = self._overlay_doc()
        if not overlay_ok:
            logger.warning("speech 管理覆盖层坏档，roles 视图降级 tracked 面：{}",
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

    def view_params(self) -> dict:
        """params.tts 三层合并视图（出厂默认 ⊕ tracked ⊕ overlay）。overlay
        坏档 → 降级（tracked ⊕ 出厂默认）面（查询面不炸）。"""
        overlay, overlay_ok = self._overlay_doc()
        return self._merged_params(overlay if overlay_ok else {},
                                   self._tracked_doc())

    def _merged_asr_params(self, overlay: dict, tracked: dict) -> dict:
        """params.asr 三层合并只读视图（出厂默认 ⊕ tracked ⊕ overlay，与
        _merged_params 同构；未知键不暴露）。"""
        merged = {f.name: getattr(AsrParams, f.name) for f in fields(AsrParams)}
        keys = {f.name for f in fields(AsrParams)}
        for doc in (tracked, overlay):
            params = doc.get("params") if isinstance(doc, dict) else None
            asr = params.get("asr") if isinstance(params, dict) else None
            if isinstance(asr, dict):
                merged.update({
                    str(k): v for k, v in asr.items()
                    if str(k) in keys
                })
        return merged

    def view_asr_params(self) -> dict:
        """params.asr 合并视图（供客户端读取 VAD 参数；与 merged_document 的
        params.asr 同一合并口径）。"""
        overlay, overlay_ok = self._overlay_doc()
        return self._merged_asr_params(overlay if overlay_ok else {},
                                       self._tracked_doc())

    def _api_key_set(self, entry: dict) -> bool:
        """环境引用或运行时引用是否实际可取；损坏/缺席均显示未设置。"""
        try:
            if _runtime_secrets.api_key_ref(entry):
                return bool(_runtime_secrets.resolve_api_key(
                    entry, provider="view", environ=self._environ,
                    store=self._secrets, error_type=SpeechConfigError))
            raw = str(entry.get("api_key") or "")
            match = _ENV_REF_RE.fullmatch(raw.strip())
            if match is not None:
                return bool(self._environ.get(match.group(1)))
            return bool(raw)
        except (_runtime_secrets.SecretReferenceError, SpeechConfigError):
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

    @staticmethod
    def _validate_api_key(raw: object) -> str | None:
        """api_key 校验：非空、不含换行（secrets YAML 按单行字符串保存）。"""
        if not isinstance(raw, str) or not raw:
            return None
        if "\r" in raw or "\n" in raw:
            return None
        return raw

    @staticmethod
    def _newline_key_reject() -> tuple[int, dict]:
        return SpeechAdminBridge._reject(
            "api_key 含换行符（运行时密钥按单行字符串保存）")

    # ------------------------------------------------------------- 热载缝

    def _fire_reload(self) -> tuple[int, dict] | None:
        """尾随热载缝（add/update/delete/set_role/
        set_params 成功后尾随调恰一次）。异常 → (500, 带说明)（overlay 已落盘
        ——重启自愈；旧客户端保留为装配根语义）；hook 缺席 = 静默跳过（仍 2xx）。
        异常报文零密钥：回调异常只携原因。"""
        if self._reload_hook is None:
            return None
        try:
            self._reload_hook()
        except Exception as exc:  # noqa: BLE001 — 重载失败：500 带说明（盘面事实
            # 已落——重启自愈；旧客户端保留为装配根语义）
            logger.warning("speech 管理写面热重载失败（盘面已落盘，重启自愈）：{!r}", exc)
            return 500, {"error": f"配置已落盘，但热重载失败（旧客户端保留，重启后生效）：{exc}"}
        return None

    def _referencing_roles(self, name: str) -> list[tuple[str, str]]:
        """合并 roles 视图内引用该 provider 的 (role, ref) 清单（删除守卫域 =
        全部语音角色 {tts, asr}——两者皆无装载回退路径）。"""
        return [(role, str(ref)) for role, ref in self.view_roles().items()
                if str(ref).partition("/")[0] == name]

    # ------------------------------------------------------------- 写面：add

    @_guard_writes
    def add_provider(self, payload: dict) -> tuple[int, dict]:
        """POST：校验（400 指名）→ 注册表闸（400 带可用厂商清单）→ 重名 409
        （合并视图内已存在且非影删）→ 落盘序 secrets.local.yaml（运行时密钥）→
        overlay 条目（api_key_ref 恒为 runtime 引用，非明文）→ 尾随
        reload_hook。拒绝路径零落盘。"""
        payload = payload if isinstance(payload, dict) else {}
        name = str(payload.get("name") or "").strip()
        if not name:
            return self._reject("缺必填字段：name")
        if not _NAME_RE.fullmatch(name):
            return self._reject(f"name 非法（须匹配 ^[a-z0-9_]+$，小写）：{name}")
        base_url = str(payload.get("base_url") or "").strip()
        if not base_url:
            return self._reject("缺必填字段：base_url")
        if not self._valid_base_url(base_url):
            return self._reject(f"base_url 非法（须为 http(s) URL）：{base_url}")
        api_key = self._validate_api_key(payload.get("api_key"))
        if api_key is None:
            raw = payload.get("api_key")
            if isinstance(raw, str) and ("\r" in raw or "\n" in raw):
                return self._newline_key_reject()
            return self._reject("缺必填字段：api_key（非空字符串）")

        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 speech.local.yaml 后重试）", status=500)
        if name not in self._registry:
            return self._reject(
                f"provider {name} 不在厂商注册表（新厂商 = 代码卡登记，写面不收；"
                f"可用厂商：{', '.join(sorted(self._registry))}）")
        if name in self._merged_providers(overlay, self._tracked_doc()):
            return self._reject(
                f"provider 重名（合并视图已存在且非影删）：{name}", status=409)

        runtime_ref = _runtime_secrets.reference("speech", name)
        _WRITE_STAGE.set("secrets.local.yaml")
        self._secrets.set("speech", name, api_key)
        _WRITE_PARTIAL.set(True)
        _WRITE_STAGE.set("speech.local.yaml")
        self._write_overlay_provider(
            name, {"base_url": base_url, "api_key_ref": runtime_ref}, overlay)
        logger.bind(provider=name).info(
            "语音 provider 已添加（写覆盖层 speech.local.yaml，密钥落运行时文件）")
        # 尾随热载缝（写面成功尾随语义同构）
        failure = self._fire_reload()
        if failure is not None:
            return failure
        return 201, {"name": name, "api_key_ref": runtime_ref, "status": "created"}

    # ------------------------------------------------------------- 写面：update

    @_guard_writes
    def update_provider(self, name: str, payload: dict) -> tuple[int, dict]:
        """PUT：base_url/api_key 皆可缺省（缺席 = 保留旧值）。改 key = 写运行时
        密钥文件并把条目改为 runtime 引用（摘除 api_key 字段）。对 tracked
        声明的改配以 local 同名覆盖条目表达（tracked 逐字不动）。
        注册表外键（手工声明的只读异常态）写面拒改 400。"""
        name = str(name or "").strip()
        payload = payload if isinstance(payload, dict) else {}
        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 speech.local.yaml 后重试）", status=500)
        merged = self._merged_providers(overlay, self._tracked_doc())
        if name not in merged:
            return self._reject(f"未知 provider：{name}", status=404)
        if name not in self._registry:
            return self._reject(
                f"provider {name} 在厂商注册表之外（手工声明的只读异常态，写面拒改）")

        entry, _source = merged[name]
        if payload.get("api_key") is None:
            _runtime_secrets.api_key_ref(entry)
        new_entry = dict(entry)
        if "base_url" in payload and payload.get("base_url") is not None:
            base_url = str(payload["base_url"]).strip()
            if not base_url:
                return self._reject("base_url 非法（空值）")
            if not self._valid_base_url(base_url):
                return self._reject(f"base_url 非法（须为 http(s) URL）：{base_url}")
            new_entry["base_url"] = base_url
        if payload.get("api_key") is not None:
            api_key = self._validate_api_key(payload["api_key"])
            if api_key is None:
                raw = payload.get("api_key")
                if isinstance(raw, str) and ("\r" in raw or "\n" in raw):
                    return self._newline_key_reject()
                return self._reject("api_key 非法（须为非空字符串）")
            runtime_ref = _runtime_secrets.reference("speech", name)
            _WRITE_STAGE.set("secrets.local.yaml")
            self._secrets.set("speech", name, api_key)
            _WRITE_PARTIAL.set(True)
            _WRITE_STAGE.set("speech.local.yaml")
            new_entry.pop("api_key", None)
            new_entry["api_key_ref"] = runtime_ref
        self._write_overlay_provider(name, new_entry, overlay)
        logger.bind(provider=name).info("语音 provider 已改配（写覆盖层 speech.local.yaml）")
        failure = self._fire_reload()
        if failure is not None:
            return failure
        return 200, {"name": name, "status": "ok"}

    # ------------------------------------------------------------- 写面：delete

    @_guard_writes
    def delete_provider(self, name: str) -> tuple[int, dict]:
        """DELETE：守卫（roles.tts/asr 任一引用 → 409 带引用角色清单）→
        overlay 摘除（tracked 声明写影删条目 deleted: true）+ 该条目的运行时
        Key 摘除（仅 api_key_ref 条目；环境变量引用零触碰）。注册表外键写面
        拒改 400；删除成功亦尾随 reload_hook。"""
        name = str(name or "").strip()
        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 speech.local.yaml 后重试）", status=500)
        merged = self._merged_providers(overlay, self._tracked_doc())
        if name not in merged:
            return self._reject(f"未知 provider：{name}", status=404)
        if name not in self._registry:
            return self._reject(
                f"provider {name} 在厂商注册表之外（手工声明的只读异常态，写面拒改）")

        refs = self._referencing_roles(name)
        if refs:
            roles_text = ", ".join(sorted(role for role, _ref in refs))
            return self._reject(
                f"provider 被角色绑定引用，拒绝删除：{name}"
                f"（引用角色：{roles_text}——先改绑再删）", status=409)

        entry, _source = merged[name]
        tracked_providers = self._providers_section(self._tracked_doc())
        providers = self._attached_section(overlay, "providers")
        providers.pop(name, None)
        if name in tracked_providers:
            # tracked 声明：影删条目（deleted: true，与 MCP 同型；tracked 逐字不动）
            providers[name] = {"deleted": True}
        _WRITE_STAGE.set("speech.local.yaml")
        self._persist_overlay(overlay)
        _WRITE_STAGE.set("secrets.local.yaml")
        _WRITE_PARTIAL.set(True)
        # 只删运行时密钥；环境变量引用由管理员维护，客户端不得删除。
        if str((entry or {}).get("api_key_ref") or "").strip():
            self._secrets.delete("speech", name)
        logger.bind(provider=name).info(
            "语音 provider 已删除（overlay 摘除/影删，运行时密钥同步摘除）")
        failure = self._fire_reload()
        if failure is not None:
            return failure
        return 200, {"deleted": name, "status": "ok"}

    # ------------------------------------------------------------- 写面：set_role

    @_guard_writes
    def set_role(self, role: str, ref: str) -> tuple[int, dict]:
        """角色持久化绑定：role ∈ {tts, asr}（固定双角色，未知 400）；ref 形态
        provider/model（裸名一律 400，写面比装载面更严）；provider 须在厂商
        注册表内（缺席/表外键 400 指名——表外键为手工声明的只读异常态，修订
        记录 7）且注册表支持所设角色（单栖厂商拒设 400 指名）。
        落 overlay roles 段 + 尾随热载缝。"""
        role = str(role or "").strip()
        ref = str(ref or "").strip()
        if role not in _KNOWN_ROLES:
            return self._reject(
                f"未知 role：{role}（语音角色集固定：tts, asr）")
        provider_key, sep, model = ref.partition("/")
        if not sep or not provider_key or not model:
            return self._reject(
                f"ref 形态非法（写面强制显式绑定，应为 provider/model，裸模型名"
                f"不接受）：{ref}")
        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 speech.local.yaml 后重试）", status=500)
        merged = self._merged_providers(overlay, self._tracked_doc())
        if provider_key not in self._registry:
            if provider_key in merged:
                return self._reject(
                    f"provider {provider_key} 在厂商注册表之外（手工声明的只读"
                    "异常态，写面拒改绑定）")
            return self._reject(
                f"未知 provider：{provider_key}（不在厂商注册表，写面不收；"
                f"可用厂商：{', '.join(sorted(self._registry))}）")
        supported = self._registry.get(provider_key) or {}
        if role not in supported:
            return self._reject(
                f"厂商 {provider_key} 不支持 {role} 角色（单栖厂商拒设——注册表仅"
                f"声明：{', '.join(sorted(supported)) or '∅'}）")
        roles = self._attached_section(overlay, "roles")
        roles[role] = ref
        self._persist_overlay(overlay)
        logger.bind(role=role).info(
            "语音角色绑定已持久化（写覆盖层 speech.local.yaml）：{} → {}", role, ref)
        failure = self._fire_reload()
        if failure is not None:
            return failure
        return 200, {"role": role, "model": ref, "status": "ok"}

    # ------------------------------------------------------------- 写面：set_params

    @_guard_writes
    def set_params(self, payload: dict) -> tuple[int, dict]:
        """合成参数持久化（载荷冻结 = 扁平键值，：{"voice": ...}
        直写 params.tts 段，零嵌套包裹）。键白名单 = 已注册默认键（voice/
        format/sample_rate——「新增键无默认 = 装载即拒」的写面延伸，
        未知键 400 指名零落盘）；部分键写入（缺席键不动——保持 tracked/出厂
        默认值）；落 overlay params.tts 段 + 尾随热载缝。"""
        payload = payload if isinstance(payload, dict) else {}
        unknown = sorted(str(k) for k in payload if str(k) not in _TTS_PARAM_KEYS)
        if unknown:
            return self._reject(
                f"params 未知键 {unknown}（白名单 = 已注册默认键 "
                f"{sorted(_TTS_PARAM_KEYS)}；新增配置键必须带出厂默认值——"
                "先在 TtsParams 同层登记默认再启用）")
        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 speech.local.yaml 后重试）", status=500)
        updates = {k: payload[k] for k in payload if str(k) in _TTS_PARAM_KEYS}
        try:
            parse_streaming_params(updates) #  四键类型/值域（与装载面同源，坏值零落盘）
        except SpeechConfigError as exc:
            return self._reject(str(exc))
        if not updates:
            return 200, {"tts": self.view_params(), "status": "ok"}
        params_doc = self._attached_section(overlay, "params")
        tts = self._attached_section(params_doc, "tts")
        tts.update(updates)
        self._persist_overlay(overlay)
        logger.bind(role="tts").info(
            "语音合成参数已持久化（写覆盖层 speech.local.yaml）：{}",
            sorted(str(k) for k in updates),
        )
        failure = self._fire_reload()
        if failure is not None:
            return failure
        return 200, {"tts": self.view_params(), "status": "ok"}

    # ------------------------------------------------------------- 试听面

    async def test_tts(self, text: str) -> tuple[int, bytes | dict]:
        """TTS 短句实测（冻结形态）：用当前 tts 绑定按
        注册表构造客户端（构造期密钥展开——展开后值达构造面）合成短句 →
        (200, 音频 bytes)；空 text 400；超长截断 200 字符 + 截断事实落日志；
        绑定缺席/悬空 409 带说明；密钥引用环境缺席 → 502 点名变量（值永不进
        报文）；构造失败/合成失败 → 502 带说明不炸（可重复）。"""
        text = str(text or "")
        if not text.strip():
            return self._reject("text 必填（非空字符串，试听短句）")
        if len(text) > _TTS_TEST_MAX_CHARS:
            logger.warning("试听文本超长（{} 字符），截断至 {} 字符合成",
                           len(text), _TTS_TEST_MAX_CHARS)
            text = text[:_TTS_TEST_MAX_CHARS]

        overlay, overlay_ok = self._overlay_doc()
        merged = self._merged_providers(overlay if overlay_ok else {},
                                        self._tracked_doc())
        ref = self.view_roles().get("tts")
        if not ref:
            return self._reject(
                "tts 绑定缺席（试听需要 roles.tts 绑定——先经 "
                "PUT /config/speech/roles/tts 改绑）", status=409)
        provider_name, _, model = str(ref).partition("/")
        hit = merged.get(provider_name)
        if hit is None:
            return self._reject(
                f"tts 绑定悬空：provider {provider_name} 未在 providers 段声明"
                "（试听面不可用）", status=409)
        cls = (self._registry.get(provider_name) or {}).get("tts")
        if cls is None:
            return self._reject(
                f"厂商 {provider_name} 不支持 tts 角色（试听面不可用）",
                status=409)
        binding, _source = hit
        try:
            key = _runtime_secrets.resolve_api_key(
                binding, provider=provider_name, environ=self._environ,
                store=self._secrets, error_type=SpeechConfigError)
        except (SpeechConfigError, _runtime_secrets.SecretReferenceError) as exc:
            return self._reject(f"试听失败：{exc}", status=502)
        params = self._merged_params(overlay if overlay_ok else {},
                                     self._tracked_doc())
        # 音色-模型错配预检：零网络纯函数，命中即 409 人话说明（配置冲突
        # 与绑定缺席同档——不发上游请求，免于 411/418 盲猜）
        voices = params.get("voices")
        issue = voice_binding_issue(
            model, params.get("voice"), voices if isinstance(voices, dict) else None)
        if issue:
            logger.warning("试听音色-模型预检拦截（409）：{}", issue)
            return self._reject(issue, status=409)
        try:
            # 构造期密钥展开（同源：展开后值达构造面，非 ${} 引用透传）
            client = cls(
                base_url=str(binding.get("base_url") or "").rstrip("/"),
                api_key=key,
                model=model,
                voice=params.get("voice"),
                format=params.get("format"),
                sample_rate=params.get("sample_rate"),
                voices=params.get("voices"), #：与工厂路同参（两路一致）
            )
        except Exception as exc:  # noqa: BLE001 — 构造失败（含密钥缺席形态）→ 502
            logger.warning("试听客户端构造失败（收敛 502，不炸）：{!r}", exc)
            return self._reject(
                f"试听客户端构造失败（{provider_name}/{model}）：{exc}",
                status=502)
        try:
            audio, _fmt = await asyncio.wait_for(
                asyncio.to_thread(client.synthesize, text),
                timeout=_TTS_TEST_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001 — 合成失败/超时 → 502 不炸（可重复）
            # 上游诊断透传：状态码 + 上游 code/message，脱敏（密钥值/
            # 签名/令牌形态）后截断 300 字符——报文与日志同源，排障零旁路探针
            secrets = (key,) if key else ()
            diagnostic = describe_upstream_error(exc, secrets=secrets)
            logger.warning("试听合成失败（收敛 502，不炸）：{}：{}",
                           type(exc).__name__, diagnostic)
            status, body = self._reject(
                f"试听合成失败（{provider_name}/{model}）：{diagnostic}", status=502)
            response = getattr(exc, "response", None)
            if response is not None and getattr(response, "status_code", None) is not None:
                body["upstream"] = upstream_diagnostic(response, secrets=secrets)
            return status, body
        return 200, bytes(audio or b"")

    @staticmethod
    def _reject_asr(message: str, code: str, status: int) -> tuple[int, dict]:
        return int(status), {"error": message, "code": code}

    async def test_asr(self, audio: bytes, fmt: str) -> tuple[int, dict]:
        """ASR 识别测试：按当前 roles.asr 合并配置现场构造识别客户端转写一段音频。

        与 test_tts 同纪律：绑定缺席 503（asr_not_configured）/ 参数或扩展名问题 400 /
        密钥缺席 503（asr_key_missing）/ 渠道配置构造失败 503（asr_config_invalid）/
        上游失败或超时 502（asr_* 分类码），报文经 bridge_response 落成统一信封
        （error=稳定码，detail=中文说明，code 为兼容副本）。调用成功但无有效说话声
        → 200 {"text": "", "empty": True, "message": ...}（空结果与调用失败分开表达）。
        纯测试动作：零配置落盘、零热载、零事件/资产写入、零 AI 触发；不记转写正文进日志。
        """
        ext = str(fmt or "").strip().lower().lstrip(".")
        if not ext or ext not in _ASR_TEST_EXTS:
            return self._reject_asr(
                "测试音频格式不支持（可选 wav / mp3 / m4a / ogg / opus；"
                "DeepSeek 识别仅收 wav 或 ogg/opus）", "unsupported_media", 400)
        data = bytes(audio or b"")
        if not data:
            return self._reject_asr("测试音频为空，请录一段声音或选择非空音频文件",
                                    "invalid_parameter", 400)
        if len(data) > _ASR_TEST_MAX_BYTES:
            return self._reject_asr("测试音频超过 10 MiB 上限，请缩短录音后再试",
                                    "file_too_large", 413)

        overlay, overlay_ok = self._overlay_doc()
        merged = self._merged_providers(overlay if overlay_ok else {},
                                        self._tracked_doc())
        ref = self.view_roles().get("asr")
        if not ref:
            return self._reject_asr(
                "尚未绑定语音识别（asr）用途——请先在本页上方「语音识别 asr」选择渠道并填写模型名保存",
                "asr_not_configured", 503)
        provider_name, _, model = str(ref).partition("/")
        hit = merged.get(provider_name)
        if hit is None:
            return self._reject_asr(
                f"asr 绑定的渠道 {provider_name} 不存在或已删除，请重新绑定", "asr_config_invalid", 503)
        cls = (self._registry.get(provider_name) or {}).get("asr")
        if cls is None:
            return self._reject_asr(
                f"厂商 {provider_name} 不支持语音识别（asr）", "asr_config_invalid", 503)
        binding, _source = hit
        try:
            key = _runtime_secrets.resolve_api_key(
                binding, provider=provider_name, environ=self._environ,
                store=self._secrets, error_type=SpeechConfigError)
        except (SpeechConfigError, _runtime_secrets.SecretReferenceError) as exc:
            return self._reject_asr(f"语音识别密钥未就绪：{exc}", "asr_key_missing", 503)
        secrets = (key,) if key else ()
        client = None
        try:
            client = cls(
                base_url=str(binding.get("base_url") or "").rstrip("/"),
                api_key=key,
                model=model,
            )
        except Exception as exc:  # noqa: BLE001 — 构造失败（含密钥展开异常）→ 脱敏说明
            diagnostic = describe_upstream_error(exc, secrets=secrets)
            logger.warning("ASR 测试客户端构造失败（{}）：{}", provider_name, type(exc).__name__)
            code = "asr_key_missing" if isinstance(exc, SpeechConfigError) else "asr_config_invalid"
            return self._reject_asr(
                f"语音识别客户端未能启动（{provider_name}/{model}）：{diagnostic}"[:300],
                code, 503)

        try:
            text = await asyncio.wait_for(
                asyncio.to_thread(client.transcribe, data, format=ext),
                timeout=_ASR_TEST_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            logger.warning("ASR 测试转写超时（provider={} model={}）", provider_name, model)
            return self._reject_asr(
                f"识别测试超时：超过 {int(_ASR_TEST_TIMEOUT_S)} 秒未返回结果，请检查网络或稍后重试",
                "asr_timeout", 502)
        except SpeechUpstreamError as exc:
            diag = describe_upstream_error(exc, secrets=secrets)
            logger.warning("ASR 测试上游拒绝/失败（provider={} status={}）：{}",
                           provider_name, exc.status, diag)
            status = exc.status
            if status == 429:
                code, prefix = "asr_quota_or_rate", "额度不足、欠费或请求太频繁"
            elif status in (401, 403):
                code, prefix = "asr_auth_failed", "API Key 无效或没有权限"
            elif (status is not None and 400 <= status < 500) or "不支持" in diag or "上限" in diag:
                code, prefix = "asr_rejected", "音频被识别服务拒绝"
            else:
                code, prefix = "asr_failed", "语音识别调用失败"
            return self._reject_asr(f"{prefix}：{diag}"[:320], code, 502)
        except Exception as exc:  # noqa: BLE001 — 网络/解析等异常统一脱敏返回
            diag = describe_upstream_error(exc, secrets=secrets)
            logger.warning("ASR 测试异常（provider={} type={}）：{}", provider_name,
                           type(exc).__name__, diag)
            code = "asr_timeout" if "timeout" in type(exc).__name__.lower() else "asr_failed"
            prefix = "识别超时" if code == "asr_timeout" else "识别测试失败"
            return self._reject_asr(f"{prefix}（{provider_name}/{model}）：{diag}"[:320], code, 502)
        finally:
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001 — 关闭失败不影响测试结果
                    pass

        text_str = str(text or "").strip()
        if not text_str:
            return 200, {
                "text": "",
                "empty": True,
                "message": "识别服务已连通，但没有听出有效说话声——请靠近麦克风、正常音量说一段话再试",
            }
        logger.info("ASR 识别测试成功（provider={} model={} chars={}）",
                    provider_name, model, len(text_str))
        return 200, {"text": text_str, "empty": False}

    # ------------------------------------------------------------- overlay 落盘

    def _write_overlay_provider(self, name: str, entry: dict, overlay: dict) -> None:
        """providers 段单条目落盘（键位保持——已有同名键原位覆盖，新键尾插；
        其余内容原样保留：覆盖层是用户/写面共管文档，非本写面独占）。"""
        providers = self._attached_section(overlay, "providers")
        providers[name] = entry
        self._persist_overlay(overlay)

    def _persist_overlay(self, overlay: dict) -> None:
        """覆盖层写回（写面唯一落盘点：speech.local.yaml；tracked speech.yaml
        永不触碰）。键插入序保持（文本序可对账）；写盘机械面经 common/config_io
        （本模块零写原语——「语义在桥、笔画在 common」）。"""
        _config_io.write_yaml_doc(self._overlay_path, overlay)
