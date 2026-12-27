"""DeepSeek 语音渠道：厂商登记、协议对接、配置装载与热重载。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import yaml

from src.common import runtime_secrets
from src.speech import admin as speech_admin
from src.speech import providers as speech_providers


class FakeWs:
    def __init__(self, incoming):
        self.incoming = list(incoming)
        self.sent = []
        self.closed = False

    def send(self, data):
        self.sent.append(data)

    def recv(self):
        if not self.incoming:
            raise RuntimeError("连接已无消息")
        return self.incoming.pop(0)

    def close(self):
        self.closed = True


def _ws_factory(record: dict, incoming):
    def factory(url, headers):
        record["url"] = url
        record["headers"] = headers
        conn = FakeWs(incoming)
        record["conn"] = conn
        return conn

    return factory


def test_speech_registry_lists_dashscope_and_deepseek():
    registry = speech_admin.default_registry()

    assert registry["dashscope"]["tts"] is speech_providers.DashscopeTtsClient
    assert registry["deepseek"]["tts"] is speech_providers.DeepseekTtsClient
    assert registry["deepseek"]["asr"] is speech_providers.DeepseekAsrClient
    bridge = speech_admin.SpeechAdminBridge(Path("unused.yaml"), registry=registry)
    assert bridge.view_registry_vendors() == ["dashscope", "deepseek"]


def test_admin_can_add_and_bind_deepseek_provider(tmp_path):
    tracked = tmp_path / "speech.yaml"
    tracked.write_text(yaml.safe_dump({
        "config_version": 1, "providers": {}, "roles": {}, "params": {},
    }), encoding="utf-8")
    overlay = tmp_path / "speech.local.yaml"
    overlay.write_text("config_version: 1\nproviders: {}\nroles: {}\n",
                       encoding="utf-8")
    bridge = speech_admin.SpeechAdminBridge(
        overlay, tracked_path=tracked, environ={},
        secrets_path=tmp_path / "secrets.local.yaml")

    status, body = bridge.add_provider({
        "name": "deepseek", "base_url": "https://api.deepseek.com",
        "api_key": "deepseek-speech-key",
    })
    assert status == 201, body
    assert bridge.set_role("tts", "deepseek/stella")[0] == 200
    assert bridge.set_role("asr", "deepseek/asr")[0] == 200
    assert bridge.view_roles() == {"tts": "deepseek/stella", "asr": "deepseek/asr"}


def test_builders_select_deepseek_clients(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_TEST_KEY", "key-value")
    cfg = speech_providers.SpeechConfig(
        providers={"deepseek": speech_providers.ProviderBinding(
            base_url="https://api.deepseek.com", api_key="${DEEPSEEK_TEST_KEY}")},
        roles={"tts": "deepseek/stella", "asr": "deepseek/asr"},
        params=speech_providers._default_params(),
    )

    tts = speech_providers.build_tts_client(cfg)
    asr = speech_providers.build_asr_client(cfg)
    try:
        assert isinstance(tts, speech_providers.DeepseekTtsClient)
        assert tts.voice == "stella"
        assert tts.format == "wav"  # 出厂 mp3 不支持，按文档默认用 wav
        assert isinstance(asr, speech_providers.DeepseekAsrClient)
    finally:
        if tts is not None:
            tts.close()
        if asr is not None:
            asr.close()


def test_deepseek_tts_synthesize_posts_text_and_returns_audio(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_TEST_KEY", "dsk-secret")
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, content=b"RIFF-audio",
                              headers={"content-type": "audio/wav"})

    client = speech_providers.DeepseekTtsClient(
        base_url="https://api.deepseek.com/v1", api_key="${DEEPSEEK_TEST_KEY}",
        model="tts", transport=httpx.MockTransport(handler))
    try:
        audio, fmt = client.synthesize("你好")
    finally:
        client.close()

    assert audio == b"RIFF-audio"
    assert fmt == "wav"
    assert seen["url"] == "https://api.deepseek.com/v1/tools/tts"
    assert seen["auth"] == "Bearer dsk-secret"
    assert seen["body"] == {"text": "你好", "voice_id": "stella", "format": "wav"}


def test_deepseek_tts_streams_pcm_until_finish(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_TEST_KEY", "dsk-secret")
    record = {}
    incoming = [b"\x01\x02", b"\x03\x04",
                json.dumps({"event": "finish", "code": "success", "message": ""})]
    client = speech_providers.DeepseekTtsClient(
        base_url="https://api.deepseek.com", api_key="${DEEPSEEK_TEST_KEY}",
        model="tide", ws_factory=_ws_factory(record, incoming))

    chunks = list(client.synthesize_stream("你好"))

    assert record["url"] == (
        "wss://api.deepseek.com/v1/tools/tts?voice_id=tide&format=pcm")
    assert record["headers"]["Authorization"] == "Bearer dsk-secret"
    assert [json.loads(m) for m in record["conn"].sent] == [
        {"event": "text", "text": "你好"}, {"event": "finish_text"}]
    assert chunks == [b"\x01\x02", b"\x03\x04"]
    assert client.stream_sample_rate == 24000
    assert record["conn"].closed is True


def test_deepseek_tts_stream_finish_error_reports_code_without_key(monkeypatch):
    key = "dsk-secret-value"
    monkeypatch.setenv("DEEPSEEK_TEST_KEY", key)
    record = {}
    incoming = [json.dumps({
        "event": "finish", "code": "content_filter", "message": f"bad text {key}",
    })]
    client = speech_providers.DeepseekTtsClient(
        base_url="https://api.deepseek.com", api_key="${DEEPSEEK_TEST_KEY}",
        model="stella", ws_factory=_ws_factory(record, incoming))

    with pytest.raises(speech_providers.SpeechUpstreamError) as err:
        list(client.synthesize_stream("你好"))

    assert "content_filter" in str(err.value)
    assert key not in str(err.value)
    assert record["conn"].closed is True


def test_deepseek_asr_posts_wav_and_returns_text():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["ctype"] = request.headers.get("content-type", "")
        seen["body"] = request.content
        return httpx.Response(200, json={
            "request_id": "r1", "text": "上海今天天气怎么样？", "duration_ms": 3200})

    client = speech_providers.DeepseekAsrClient(
        base_url="https://api.deepseek.com/v1", api_key="literal-key",
        model="asr", transport=httpx.MockTransport(handler))
    try:
        text = client.transcribe(b"RIFF-wav-bytes", format="wav")
    finally:
        client.close()

    assert text == "上海今天天气怎么样？"
    assert seen["url"] == "https://api.deepseek.com/v1/tools/asr"
    assert seen["auth"] == "Bearer literal-key"
    assert "multipart/form-data" in seen["ctype"]
    assert b'filename="audio.wav"' in seen["body"]
    assert b"RIFF-wav-bytes" in seen["body"]
    assert not callable(getattr(client, "transcribe_stream", None))
    assert not callable(getattr(client, "transcribe_segments", None))


def test_speech_admin_view_asr_params_merges_defaults_tracked_and_overlay(tmp_path):
    """view_asr_params 合并出厂默认、tracked 与覆盖层 params.asr，未覆盖键保留默认。"""
    tracked = tmp_path / "speech.yaml"
    tracked.write_text(yaml.safe_dump({
        "config_version": 1, "providers": {}, "roles": {},
        "params": {"asr": {"vad_threshold_db": -35, "vad_silence_ms": 1200}},
    }), encoding="utf-8")
    overlay = tmp_path / "speech.local.yaml"
    overlay.write_text(yaml.safe_dump({
        "params": {"asr": {"vad_silence_ms": 1500}},
    }), encoding="utf-8")
    bridge = speech_admin.SpeechAdminBridge(overlay, tracked_path=tracked)

    merged = bridge.view_asr_params()
    assert merged["vad_threshold_db"] == -35
    assert merged["vad_silence_ms"] == 1500
    assert merged["vad_min_speech_ms"] == 200


def test_deepseek_asr_rejects_bad_format_and_large_audio_without_network():
    calls = []
    transport = httpx.MockTransport(
        lambda request: calls.append(request) or httpx.Response(200, json={"text": "x"}))
    client = speech_providers.DeepseekAsrClient(
        base_url="https://api.deepseek.com", api_key="literal-key",
        model="asr", transport=transport)

    with pytest.raises(speech_providers.SpeechUpstreamError, match="wav"):
        client.transcribe(b"mp3-bytes", format="mp3")
    with pytest.raises(speech_providers.SpeechUpstreamError, match="8 MiB"):
        client.transcribe(b"x" * (8 * 1024 * 1024 + 1), format="wav")
    assert calls == []


def test_deepseek_asr_error_keeps_key_out_of_message():
    key = "sk-deepseek-secret-123456"

    def handler(_request):
        return httpx.Response(400, json={
            "code": "invalid_request_error", "message": f"bad key {key}"})

    client = speech_providers.DeepseekAsrClient(
        base_url="https://api.deepseek.com", api_key=key,
        model="asr", transport=httpx.MockTransport(handler))

    with pytest.raises(speech_providers.SpeechUpstreamError) as err:
        client.transcribe(b"RIFF-wav-bytes", format="wav")

    assert "HTTP 400" in str(err.value)
    assert key not in str(err.value)


def test_hot_reload_builds_deepseek_clients_with_runtime_key(monkeypatch, tmp_path):
    from src import main

    monkeypatch.setattr(main, "_LOCAL_CONFIG_DIR", tmp_path)
    secret = "runtime-deepseek-secret"
    runtime_secrets.RuntimeSecretStore(tmp_path / "secrets.local.yaml").set(
        "speech", "deepseek", secret)
    doc = {
        "providers": {"deepseek": {
            "base_url": "https://api.deepseek.com",
            "api_key_ref": "runtime:speech/deepseek",
        }},
        "roles": {"tts": "deepseek/stella", "asr": "deepseek/asr"},
        "params": {"tts": {"format": "wav"}},
    }
    registry = speech_admin.default_registry()

    tts = main._sa_build_role_client("tts", doc, registry)
    asr = main._sa_build_role_client("asr", doc, registry)
    try:
        assert isinstance(tts, speech_providers.DeepseekTtsClient)
        assert tts.api_key == secret
        assert isinstance(asr, speech_providers.DeepseekAsrClient)
        assert asr.api_key == secret
    finally:
        tts.close()
        asr.close()
