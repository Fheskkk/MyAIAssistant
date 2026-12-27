"""adapters/web/_speech_errors.py ——语音失败分类与安全文案（纯标准库、零 speech 导入）。

把 ASR/TTS 调用异常与上行未装配状态收敛成稳定 `code` + 面向用户的中文 `message`。
红线：
- 不读 `str(exc)` 拼进用户文案（httpx 异常文本常带完整请求 URL，二段下载 URL 可能含
  签名 query）；只读语音层已脱敏的 `diagnostic` 属性，并再次剔除 URL/令牌形态后限长；
- 关闭帧 reason 只放这里的短 ASCII code，绝不放中文长句或诊断正文；
- 程序分支只用稳定 code（契约 README §3），`message` 只供展示。
"""

from __future__ import annotations

import asyncio
import re

# ---------------------------------------------------------------- ASR 稳定码（均在 errors.ERROR_SPECS 注册）

ASR_NOT_CONFIGURED = "asr_not_configured"
ASR_KEY_MISSING = "asr_key_missing"
ASR_CONFIG_INVALID = "asr_config_invalid"
ASR_AUTH_FAILED = "asr_auth_failed"
ASR_QUOTA_OR_RATE = "asr_quota_or_rate"
ASR_TIMEOUT = "asr_timeout"
ASR_REJECTED = "asr_rejected"
ASR_UNREACHABLE = "asr_unreachable"
ASR_FAILED = "asr_failed"
ASR_EMPTY = "asr_empty"

# 开启 on_asr_failure=discard 后，上行以 1000 关闭且 reason 取下列值时表示
# 「本次录音已被服务端丢弃（未落盘、未落事件、未入队），不会有 AI 回复」。
ASR_DISCARD_OUTCOME_CODES = frozenset({
    ASR_AUTH_FAILED,
    ASR_QUOTA_OR_RATE,
    ASR_TIMEOUT,
    ASR_REJECTED,
    ASR_UNREACHABLE,
    ASR_FAILED,
    ASR_EMPTY,
})

ASR_CLOSE_REASON_CODES = frozenset({
    ASR_NOT_CONFIGURED, ASR_KEY_MISSING, ASR_CONFIG_INVALID, "asset_store_missing",
}) | ASR_DISCARD_OUTCOME_CODES

_ASR_DEFAULT_MESSAGES = {
    ASR_NOT_CONFIGURED: "尚未配置语音识别模型，请在「设置 → 模型设置 → 语音服务」里绑定语音识别用途",
    ASR_KEY_MISSING: "语音识别已绑定，但 API Key 未设置，请在语音服务设置里填写或配置密钥",
    ASR_CONFIG_INVALID: "语音识别已绑定，但渠道配置无效（地址、模型或参数有误），请在语音服务设置里检查",
    ASR_AUTH_FAILED: "语音识别失败：API Key 无效或没有权限，请检查语音识别渠道的密钥",
    ASR_QUOTA_OR_RATE: "语音识别失败：额度不足、欠费或请求太频繁，请检查账户余额或稍后重试",
    ASR_TIMEOUT: "语音识别超时了，请检查网络后重试",
    ASR_REJECTED: "语音识别服务拒收了这段音频（可能是音频格式不支持或内容未通过审核）",
    ASR_UNREACHABLE: "语音识别失败：连不上语音识别服务，请检查网络或渠道地址",
    ASR_FAILED: "语音识别失败，请稍后重试或查看服务端日志",
    ASR_EMPTY: "没有识别到说话声，请靠近麦克风、说清楚一点再试",
}

# ---------------------------------------------------------------- TTS 稳定码（speech_notice kind=tts）

TTS_NOT_READY = "tts_not_ready"
TTS_AUTH_FAILED = "tts_auth_failed"
TTS_QUOTA_OR_RATE = "tts_quota_or_rate"
TTS_TIMEOUT = "tts_timeout"
TTS_REJECTED = "tts_rejected"
TTS_UNREACHABLE = "tts_unreachable"
TTS_TRUNCATED = "tts_truncated"
TTS_STORE_FAILED = "tts_store_failed"
TTS_FAILED = "tts_failed"

TTS_DEFAULT_MESSAGES = {
    TTS_NOT_READY: "语音播报未开启：语音合成已绑定，但密钥未设置或配置有误（文字回复不受影响）",
    TTS_AUTH_FAILED: "语音播报失败：语音合成的 API Key 无效或无权限，请检查合成渠道的密钥（文字回复不受影响）",
    TTS_QUOTA_OR_RATE: "语音播报失败：合成额度不足、欠费或请求太频繁（文字回复不受影响）",
    TTS_TIMEOUT: "语音播报失败：语音合成超时（文字回复不受影响）",
    TTS_REJECTED: "语音播报失败：合成服务拒收了这段文本或音色（文字回复不受影响）",
    TTS_UNREACHABLE: "语音播报失败：连不上语音合成服务，请检查网络或渠道地址（文字回复不受影响）",
    TTS_TRUNCATED: "语音播报不完整：部分语音在合成途中中断（文字回复不受影响）",
    TTS_STORE_FAILED: "语音播报失败：音频已生成但保存失败，无法投递播放（文字回复不受影响）",
    TTS_FAILED: "语音播报失败（文字回复不受影响）",
}

_URL_RE = re.compile(r"https?://[^\s）)\"']+", re.IGNORECASE)
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")
_TOKENISH_RE = re.compile(
    r"(?i)(bearer\s+[a-z0-9._~+/=-]+|(?:api[_-]?key|token|signature|security-token)[\"'=:\s]+[^\s,;\"']+)"
)
_QUOTA_KEYWORDS = (
    "arrearage", "insufficient", "quota", "balance", "overdue",
    "欠费", "余额", "额度不足",
)


def clean_detail(raw: object, limit: int = 120) -> str:
    """清理已脱敏 diagnostic：去 URL（防签名链接）、控制字符、令牌片段，限长。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    text = _URL_RE.sub("链接已省略", text)
    text = _TOKENISH_RE.sub("[已脱敏]", text)
    text = _CTRL_RE.sub(" ", text)
    return text.strip()[:limit]


def _exc_status(exc: object) -> int | None:
    if exc is None:
        return None
    status = getattr(exc, "status", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None)
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    return None


def _exc_diag(exc: object) -> str:
    if exc is None:
        return ""
    # 只取语音层已脱敏的 diagnostic 字段；不回退 str(exc)（可能含带签名 URL）
    return clean_detail(getattr(exc, "diagnostic", ""))


def _join_detail(base: str, detail: str, suffix: str = "") -> str:
    if detail:
        # 基础句末已有句号/括号时直接括号衔接，避免连续句读号
        head = base.rstrip("。；")
        return f"{head}（{detail}）{suffix}"
    return f"{base}{suffix}"


def classify_asr_error(exc: object = None, *, reason: str | None = None) -> tuple[str, str]:
    """ASR 异常/空结果 → (稳定 code, 人话 message)。"""
    if reason == "empty":
        return ASR_EMPTY, _ASR_DEFAULT_MESSAGES[ASR_EMPTY]
    tname = type(exc).__name__.lower() if exc is not None else ""
    detail = _exc_diag(exc)
    low = detail.lower()
    if (
        reason == "timeout"
        or isinstance(exc, (asyncio.TimeoutError, TimeoutError))
        or "timeout" in tname
        or "timeout" in low
        or "timed out" in low
    ):
        return ASR_TIMEOUT, _ASR_DEFAULT_MESSAGES[ASR_TIMEOUT]
    status = _exc_status(exc)
    if status == 429 or any(k in low for k in _QUOTA_KEYWORDS):
        return ASR_QUOTA_OR_RATE, _ASR_DEFAULT_MESSAGES[ASR_QUOTA_OR_RATE]
    if status in (401, 403):
        return ASR_AUTH_FAILED, _ASR_DEFAULT_MESSAGES[ASR_AUTH_FAILED]
    if "结果为空" in detail:
        return ASR_EMPTY, _ASR_DEFAULT_MESSAGES[ASR_EMPTY]
    if (status is not None and 400 <= status < 500) or (
        detail and ("不支持" in detail or "上限" in detail and "超过" in detail)
    ):
        msg = _join_detail("语音识别失败：音频未被接受", detail) if detail else _ASR_DEFAULT_MESSAGES[ASR_REJECTED]
        return ASR_REJECTED, msg
    # 客户端常把 httpx.ConnectError 包装成 SpeechUpstreamError（类名丢失，
    # 连接异常类名/描述在 diagnostic 里），故同时检查脱敏诊断文本。
    if (
        "connect" in tname or "network" in tname or "connection" in tname
        or any(k in low for k in (
            "connecterror", "connection refused", "connection error",
            "connect error", "network is unreachable", "no route to host",
            "name or service not known", "temporary failure in name resolution",
            "failed to establish a new connection",
        ))
    ):
        return ASR_UNREACHABLE, _ASR_DEFAULT_MESSAGES[ASR_UNREACHABLE]
    msg = _join_detail("语音识别失败", detail) if detail else _ASR_DEFAULT_MESSAGES[ASR_FAILED]
    return ASR_FAILED, msg


def asr_default_message(code: str) -> str:
    return _ASR_DEFAULT_MESSAGES.get(str(code), _ASR_DEFAULT_MESSAGES[ASR_FAILED])


def classify_tts_error(exc: object = None, *, reason: str | None = None,
                       truncated: bool = False) -> tuple[str, str]:
    """TTS 合成异常/截断 → (稳定 code, 人话 message)。"""
    if reason == "truncated" or (truncated and reason == "timeout"):
        if reason == "timeout":
            return TTS_TRUNCATED, "语音播报不完整：部分语音在合成途中超时中断（文字回复不受影响）"
        return TTS_TRUNCATED, TTS_DEFAULT_MESSAGES[TTS_TRUNCATED]
    tname = type(exc).__name__.lower() if exc is not None else ""
    detail = _exc_diag(exc)
    low = detail.lower()
    if reason == "timeout" or isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timeout" in tname or "timed out" in low:
        return TTS_TIMEOUT, TTS_DEFAULT_MESSAGES[TTS_TIMEOUT]
    status = _exc_status(exc)
    if status == 429 or any(k in low for k in _QUOTA_KEYWORDS):
        return TTS_QUOTA_OR_RATE, TTS_DEFAULT_MESSAGES[TTS_QUOTA_OR_RATE]
    if status in (401, 403):
        return TTS_AUTH_FAILED, TTS_DEFAULT_MESSAGES[TTS_AUTH_FAILED]
    if (status is not None and 400 <= status < 500) or ("不支持" in detail and "音色" in detail):
        base = TTS_DEFAULT_MESSAGES[TTS_REJECTED].split("（")[0]
        msg = _join_detail(base, detail, "（文字回复不受影响）") if detail else TTS_DEFAULT_MESSAGES[TTS_REJECTED]
        return TTS_REJECTED, msg
    if "connect" in tname or "network" in tname or "connection" in tname:
        return TTS_UNREACHABLE, TTS_DEFAULT_MESSAGES[TTS_UNREACHABLE]
    base = TTS_DEFAULT_MESSAGES[TTS_FAILED].split("（")[0]
    msg = _join_detail(base, detail, "（文字回复不受影响）") if detail else TTS_DEFAULT_MESSAGES[TTS_FAILED]
    return TTS_FAILED, msg
