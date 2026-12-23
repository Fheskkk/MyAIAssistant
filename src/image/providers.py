"""image/providers.py ——生图渠道 vendor 注册表 + 配置装载 + 客户端工厂。

  的实现面。配置形态镜像 speech 族：

  providers:                         # 渠道台账（名字自定）
    bailian:
      vendor: bailian_wanx           # 注册表键（_VENDORS）
      base_url: https://dashscope.aliyuncs.com/api/v1
      api_key: ${DASHSCOPE_API_KEY}  # 密钥只写 ${ENV_VAR} 引用，零入库
      params: {size: 1024x1024, sizes: [...], timeout: 120, response_format: b64_json}
  generate: bailian/<生图模型名>      # 绑定键：provider/model

装载优先级（speech 同构）：显式 path > ASSISTANT_IMAGE_YAML > configs/image.local.yaml
（存在才用；v1 逐层继承 tracked）> configs/image.yaml（tracked 出厂 = providers 空表
+ generate 缺席）。绑定缺席/悬空/vendor 未知/密钥环境缺席 → build_image_client
返回 None（声明式缺席：image_gen 不注册，零炸启动）。

vendor 注册表 _VENDORS（v1 双 vendor，注册表留扩——新 vendor = 加客户端类 + 登记一行）：
  bailian_wanx   百炼 wanx 文生图异步任务形态：POST 创建任务（X-DashScope-Async）
                 → GET /tasks/{id} 轮询至终态 → 下载结果 URL 取图字节；
  openai_images  OpenAI 兼容同步形态：POST /images/generations → data[0].b64_json
                 （或 url 二段下载）。

鸭子面（ImageClient）：generate(prompt, *, size=None) -> (bytes, ext, revised_prompt|None)
——同步阻塞面（消费方 image_gen 工具经线程池 + 超时护栏消费，ASR/TTS 约定）；
上游非 2xx/字段缺失 → ImageUpstreamError（附脱敏响应体片段——约定：零透传
即打回）；任务终态失败 → ImageUpstreamError；轮询超时 → TimeoutError。

超时护栏（实现面裁量，登记 notes）：params.timeout = 单次生成总预算（缺省
DEFAULT_TIMEOUT_S=120s，含异步轮询）；HTTP 单步超时 = min(总预算余量, 60s)；
wanx 轮询间隔 2s。零重试（vendor 自身之外不重放——生图非幂等且计费）。

尺寸口径：工具面统一 "宽x高"（如 1024x1024）；客户端声明 sizes 白名单（vendor
缺省集，params.sizes 可覆盖），bailian_wanx 发送时转写为 "宽*高"。

本单元只被装配根 main import（tools/imagegen 经 activate 注入鸭子面）；
依赖面只有 common/events/storage（storage.assets.sniff_image_ext 定 ext）。
密钥零回显：配置产物保留 ${VAR} 引用原文，展开值只活在客户端实例；诊断文本经
redact 逐字替换密钥 + Bearer/sk-/长不透明串掩码。

我是：生图渠道的配置装载、客户端工厂与 wire 协议实现。我不是：工具（tools/
imagegen）、落盘（storage/assets 唯一写面）、提示词抛光（不加中间层）。
"""

from __future__ import annotations

import base64
import binascii
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

import httpx
import yaml
from loguru import logger

from src.common import config_layers as _config_layers
from src.common import config_sources as _config_sources
from src.common import config_version as _config_version
from src.common import paths as _paths
from src.common import runtime_secrets as _runtime_secrets
from src.storage.assets import sniff_image_ext

_DEFAULT_CONFIG_DIR = _paths.TRACKED_CONFIG_DIR
_TRACKED_NAME = "image.yaml"

_ENV_REF_PATTERN = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")

DEFAULT_TIMEOUT_S = 120.0       # 单次生成总预算（params.timeout 覆盖）
_STEP_TIMEOUT_CAP_S = 60.0      # HTTP 单步超时上限
_WANX_POLL_INTERVAL_S = 2.0     # wanx 任务轮询间隔

_WANX_CREATE_PATH = "/services/aigc/text2image/image-synthesis"
_WANX_TASK_PATH = "/tasks/{task_id}"
_OPENAI_IMAGES_PATH = "/images/generations"

_PARAM_KEYS = frozenset({"size", "sizes", "timeout", "response_format"})
_SIZE_RE = re.compile(r"^\d{2,5}x\d{2,5}$")

_DIAG_MAX_CHARS = 300
_REDACTED = "***"
_REDACT_RULES = (
    (re.compile(r"(?i)\bbearer\s+[^\s'\",;]+"), "Bearer " + _REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}"), "sk-" + _REDACTED),
    (re.compile(r"(?i)\b(signature|accesskeyid|ossaccesskeyid|security[-_]token|"
                r"token|api[-_]?key|expires)=([^&\s'\"<>]+)"), r"\1=" + _REDACTED),
)
_OPAQUE_RE = re.compile(r"[A-Za-z0-9+/=_\-]{48,}")


class ImageConfigError(ValueError):
    """image 配置非法（结构/值域/未知键/密钥引用缺席）——工厂收敛为 None。"""


class ImageUpstreamError(RuntimeError):
    """生图上游协议步失败：step 点名协议步，status 为 HTTP 状态（无则 None），
    消息附脱敏响应体片段（≤300 字符，零密钥）。"""

    def __init__(self, step: str, diagnostic: str, status: int | None = None) -> None:
        super().__init__(f"{step} 失败：{diagnostic}")
        self.step = step
        self.status = status
        self.diagnostic = diagnostic


# ---------------------------------------------------------------- 诊断（脱敏 + 截断）

def redact(text: str, secrets=()) -> str:
    out = str(text or "")
    for secret in secrets or ():
        if secret and len(str(secret)) >= 4:
            out = out.replace(str(secret), _REDACTED)
    for pattern, repl in _REDACT_RULES:
        out = pattern.sub(repl, out)
    return _OPAQUE_RE.sub(_REDACTED, out)


def _clip(text: str, limit: int = _DIAG_MAX_CHARS) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _body_snippet(response, secrets=()) -> str:
    try:
        body = str(getattr(response, "text", "") or "")
    except Exception:  # noqa: BLE001 — 诊断面不制造新错误
        body = ""
    return _clip(redact(body, secrets), 200)


def _diagnostic(response, secrets=()) -> str:
    """上游响应 → "HTTP <状态>；body=<脱敏片段>"（响应体片段即错误透传面）。"""
    parts = [f"HTTP {getattr(response, 'status_code', '?')}"]
    snippet = _body_snippet(response, secrets)
    if snippet:
        parts.append(f"body={snippet}")
    return _clip("；".join(parts))


# ---------------------------------------------------------------- 协议面

class ImageClient(Protocol):
    """生图客户端鸭子面（冻结面）。"""

    sizes: tuple[str, ...]
    timeout_s: float

    def generate(self, prompt: str, *, size: str | None = None) -> tuple[bytes, str, str | None]:
        ...


def normalize_size(size: object) -> str:
    """尺寸口径归一："1024*1024" / "1024×1024" / " 1024X1024 " → "1024x1024"。"""
    return str(size or "").strip().lower().replace("*", "x").replace("×", "x").replace(" ", "")


# ---------------------------------------------------------------- 配置产物

@dataclass(frozen=True)
class ProviderBinding:
    """渠道绑定（api_key 保持 ${VAR} 引用原文——密钥值永不进配置产物/日志）。"""

    vendor: str
    base_url: str
    api_key: str
    params: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ImageConfig:
    providers: dict = field(default_factory=dict)  # name → ProviderBinding
    generate: str | None = None                    # "provider/model"


def _parse_params(name: str, raw: object) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ImageConfigError(f"providers.{name}.params 必须是映射")
    unknown = sorted(set(map(str, raw)) - _PARAM_KEYS)
    if unknown:
        raise ImageConfigError(
            f"providers.{name}.params 未知键 {unknown}（新增配置键必须带出厂默认值）")
    out: dict = {}
    if raw.get("size") is not None:
        size = normalize_size(raw["size"])
        if not _SIZE_RE.fullmatch(size):
            raise ImageConfigError(f"providers.{name}.params.size 必须形如 1024x1024")
        out["size"] = size
    if raw.get("sizes") is not None:
        sizes = raw["sizes"]
        if not isinstance(sizes, list) or not sizes:
            raise ImageConfigError(f"providers.{name}.params.sizes 必须是非空列表")
        normalized = tuple(normalize_size(s) for s in sizes)
        if not all(_SIZE_RE.fullmatch(s) for s in normalized):
            raise ImageConfigError(f"providers.{name}.params.sizes 元素必须形如 1024x1024")
        out["sizes"] = normalized
    if raw.get("timeout") is not None:
        timeout = raw["timeout"]
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ImageConfigError(f"providers.{name}.params.timeout 必须是正数（秒）")
        out["timeout"] = float(timeout)
    if "response_format" in raw:
        fmt = raw["response_format"]
        if fmt is not None and not isinstance(fmt, str):
            raise ImageConfigError(f"providers.{name}.params.response_format 必须是字符串或 null")
        out["response_format"] = fmt
    return out


def _parse(raw: object) -> ImageConfig:
    if raw is None:
        return ImageConfig()
    if not isinstance(raw, dict):
        raise ImageConfigError(f"image.yaml 顶层必须是映射，实得 {raw.__class__.__name__}")
    providers_raw = raw.get("providers")
    if providers_raw is None:
        providers_raw = {}
    if not isinstance(providers_raw, dict):
        raise ImageConfigError("providers 段必须是映射（渠道名 → {vendor, base_url, api_key}）")
    providers: dict = {}
    for name, row in providers_raw.items():
        if not isinstance(row, dict):
            raise ImageConfigError(f"providers.{name} 必须是映射")
        if row.get("deleted"):
            logger.info("image providers 段影删墓碑条目剔除（不进绑定域）：{}", name)
            continue
        try:
            runtime_ref = _runtime_secrets.api_key_ref(row)
        except _runtime_secrets.SecretReferenceError as exc:
            raise ImageConfigError(f"providers.{name}：{exc}") from None
        providers[str(name)] = ProviderBinding(
            vendor=str(row.get("vendor") or ""),
            base_url=str(row.get("base_url") or "").rstrip("/"),
            api_key=runtime_ref or str(row.get("api_key") or ""),
            params=_parse_params(str(name), row.get("params")),
        )
    generate = raw.get("generate")
    return ImageConfig(providers=providers,
                       generate=None if generate is None else str(generate))


# ---------------------------------------------------------------- 装载

def sources() -> "_config_sources.Sources":
    """文件选择（common/config_sources 单点口径——体检/热更指纹同源）。"""
    return _config_sources.image(default_dir=_DEFAULT_CONFIG_DIR)


def _read_doc(resolved: Path) -> object:
    try:
        raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RuntimeError(f"image.yaml 读取失败: {resolved.name}：{exc}") from exc
    except yaml.YAMLError as exc:
        raise ImageConfigError(f"image.yaml 不是合法 YAML: {resolved.name}") from exc
    _config_version.ensure_supported(raw, resolved)
    return raw


def load_image_config(path: str | Path | None = None) -> ImageConfig:
    """image.yaml 装载。全层缺席 → 空产物（功能缺席，不抛）；显式 path 不存在 =
    RuntimeError；结构非法 = ImageConfigError。自动发现的 v1 覆盖层逐层继承
    tracked（common/config_layers.compose，体检同一函数）。"""
    if path is not None:
        return _parse(_read_doc(Path(path)))
    src = sources()
    if src.explicit is not None:
        return _parse(_read_doc(src.explicit))
    tracked = _read_doc(src.tracked) if src.tracked.is_file() else None
    local = _read_doc(src.local) if src.local is not None and src.local.is_file() else None
    if tracked is None and local is None:
        logger.debug("image 配置全层缺席（生图能力声明式缺席）")
        return ImageConfig()
    if tracked is not None and not isinstance(tracked, dict):
        raise ImageConfigError("image.yaml 顶层必须是映射")
    doc, _mode = _config_layers.compose("image", tracked or {}, local, src.local.name)
    cfg = _parse(doc)
    logger.info("image 配置已装载：providers={} generate={}（密钥经环境变量注入）",
                sorted(cfg.providers), cfg.generate or "∅")
    return cfg


def _require_env_key(raw_key: str, provider: str) -> str:
    """展开 ${VAR} 或 runtime: 引用（客户端构造期）；缺席/损坏 → ImageConfigError。"""
    store = _runtime_secrets.RuntimeSecretStore(
        _paths.local_config_dir() / "secrets.local.yaml")
    return _runtime_secrets.resolve_key_reference(
        raw_key, provider=provider, environ=os.environ,
        store=store, error_type=ImageConfigError)


# ---------------------------------------------------------------- vendor 客户端

class _BaseImageClient:
    """vendor 客户端公共面：构造期密钥展开 + 尺寸白名单 + 超时预算 + 单步请求。"""

    vendor = ""
    default_sizes: tuple[str, ...] = ()

    def __init__(self, base_url: str, api_key: str, model: str, *,
                 size: str | None = None, sizes=None, timeout: float | None = None,
                 response_format: str | None = "b64_json",
                 transport: httpx.BaseTransport | None = None,
                 poll_interval_s: float = _WANX_POLL_INTERVAL_S) -> None:
        if not base_url:
            raise ImageConfigError(f"{self.vendor} 渠道缺 base_url")
        if not model:
            raise ImageConfigError(f"{self.vendor} 绑定缺模型名（generate: provider/model）")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.sizes = tuple(sizes) if sizes else self.default_sizes
        self.default_size = normalize_size(size) if size else None
        self.timeout_s = float(timeout) if timeout else DEFAULT_TIMEOUT_S
        self.response_format = response_format
        self.poll_interval_s = poll_interval_s
        self._transport = transport
        self.api_key = _require_env_key(api_key, f"{self.vendor}/{model}")

    def _secrets(self) -> tuple[str, ...]:
        return (self.api_key,)

    def _auth(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"}

    def _resolve_size(self, size: str | None) -> str | None:
        chosen = normalize_size(size) if size else self.default_size
        if chosen and self.sizes and chosen not in self.sizes:
            raise ValueError(f"size {chosen} 不在白名单内（可选：{', '.join(self.sizes)}）")
        return chosen

    def _call(self, step: str, send):
        """单步请求：传输异常/非 2xx → ImageUpstreamError（附脱敏响应体片段）。"""
        try:
            response = send()
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"{step} 超时：{type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            raise ImageUpstreamError(
                step, _clip(redact(f"{type(exc).__name__}: {exc}", self._secrets()))) from exc
        if not 200 <= response.status_code < 300:
            raise ImageUpstreamError(step, _diagnostic(response, self._secrets()),
                                     status=response.status_code)
        return response

    def _json(self, step: str, response) -> dict:
        try:
            payload = response.json()
        except ValueError as exc:
            raise ImageUpstreamError(
                step, f"响应非 JSON；body={_body_snippet(response, self._secrets())}") from exc
        return payload if isinstance(payload, dict) else {}

    def _download(self, client: httpx.Client, url: str) -> tuple[bytes, str]:
        """结果 URL 二段下载（presigned 对象存储：鉴权在签名参数，零 Bearer）。"""
        response = self._call("结果下载", lambda: client.get(url))
        data = response.content
        if not data:
            raise ImageUpstreamError("结果下载", "图片字节为空")
        return data, _ext_for(data, url, response.headers.get("content-type", ""))


def _ext_for(data: bytes, url: str = "", content_type: str = "") -> str:
    """扩展名：魔数嗅探 > content-type > URL 后缀（字母数字）> png。"""
    sniffed = sniff_image_ext(data)
    if sniffed:
        return sniffed
    ctype = content_type.split(";")[0].strip().lower()
    if ctype.startswith("image/"):
        sub = ctype.split("/", 1)[1]
        sub = "jpg" if sub == "jpeg" else sub
        if sub.isalnum():
            return sub
    suffix = Path(url.split("?", 1)[0]).suffix.lstrip(".").lower()
    if suffix.isalnum() and 0 < len(suffix) <= 5:
        return "jpg" if suffix == "jpeg" else suffix
    return "png"


class BailianWanxClient(_BaseImageClient):
    """百炼 wanx 文生图（异步任务形态）：

      ① POST {base_url}/services/aigc/text2image/image-synthesis
         头 X-DashScope-Async: enable；json = {model, input:{prompt},
         parameters:{n:1, size:"宽*高"?}} → output.task_id
      ② GET {base_url}/tasks/{task_id} 轮询：PENDING/RUNNING → 等待；
         SUCCEEDED → output.results[0].url（actual_prompt = revised_prompt）；
         FAILED/CANCELED/UNKNOWN → ImageUpstreamError（附 code/message 片段）；
         总预算耗尽 → TimeoutError
      ③ GET 结果 URL 取图字节（零 Bearer）。"""

    vendor = "bailian_wanx"
    default_sizes = ("1024x1024", "720x1280", "1280x720", "768x1152", "1152x768")

    def generate(self, prompt: str, *, size: str | None = None) -> tuple[bytes, str, str | None]:
        chosen = self._resolve_size(size)
        deadline = time.monotonic() + self.timeout_s
        parameters: dict = {"n": 1}
        if chosen:
            parameters["size"] = chosen.replace("x", "*")
        with httpx.Client(transport=self._transport,
                          timeout=min(self.timeout_s, _STEP_TIMEOUT_CAP_S)) as client:
            created = self._call("任务创建", lambda: client.post(
                f"{self.base_url}{_WANX_CREATE_PATH}",
                headers={**self._auth(), "X-DashScope-Async": "enable",
                         "Content-Type": "application/json"},
                json={"model": self.model, "input": {"prompt": prompt},
                      "parameters": parameters},
            ))
            output = self._json("任务创建", created).get("output")
            task_id = str((output or {}).get("task_id") or "") if isinstance(output, dict) else ""
            if not task_id:
                raise ImageUpstreamError(
                    "任务创建", f"未返回 task_id；body={_body_snippet(created, self._secrets())}")
            result = self._poll(client, task_id, deadline)
            url = str(result.get("url") or "")
            data, ext = self._download(client, url)
        revised = result.get("actual_prompt")
        return data, ext, str(revised) if revised else None

    def _poll(self, client: httpx.Client, task_id: str, deadline: float) -> dict:
        while True:
            polled = self._call("任务轮询", lambda: client.get(
                f"{self.base_url}{_WANX_TASK_PATH.format(task_id=task_id)}",
                headers=self._auth(),
            ))
            output = self._json("任务轮询", polled).get("output") or {}
            status = str(output.get("task_status") or "") if isinstance(output, dict) else ""
            if status == "SUCCEEDED":
                for row in output.get("results") or []:
                    if isinstance(row, dict) and row.get("url"):
                        return row # v1 取首张（多图 = 批量面）
                raise ImageUpstreamError(
                    "任务结果", f"成功态无图片 url；body={_body_snippet(polled, self._secrets())}")
            if status in ("FAILED", "CANCELED", "UNKNOWN"):
                raise ImageUpstreamError(
                    "任务终态", f"{status}；body={_body_snippet(polled, self._secrets())}")
            if status not in ("PENDING", "RUNNING"):
                raise ImageUpstreamError(
                    "任务轮询", f"未知状态 {status!r}；body={_body_snippet(polled, self._secrets())}")
            if time.monotonic() + self.poll_interval_s > deadline:
                raise TimeoutError(
                    f"wanx 任务轮询超时（{self.timeout_s:g}s 预算，task_id={task_id}，最后状态 {status}）")
            time.sleep(self.poll_interval_s)


class OpenAIImagesClient(_BaseImageClient):
    """OpenAI 兼容 images（同步形态）：POST {base_url}/images/generations
    json = {model, prompt, n:1, size?, response_format?} → data[0].b64_json
    （或 data[0].url 二段下载）；revised_prompt 透传。"""

    vendor = "openai_images"
    default_sizes = ("1024x1024", "1024x1536", "1536x1024", "1024x1792", "1792x1024")

    def generate(self, prompt: str, *, size: str | None = None) -> tuple[bytes, str, str | None]:
        chosen = self._resolve_size(size)
        body: dict = {"model": self.model, "prompt": prompt, "n": 1}
        if chosen:
            body["size"] = chosen
        if self.response_format:
            body["response_format"] = self.response_format
        with httpx.Client(transport=self._transport, timeout=self.timeout_s) as client:
            response = self._call("生成请求", lambda: client.post(
                f"{self.base_url}{_OPENAI_IMAGES_PATH}",
                headers={**self._auth(), "Content-Type": "application/json"},
                json=body,
            ))
            rows = self._json("生成请求", response).get("data")
            first = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else None
            if first is None:
                raise ImageUpstreamError(
                    "生成请求", f"响应缺 data[0]；body={_body_snippet(response, self._secrets())}")
            if first.get("b64_json"):
                try:
                    data = base64.b64decode(str(first["b64_json"]), validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise ImageUpstreamError("生成请求", "b64_json 解码失败") from exc
                if not data:
                    raise ImageUpstreamError("生成请求", "b64_json 为空")
                ext = _ext_for(data)
            elif first.get("url"):
                data, ext = self._download(client, str(first["url"]))
            else:
                raise ImageUpstreamError(
                    "生成请求", f"data[0] 无 b64_json/url；body={_body_snippet(response, self._secrets())}")
        revised = first.get("revised_prompt")
        return data, ext, str(revised) if revised else None


# vendor 注册表（v1 双 vendor；新 vendor = 加客户端类 + 登记一行）
_VENDORS: dict[str, type[_BaseImageClient]] = {
    BailianWanxClient.vendor: BailianWanxClient,
    OpenAIImagesClient.vendor: OpenAIImagesClient,
}


def available_vendors() -> list[str]:
    return sorted(_VENDORS)


def build_image_client(cfg: ImageConfig, *, transport: httpx.BaseTransport | None = None):
    """generate 缺席 / 绑定非 provider/model / provider 悬空 / vendor 未知 /
    ${VAR} 未设 → None + app 日志（声明式缺席，不炸装配）。"""
    ref = cfg.generate
    if not ref:
        logger.debug("image generate 绑定缺席——生图客户端不装配（image_gen 不注册）")
        return None
    provider_name, _, model = str(ref).partition("/")
    binding = cfg.providers.get(provider_name) if isinstance(cfg.providers, dict) else None
    if binding is None or not model.strip():
        logger.warning("image generate 绑定悬空或缺模型名（需 provider/model，provider 须在台账）"
                       "——生图降级缺席：{}", provider_name or "∅")
        return None
    cls = _VENDORS.get(binding.vendor)
    if cls is None:
        logger.warning("image provider {} 的 vendor {!r} 未在注册表（可选：{}）——生图降级缺席",
                       provider_name, binding.vendor, available_vendors())
        return None
    params = binding.params or {}
    try:
        client = cls(
            binding.base_url, binding.api_key, model.strip(),
            size=params.get("size"), sizes=params.get("sizes"),
            timeout=params.get("timeout"),
            response_format=params.get("response_format", "b64_json"),
            transport=transport,
        )
    except Exception as exc:  # noqa: BLE001 — 密钥引用未设等 = 降级 None（不炸装配）
        logger.warning("image 客户端装配失败（降级 None）：{}", exc)
        return None
    logger.info("image 客户端装配完成（provider={} vendor={} model={} timeout={:g}s）",
                provider_name, binding.vendor, client.model, client.timeout_s)
    return client


def build_from_disk():
    """装载 + 构造一体（装配根/热更共用）：任何异常 → None + 日志（零炸启动）。"""
    try:
        return build_image_client(load_image_config())
    except Exception as exc:  # noqa: BLE001 — 配置坏/未来版本 = 声明式缺席
        logger.warning("image 配置装载失败（生图降级缺席，照常运行）：{!r}", exc)
        return None
