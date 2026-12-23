"""image/admin.py ——生图配置热更面与设置页管理桥（装配面后半）。

热更：装配根周期调用 ImageConfigWatcher.poll()——对 config_sources.image 实际
选择的现存文件取指纹（层/路径/mtime_ns/大小），指纹变化即重装载 + 重建客户端，
经 on_swap 回调原子换入换出（装配根把回调接到 tools/imagegen 的
activate/deactivate：客户端在场 → image_gen 注册/换入；None → image_gen 注销）。

设置页管理：ImageAdminBridge 提供 /config/image/* 端点族的域逻辑——管理生图
渠道（providers）与生图模型绑定（generate），密钥只写 secrets.local.yaml 的
image 命名空间（overlay 条目只写 api_key_ref: runtime:image/<name>），写面成功
尾随 reload_hook（装配根接到 ImageConfigWatcher.reload）。写面只落
configs/image.local.yaml，tracked image.yaml 逐字不动。

边界：重载失败 = None（声明式缺席，零炸），日志点名原因、零密钥；密钥环境变量
运行中变更不触发热更（进程环境本就不热更，.env 改动需重启）。

我是：配置文件指纹比对 + 换入调度 + 生图渠道/绑定写面。我不是：配置解析/
客户端构造（providers）、工具注册（tools/imagegen）。
"""

from __future__ import annotations

import contextvars
import functools
import os
import re
from pathlib import Path
from typing import Callable

import yaml
from loguru import logger

from src.common import config_io as _config_io
from src.common import config_version as _config_version
from src.common import runtime_secrets as _runtime_secrets
from src.image import providers as _providers

# 装配根轮询间隔（秒）：覆盖层改写后数秒内生效
POLL_INTERVAL_S = 5.0

# provider 名规则（小写字母/数字/下划线）
_NAME_RE = re.compile(r"^[a-z0-9_]+$")
# 环境变量引用形态（整值引用面——与 providers._ENV_REF_PATTERN 同形约定）
_ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_URL_SCHEMES = ("http", "https")
_TRACKED_NAME = "image.yaml"

_WRITE_STAGE = contextvars.ContextVar("image_write_stage", default="配置文件")
_WRITE_PARTIAL = contextvars.ContextVar("image_write_partial", default=False)


def _fingerprint() -> tuple:
    try:
        consumed = _providers.sources().consumed()
    except Exception as exc:  # noqa: BLE001 — 定位失败视作「全层缺席」指纹
        logger.debug("image 配置定位失败（按缺席处理）：{!r}", exc)
        return ()
    out = []
    for layer, path in consumed:
        try:
            st = path.stat()
        except OSError:
            continue
        out.append((layer, str(path), st.st_mtime_ns, st.st_size))
    return tuple(out)


class ImageConfigWatcher:
    """配置指纹热更器：reload() 无条件重建并换入；poll() 指纹变化才 reload。"""

    def __init__(self, on_swap: Callable[[object], None], *,
                 builder: Callable[[], object] | None = None,
                 fingerprint: Callable[[], tuple] | None = None) -> None:
        self._on_swap = on_swap
        self._builder = builder or _providers.build_from_disk
        self._fingerprint = fingerprint or _fingerprint
        self._last: tuple | None = None
        self.client = None

    def reload(self) -> object:
        self._last = self._fingerprint()
        try:
            client = self._builder()
        except Exception as exc:  # noqa: BLE001 — 构造面失败 = 声明式缺席
            logger.warning("image 客户端重建失败（降级缺席）：{!r}", exc)
            client = None
        previous, self.client = self.client, client
        self._on_swap(client)
        if previous is not client:
            logger.info("image 客户端热更换入：{} → {}",
                        "在场" if previous is not None else "缺席",
                        "在场" if client is not None else "缺席")
        return client

    def poll(self) -> bool:
        """指纹变化 → reload 并返回 True；未变 → False（零 I/O 之外零副作用）。"""
        current = self._fingerprint()
        if self._last is not None and current == self._last:
            return False
        self.reload()
        return True


# ----------------------------------------------------------------- 设置页管理桥

class ImageAdminBridge:
    """生图渠道/绑定自助管理桥（接口契约见 /config/image/*）。

    overlay_path：必注入（测试 tmp_path；真实装配 = 覆盖层根下的 image.local.yaml）。
    tracked = overlay 同级 image.yaml（或显式 tracked_path，覆盖层根外置时由装配根
    注入代码目录下的 tracked 文件）。密钥只写 secrets.local.yaml 的 image 命名空间，
    overlay 条目只写 api_key_ref: runtime:image/<name>；明文密钥永不进日志/响应/配置。
    写面成功尾随 reload_hook（装配根接到 ImageConfigWatcher.reload，生图工具随配置
    即时换入/换出）。
    """

    def __init__(self, overlay_path, *, tracked_path=None, secrets_path=None,
                 reload_hook=None, environ=None) -> None:
        self._overlay_path = Path(overlay_path)
        secrets_file = (Path(secrets_path) if secrets_path is not None
                        else self._overlay_path.parent / "secrets.local.yaml")
        self._secrets = _runtime_secrets.RuntimeSecretStore(secrets_file)
        self._tracked_path = (Path(tracked_path) if tracked_path is not None
                              else self._overlay_path.parent / _TRACKED_NAME)
        self._reload_hook = reload_hook
        self._environ = os.environ if environ is None else environ

    # ------------------------------------------------------------- 写盘错误边界

    @staticmethod
    def _write_failure(exc: Exception, target: str, *, partial: bool = False) -> tuple[int, dict]:
        hint = _config_io.write_error_hint(exc)
        note = "；此前的配置步骤可能已部分生效，请刷新后核对" if partial else ""
        message = f"{target}写入失败：{exc.__class__.__name__}；{hint}{note}"
        logger.warning("image 管理配置写盘失败：target={} error={!r}", target, exc)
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
        if not path.is_file():
            return None, True
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 — 坏档 = 健康位 False（不炸查询面）
            logger.warning("image 管理配置解析失败（坏档降级）：{}：{!r}", path, exc)
            return None, False
        try:
            _config_version.ensure_supported(raw, path)
        except _config_version.ConfigVersionError as exc:
            logger.warning("image 管理配置版本不受支持（坏档降级）：{}", exc)
            return None, False
        return (raw if isinstance(raw, dict) else {}), True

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
    def _attached_section(doc: dict, key: str) -> dict:
        section = doc.get(key)
        if not isinstance(section, dict):
            section = {}
            doc[key] = section
        return section

    def _merged_providers(self, overlay: dict, tracked: dict) -> dict:
        merged: dict[str, tuple[dict, str]] = {}
        for name, body in self._providers_section(tracked).items():
            if isinstance(body, dict):
                merged[str(name)] = (dict(body), "tracked")
        for name, body in self._providers_section(overlay).items():
            if not isinstance(body, dict):
                continue
            name = str(name)
            if body.get("deleted"):
                merged.pop(name, None)
                continue
            merged[name] = (dict(body), "local")
        return merged

    def _merged_generate(self) -> str:
        overlay, overlay_ok = self._overlay_doc()
        doc: dict = dict(self._tracked_doc())
        if overlay_ok:
            doc.update(overlay)
        value = doc.get("generate")
        return value.strip() if isinstance(value, str) and value.strip() else ""

    # ------------------------------------------------------------- 视图面

    def view_providers(self) -> list[dict]:
        """合并视图（零密钥值）：[{name, vendor, vendor_ok, base_url,
        api_key_set, env_var, api_key_ref, source}]。overlay 坏档 → 降级空表。"""
        overlay, overlay_ok = self._overlay_doc()
        if not overlay_ok:
            logger.warning("image 管理覆盖层坏档，providers 视图降级空表（查询面不炸）：{}",
                           self._overlay_path)
            return []
        vendors = set(_providers.available_vendors())
        rows: list[dict] = []
        for name, (entry, source) in self._merged_providers(overlay, self._tracked_doc()).items():
            vendor = str(entry.get("vendor") or "")
            raw = str(entry.get("api_key") or "")
            match = _ENV_REF_RE.fullmatch(raw.strip())
            rows.append({
                "name": name,
                "vendor": vendor,
                "vendor_ok": vendor in vendors,
                "base_url": str(entry.get("base_url") or ""),
                "api_key_set": self._api_key_set(entry),
                "env_var": match.group(1) if match else None,
                "api_key_ref": _runtime_secrets.display_api_key_ref(entry),
                "source": source,
            })
        return rows

    def view_vendors(self) -> list[str]:
        """厂商注册表键只读清单（前端厂商下拉数据源）。"""
        return _providers.available_vendors()

    def view_binding(self) -> str:
        return self._merged_generate()

    def _api_key_set(self, entry: dict) -> bool:
        try:
            if _runtime_secrets.api_key_ref(entry):
                return bool(_runtime_secrets.resolve_api_key(
                    entry, provider="view", environ=self._environ,
                    store=self._secrets, error_type=_providers.ImageConfigError))
            raw = str(entry.get("api_key") or "")
            match = _ENV_REF_RE.fullmatch(raw.strip())
            if match is not None:
                return bool(self._environ.get(match.group(1)))
            return bool(raw)
        except (_runtime_secrets.SecretReferenceError, _providers.ImageConfigError):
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
        if not isinstance(raw, str) or not raw:
            return None
        if "\r" in raw or "\n" in raw:
            return None
        return raw

    def _fire_reload(self) -> tuple[int, dict] | None:
        if self._reload_hook is None:
            return None
        try:
            self._reload_hook()
        except Exception as exc:  # noqa: BLE001 — 盘面已落，重启自愈
            logger.warning("image 管理写面热重载失败（盘面已落盘，重启自愈）：{!r}", exc)
            return 500, {"error": f"配置已落盘，但热重载失败（旧客户端保留，重启后生效）：{exc}"}
        return None

    # ------------------------------------------------------------- 写面：渠道

    @_guard_writes
    def add_provider(self, payload: dict) -> tuple[int, dict]:
        payload = payload if isinstance(payload, dict) else {}
        name = str(payload.get("name") or "").strip()
        if not name:
            return self._reject("缺必填字段：name")
        if not _NAME_RE.fullmatch(name):
            return self._reject(f"name 非法（须匹配 ^[a-z0-9_]+$，小写）：{name}")
        vendor = str(payload.get("vendor") or "").strip()
        vendors = _providers.available_vendors()
        if vendor not in vendors:
            return self._reject(
                f"vendor 非法：{vendor or '∅'}（可选：{', '.join(vendors)}）")
        base_url = str(payload.get("base_url") or "").strip()
        if not base_url:
            return self._reject("缺必填字段：base_url")
        if not self._valid_base_url(base_url):
            return self._reject(f"base_url 非法（须为 http(s) URL）：{base_url}")
        api_key = self._validate_api_key(payload.get("api_key"))
        if api_key is None:
            raw = payload.get("api_key")
            if isinstance(raw, str) and ("\r" in raw or "\n" in raw):
                return self._reject("api_key 含换行符（运行时密钥按单行字符串保存）")
            return self._reject("缺必填字段：api_key（非空字符串）")

        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 image.local.yaml 后重试）", status=500)
        if name in self._merged_providers(overlay, self._tracked_doc()):
            return self._reject(f"provider 重名（合并视图已存在且非影删）：{name}", status=409)

        runtime_ref = _runtime_secrets.reference("image", name)
        _WRITE_STAGE.set("secrets.local.yaml")
        self._secrets.set("image", name, api_key)
        _WRITE_PARTIAL.set(True)
        _WRITE_STAGE.set("image.local.yaml")
        providers = self._attached_section(overlay, "providers")
        providers[name] = {
            "vendor": vendor,
            "base_url": base_url.rstrip("/"),
            "api_key_ref": runtime_ref,
        }
        self._persist_overlay(overlay)
        logger.bind(provider=name).info("生图 provider 已添加（写覆盖层 image.local.yaml）")
        failure = self._fire_reload()
        if failure is not None:
            return failure
        return 201, {"name": name, "vendor": vendor, "api_key_ref": runtime_ref,
                     "status": "created"}

    @_guard_writes
    def update_provider(self, name: str, payload: dict) -> tuple[int, dict]:
        name = str(name or "").strip()
        payload = payload if isinstance(payload, dict) else {}
        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 image.local.yaml 后重试）", status=500)
        merged = self._merged_providers(overlay, self._tracked_doc())
        if name not in merged:
            return self._reject(f"未知 provider：{name}", status=404)
        entry, _source = merged[name]
        if str(entry.get("vendor") or "") not in _providers.available_vendors():
            return self._reject(
                f"provider {name} 的 vendor 不在注册表（手工声明的只读异常态，写面拒改）")
        new_entry = dict(entry)
        if "base_url" in payload and payload.get("base_url") is not None:
            base_url = str(payload["base_url"]).strip()
            if not base_url:
                return self._reject("base_url 非法（空值）")
            if not self._valid_base_url(base_url):
                return self._reject(f"base_url 非法（须为 http(s) URL）：{base_url}")
            new_entry["base_url"] = base_url.rstrip("/")
        if payload.get("api_key") is not None:
            api_key = self._validate_api_key(payload["api_key"])
            if api_key is None:
                raw = payload.get("api_key")
                if isinstance(raw, str) and ("\r" in raw or "\n" in raw):
                    return self._reject("api_key 含换行符（运行时密钥按单行字符串保存）")
                return self._reject("api_key 非法（须为非空字符串）")
            runtime_ref = _runtime_secrets.reference("image", name)
            _WRITE_STAGE.set("secrets.local.yaml")
            self._secrets.set("image", name, api_key)
            _WRITE_PARTIAL.set(True)
            _WRITE_STAGE.set("image.local.yaml")
            new_entry.pop("api_key", None)
            new_entry["api_key_ref"] = runtime_ref
        providers = self._attached_section(overlay, "providers")
        providers[name] = new_entry
        self._persist_overlay(overlay)
        logger.bind(provider=name).info("生图 provider 已改配（写覆盖层 image.local.yaml）")
        failure = self._fire_reload()
        if failure is not None:
            return failure
        return 200, {"name": name, "status": "ok"}

    @_guard_writes
    def delete_provider(self, name: str) -> tuple[int, dict]:
        name = str(name or "").strip()
        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 image.local.yaml 后重试）", status=500)
        merged = self._merged_providers(overlay, self._tracked_doc())
        if name not in merged:
            return self._reject(f"未知 provider：{name}", status=404)
        entry, _source = merged[name]
        if str(entry.get("vendor") or "") not in _providers.available_vendors():
            return self._reject(
                f"provider {name} 的 vendor 不在注册表（手工声明的只读异常态，写面拒改）")
        binding = self._merged_generate()
        if binding and binding.partition("/")[0] == name:
            return self._reject(
                f"provider 被生图绑定引用，拒绝删除：{name}（generate: {binding}——先解除绑定再删）",
                status=409)
        tracked_providers = self._providers_section(self._tracked_doc())
        providers = self._attached_section(overlay, "providers")
        providers.pop(name, None)
        if name in tracked_providers:
            providers[name] = {"deleted": True}
        _WRITE_STAGE.set("image.local.yaml")
        self._persist_overlay(overlay)
        _WRITE_STAGE.set("secrets.local.yaml")
        _WRITE_PARTIAL.set(True)
        if str((entry or {}).get("api_key_ref") or "").strip():
            self._secrets.delete("image", name)
        logger.bind(provider=name).info(
            "生图 provider 已删除（overlay 摘除/影删，运行时密钥同步摘除）")
        failure = self._fire_reload()
        if failure is not None:
            return failure
        return 200, {"deleted": name, "status": "ok"}

    # ------------------------------------------------------------- 写面：绑定

    @_guard_writes
    def set_binding(self, payload: dict) -> tuple[int, dict]:
        payload = payload if isinstance(payload, dict) else {}
        ref = str(payload.get("model") or "").strip()
        overlay, healthy = self._overlay_doc()
        if not healthy:
            return self._reject(
                "覆盖层配置解析失败（坏档不雪上加霜，写面拒绝落盘；"
                "请手工修复 image.local.yaml 后重试）", status=500)
        if not ref:
            tracked = self._tracked_doc()
            if isinstance(tracked.get("generate"), str):
                overlay["generate"] = None
            else:
                overlay.pop("generate", None)
            self._persist_overlay(overlay)
            logger.info("生图绑定已解除（写覆盖层 image.local.yaml）")
            failure = self._fire_reload()
            if failure is not None:
                return failure
            return 200, {"binding": "", "status": "ok"}
        provider_key, sep, model = ref.partition("/")
        if not sep or not provider_key or not model.strip():
            return self._reject(
                f"ref 形态非法（应为 provider/model，裸模型名不接受）：{ref}")
        merged = self._merged_providers(overlay, self._tracked_doc())
        entry = merged.get(provider_key)
        if entry is None:
            return self._reject(f"未知 provider：{provider_key}（先添加生图渠道）")
        if str(entry[0].get("vendor") or "") not in _providers.available_vendors():
            return self._reject(
                f"provider {provider_key} 的 vendor 不在注册表（手工声明的只读异常态，写面拒改绑定）")
        overlay["generate"] = f"{provider_key}/{model.strip()}"
        self._persist_overlay(overlay)
        logger.info("生图绑定已持久化（写覆盖层 image.local.yaml）：{}", overlay["generate"])
        failure = self._fire_reload()
        if failure is not None:
            return failure
        return 200, {"binding": overlay["generate"], "status": "ok"}

    # ------------------------------------------------------------- overlay 落盘

    def _persist_overlay(self, overlay: dict) -> None:
        _config_io.write_yaml_doc(self._overlay_path, overlay)
