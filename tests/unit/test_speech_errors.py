"""语音失败分类器（_speech_errors）：稳定短码准确、用户文案不泄露密钥/签名链接。

保护的使用行为：用户在界面看到的失败原因指向真实根因（密钥、额度、超时、格式），
且绝不把带签名参数的下载地址、API Key 或令牌片段显示到界面上。
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from src.adapters.web import _speech_errors as se


class _UpstreamErr(Exception):
    def __init__(self, status=None, diagnostic=""):
        super().__init__("raw exception text should never be shown")
        self.status = status
        self.diagnostic = diagnostic


def _http_status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://speech.example.invalid/tts")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError("upstream http failure", request=request, response=response)


@pytest.mark.parametrize("status,expected", [
    (401, "asr_auth_failed"),
    (403, "asr_auth_failed"),
    (429, "asr_quota_or_rate"),
    (413, "asr_rejected"),
])
def test_asr_status_maps_to_actionable_codes(status, expected):
    code, message = se.classify_asr_error(_UpstreamErr(status=status))
    assert code == expected, f"ASR HTTP {status} 应归类为 {expected}，实得 {code}（{message}）"
    assert message and "raw exception text" not in message


def test_asr_local_format_rejection_without_http_status_is_rejected_not_generic():
    exc = _UpstreamErr(status=None, diagnostic="音频格式 mp3 不支持（DeepSeek 语音识别只支持 wav 或 ogg/opus）")
    code, message = se.classify_asr_error(exc)
    assert code == "asr_rejected", f"格式拒收应归 asr_rejected 而不是笼统失败，实得 {code}"
    assert "mp3" in message and "不支持" in message


def test_asr_timeout_and_empty_are_distinguished_from_service_errors():
    code_timeout, _ = se.classify_asr_error(asyncio.TimeoutError())
    assert code_timeout == "asr_timeout"
    code_empty, _ = se.classify_asr_error(reason="empty")
    assert code_empty == "asr_empty"
    code_net, _ = se.classify_asr_error(httpx.ConnectError("boom"))
    assert code_net == "asr_unreachable"


def test_asr_wrapped_connect_error_in_diagnostic_maps_to_unreachable():
    """客户端把 ConnectError 包装成通用上游异常类后，连接失败仍应归「连不上识别服务」而非笼统 asr_failed。"""
    from src.speech.providers import SpeechUpstreamError

    exc = SpeechUpstreamError(
        "ASR 转写", "ConnectError: [Errno 111] Connection refused")
    code, _message = se.classify_asr_error(exc)
    assert code == "asr_unreachable", f"包装后的连接失败应归 asr_unreachable，实得 {code}"


@pytest.mark.parametrize("status,expected", [
    (401, "tts_auth_failed"),
    (429, "tts_quota_or_rate"),
    (400, "tts_rejected"),
])
def test_tts_status_codes_have_text_reply_reassurance(status, expected):
    code, message = se.classify_tts_error(_UpstreamErr(status=status))
    assert code == expected, f"TTS HTTP {status} 应归类为 {expected}，实得 {code}"
    assert "文字回复不受影响" in message


def test_tts_truncation_and_timeout_after_audio_started_say_incomplete():
    code_cut, msg_cut = se.classify_tts_error(None, reason="truncated")
    assert code_cut == "tts_truncated" and "不完整" in msg_cut
    code_to, msg_to = se.classify_tts_error(None, reason="timeout", truncated=True)
    assert code_to == "tts_truncated" and "不完整" in msg_to
    code_before, _ = se.classify_tts_error(None, reason="timeout", truncated=False)
    assert code_before == "tts_timeout"


def test_diagnostic_strips_signed_urls_and_key_fragments():
    leaked_secret = "SYNTHETIC_SIGN_SECRET_998877"
    exc = _UpstreamErr(
        status=400,
        diagnostic=(
            f"bad request at https://oss.example.invalid/a.mp3?Signature={leaked_secret}"
            f" Authorization: Bearer sk-syntheticsecret12345 api_key={leaked_secret}"
        ),
    )
    for classify in (se.classify_asr_error, se.classify_tts_error):
        _code, message = classify(exc)
        assert leaked_secret not in message, f"签名/密钥片段不得出现在用户提示中：{message}"
        assert "sk-syntheticsecret12345" not in message, f"API Key 不得出现在用户提示中：{message}"
        assert "https://" not in message, f"链接不得直接带进提示（可能含签名参数）：{message}"
