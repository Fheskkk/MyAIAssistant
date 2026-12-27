"""speech/providers.py ——语音供应商抽象 + 两段式配置（语音双工基座）。

 接口契约的实现面。三段式 speech.yaml（与 models.yaml 同构约定）：

  providers:                        # 第一层：厂商
    dashscope:
      base_url: https://dashscope.aliyuncs.com/api/v1
      api_key: ${DASHSCOPE_API_KEY}   # 密钥只写 ${ENV_VAR} 引用，零入库
  roles:                            # 第二层：角色 → "provider键/模型名"
    tts: dashscope/cosyvoice-v1
    asr: dashscope/paraformer-v2 # ASR 消费；本实现先定义面
  params:                           # 第三段：合成参数（全键带出厂默认）
    tts: {voice: longxiaochun, format: mp3, sample_rate: 22050}
    # voices：model → 音色全名含版本后缀 映射（缺席/未命中回退 voice）

装载优先级（models.yaml 同构）：显式 path > ASSISTANT_SPEECH_YAML 环境变量
> configs/speech.local.yaml（存在才用，gitignored 覆盖层）> configs/speech.yaml
（tracked 出厂默认 = providers 空表）。全部缺席/空 → 降级（SpeechConfig 空产物，
不炸装配——可选组件默认关闭同款降级哲学）。

鸭子面：消费方只依赖 AsrClient/TtsClient Protocol；synthesize
超时/异常原样上抛，降级判定在调用方（web 适配器渲染面——文本始终第一交付）。
密钥展开延迟到客户端构造期：api_key 以 ${VAR} 引用形态进
SpeechConfig（配置面无密钥值），DashscopeTtsClient 构造时展开，引用变量缺席 =
raise SpeechConfigError（点名变量），build_tts_client 收敛为 None + app 日志
（降级语义，不炸装配）。密钥值永不进日志。

影删墓碑装载过滤：providers
段条目 deleted 真值 = 覆盖层影删墓碑（`{deleted: true}` 同型），_parse 剔除并
logger.info 点名渠道——僵尸 ProviderBinding（空 base_url）不再进入绑定域
（llm 装载脸同款语义）；非 dict 条目严格拒绝（SpeechConfigError）。

依赖边：本单元只被装配根 main import（web 适配器经构造注入鸭子面，
不 import 本单元）；kernel 不 import speech。

我是：语音供应商的配置装载与客户端工厂（ASR 客户端真身同栖本模块
——paraformer 录音文件识别 REST；降级判定归调用方 web 摄取面）。我不是：认知
（TTS 触发决策在 web 适配器渲染面）、不做音色克隆、不做 VAD 断句。
  DashscopeTtsClient 另具 TTS 流式面（CosyVoice WebSocket 长连接，
synthesize_stream/stream_sample_rate 鸭子属性——TtsClient 冻结面不动，见
TtsStreamClient 与 _TTS_WS_* 协议常量块）。
  DashscopeAsrClient 另具 ASR 流式面（Paraformer 实时识别 WebSocket，
transcribe_stream 鸭子方法——AsrClient 冻结面 transcribe 不动，见 AsrStreamClient
与 _ASR_WS_* 协议常量块）；params.asr 三键（AsrParams）由 web 上行适配器消费； VAD 四键（vad=provider 时
run-task 追加 _ASR_WS_VAD_* 块）。
  DeepseekTtsClient / DeepseekAsrClient 对接 DeepSeek 工具 API（语音合成
整段 REST + WebSocket 流式 PCM 24 kHz；语音识别整段 multipart 上传，无流式、
无句级时间点）；厂商登记见 speech_provider_registry。
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Iterator, Literal, Protocol
from urllib.parse import urlencode, urlsplit

import httpx
import yaml
from loguru import logger

from src.common import config_layers as _config_layers
from src.common import config_sources as _config_sources
from src.common import config_version as _config_version
from src.common import paths as _paths

# ---------------------------------------------------------------- 装载接缝

# 配置根默认值：随代码发布的 tracked configs/（取自 common/paths 单点）
_DEFAULT_CONFIG_DIR = _paths.TRACKED_CONFIG_DIR
_LOCAL_NAME = "speech.local.yaml"   # 本机覆盖层（gitignored）：真实 provider 绑定
_TRACKED_NAME = "speech.yaml"       # tracked 出厂默认（providers 空表 = 降级）

# ${ENV_VAR} 引用形态（与 llm/providers._ENV_REF_PATTERN 同款约定）
_ENV_REF_PATTERN = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")

# 超时护栏（错误与边界：默认 10s，超时 = 合成失败降级支）
_TTS_TIMEOUT_S = 10.0


# ASR 转写超时/轮询护栏（录音文件识别为异步任务面——提交 + 轮询；
# 超时 = 异常上抛，降级判定在调用方 web /audio 摄取面）
_ASR_SUBMIT_TIMEOUT_S = 10.0
_ASR_POLL_INTERVAL_S = 1.0
_ASR_POLL_DEADLINE_S = 50.0

# 录音文件识别协议对表（官方文档「上传本地
# 文件获取临时 URL」——字段名按官方文档校准，真机复验为运维步骤）。三步：
#   ① GET {base_url}/uploads?action=getPolicy&model=<m>（Bearer）→ data{...}
#   ② multipart POST data.upload_host（OSS 域，零 Bearer）：下表字段 + key +
#      success_action_status + file（file 必须是末字段——OSS 表单约束）
#   ③ 提交 file_urls=["oss://<key>"] + OssResourceResolve 头（百炼侧解析 oss://）
_ASR_POLICY_PATH = "/uploads"
_ASR_POLICY_ACTION = "getPolicy"
_ASR_OSS_FORM_FIELDS = (            # (OSS 表单字段名, getPolicy data 键)
    ("OSSAccessKeyId", "oss_access_key_id"),
    ("Signature", "signature"),
    ("policy", "policy"),
    ("x-oss-object-acl", "x_oss_object_acl"),
    ("x-oss-forbid-overwrite", "x_oss_forbid_overwrite"),
)
_ASR_OSS_SUCCESS_STATUS = "200"
_ASR_OSS_URL_SCHEME = "oss://"
_ASR_OSS_RESOLVE_HEADER = "X-DashScope-OssResourceResolve"
_ASR_TRANSCRIPTION_PATH = "/services/audio/asr/transcription"
_ASR_TASK_PATH = "/tasks/{task_id}"  # 异步任务查询（官方 GET /api/v1/tasks/{task_id}）

# 上游诊断透传护栏（状态码 + 上游 code/message，脱敏后截断）
_DIAG_MAX_CHARS = 300
_REDACTED = "***"
_REDACT_RULES = (
    # URL/表单查询参数里的签名/凭据（presigned URL 的 Signature/AccessKeyId 等）
    (re.compile(r"(?i)\b(signature|ossaccesskeyid|accesskeyid|access_key_id|"
                r"x-oss-signature|x-oss-credential|x-oss-security-token|"
                r"security[-_]token|token|api[-_]?key|policy|key)=([^&\s'\"<>]+)"),
     r"\1=" + _REDACTED),
    # JSON 体里的密钥类字段
    (re.compile(r"(?i)\"(api[-_]?key|token|access[-_]?token|signature|policy|secret|"
                r"password|authorization|oss_access_key_id|security[-_]token)\"\s*:"
                r"\s*\"[^\"]*\""),
     r'"\1": "' + _REDACTED + '"'),
    (re.compile(r"(?i)\bbearer\s+[^\s'\",;]+"), "Bearer " + _REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{6,}"), "sk-" + _REDACTED),
)
# 长不透明串（base64 policy/签名/令牌形态）；UUID 形（request_id）保留以便排障
_OPAQUE_RE = re.compile(r"[A-Za-z0-9+/=_\-]{32,}")
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
# OSS 错误体为 XML（<Code>/<Message>）
_XML_CODE_RE = re.compile(r"<Code>([^<]{1,120})</Code>")
_XML_MESSAGE_RE = re.compile(r"<Message>([^<]{1,300})</Message>")

# 音色-模型后缀规则（预检；真机证据：cosyvoice-v2 系统
# 音色须带 _v2 后缀，裸名 418/411——按官方文档校准）。(模型全名, 音色后缀,
# 豁免前缀)：复刻音色 ID 以 "cosyvoice-" 头，不适用后缀规则
_VOICE_SUFFIX_RULES = (
    ("cosyvoice-v2", "_v2", "cosyvoice-"),
)


# CosyVoice 流式合成 WebSocket 协议对表（字段/事件名
# 集中常量块，按官方文档「CosyVoice WebSocket API」校准；真机复验为运维步骤）。一条连接上任务串行：
#   connect wss://{host}/api-ws/v1/inference/（Authorization: Bearer）
#   → run-task（header.streaming=duplex；payload.parameters 含 format=pcm/sample_rate）
#   ← task-started → continue-task{payload.input.text} → finish-task
#   ← 二进制音频帧*（夹杂 result-generated 等 JSON 事件，忽略）→ task-finished | task-failed
# task-finished 后同连接可复用发下一个 run-task（跨句跨轮复用）。
_TTS_WS_PATH = "/api-ws/v1/inference/"
_TTS_WS_ACTION_RUN = "run-task"
_TTS_WS_ACTION_CONTINUE = "continue-task"
_TTS_WS_ACTION_FINISH = "finish-task"
_TTS_WS_EVENT_STARTED = "task-started"
_TTS_WS_EVENT_FINISHED = "task-finished"
_TTS_WS_EVENT_FAILED = "task-failed"
_TTS_WS_STREAMING = "duplex"
_TTS_WS_TASK_GROUP = "audio"
_TTS_WS_TASK = "tts"
_TTS_WS_FUNCTION = "SpeechSynthesizer"
_TTS_WS_TEXT_TYPE = "PlainText"
_TTS_WS_FORMAT = "pcm"               # 裸 PCM16 LE 单声道（前端 Web Audio 直接排程）
_TTS_WS_IDLE_S = 60.0                # 连接空闲超时出厂默认（超时后下次合成重连）
_TTS_WS_RECV_TIMEOUT_S = _TTS_TIMEOUT_S  # 单次 recv 等待护栏（首块/块间最长静默）
_TTS_WS_POOL_MAX = 4                 # 空闲连接池上限（并行句各占一条连接）

# Paraformer 实时语音识别 WebSocket 协议对表（字段/事件名
# 集中常量块，按官方文档「Paraformer 实时语音识别 WebSocket API」校准；四步 REST
# 常量块不动，本块并列。真机复验为运维步骤）：
#   connect wss://{host}/api-ws/v1/inference/（Authorization: Bearer）
#   → run-task（header.streaming=duplex；payload{task_group=audio, task=asr,
#     function=recognition, model, parameters{format=pcm, sample_rate}, input{}}）
#   ← task-started → 二进制音频帧*（裸 PCM16 LE 单声道）→ finish-task{payload.input{}}
#   ← result-generated{payload.output.sentence{text, sentence_end, begin_time, …}}*
#   ← task-finished | task-failed{header.error_code/error_message}
# sentence_end=false → 该句中间结果（partial）；true → 该句（累积，任务末拼接为
# 一次 final）。一条连接一个任务（识别会话短且独占，不入池复用）。
_ASR_WS_PATH = "/api-ws/v1/inference/"
_ASR_WS_ACTION_RUN = "run-task"
_ASR_WS_ACTION_FINISH = "finish-task"
_ASR_WS_EVENT_STARTED = "task-started"
_ASR_WS_EVENT_RESULT = "result-generated"
_ASR_WS_EVENT_FINISHED = "task-finished"
_ASR_WS_EVENT_FAILED = "task-failed"
_ASR_WS_STREAMING = "duplex"
_ASR_WS_TASK_GROUP = "audio"
_ASR_WS_TASK = "asr"
_ASR_WS_FUNCTION = "recognition"
_ASR_WS_FORMAT = "pcm"                # 裸 PCM16 LE 单声道（上行适配器剥去 MAAS 帧头后直送）
_ASR_WS_STREAM_MODEL = "paraformer-realtime-v2"  # 出厂流式模型（v2 支持任意采样率）
# 单次 recv 等待护栏：说话停顿期间上游可能长时间无事件，护栏须覆盖上行 60s 上限
_ASR_WS_RECV_TIMEOUT_S = 70.0
_ASR_WS_SEND_JOIN_S = 2.0             # 收尾时等发送线程退出的上限（守护线程，不阻塞调用方）
# 服务端 VAD（params.asr.vad=provider 时 run-task parameters 增此块）。
# 按官方文档「Paraformer 实时语音识别 WebSocket API」run-task parameters 校准：
#   semantic_punctuation_enabled=false → VAD 断句（true = 语义断句，静音阈值不生效）；
#   max_sentence_silence = VAD 断句静音阈值毫秒（文档值域 200..6000，出厂 800）→ 取
#   params.asr.vad_silence_ms 并夹到值域内。上游据此产 sentence_end=true；客户端随即主动
# finish-task（不再等前端 end）→ task-finished → final。真机复验为运维步骤。
_ASR_WS_VAD_SEMANTIC_KEY = "semantic_punctuation_enabled"
_ASR_WS_VAD_SILENCE_KEY = "max_sentence_silence"
_ASR_WS_VAD_SILENCE_MIN_MS = 200
_ASR_WS_VAD_SILENCE_MAX_MS = 6000
_ASR_VAD_MODES = ("client", "provider", "off")

# DeepSeek 工具 API（语音合成/语音识别，按官方文档校准；接口不带模型名，
# 角色绑定里的 model 段对语音识别忽略、对语音合成可填音色 stella/tide）。
# TTS：整段 POST {api_root}/tools/tts（音频字节直接流式返回，wav/pcm）；
#     流式 WS {ws_api_root}/tools/tts?voice_id=&format=pcm（text/finish_text
#     → 二进制 PCM → finish{code}）；一次会话结束即关闭连接，不复用。
# ASR：POST {api_root}/tools/asr（multipart file，16 位 PCM WAV 或 Ogg Opus，
#     ≤8 MiB、≤120 秒；整段返回 text，无流式、无句级时间点）。
_DEEPSEEK_TOOLS_SUFFIX = "/tools/tts"
_DEEPSEEK_ASR_SUFFIX = "/tools/asr"
_DEEPSEEK_VOICES = ("stella", "tide")
_DEEPSEEK_DEFAULT_VOICE = "stella"
_DEEPSEEK_FORMATS = ("wav", "pcm")
_DEEPSEEK_DEFAULT_FORMAT = "wav"
_DEEPSEEK_STREAM_FORMAT = "pcm"
_DEEPSEEK_STREAM_SAMPLE_RATE = 24000   # 文档：pcm 为 24 kHz、16 位、单声道
_DEEPSEEK_ASR_FORMATS = ("wav", "ogg", "opus")
_DEEPSEEK_ASR_MAX_BYTES = 8 * 1024 * 1024
_DEEPSEEK_ASR_TIMEOUT_S = 55.0         # 小于调用方 60s 整段转写护栏


def _deepseek_api_root(base_url: str) -> str:
    """base_url（可带 /v1）→ https://host[/前缀]/v1。"""
    base = str(base_url or "").rstrip("/")
    return base if base.endswith("/v1") else f"{base}/v1"


class SpeechConfigError(ValueError):
    """speech 配置非法（结构/值域/未知键）——装载期拒绝，错误尽早暴露。"""


class SpeechUpstreamError(RuntimeError):
    """语音上游协议步失败：step 点名协议步，status 为 HTTP 状态（无则
    None），消息为脱敏诊断（≤300 字符，零密钥/签名）。调用方按降级处理——
    ASR 转写失败 ≠ 摄取失败。"""

    def __init__(self, step: str, diagnostic: str, status: int | None = None) -> None:
        super().__init__(f"{step} 失败：{diagnostic}")
        self.step = step
        self.status = status
        self.diagnostic = diagnostic


class AsrSegmentError(ValueError):
    """批量分段报文非法：缺 begin/end、非数值、负值、end<=start、
    句序倒序或零句产物。明确失败，绝不估算/伪造坐标（摄取层落 INGEST_FAILED）。"""


# ---------------------------------------------------------------- 上游诊断

def redact_secrets(text: str, secrets=()) -> str:
    """诊断文本脱敏：已知密钥值逐字替换 + 签名/令牌/凭据形态替换为 ***
    （查询参数/JSON 字段/Bearer/sk- 前缀/≥32 位不透明串；UUID 形保留）。"""
    out = str(text or "")
    for secret in secrets or ():
        if secret and len(str(secret)) >= 4:
            out = out.replace(str(secret), _REDACTED)
    for pattern, repl in _REDACT_RULES:
        out = pattern.sub(repl, out)
    return _OPAQUE_RE.sub(
        lambda m: m.group(0) if _UUID_RE.fullmatch(m.group(0)) else _REDACTED, out)


def _clip(text: str) -> str:
    text = " ".join(str(text).split())
    if len(text) <= _DIAG_MAX_CHARS:
        return text
    return text[: _DIAG_MAX_CHARS - 1] + "…"


def upstream_diagnostic(response, *, secrets=()) -> dict:
    """上游响应 → 脱敏诊断 {status, code, message}（DashScope JSON 错误体
    {code, message, request_id} / OSS XML 错误体 <Code>/<Message> / 其他取正文
    片段）。解析失败零上抛（诊断面不制造新错误）。"""
    status = getattr(response, "status_code", None)
    code = message = ""
    data = None
    try:
        data = response.json()
    except Exception:  # noqa: BLE001 — 非 JSON 体走正文片段
        data = None
    if isinstance(data, dict):
        output = data.get("output") if isinstance(data.get("output"), dict) else {}
        code = str(data.get("code") or output.get("code") or "")
        message = str(data.get("message") or output.get("message") or "")
    else:
        try:
            body = str(getattr(response, "text", "") or "")
        except Exception:  # noqa: BLE001
            body = ""
        code_m, msg_m = _XML_CODE_RE.search(body), _XML_MESSAGE_RE.search(body)
        code = code_m.group(1) if code_m else ""
        message = msg_m.group(1) if msg_m else body[:200]
    return {
        "status": status if isinstance(status, int) else None,
        "code": _clip(redact_secrets(code, secrets)),
        "message": _clip(redact_secrets(message, secrets)),
    }


def _format_diagnostic(diag: dict) -> str:
    parts = []
    if diag.get("status") is not None:
        parts.append(f"HTTP {diag['status']}")
    if diag.get("code"):
        parts.append(f"code={diag['code']}")
    if diag.get("message"):
        parts.append(f"message={diag['message']}")
    return _clip("；".join(parts))


def describe_upstream_error(exc: BaseException, *, secrets=()) -> str:
    """异常 → 脱敏诊断串（≤300 字符）：带上游响应（HTTPStatusError 族）→
    HTTP 状态 + 上游 code/message；否则 → 异常类名 + 脱敏消息。"""
    if isinstance(exc, SpeechUpstreamError):
        return _clip(redact_secrets(str(exc), secrets))
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "status_code", None) is not None:
        text = _format_diagnostic(upstream_diagnostic(response, secrets=secrets))
        if text:
            return text
    return _clip(redact_secrets(f"{type(exc).__name__}: {exc}", secrets))


def voice_binding_issue(model: str, voice: str | None,
                        voices: dict[str, str] | None) -> str | None:
    """音色-模型错配预检：返回人话说明或 None（零网络纯函数）。

    ① voices 映射非空、绑定模型无条目、且回退单值音色已映射给其他模型 →
       错配（该音色属于别的模型体系，回退必然撞 411/418）；
    ② 后缀规则表（_VOICE_SUFFIX_RULES）：模型全名命中而解析音色缺版本后缀
       （复刻音色前缀豁免）→ 错配。"""
    mapping = {str(m): str(v) for m, v in (voices or {}).items() if v is not None}
    voice = str(voice) if voice is not None else ""
    resolved = mapping.get(model) or voice
    if mapping and model not in mapping:
        owners = sorted(m for m, v in mapping.items() if v == voice and m != model)
        if owners:
            return (
                f"音色-模型错配：模型 {model} 在 params.tts.voices 中无映射，"
                f"回退音色 {voice} 已映射给模型 {', '.join(owners)}——请为 {model} "
                "增配 voices 条目（音色全名含版本后缀）或改绑 tts 模型"
            )
    for rule_model, suffix, exempt_prefix in _VOICE_SUFFIX_RULES:
        if (model == rule_model and resolved and not resolved.endswith(suffix)
                and not resolved.startswith(exempt_prefix)):
            return (
                f"音色-模型错配：模型 {model} 的系统音色须带 {suffix} 版本后缀，"
                f"当前音色 {resolved} 缺后缀——请在 params.tts.voices 为 {model} "
                f"配置音色全名（如 <音色名>{suffix}）"
            )
    return None


# ---------------------------------------------------------------- 协议面（消费方唯一依赖）

class AsrClient(Protocol):
    """ASR 客户端鸭子面（契约；唯一消费面，本实现只定义）。"""

    def transcribe(self, audio: bytes, *, format: str) -> str:
        """音频字节 → 转写文本（v1 非流式整段）。"""
        ...


@dataclass(frozen=True)
class AsrEvent:
    """流式识别事件（接口契约）：partial = 识别中间结果（只经下行 WS 回显，
    不落事件流）；final = 本次识别全文（多句按序拼接，迭代末尾恰一个）。"""

    kind: Literal["partial", "final"]
    text: str


class AsrStreamClient(Protocol):
    """ASR 流式鸭子面（AsrClient 冻结面不变，
    流式能力以鸭子方法存在，可缺席；调用方按「具可调用 transcribe_stream」
    判定，缺席/失败回落 transcribe 整段）。

    transcribe_stream(frames, *, sample_rate) → 同步迭代器：frames 逐帧裸 PCM16 LE
    单声道（边收边发），产出 AsrEvent（partial* → final）。失败统一
    SpeechUpstreamError（脱敏诊断）。"""

    def transcribe_stream(self, frames: Iterator[bytes], *,
                          sample_rate: int) -> Iterator[AsrEvent]:
        ...


class AsrSegmentClient(Protocol):
    """ASR 批量分段鸭子面（与 transcribe、流式面并列的独立能力）。

    transcribe_segments(audio, *, format) → 归一化秒级句级分段
    `[{start, end, text}]`（毫秒→秒与校验集中在 provider）；缺坐标/非法坐标
    统一 AsrSegmentError（明确失败，零估算坐标）。知识库音频摄取只调用这个面：
    客户端没有可调用的 transcribe_segments 时，该文件摄取失败（INGEST_FAILED），
    不回落整段 transcribe。"""

    def transcribe_segments(self, audio: bytes, *,
                            format: str) -> list[dict]:
        ...


class TtsClient(Protocol):
    """TTS 客户端鸭子面（冻结面）。

    返回 (音频字节, 格式名)；超时/异常原样上抛——降级判定在调用方
    （web 适配器渲染面：失败只跳过音频帧，不拖垮文本流与回执）。
    """

    def synthesize(self, text: str) -> tuple[bytes, str]:
        ...


class TtsStreamClient(Protocol):
    """TTS 流式鸭子面（TtsClient 冻结面不变，
    流式能力以鸭子属性存在，可缺席）。

    synthesize_stream(text) → 同步迭代器，逐块产出裸 PCM16 LE 单声道字节（块
    原样转发，不聚合不切分）；采样率由 stream_sample_rate 声明。失败统一
    SpeechUpstreamError（脱敏诊断），调用方据此回落 synthesize 整段。"""

    stream_sample_rate: int

    def synthesize_stream(self, text: str) -> Iterator[bytes]:
        ...


# ---------------------------------------------------------------- 配置产物

@dataclass(frozen=True)
class ProviderBinding:
    """厂商绑定（api_key 保持 ${VAR} 引用原文——密钥值永不进配置产物/日志）。"""

    base_url: str
    api_key: str


@dataclass(frozen=True)
class TtsParams:
    """TTS 合成参数（params.tts 三键 + voices 映射键，全键带
    出厂默认——配置约定红线：新增配置键必须带出厂默认值，未知键装载期拒绝）。

    voices：model → 音色全名含版本后缀 的绑定映射；roles.tts 绑定
    模型命中 → 取映射音色，未命中/空/缺席 → 回退单值 voice。出厂缺省 None
    （= 空映射语义；frozen dataclass 可变默认禁用 + 消费面类属性读取
    （admin._merged_params）约束下的空映射等价形）。"""

    voice: str = "longxiaochun"
    format: str = "mp3"
    sample_rate: int = 22050
    voices: dict[str, str] | None = None
    #  句级流式 TTS 四键（web 适配器轮内逐句合成消费；全带出厂默认）
    sentence_min_chars: int = 2         # 最短句长（内容字数，短句并入后句）
    soft_flush_idle_s: float = 1.0      # 文本空闲多久把残余当一句提交（0 = 关闭）
    max_concurrent: int = 3             # 并行合成上限（适配器实例级共享）
    per_sentence_timeout_s: float = 10.0  # 逐句合成护栏（取代轮级总闸）
    #  TTS 流式协议三键（WS 长连接 + audio_chunk 二进制帧；全带出厂默认）
    stream: bool = True # 流式合成开关（false = 全程整段，等价）
    stream_sample_rate: int = 24000     # 流式 PCM16 单声道采样率（直通前端，不重采样）
    first_chunk_gap_ms: int = 30        # 前端首块起播留白（毫秒；前端出厂常量同值）


_TTS_PARAM_KEYS = frozenset(f.name for f in fields(TtsParams))


@dataclass(frozen=True)
class WebParams:
    """web 适配器投递参数（params.web 段，全键带出厂默认）：首连前有界缓冲。

    从未注册过 WS 的会话，render 的文本 chunk 帧先入缓冲（≤ render_buffer_frames 帧、
    ≤ render_buffer_s 秒），WS 注册时按序回放；flush 检查点至多等首连 render_buffer_s。"""

    render_buffer_s: float = 2.0        # 首连等待/缓冲帧寿命秒数（≥ 0；0 = 关闭缓冲）
    render_buffer_frames: int = 64      # 单会话缓冲帧数上限（int ≥ 1）


_WEB_PARAM_RULES = {
    "render_buffer_s": (float, 0.0),
    "render_buffer_frames": (int, 1),
}


def _parse_web_params(row: object) -> WebParams:
    """params.web 段（缺席/None = 出厂默认；未知键/类型/值域不合 → SpeechConfigError）。"""
    if row is None:
        return WebParams()
    if not isinstance(row, dict):
        raise SpeechConfigError(f"params.web 必须是映射，实得 {row.__class__.__name__}")
    unknown = sorted(set(row) - set(_WEB_PARAM_RULES))
    if unknown:
        raise SpeechConfigError(
            f"params.web 未知键 {unknown}（新增配置键必须带出厂默认值——WebParams 未登记的键不接受）")
    out: dict = {}
    for key, (kind, floor) in _WEB_PARAM_RULES.items():
        value = row.get(key)
        if value is None:
            continue
        numeric = (int,) if kind is int else (int, float)
        if isinstance(value, bool) or not isinstance(value, numeric) \
                or not math.isfinite(value) or value < floor:
            raise SpeechConfigError(f"params.web.{key} 必须是 ≥ {floor} 的有限数值，实得 {value!r}")
        out[key] = kind(value)
    return WebParams(**out)


@dataclass(frozen=True)
class AsrParams:
    """实时 ASR 上行参数（params.asr 段，全键带出厂默认）：web 上行 WS
    /stream/audio 消费。"""

    stream: bool = True             # 流式识别开关（false = 上行累积后整段 transcribe）
    max_frame_ms: int = 120         # 单帧时长上限毫秒（超限关闭 1009；int ≥ 1）
    min_audio_ms: int = 100         # 最短有效录音毫秒（不足即丢弃零事件；int ≥ 0）
    #  VAD 四键（全带出厂默认）
    vad: Literal["client", "provider", "off"] = "client"  # 断句源：前端能量 VAD / 上游 VAD / 关
    vad_threshold_db: float = -40.0  # 前端能量 VAD 阈值 dBFS（前端常量镜像；有限数值）
    vad_silence_ms: int = 1000        # 连续静音毫秒 → 自动 end（provider：上游静音阈值；int ≥ 1）
    vad_min_speech_ms: int = 200     # 累计响段毫秒才算开口（抖动过滤；int ≥ 0）

    def __post_init__(self) -> None:
        # 直接构造面同口径守卫（装载面另有逐键点名校验）
        if self.vad not in _ASR_VAD_MODES:
            raise SpeechConfigError(
                f"AsrParams.vad 必须是 {'/'.join(_ASR_VAD_MODES)} 之一，实得 {self.vad!r}")
        if isinstance(self.vad_silence_ms, bool) or not isinstance(self.vad_silence_ms, int) \
                or self.vad_silence_ms <= 0:
            raise SpeechConfigError(
                f"AsrParams.vad_silence_ms 必须是 ≥ 1 的整数，实得 {self.vad_silence_ms!r}")


_ASR_PARAM_RULES = {
    "max_frame_ms": 1,
    "min_audio_ms": 0,
    "vad_silence_ms": 1,
    "vad_min_speech_ms": 0,
}
_ASR_BOOL_KEYS = ("stream",)
_ASR_ENUM_KEYS = {"vad": _ASR_VAD_MODES}
_ASR_FLOAT_KEYS = ("vad_threshold_db",)


def _parse_asr_params(row: object) -> AsrParams:
    """params.asr 段（缺席/None = 出厂默认；未知键/类型/值域不合 → SpeechConfigError）。
    parse_streaming_params 同风格：bool 键只收 true/false，整数键拒 bool/非整数。"""
    if row is None:
        return AsrParams()
    if not isinstance(row, dict):
        raise SpeechConfigError(f"params.asr 必须是映射，实得 {row.__class__.__name__}")
    unknown = sorted(set(row) - set(_ASR_PARAM_RULES) - set(_ASR_BOOL_KEYS)
                     - set(_ASR_ENUM_KEYS) - set(_ASR_FLOAT_KEYS))
    if unknown:
        raise SpeechConfigError(
            f"params.asr 未知键 {unknown}（新增配置键必须带出厂默认值——AsrParams 未登记的键不接受）")
    out: dict = {}
    for key in _ASR_BOOL_KEYS:
        value = row.get(key)
        if value is None:
            continue
        if not isinstance(value, bool):
            raise SpeechConfigError(
                f"params.asr.{key} 必须是布尔值（true/false），实得 {value.__class__.__name__}")
        out[key] = value
    for key, allowed in _ASR_ENUM_KEYS.items():
        value = row.get(key)
        if value is None:
            continue
        if value is False and "off" in allowed:
            value = "off"  # YAML 1.1：未加引号的 off 装载为 False（true 仍拒绝）
        if not isinstance(value, str) or value not in allowed:
            raise SpeechConfigError(
                f"params.asr.{key} 必须是 {'/'.join(allowed)} 之一，实得 {value!r}")
        out[key] = value
    for key in _ASR_FLOAT_KEYS:
        value = row.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(value):
            raise SpeechConfigError(f"params.asr.{key} 必须是有限数值，实得 {value!r}")
        out[key] = float(value)
    for key, floor in _ASR_PARAM_RULES.items():
        value = row.get(key)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value < floor:
            raise SpeechConfigError(f"params.asr.{key} 必须是 ≥ {floor} 的整数，实得 {value!r}")
        out[key] = value
    return AsrParams(**out)


def _default_params() -> dict:
    """params 恒在场段（web /  asr：缺席 = 出厂默认）。"""
    return {"web": WebParams(), "asr": AsrParams()}


@dataclass(frozen=True)
class SpeechConfig:
    """speech.yaml 装载产物（providers/roles/params 三段；全层缺席 = 空产物降级）。"""

    providers: dict = field(default_factory=dict)  # name → ProviderBinding
    roles: dict = field(default_factory=dict)      # role → "provider/model"
    params: dict = field(default_factory=_default_params)  # role → 参数对象（tts: TtsParams / web: WebParams / asr: AsrParams）


# ---------------------------------------------------------------- 解析

def _parse_params(raw: object) -> dict:
    """params 段解析（严格键面：tts 三键 +  voices 键 +  句级流式四键带默认；未知键/
    未知角色 = 装载拒绝）。voices 纪律：值非映射 / 映射值含
    非 str 项 → SpeechConfigError 点名键位。"""
    if raw is None:
        return _default_params()
    if not isinstance(raw, dict):
        raise SpeechConfigError(f"params 段必须是映射，实得 {raw.__class__.__name__}")
    #  / ：params.web / params.asr 恒在场（缺席 = 出厂默认）
    out: dict = {"web": _parse_web_params(raw.get("web")),
                 "asr": _parse_asr_params(raw.get("asr"))}
    for role, row in raw.items():
        role_name = str(role)
        if role_name in ("web", "asr"):
            continue
        if role_name != "tts":
            raise SpeechConfigError(
                f"params.{role_name} 未声明（只定义 params.tts / params.web / params.asr 段；"
                "新增配置键必须带出厂默认值——先在 TtsParams 同层登记默认再启用）"
            )
        if not isinstance(row, dict):
            raise SpeechConfigError(f"params.tts 必须是映射，实得 {row.__class__.__name__}")
        unknown = sorted(set(row) - _TTS_PARAM_KEYS)
        if unknown:
            raise SpeechConfigError(
                f"params.tts 未知键 {unknown}（新增配置键必须带出厂默认值——"
                "TtsParams 未登记默认的键不接受）"
            )
        voices_raw = row.get("voices")
        voices: dict[str, str] | None = None
        if voices_raw is not None:
            if not isinstance(voices_raw, dict):
                raise SpeechConfigError(
                    f"params.tts.voices 必须是映射（model → 音色全名含版本后缀），"
                    f"实得 {voices_raw.__class__.__name__}"
                )
            voices = {}
            for m, v in voices_raw.items():
                if not isinstance(v, str):
                    raise SpeechConfigError(
                        f"params.tts.voices 映射值必须全为 str（model → 音色全名"
                        f"含版本后缀）：键 {m!r} 的值类型 {v.__class__.__name__}"
                    )
                voices[str(m)] = v
        out["tts"] = TtsParams(
            voice=str(row.get("voice") or TtsParams.voice),
            format=str(row.get("format") or TtsParams.format),
            sample_rate=int(row.get("sample_rate") or TtsParams.sample_rate),
            voices=voices,
            **parse_streaming_params(row),
        )
    return out


# 四键 +  两数值键值域：键 → (类型, 下界, 下界是否可取)
_STREAMING_PARAM_RULES = {
    "sentence_min_chars": (int, 1, True),
    "soft_flush_idle_s": (float, 0.0, True),
    "max_concurrent": (int, 1, True),
    "per_sentence_timeout_s": (float, 0.0, False),
    "stream_sample_rate": (int, 0, False),
    "first_chunk_gap_ms": (int, 0, True),
}
# 布尔键（必须是 yaml true/false——数字/字符串误写拒绝）
_STREAMING_BOOL_KEYS = ("stream",)


def parse_streaming_params(row: dict) -> dict:
    """ 句级流式四键 +  流式协议三键（缺席/None = 出厂默认；
    类型/值域不合 → SpeechConfigError 点名键位。bool 不算数值——yaml true/false
    误写拒绝；stream 只收 bool）。装载面、管理写面与装配根热载缝共用（防漂移）。"""
    out: dict = {}
    for key in _STREAMING_BOOL_KEYS:
        value = row.get(key)
        if value is None:
            continue
        if not isinstance(value, bool):
            raise SpeechConfigError(
                f"params.tts.{key} 必须是布尔值（true/false），实得 {value.__class__.__name__}")
        out[key] = value
    for key, (kind, floor, inclusive) in _STREAMING_PARAM_RULES.items():
        value = row.get(key)
        if value is None:
            continue
        numeric = (int,) if kind is int else (int, float)
        if isinstance(value, bool) or not isinstance(value, numeric):
            raise SpeechConfigError(
                f"params.tts.{key} 必须是{'整数' if kind is int else '数值'}，"
                f"实得 {value.__class__.__name__}")
        if not math.isfinite(value):
            raise SpeechConfigError(f"params.tts.{key} 必须是有限数值，实得 {value!r}")
        if value < floor or (not inclusive and value == floor):
            bound = f"≥ {floor}" if inclusive else f"> {floor}"
            raise SpeechConfigError(f"params.tts.{key} 必须 {bound}，实得 {value!r}")
        out[key] = kind(value)
    return out


def _parse(raw: object) -> SpeechConfig:
    """yaml 产物 → SpeechConfig（三段解析；providers 空表 = 合法降级出厂形态）。"""
    if raw is None:
        return SpeechConfig()
    if not isinstance(raw, dict):
        raise SpeechConfigError(f"speech.yaml 顶层必须是映射，实得 {raw.__class__.__name__}")
    providers_raw = raw.get("providers")
    if providers_raw is None:
        providers_raw = {}
    if not isinstance(providers_raw, dict):
        raise SpeechConfigError("providers 段必须是映射（厂商名 → {base_url, api_key}）")
    providers: dict = {}
    for name, row in providers_raw.items():
        if not isinstance(row, dict):
            raise SpeechConfigError(f"providers.{name} 必须是映射（base_url/api_key）")
        if row.get("deleted"):
            # 影删墓碑装载过滤（③）：deleted 真值条目剔除 +
            # 点名——僵尸 ProviderBinding（空 base_url）不进绑定域（不炸装载
            # 但语义同错的脸）；非 dict 严格拒绝口径不动（上方判定先行）。
            logger.info(
                "speech providers 段影删墓碑条目剔除（deleted 真值，不进绑定域）：{}",
                name,
            )
            continue
        from src.common import runtime_secrets as _runtime_secrets

        try:
            runtime_ref = _runtime_secrets.api_key_ref(row)
        except _runtime_secrets.SecretReferenceError as exc:
            raise SpeechConfigError(f"providers.{name}：{exc}") from None
        providers[str(name)] = ProviderBinding(
            base_url=str(row.get("base_url") or "").rstrip("/"),
            api_key=runtime_ref or str(row.get("api_key") or ""),
        )
    roles_raw = raw.get("roles")
    if roles_raw is None:
        roles_raw = {}
    if not isinstance(roles_raw, dict):
        raise SpeechConfigError("roles 段必须是映射（role → 'provider/model'）")
    roles = {str(k): str(v) for k, v in roles_raw.items() if v is not None}
    return SpeechConfig(
        providers=providers, roles=roles, params=_parse_params(raw.get("params"))
    )


# ---------------------------------------------------------------- 装载

def _sources() -> "_config_sources.Sources":
    """文件选择（src/common/config_sources 单点口径——启动预检/体检同源）。"""
    return _config_sources.speech(default_dir=_DEFAULT_CONFIG_DIR)


def _resolve_path(path: str | Path | None) -> Path | None:
    """装载优先级（冻结）：显式 path > ASSISTANT_SPEECH_YAML >
    speech.local.yaml（存在才用）> speech.yaml（tracked）；全层缺席 → None
    （降级返回空产物，不炸装配）。"""
    if path is not None:
        return Path(path)
    src = _sources()
    if src.explicit is not None:
        return src.explicit
    if src.local.is_file():
        return src.local
    if src.tracked.is_file():
        return src.tracked
    return None


def _read_doc(resolved: Path) -> object:
    try:
        raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RuntimeError(f"speech.yaml 读取失败: {resolved}：{exc}") from exc
    except yaml.YAMLError as exc:
        raise SpeechConfigError(f"speech.yaml 不是合法 YAML: {resolved}：{exc}") from exc
    _config_version.ensure_supported(raw, resolved)  # 未来版本拒绝装载
    return raw


def _layered_raw(resolved: Path, raw: object, path: str | Path | None) -> object:
    """自动发现的覆盖层与 tracked 逐层合成；显式指名文件整体装载。"""
    if path is not None or not isinstance(raw, dict):
        return raw
    src = _sources()
    if src.explicit is not None:
        return raw
    config_dir = src.tracked.parent
    if resolved != src.local:
        return raw
    tracked_path = config_dir / _TRACKED_NAME
    tracked = _read_doc(tracked_path) if tracked_path.is_file() else {}
    if tracked is not None and not isinstance(tracked, dict):
        raise SpeechConfigError(f"speech.yaml 顶层必须是映射: {tracked_path}")
    return _config_layers.merge_speech(tracked or {}, raw)


def load_speech_config(path: str | Path | None = None) -> SpeechConfig:
    """speech.yaml 装载（契约面）。全层缺席 → 空产物（功能降级，不抛）；
    显式 path 指向不存在的文件 = 装配错误（RuntimeError 原样上抛）；结构非法 =
    SpeechConfigError（错误尽早暴露）。日志只记绑定引用，密钥值零进日志。
    自动发现的覆盖层逐层继承 tracked（见 _layered_raw）。"""
    resolved = _resolve_path(path)
    if resolved is None:
        logger.debug("speech 配置全层缺席（providers 空表语义 = TTS/ASR 降级缺席）")
        return SpeechConfig()
    raw = _layered_raw(resolved, _read_doc(resolved), path)
    cfg = _parse(raw)
    logger.info(
        "speech 配置已装载（{}）：providers={} roles={}（密钥经环境变量注入）",
        resolved, sorted(cfg.providers), cfg.roles or "∅",
    )
    return cfg


# ---------------------------------------------------------------- 客户端工厂

def _require_env_key(raw_key: str, provider: str) -> str:
    """展开 ${VAR} 或 runtime: 引用；缺席/损坏 → SpeechConfigError。"""
    from src.common import runtime_secrets as _runtime_secrets

    store = _runtime_secrets.RuntimeSecretStore(
        _paths.local_config_dir() / "secrets.local.yaml")
    return _runtime_secrets.resolve_key_reference(
        raw_key, provider=provider, environ=os.environ,
        store=store, error_type=SpeechConfigError)


class _LazyHttpClient:
    """持久 httpx.Client 懒建持有者：get() 首次构造（构造时取模块级
    httpx.Client——测试计数/替身缝同一处），关闭后再 get 重建；close() 幂等。"""

    def __init__(self, factory) -> None:
        self._factory = factory
        self._client = None
        self._lock = threading.Lock()

    def get(self):
        with self._lock:
            if self._client is None or getattr(self._client, "is_closed", False):
                self._client = self._factory()
            return self._client

    def close(self) -> None:
        with self._lock:
            client, self._client = self._client, None
        close = getattr(client, "close", None)
        if callable(close):
            close()


class DashscopeTtsClient:
    """百炼（DashScope）cosyvoice TTS 客户端（REST 面，真机演示用——测试全走
    Mock 鸭子面替身注入，零网络零密钥）。

    构造期做 ${VAR} 密钥展开（缺席即 raise，点名变量——工厂收敛为 None 的
    机械前提）与音色-模型绑定解析（voices 映射命中绑定模型
    → 取映射音色，未命中/空/缺席 → 回退单值 voice）；synthesize 为同步阻塞 REST 调用（httpx，10s
    超时护栏），超时/HTTP 错误原样上抛，降级判定归调用方。v1 协议形态
    （接口契约， 三偏差收口）：

      POST {base_url}/services/audio/tts/SpeechSynthesizer
      json = {"model": model, "input": {text, voice, format, sample_rate}}

    响应两段式：首段 JSON output.audio.url → 二段 GET 下载（presigned URL，
    零 Authorization——鉴权在签名参数）→ (音频字节, 配置格式)；url 缺席/
    JSON 畸形 → KeyError/ValueError 自然异常直通（解析零包装），二段失败/
    超时 → 异常原样上抛。

    连接复用：整段两段 REST 走同一持久 httpx.Client
    （首次合成懒建、线程安全；transport 为注入缝，缺省 None = 默认传输），
    close() 幂等——关闭持久 Client 与流式空闲连接池，装配根关闭钩子调用。"""

    provider = "dashscope" # 遥测自述（speech_calls.jsonl provider 字段）

    def __init__(self, base_url: str, api_key: str, model: str,
                 voice: str = TtsParams.voice, format: str = TtsParams.format,
                 sample_rate: int = TtsParams.sample_rate,
                 voices: dict[str, str] | None = None,
                 stream: bool = True, stream_idle_s: float = _TTS_WS_IDLE_S,
                 ws_factory=None,
                 stream_sample_rate: int = TtsParams.stream_sample_rate,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        # 音色-模型绑定解析（构造期——model 构造期恒定）
        self.voice = (voices or {}).get(model) or voice
        self.format = format
        self.sample_rate = sample_rate
        # 构造期密钥展开（${VAR} 未设 = SpeechConfigError 点名变量）
        self.api_key = _require_env_key(api_key, f"dashscope/{model}")
        #  流式面：stream = 能力开关（调用方鸭子判定）；ws_factory
        # = 注入缝 ws_factory(url, headers) → 具 send/recv/close 的连接（None =
        # websockets.sync 默认实现）；空闲连接池跨句跨轮复用，空闲超时/异常作废
        self.stream = bool(stream)
        self.stream_sample_rate = int(stream_sample_rate)
        self.stream_idle_s = float(stream_idle_s)
        self._ws_factory = ws_factory if ws_factory is not None else _default_ws_factory
        self._ws_pool: list[tuple[object, float]] = []
        self._ws_lock = threading.Lock()
        #  整段 REST 持久连接（懒建；并行句多线程共用——httpx.Client 线程安全）
        self._transport = transport
        self._http = _LazyHttpClient(lambda: httpx.Client(
            transport=self._transport, timeout=_TTS_TIMEOUT_S))

    def close(self) -> None:
        """关闭持久 httpx.Client 与流式空闲连接（幂等；未用过亦安全）。"""
        self._http.close()
        with self._ws_lock:
            pool, self._ws_pool = self._ws_pool, []
        for conn, _last in pool:
            _ws_close_quietly(conn)

    def synthesize(self, text: str) -> tuple[bytes, str]:
        """整段文本 → (音频字节, 格式名)。同步阻塞面（调用方经线程池 + 超时
        护栏消费）；超时/网络/HTTP 错误原样上抛（两段全零包装——
        解析 KeyError/ValueError 直通，411/400/超时/二段失败原样
        上抛，降级判定在调用方）。"""
        client = self._http.get() # 两段 REST 共用持久 Client
        response = client.post(
            f"{self.base_url}/services/audio/tts/SpeechSynthesizer",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": self.model,
                "input": {
                    "text": text,
                    "voice": self.voice,
                    "format": self.format,
                    "sample_rate": self.sample_rate,
                },
            },
            timeout=_TTS_TIMEOUT_S,
        )
        response.raise_for_status()
        # 首段 JSON 解析零包装（url 缺席/畸形 JSON 的
        # KeyError/ValueError 自然异常直通，不吞不转译）
        audio_url = response.json()["output"]["audio"]["url"]
        # 二段下载：presigned 对象存储 URL，鉴权在签名参数——零 Authorization
        # 头，timeout 同首段护栏
        audio = client.get(str(audio_url), timeout=_TTS_TIMEOUT_S)
        audio.raise_for_status()
        return audio.content, self.format


    # ------------------------------------------------ 流式面

    def _ws_url(self) -> str:
        """base_url host 派生流式端点（https → wss；http → ws，本地端点容忍）。"""
        parts = urlsplit(self.base_url)
        scheme = "ws" if parts.scheme == "http" else "wss"
        return f"{scheme}://{parts.netloc}{_TTS_WS_PATH}"

    def _ws_acquire(self):
        """取一条可用连接：池内未过空闲期的复用，过期的关闭；无则新建。
        连接失败 → SpeechUpstreamError（脱敏诊断；不熔断，下次照常再连）。"""
        now = time.monotonic()
        with self._ws_lock:
            while self._ws_pool:
                conn, last_used = self._ws_pool.pop()
                if now - last_used <= self.stream_idle_s:
                    return conn
                _ws_close_quietly(conn)
        try:
            return self._ws_factory(self._ws_url(),
                                    {"Authorization": f"Bearer {self.api_key}"})
        except Exception as exc:  # noqa: BLE001 — 连接面任何失败 = 上游不可用（调用方降级整段）
            raise SpeechUpstreamError(
                "TTS 流式连接", describe_upstream_error(exc, secrets=(self.api_key,))
            ) from exc

    def _ws_release(self, conn) -> None:
        """任务正常收尾（task-finished）→ 归池复用；池满则关闭。"""
        with self._ws_lock:
            if len(self._ws_pool) < _TTS_WS_POOL_MAX:
                self._ws_pool.append((conn, time.monotonic()))
                return
        _ws_close_quietly(conn)

    def _ws_command(self, action: str, task_id: str, payload: dict) -> str:
        return json.dumps(
            {"header": {"action": action, "task_id": task_id,
                        "streaming": _TTS_WS_STREAMING},
             "payload": payload},
            ensure_ascii=False,
        )

    def _ws_task_failed(self, data: dict) -> SpeechUpstreamError:
        header = data.get("header") if isinstance(data.get("header"), dict) else {}
        code = str(header.get("error_code") or data.get("code") or "")
        message = str(header.get("error_message") or data.get("message") or "")
        diag = _format_diagnostic({
            "status": None,
            "code": _clip(redact_secrets(code, (self.api_key,))),
            "message": _clip(redact_secrets(message, (self.api_key,))),
        })
        return SpeechUpstreamError("TTS 流式合成", diag or "task-failed（上游未给出诊断）")

    def synthesize_stream(self, text: str) -> Iterator[bytes]:
        """单句文本 → 逐块 PCM16 LE 单声道字节（同步迭代器；一句 = 同连接上一个
        run-task…finish-task 任务）。块到达即产出（不等 task-finished）；
        continue-task 后紧随 finish-task（上游据此在末块后回 task-finished）。
        连接失败 / task-failed / 收发异常 → SpeechUpstreamError（脱敏）且连接作废；
        迭代被提前关闭（调用方取消）→ 连接作废，上游任务随连接关闭中止。"""
        conn = self._ws_acquire()
        task_id = uuid.uuid4().hex
        finished = False
        try:
            conn.send(self._ws_command(_TTS_WS_ACTION_RUN, task_id, {
                "task_group": _TTS_WS_TASK_GROUP,
                "task": _TTS_WS_TASK,
                "function": _TTS_WS_FUNCTION,
                "model": self.model,
                "parameters": {
                    "text_type": _TTS_WS_TEXT_TYPE,
                    "voice": self.voice,
                    "format": _TTS_WS_FORMAT,
                    "sample_rate": self.stream_sample_rate,
                },
                "input": {},
            }))
            started = False
            while not started:
                msg = conn.recv()
                if isinstance(msg, (bytes, bytearray)):
                    continue  # 任务开始前的二进制不属本任务（容错丢弃）
                event, data = _ws_event(msg)
                if event == _TTS_WS_EVENT_FAILED:
                    raise self._ws_task_failed(data)
                started = event == _TTS_WS_EVENT_STARTED
            conn.send(self._ws_command(_TTS_WS_ACTION_CONTINUE, task_id,
                                       {"input": {"text": text}}))
            conn.send(self._ws_command(_TTS_WS_ACTION_FINISH, task_id, {"input": {}}))
            while True:
                msg = conn.recv()
                if isinstance(msg, (bytes, bytearray)):
                    if msg:
                        yield bytes(msg)
                    continue
                event, data = _ws_event(msg)
                if event == _TTS_WS_EVENT_FINISHED:
                    finished = True
                    return
                if event == _TTS_WS_EVENT_FAILED:
                    raise self._ws_task_failed(data)
                # result-generated 等中间事件：忽略
        except SpeechUpstreamError:
            raise
        except Exception as exc:  # noqa: BLE001 — 收发/超时/解析异常统一上游失败（脱敏）
            raise SpeechUpstreamError(
                "TTS 流式合成", describe_upstream_error(exc, secrets=(self.api_key,))
            ) from exc
        finally:
            if finished:
                self._ws_release(conn)
            else:
                _ws_close_quietly(conn)  # 失败/提前关闭：连接作废（不归池）


class DeepseekTtsClient:
    """DeepSeek 语音合成客户端（工具 API：REST 整段 + WebSocket 流式）。

    REST：POST {base_url 的 /v1}/tools/tts，JSON {text, voice_id, format}
    → 音频字节直接随响应返回（文档：中途断开视为失败，httpx 对提前结束
    的响应抛错）。只支持 wav/pcm；配置为 mp3 等不支持的格式时按文档默认
    用 wav，返回格式如实声明为实际格式。接口无 model 参数：model 段可填
    音色 stella/tide，也忽略不认识的模型名（遥测仍如实记录 model）。
    WebSocket：wss://{host}/v1/tools/tts?voice_id=&format=pcm，发送
    {"event":"text"} + {"event":"finish_text"} → 二进制 PCM 帧 →
    {"event":"finish","code":...}；单次会话结束即关闭连接（不复用）。
    输出固定 24 kHz 16 位单声道 PCM（文档值，直通前端）。
    """

    provider = "deepseek"

    def __init__(self, base_url: str, api_key: str, model: str,
                 voice: str = TtsParams.voice, format: str = TtsParams.format,
                 sample_rate: int = TtsParams.sample_rate,
                 voices: dict[str, str] | None = None,
                 stream: bool = True, stream_idle_s: float = _TTS_WS_IDLE_S,
                 ws_factory=None,
                 stream_sample_rate: int = TtsParams.stream_sample_rate,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.base_url = str(base_url or "").rstrip("/")
        self.api_root = _deepseek_api_root(self.base_url)
        self.model = model
        picked = (voices or {}).get(model)
        if not picked and model in _DEEPSEEK_VOICES:
            picked = model
        if not picked:
            picked = voice
        if picked not in _DEEPSEEK_VOICES:
            if picked:
                logger.warning(
                    "DeepSeek 语音合成音色 {!r} 不支持（可用：{}），改用默认 {}",
                    picked, "/".join(_DEEPSEEK_VOICES), _DEEPSEEK_DEFAULT_VOICE,
                )
            picked = _DEEPSEEK_DEFAULT_VOICE
        self.voice = picked
        requested_format = str(format or _DEEPSEEK_DEFAULT_FORMAT).lower()
        if requested_format not in _DEEPSEEK_FORMATS:
            logger.warning(
                "DeepSeek 语音合成不支持格式 {!r}（可用：{}），整段合成改用 {}",
                requested_format, "/".join(_DEEPSEEK_FORMATS), _DEEPSEEK_DEFAULT_FORMAT,
            )
            requested_format = _DEEPSEEK_DEFAULT_FORMAT
        self.format = requested_format
        self.sample_rate = sample_rate
        self.api_key = _require_env_key(api_key, f"deepseek/{model}")
        self.stream = bool(stream)
        self.stream_sample_rate = _DEEPSEEK_STREAM_SAMPLE_RATE
        self.stream_idle_s = float(stream_idle_s)  # 兼容统一构造参数；单次会话不复用
        self._ws_factory = ws_factory if ws_factory is not None else _default_ws_factory
        self._transport = transport
        self._http = _LazyHttpClient(lambda: httpx.Client(
            transport=self._transport, timeout=_TTS_TIMEOUT_S))

    def close(self) -> None:
        self._http.close()

    def _auth_headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json"}

    def synthesize(self, text: str) -> tuple[bytes, str]:
        client = self._http.get()
        response = client.post(
            f"{self.api_root}{_DEEPSEEK_TOOLS_SUFFIX}",
            headers=self._auth_headers(),
            json={"text": text, "voice_id": self.voice, "format": self.format},
            timeout=_TTS_TIMEOUT_S,
        )
        response.raise_for_status()
        return response.content, self.format

    def _ws_url(self) -> str:
        parts = urlsplit(self.api_root)
        scheme = "ws" if parts.scheme == "http" else "wss"
        path = parts.path.rstrip("/") + _DEEPSEEK_TOOLS_SUFFIX
        query = urlencode({"voice_id": self.voice, "format": _DEEPSEEK_STREAM_FORMAT})
        return f"{scheme}://{parts.netloc}{path}?{query}"

    def synthesize_stream(self, text: str) -> Iterator[bytes]:
        try:
            conn = self._ws_factory(
                self._ws_url(), {"Authorization": f"Bearer {self.api_key}"})
        except Exception as exc:  # noqa: BLE001 — 连接失败 = 上游不可用（调用方回落整段）
            raise SpeechUpstreamError(
                "TTS 流式连接", describe_upstream_error(exc, secrets=(self.api_key,))
            ) from exc
        try:
            conn.send(json.dumps({"event": "text", "text": text}, ensure_ascii=False))
            conn.send(json.dumps({"event": "finish_text"}))
            while True:
                msg = conn.recv()
                if isinstance(msg, (bytes, bytearray)):
                    if msg:
                        yield bytes(msg)
                    continue
                event, data = _ws_event(msg)
                if event == "finish":
                    code = str(data.get("code") or "")
                    if code != "success":
                        diag = _format_diagnostic({
                            "status": None,
                            "code": _clip(redact_secrets(code, (self.api_key,))),
                            "message": _clip(redact_secrets(
                                str(data.get("message") or ""), (self.api_key,))),
                        })
                        raise SpeechUpstreamError(
                            "TTS 流式合成", diag or "finish（上游未给出诊断）")
                    return
        except SpeechUpstreamError:
            raise
        except Exception as exc:  # noqa: BLE001 — 收发/超时/解析异常统一上游失败（脱敏）
            raise SpeechUpstreamError(
                "TTS 流式合成", describe_upstream_error(exc, secrets=(self.api_key,))
            ) from exc
        finally:
            _ws_close_quietly(conn)  # 单次会话结束即关闭（文档：finish 后会话结束）


def _ws_event(msg) -> tuple[str, dict]:
    """上游 JSON 事件 → (event 名, 原报文)；非 JSON/非映射 → ("", {})。"""
    try:
        data = json.loads(msg)
    except (TypeError, ValueError):
        return "", {}
    if not isinstance(data, dict):
        return "", {}
    header = data.get("header") if isinstance(data.get("header"), dict) else {}
    return str(header.get("event") or data.get("event") or ""), data


def _asr_sentence(data: dict) -> tuple[str, bool] | None:
    """result-generated 报文 → (句文本, sentence_end)；缺 sentence 段 → None。"""
    payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}
    output = payload.get("output") if isinstance(payload.get("output"), dict) else {}
    sentence = output.get("sentence")
    if not isinstance(sentence, dict):
        return None
    return str(sentence.get("text") or ""), bool(sentence.get("sentence_end"))


def _segment_number(value, where: str) -> float:
    """句级时间字段 → 有限数值（bool/字符串/NaN/inf 一律拒绝）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AsrSegmentError(
            f"{where} 必须为数值（毫秒），实得 {type(value).__name__}")
    number = float(value)
    if not math.isfinite(number):
        raise AsrSegmentError(f"{where} 必须为有限数值，实得 {value!r}")
    return number


def normalize_asr_sentences(sentences) -> list[dict]:
    """上游句级分段（`begin_time`/`end_time` 毫秒 + `text`）→ 归一化秒级分段。

    返回 `[{"start": float, "end": float, "text": str}]`（与下游 metadata.segments
    同构、同名）。毫秒→秒、字段归一与严格校验集中在本模块（knowledge 层只消费
    结果、不解析供应商报文）。校验口径（任一不满足 → AsrSegmentError，零估算）：
    句级列表非空、逐句映射、begin/end 均在场且有限、start>=0、end>start、
    text 非空、句序坐标单调非降（允许句间空白间隔，不重排、不补句）。
    """
    if isinstance(sentences, (str, bytes)) or not isinstance(sentences, (list, tuple)):
        raise AsrSegmentError(
            f"批量分段报文应为句级列表，实得 {type(sentences).__name__}")
    segments: list[dict] = []
    previous: tuple[float, float] | None = None
    for index, sentence in enumerate(sentences):
        where = f"第 {index + 1} 句"
        if not isinstance(sentence, dict):
            raise AsrSegmentError(f"{where}报文不是映射（实得 {type(sentence).__name__}）")
        for key in ("begin_time", "end_time"):
            if sentence.get(key) is None:
                raise AsrSegmentError(f"{where}缺 {key}（禁止估算时间坐标）")
        start = _segment_number(sentence["begin_time"], f"{where} begin_time") / 1000.0
        end = _segment_number(sentence["end_time"], f"{where} end_time") / 1000.0
        if start < 0.0 or end <= start:
            raise AsrSegmentError(
                f"{where}坐标非法：start={start!r} end={end!r}"
                "（须 0 <= start < end）")
        if previous is not None and (start < previous[0] or end < previous[1]):
            raise AsrSegmentError(
                f"{where}坐标倒序：start={start!r} end={end!r}"
                f"（前一句 {previous!r}；不得重排/补句）")
        text = sentence.get("text")
        if not isinstance(text, str) or not text.strip():
            raise AsrSegmentError(f"{where}缺 text（句级文本不得丢失）")
        segments.append({"start": start, "end": end, "text": text})
        previous = (start, end)
    if not segments:
        raise AsrSegmentError("批量分段产物为空（零句），按失败处理")
    return segments


def _ws_close_quietly(conn) -> None:
    try:
        conn.close()
    except Exception:  # noqa: BLE001 — 作废连接的关闭失败无后果
        pass


class _SyncWsConnection:
    """websockets.sync 连接的 send/recv/close 薄包装（recv 带单次等待护栏）。"""

    def __init__(self, ws, recv_timeout_s: float = _TTS_WS_RECV_TIMEOUT_S) -> None:
        self._ws = ws
        self._recv_timeout_s = recv_timeout_s

    def send(self, data) -> None:
        self._ws.send(data)

    def recv(self):
        return self._ws.recv(timeout=self._recv_timeout_s)

    def close(self) -> None:
        self._ws.close()


def _default_ws_factory(url: str, headers: dict) -> _SyncWsConnection:
    """默认 ws_factory：websockets.sync.client.connect（requirements 既有依赖）。"""
    from websockets.sync.client import connect

    return _SyncWsConnection(connect(url, additional_headers=headers,
                                     open_timeout=_TTS_TIMEOUT_S, max_size=None))


def _default_asr_ws_factory(url: str, headers: dict) -> _SyncWsConnection:
    """ASR 流式默认 ws_factory：同 TTS 连接面，recv 护栏放宽到覆盖说话停顿。"""
    from websockets.sync.client import connect

    return _SyncWsConnection(connect(url, additional_headers=headers,
                                     open_timeout=_ASR_SUBMIT_TIMEOUT_S, max_size=None),
                             recv_timeout_s=_ASR_WS_RECV_TIMEOUT_S)


class DashscopeAsrClient:
    """百炼（DashScope）paraformer 录音文件识别客户端（REST 面，
    接口契约；上传协议对表——真机验收为运维步骤，测试走 httpx
    MockTransport 假上游与 Mock 鸭子面替身，零网络零密钥）。

    构造期做 ${VAR} 密钥展开（缺席即 raise，点名变量——工厂收敛为 None 的
    机械前提）。transcribe 为同步阻塞面（调用方 web /audio 摄取面经线程池 +
    wait_for 超时护栏消费）：v1 录音文件识别是异步任务协议——
      ① 上传凭证（GET /uploads?action=getPolicy&model=<m> → data 政策）；
      ② 原件按政策 multipart 直传 OSS（data.upload_host，key=<upload_dir>/<文件名>）；
      ③ 提交转写任务（file_urls=["oss://<key>"]，X-DashScope-Async +
         X-DashScope-OssResourceResolve）→ 轮询任务（GET /tasks/{task_id}）至
         终态 → 结果 JSON（transcription_url）拼全文。
    任一步非 2xx/字段缺失 → SpeechUpstreamError（脱敏诊断）；终态失败、轮询
    超时、结果为空 → 异常上抛（降级判定在调用方）。transport 为注入
    缝（缺省 None = httpx 默认传输）。不引入 ffmpeg（红线口径）；音频字节零落日志。
    连接复用：持久 httpx.Client 首次转写懒建（transport 即其 transport），
    close() 幂等，装配根关闭钩子调用。

    流式面：transcribe_stream 走 Paraformer 实时识别 WebSocket
    （stream_model，出厂 paraformer-realtime-v2；协议见 _ASR_WS_* 常量块）。
    ws_factory = 注入缝 ws_factory(url, headers) → 具 send/recv/close 的连接（None =
    websockets.sync 默认实现）。整段 transcribe 不触碰流式面（降级目标独立）。

    批量分段面：transcribe_segments 与 transcribe 共用
    上传/提交/轮询三步，但读结果 JSON 的句级 `transcripts[].sentences[]`
    （begin_time/end_time 毫秒 + text）→ 经 normalize_asr_sentences 归一为秒级
    `[{start,end,text}]`；缺坐标/非法坐标 = AsrSegmentError（不估算、不静默降级）。
    整段 transcribe 与流式面都不经过它。"""

    provider = "dashscope" # 遥测自述（speech_calls.jsonl provider 字段）

    def __init__(self, base_url: str, api_key: str, model: str,
                 poll_deadline_s: float = _ASR_POLL_DEADLINE_S,
                 transport: httpx.BaseTransport | None = None,
                 stream_model: str = _ASR_WS_STREAM_MODEL,
                 ws_factory=None, vad: str = "client",
                 vad_silence_ms: int = 1000) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.poll_deadline_s = poll_deadline_s
        self._transport = transport
        self.stream_model = str(stream_model or _ASR_WS_STREAM_MODEL)
        self._ws_factory = ws_factory if ws_factory is not None else _default_asr_ws_factory
        # provider = 上游 VAD 断句 + sentence_end 后主动 finish-task（其余模式协议不变）
        self.vad = vad if vad in _ASR_VAD_MODES else "client"
        self.vad_silence_ms = int(vad_silence_ms)
        # 构造期密钥展开（${VAR} 未设 = SpeechConfigError 点名变量）
        self.api_key = _require_env_key(api_key, f"dashscope/{model}")
        self._http = _LazyHttpClient(lambda: httpx.Client(
            transport=self._transport, timeout=_ASR_SUBMIT_TIMEOUT_S))

    def close(self) -> None:
        """关闭持久 httpx.Client（幂等；未用过亦安全）。"""
        self._http.close()

    def transcribe(self, audio: bytes, *, format: str) -> str:  # noqa: A002
        """音频字节 → 转写文本（v1 非流式整段）。失败/超时/空结果异常上抛。"""
        client = self._http.get()
        file_ref = self._upload(client, audio, format)
        output = self._submit_and_poll(client, file_ref)
        text = self._extract_text(client, output)
        if not text or not text.strip():
            raise RuntimeError(f"paraformer 转写结果为空（model={self.model}）")
        return text

    def transcribe_segments(self, audio: bytes, *, format: str) -> list[dict]:  # noqa: A002
        """音频字节 → 真实句级分段（归一化秒级 `[{start,end,text}]`）。

        与 transcribe 同一上传/提交/轮询协议；结果 JSON 的句级
        `transcripts[].sentences[]`（`begin_time`/`end_time` 毫秒）经
        normalize_asr_sentences 归一与严格校验。缺坐标/非法坐标/零句 →
        AsrSegmentError（明确失败；绝不回退整段文本或等分估算）。"""
        client = self._http.get()
        file_ref = self._upload(client, audio, format)
        output = self._submit_and_poll(client, file_ref)
        sentences = self._extract_sentences(client, output)
        return normalize_asr_sentences(sentences)

    # ------------------------------------------------ 流式面

    def _ws_url(self) -> str:
        """base_url host 派生实时识别端点（https → wss；http → ws，本地端点容忍）。"""
        parts = urlsplit(self.base_url)
        scheme = "ws" if parts.scheme == "http" else "wss"
        return f"{scheme}://{parts.netloc}{_ASR_WS_PATH}"

    def _ws_command(self, action: str, task_id: str, payload: dict) -> str:
        return json.dumps(
            {"header": {"action": action, "task_id": task_id,
                        "streaming": _ASR_WS_STREAMING},
             "payload": payload},
            ensure_ascii=False,
        )

    def _ws_task_failed(self, data: dict) -> SpeechUpstreamError:
        header = data.get("header") if isinstance(data.get("header"), dict) else {}
        code = str(header.get("error_code") or data.get("code") or "")
        message = str(header.get("error_message") or data.get("message") or "")
        diag = _format_diagnostic({
            "status": None,
            "code": _clip(redact_secrets(code, (self.api_key,))),
            "message": _clip(redact_secrets(message, (self.api_key,))),
        })
        return SpeechUpstreamError("ASR 流式识别", diag or "task-failed（上游未给出诊断）")

    def _ws_parameters(self, sample_rate: int) -> dict:
        """run-task parameters： 两键；vad=provider 追加 _ASR_WS_VAD_* 块。"""
        params: dict = {"format": _ASR_WS_FORMAT, "sample_rate": int(sample_rate)}
        if self.vad == "provider":
            silence = min(_ASR_WS_VAD_SILENCE_MAX_MS,
                          max(_ASR_WS_VAD_SILENCE_MIN_MS, self.vad_silence_ms))
            params[_ASR_WS_VAD_SEMANTIC_KEY] = False
            params[_ASR_WS_VAD_SILENCE_KEY] = silence
        return params

    def _ws_connect(self):
        try:
            return self._ws_factory(self._ws_url(), self._auth())
        except Exception as exc:  # noqa: BLE001 — 连接面任何失败 = 上游不可用（调用方降级整段）
            raise SpeechUpstreamError(
                "ASR 流式连接", describe_upstream_error(exc, secrets=(self.api_key,))
            ) from exc

    def transcribe_stream(self, frames: Iterator[bytes], *,
                          sample_rate: int) -> Iterator[AsrEvent]:
        """逐帧裸 PCM16 → AsrEvent 迭代（同步生成器；一次识别 = 一条连接上一个任务）。

        收发并行：task-started 后起发送线程逐帧送二进制、frames 耗尽补
        finish-task；当前线程逐条 recv 上游事件——sentence_end=false 即产 partial
        （文本 = 已句 + 当前句），true 只累积；task-finished 后产恰一个 final
        （句按序拼接）。连接失败 / task-failed / 收发异常 → SpeechUpstreamError
        （脱敏）；迭代提前关闭 → 连接作废、发送线程随停止标志退出。
        frames 若具 bind_cancel（可关闭句柄鸭子缝，审查）→ 登记连接关闭回调：调用方
        放弃时直接关连接（不发 finish-task），阻塞中的 recv 随之失败退出。"""
        conn = self._ws_connect()
        bind_cancel = getattr(frames, "bind_cancel", None)
        if callable(bind_cancel):
            bind_cancel(lambda: _ws_close_quietly(conn))
        task_id = uuid.uuid4().hex
        stop = threading.Event()
        finishing = threading.Event() #  provider：上游已断句、finish-task 已发——停送帧
        finish_lock = threading.Lock()
        send_error: list[BaseException] = []
        sender: threading.Thread | None = None

        def send_finish() -> None:
            # finish-task 恰一次（发送线程正常耗尽 / provider 模式上游 sentence_end 两路竞争）
            with finish_lock:
                if finishing.is_set():
                    return
                finishing.set()
                conn.send(self._ws_command(_ASR_WS_ACTION_FINISH, task_id, {"input": {}}))

        def pump() -> None:
            try:
                for frame in frames:
                    if stop.is_set() or finishing.is_set():
                        return
                    if frame:
                        with finish_lock:
                            if finishing.is_set():
                                return
                            conn.send(bytes(frame))
                if not stop.is_set():
                    send_finish()
            except Exception as exc:  # noqa: BLE001 — 发送失败交给接收侧统一上抛
                send_error.append(exc)
                if not stop.is_set():
                    _ws_close_quietly(conn)  # 唤醒阻塞中的 recv

        try:
            conn.send(self._ws_command(_ASR_WS_ACTION_RUN, task_id, {
                "task_group": _ASR_WS_TASK_GROUP,
                "task": _ASR_WS_TASK,
                "function": _ASR_WS_FUNCTION,
                "model": self.stream_model,
                "parameters": self._ws_parameters(sample_rate),
                "input": {},
            }))
            while True:
                msg = conn.recv()
                if isinstance(msg, (bytes, bytearray)):
                    continue
                event, data = _ws_event(msg)
                if event == _ASR_WS_EVENT_FAILED:
                    raise self._ws_task_failed(data)
                if event == _ASR_WS_EVENT_STARTED:
                    break
            sender = threading.Thread(target=pump, name="asr-stream-send", daemon=True)
            sender.start()
            done: list[str] = []
            pending = ""
            while True:
                try:
                    msg = conn.recv()
                except Exception:
                    if send_error:
                        raise send_error[0] from None
                    raise
                if isinstance(msg, (bytes, bytearray)):
                    continue
                event, data = _ws_event(msg)
                if event == _ASR_WS_EVENT_FAILED:
                    raise self._ws_task_failed(data)
                if event == _ASR_WS_EVENT_FINISHED:
                    yield AsrEvent("final", "".join(done) + pending)
                    return
                if event != _ASR_WS_EVENT_RESULT:
                    continue
                sentence = _asr_sentence(data)
                if sentence is None:
                    continue
                text, ended = sentence
                if ended:
                    done.append(text)
                    pending = ""
                    if self.vad == "provider" and not finishing.is_set():
                        # 上游 VAD 判定句末 → 服务端主动收尾（不等前端 end）
                        send_finish()
                else:
                    pending = text
                    yield AsrEvent("partial", "".join(done) + text)
        except SpeechUpstreamError:
            raise
        except Exception as exc:  # noqa: BLE001 — 收发/超时/解析异常统一上游失败（脱敏）
            raise SpeechUpstreamError(
                "ASR 流式识别", describe_upstream_error(exc, secrets=(self.api_key,))
            ) from exc
        finally:
            stop.set()
            _ws_close_quietly(conn)  # 一任务一连接：收尾即关（不入池）
            if sender is not None:
                sender.join(_ASR_WS_SEND_JOIN_S)

    def _auth(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"}

    def _call(self, step: str, send):
        """单步请求 + 状态校验：传输异常/非 2xx → SpeechUpstreamError（脱敏）。"""
        try:
            response = send()
        except httpx.HTTPError as exc:
            raise SpeechUpstreamError(
                step, describe_upstream_error(exc, secrets=(self.api_key,))) from exc
        if not 200 <= response.status_code < 300:
            diag = upstream_diagnostic(response, secrets=(self.api_key,))
            raise SpeechUpstreamError(step, _format_diagnostic(diag),
                                      status=response.status_code)
        return response

    def _json_data(self, step: str, response) -> dict:
        try:
            payload = response.json()
        except ValueError as exc:
            raise SpeechUpstreamError(step, "响应非 JSON") from exc
        return payload if isinstance(payload, dict) else {}

    def _upload(self, client: httpx.Client, audio: bytes, fmt: str) -> str:
        """① getPolicy → ② OSS 表单直传 → oss://<key> 引用。"""
        response = self._call("getPolicy", lambda: client.get(
            f"{self.base_url}{_ASR_POLICY_PATH}",
            params={"action": _ASR_POLICY_ACTION, "model": self.model},
            headers={**self._auth(), "Content-Type": "application/json"},
        ))
        policy = self._json_data("getPolicy", response).get("data")
        policy = policy if isinstance(policy, dict) else {}
        required = ["upload_host", "upload_dir", *(k for _f, k in _ASR_OSS_FORM_FIELDS)]
        missing = [k for k in required if not policy.get(k)]
        if missing:
            raise SpeechUpstreamError("getPolicy", f"上传凭证缺字段 {missing}")
        ext = fmt if isinstance(fmt, str) and fmt.isalnum() else "bin"
        key = f"{str(policy['upload_dir']).rstrip('/')}/{uuid.uuid4().hex}.{ext}"
        form = {field: str(policy[k]) for field, k in _ASR_OSS_FORM_FIELDS}
        form["key"] = key
        form["success_action_status"] = _ASR_OSS_SUCCESS_STATUS
        # OSS 域零 Bearer（鉴权在 policy/Signature）；file 为末字段（httpx 先 data 后 files）
        self._call("OSS 上传", lambda: client.post(
            str(policy["upload_host"]), data=form,
            files={"file": (key.rsplit("/", 1)[-1], audio)},
        ))
        return f"{_ASR_OSS_URL_SCHEME}{key}"

    def _submit_and_poll(self, client: httpx.Client, file_ref: str) -> dict:
        """提交异步转写任务并轮询至终态（SUCCEEDED → output dict；FAILED/
        CANCELED/超时 → 异常上抛）。"""
        import time

        submitted = self._call("转写提交", lambda: client.post(
            f"{self.base_url}{_ASR_TRANSCRIPTION_PATH}",
            headers={
                **self._auth(),
                "X-DashScope-Async": "enable",
                _ASR_OSS_RESOLVE_HEADER: "enable",
                "Content-Type": "application/json",
            },
            json={"model": self.model, "input": {"file_urls": [file_ref]}},
        ))
        output = self._json_data("转写提交", submitted).get("output") or {}
        task_id = str(output.get("task_id") or "") if isinstance(output, dict) else ""
        if not task_id:
            raise SpeechUpstreamError("转写提交", "未返回 task_id")
        deadline = time.monotonic() + self.poll_deadline_s
        while time.monotonic() < deadline:
            polled = self._call("任务轮询", lambda: client.get(
                f"{self.base_url}{_ASR_TASK_PATH.format(task_id=task_id)}",
                headers=self._auth(),
            ))
            output = self._json_data("任务轮询", polled).get("output") or {}
            status = str(output.get("task_status") or "")
            if status == "SUCCEEDED":
                return output
            if status in ("FAILED", "CANCELED", "UNKNOWN"):
                diag = _format_diagnostic({
                    "status": None,
                    "code": _clip(redact_secrets(str(output.get("code") or ""))),
                    "message": _clip(redact_secrets(str(output.get("message") or ""))),
                })
                raise RuntimeError(
                    f"paraformer 转写任务终态失败：{status}"
                    + (f"（{diag}）" if diag else ""))
            if status in ("PENDING", "RUNNING"):
                time.sleep(_ASR_POLL_INTERVAL_S)
                continue
            raise RuntimeError(f"paraformer 转写任务未知状态：{status!r}")
        raise TimeoutError(
            f"paraformer 转写任务轮询超时（{self.poll_deadline_s}s，task_id={task_id}）"
        )

    def _extract_text(self, client: httpx.Client, output: dict) -> str:
        """任务结果 → 全文（results[].transcription_url 拉结果 JSON：
        transcripts[].text 顺次拼接；子任务 subtask_status 非 SUCCEEDED 跳过；
        形态漂移容忍——找不到已知键 = 空串由调用方空结果降级支承接）。"""
        results = output.get("results") or []
        chunks: list[str] = []
        for row in results if isinstance(results, list) else []:
            if not isinstance(row, dict) or not row.get("transcription_url"):
                continue
            if row.get("subtask_status") not in (None, "SUCCEEDED"):
                continue
            url = str(row["transcription_url"])
            # presigned 结果 URL：鉴权在签名参数，零 Bearer
            detail = self._call("结果下载", lambda: client.get(url))
            payload = self._json_data("结果下载", detail)
            for t in payload.get("transcripts") or []:
                text = (t or {}).get("text") if isinstance(t, dict) else None
                if text:
                    chunks.append(str(text))
        return "".join(chunks)

    def _extract_sentences(self, client: httpx.Client, output: dict) -> list:
        """任务结果 → 句级分段报文（`transcripts[].sentences[]` 顺次拼接）。

        与 `_extract_text` 同一结果下载面（子任务状态过滤同口径）；只取原始
        句级映射，毫秒→秒与校验统一由 normalize_asr_sentences 负责。"""
        results = output.get("results") or []
        sentences: list = []
        for row in results if isinstance(results, list) else []:
            if not isinstance(row, dict) or not row.get("transcription_url"):
                continue
            if row.get("subtask_status") not in (None, "SUCCEEDED"):
                continue
            url = str(row["transcription_url"])
            detail = self._call("结果下载", lambda: client.get(url))
            payload = self._json_data("结果下载", detail)
            for t in payload.get("transcripts") or []:
                rows = (t or {}).get("sentences") if isinstance(t, dict) else None
                if isinstance(rows, (list, tuple)):
                    sentences.extend(rows)
        return sentences


class DeepseekAsrClient:
    """DeepSeek 语音识别客户端（工具 API：整段上传，不支持流式）。

    POST {base_url 的 /v1}/tools/asr，multipart 的 file 字段携带音频
    （文档：16 位 PCM WAV 或 Ogg Opus，≤8 MiB、≤120 秒）→ JSON
    {request_id, text, duration_ms}。无流式面（调用方自动回落整段转写），
    无句级时间点（transcribe_segments 缺席 → 知识库音频摄取明确失败，
    不估算时间坐标）。接口无 model 参数，model 段仅用于遥测标识。
    """

    provider = "deepseek"

    def __init__(self, base_url: str, api_key: str, model: str,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.base_url = str(base_url or "").rstrip("/")
        self.api_root = _deepseek_api_root(self.base_url)
        self.model = model
        self.api_key = _require_env_key(api_key, f"deepseek/{model}")
        self._transport = transport
        self._http = _LazyHttpClient(lambda: httpx.Client(
            transport=self._transport, timeout=_DEEPSEEK_ASR_TIMEOUT_S))

    def close(self) -> None:
        self._http.close()

    def transcribe(self, audio: bytes, *, format: str) -> str:  # noqa: A002
        fmt = str(format or "").lower().lstrip(".")
        if fmt not in _DEEPSEEK_ASR_FORMATS:
            raise SpeechUpstreamError(
                "ASR 转写",
                f"音频格式 {fmt or '未知'} 不支持（DeepSeek 语音识别只支持 wav 或 ogg/opus）",
            )
        if len(audio) > _DEEPSEEK_ASR_MAX_BYTES:
            raise SpeechUpstreamError(
                "ASR 转写",
                f"音频超过 DeepSeek 上限 8 MiB（{len(audio)} 字节）",
            )
        client = self._http.get()
        mime = "audio/wav" if fmt == "wav" else "audio/ogg"
        try:
            response = client.post(
                f"{self.api_root}{_DEEPSEEK_ASR_SUFFIX}",
                headers={"Authorization": f"Bearer {self.api_key}"},
                files={"file": (f"audio.{fmt}", audio, mime)},
            )
        except httpx.HTTPError as exc:
            raise SpeechUpstreamError(
                "ASR 转写", describe_upstream_error(exc, secrets=(self.api_key,))
            ) from exc
        if not 200 <= response.status_code < 300:
            diag = upstream_diagnostic(response, secrets=(self.api_key,))
            raise SpeechUpstreamError("ASR 转写", _format_diagnostic(diag),
                                      status=response.status_code)
        try:
            payload = response.json()
        except ValueError as exc:
            raise SpeechUpstreamError("ASR 转写", "响应非 JSON") from exc
        text = payload.get("text") if isinstance(payload, dict) else None
        if not isinstance(text, str):
            raise SpeechUpstreamError("ASR 转写", "上游响应 text 字段缺失或类型非法")
        # 空文本按「没听到说话声」返回空串（与其他 ASR 客户端口径一致）：
        # 由上层统一归类为 asr_empty，不抛异常误入 asr_failed。
        return text


def speech_provider_registry() -> dict:
    """语音厂商注册表（管理桥与客户端工厂共用单点）：provider → {tts, asr}。"""
    return {
        "dashscope": {"tts": DashscopeTtsClient, "asr": DashscopeAsrClient},
        "deepseek": {"tts": DeepseekTtsClient, "asr": DeepseekAsrClient},
    }


def _make_client(cls, **kwargs):
    """只传构造器接受的参数（不同厂商构造参数取交集；含 **kwargs 全收）。"""
    import inspect

    try:
        params = inspect.signature(cls).parameters
    except (TypeError, ValueError):
        return cls(**kwargs)
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return cls(**kwargs)
    return cls(**{k: v for k, v in kwargs.items() if k in params})


def _role_ref(cfg: SpeechConfig, role: str) -> tuple[str, str] | None:
    """roles.{role} → (provider键, 模型名)；缺席 = None（降级语义）。"""
    ref = cfg.roles.get(role) if isinstance(cfg.roles, dict) else None
    if not ref:
        return None
    provider_name, _, model = str(ref).partition("/")
    return provider_name, model


def _binding(cfg: SpeechConfig, provider_name: str):
    """providers 段悬空绑定检查（缺席 = None + 日志，降级不炸装配）。"""
    binding = cfg.providers.get(provider_name) if isinstance(cfg.providers, dict) else None
    if binding is None:
        logger.warning(
            "speech roles 绑定的 provider {!r} 未在 providers 段声明（悬空绑定）"
            "——语音客户端降级缺席", provider_name,
        )
    return binding


def build_tts_client(cfg: SpeechConfig) -> TtsClient | None:
    """roles.tts 缺席 / provider 悬空 / ${VAR} 未设 → None + app 日志（降级语义，
    不炸装配——契约面）。构造参数带 params.tts 三键 +  voices
    映射键 +  stream/stream_sample_rate（出厂默认兜底——音色-模型绑定
    解析在客户端构造期）。"""
    resolved = _role_ref(cfg, "tts")
    if resolved is None:
        logger.debug("speech roles.tts 缺席——TTS 客户端不装配（降级语义）")
        return None
    provider_name, model = resolved
    binding = _binding(cfg, provider_name)
    if binding is None:
        return None
    params = cfg.params.get("tts") if isinstance(cfg.params, dict) else None
    params = params if isinstance(params, TtsParams) else TtsParams()
    cls = (speech_provider_registry().get(provider_name) or {}).get("tts")
    if cls is None:
        logger.warning(
            "speech roles.tts 绑定的 provider {!r} 未在厂商注册表（TTS 客户端降级缺席）",
            provider_name,
        )
        return None
    try:
        client = _make_client(
            cls,
            base_url=binding.base_url,
            api_key=binding.api_key,
            model=model,
            voice=params.voice,
            format=params.format,
            sample_rate=params.sample_rate,
            voices=params.voices,
            stream=params.stream,
            stream_sample_rate=params.stream_sample_rate,
        )
    except Exception as exc:  # noqa: BLE001 — 密钥引用未设等 = 降级 None（不炸装配）
        logger.warning("speech TTS 客户端装配失败（降级 None）：{}", exc)
        return None
    issue = voice_binding_issue(model, params.voice, params.voices)
    if issue:  # 预检只告警不拒装（对话路照常尝试；试听面 409 显式拦截）
        logger.warning("speech TTS 音色-模型预检：{}", issue)
    logger.info(
        "speech TTS 客户端装配完成（provider={} model={} voice={} format={}）",
        provider_name, model, params.voice, params.format,
    )
    return client


def build_asr_client(cfg: SpeechConfig) -> AsrClient | None:
    """roles.asr 缺席 / provider 悬空 / ${VAR} 未设 → None + app 日志（降级语义，
    不炸装配——契约面；缺席合法，/audio 端点以 503 声明式缺席）。"""
    resolved = _role_ref(cfg, "asr")
    if resolved is None:
        logger.debug("speech roles.asr 缺席——ASR 客户端不装配（可选组件缺席）")
        return None
    provider_name, model = resolved
    binding = _binding(cfg, provider_name)
    if binding is None:
        return None
    asr_params = cfg.params.get("asr") if isinstance(cfg.params, dict) else None
    if not isinstance(asr_params, AsrParams):
        asr_params = AsrParams()
    cls = (speech_provider_registry().get(provider_name) or {}).get("asr")
    if cls is None:
        logger.warning(
            "speech roles.asr 绑定的 provider {!r} 未在厂商注册表（ASR 客户端降级缺席）",
            provider_name,
        )
        return None
    try:
        return _make_client(
            cls,
            base_url=binding.base_url, api_key=binding.api_key, model=model,
            stream_model=_ASR_WS_STREAM_MODEL,
            vad=asr_params.vad, vad_silence_ms=asr_params.vad_silence_ms,
        )
    except Exception as exc:  # noqa: BLE001 — 降级 None（不炸装配）
        logger.warning("speech ASR 客户端装配失败（降级 None）：{}", exc)
        return None
