"""语音管理写面、热重载与试听使用统一运行时密钥存储。"""

from __future__ import annotations

import errno
from pathlib import Path

import pytest
import yaml

from src.common import runtime_secrets
from src.speech import admin as speech_admin
from src.speech import providers as speech_providers


class FakeTtsClient:
    init_kwargs: dict = {}

    def __init__(self, **kwargs):
        type(self).init_kwargs = kwargs

    def synthesize(self, _text):
        return b"audio", "mp3"


class FakeAsrClient:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


def _bridge(tmp_path: Path, *, providers: dict | None = None,
            roles: dict | None = None, reload_hook=None,
            registry: dict | None = None) -> speech_admin.SpeechAdminBridge:
    tracked = tmp_path / "speech.yaml"
    tracked.write_text(yaml.safe_dump({
        "config_version": 1,
        "providers": providers or {},
        "roles": roles or {},
        "params": {"tts": {"voice": "default"}},
    }), encoding="utf-8")
    overlay = tmp_path / "speech.local.yaml"
    overlay.write_text(
        "config_version: 1\nproviders: {}\nroles: {}\nparams: {}\n",
        encoding="utf-8")
    return speech_admin.SpeechAdminBridge(
        overlay, tracked_path=tracked,
        registry=registry or {"dashscope": {"tts": FakeTtsClient, "asr": FakeAsrClient}},
        environ={}, reload_hook=reload_hook,
    )


def test_speech_add_update_delete_use_the_runtime_secret_store(tmp_path):
    bridge = _bridge(tmp_path)

    status, body = bridge.add_provider({
        "name": "dashscope", "base_url": "https://speech.test/v1",
        "api_key": "new-speech-secret",
    })
    assert status == 201, body
    assert body["api_key_ref"] == "runtime:speech/dashscope"
    doc = yaml.safe_load((tmp_path / "speech.local.yaml").read_text(encoding="utf-8"))
    assert doc["providers"]["dashscope"]["api_key_ref"] == "runtime:speech/dashscope"
    assert "new-speech-secret" not in (tmp_path / "speech.local.yaml").read_text(encoding="utf-8")

    status, _ = bridge.update_provider("dashscope", {"api_key": "replacement-speech"})
    assert status == 200
    store = runtime_secrets.RuntimeSecretStore(tmp_path / "secrets.local.yaml")
    assert store.get("runtime:speech/dashscope") == "replacement-speech"
    assert bridge._environ == {}

    status, _ = bridge.set_role("tts", "dashscope/model")
    assert status == 200
    status, body = bridge.delete_provider("dashscope")
    assert status == 409  # 角色守卫仍生效


def test_speech_delete_unreferenced_removes_runtime_key(tmp_path):
    bridge = _bridge(tmp_path)
    status, _ = bridge.add_provider({
        "name": "dashscope", "base_url": "https://speech.test/v1",
        "api_key": "speech-secret",
    })
    assert status == 201

    status, _ = bridge.delete_provider("dashscope")

    assert status == 200
    store = runtime_secrets.RuntimeSecretStore(tmp_path / "secrets.local.yaml")
    assert store.get("runtime:speech/dashscope") is None


def test_role_and_param_writes_do_not_touch_secrets(monkeypatch, tmp_path):
    bridge = _bridge(tmp_path, providers={"dashscope": {
        "base_url": "https://speech.test/v1", "api_key_ref": "runtime:speech/dashscope",
    }})

    def unexpected(*_args, **_kwargs):
        raise AssertionError("普通配置写面不得读取或写入密钥")

    monkeypatch.setattr(bridge._secrets, "get", unexpected)
    monkeypatch.setattr(bridge._secrets, "set", unexpected)
    status, _ = bridge.set_role("tts", "dashscope/model")
    assert status == 200
    status, _ = bridge.set_params({"voice": "new-voice"})
    assert status == 200


def test_tts_preview_uses_runtime_key_and_hot_reload_document(monkeypatch, tmp_path):
    secret = "speech-preview-secret"
    runtime_secrets.RuntimeSecretStore(tmp_path / "secrets.local.yaml").set(
        "speech", "dashscope", secret)
    bridge = _bridge(tmp_path, providers={"dashscope": {
        "base_url": "https://speech.test/v1",
        "api_key_ref": "runtime:speech/dashscope",
    }}, roles={"tts": "dashscope/model"})

    import asyncio

    status, payload = asyncio.run(bridge.test_tts("你好"))

    assert status == 200
    assert payload == b"audio"
    assert FakeTtsClient.init_kwargs["api_key"] == secret

    from src import main
    monkeypatch.setattr(main, "_LOCAL_CONFIG_DIR", tmp_path)
    doc = bridge.merged_document()
    client = main._sa_build_role_client(
        "tts", doc, {"dashscope": {"tts": FakeTtsClient, "asr": FakeAsrClient}})
    assert FakeTtsClient.init_kwargs["api_key"] == secret


def test_env_reference_stays_valid_until_a_new_key_is_submitted(tmp_path):
    bridge = _bridge(tmp_path, providers={"dashscope": {
        "base_url": "https://speech.test/v1",
        "api_key": "${DASHSCOPE_API_KEY}",
    }})
    bridge._environ["DASHSCOPE_API_KEY"] = "old-speech"

    status, _ = bridge.update_provider(
        "dashscope", {"base_url": "https://speech-new.test/v1"})
    assert status == 200
    doc = yaml.safe_load((tmp_path / "speech.local.yaml").read_text(encoding="utf-8"))
    assert doc["providers"]["dashscope"]["api_key"] == "${DASHSCOPE_API_KEY}"

    status, _ = bridge.update_provider("dashscope", {"api_key": "new-key"})
    assert status == 200
    doc = yaml.safe_load((tmp_path / "speech.local.yaml").read_text(encoding="utf-8"))
    assert "api_key" not in doc["providers"]["dashscope"]
    assert doc["providers"]["dashscope"]["api_key_ref"] == "runtime:speech/dashscope"
    assert bridge._environ["DASHSCOPE_API_KEY"] == "old-speech"


def test_speech_restart_loader_reads_runtime_ref(monkeypatch, tmp_path):
    config_dir = tmp_path / "speech-config"
    config_dir.mkdir()
    secret = "speech-restart-secret"
    runtime_secrets.RuntimeSecretStore(config_dir / "secrets.local.yaml").set(
        "speech", "dashscope", secret)
    path = config_dir / "speech.yaml"
    path.write_text(yaml.safe_dump({
        "config_version": 1,
        "providers": {"dashscope": {
            "base_url": "https://speech.test/v1",
            "api_key_ref": "runtime:speech/dashscope",
        }},
        "roles": {"tts": "dashscope/model"},
    }), encoding="utf-8")
    monkeypatch.setattr(speech_providers._paths, "local_config_dir", lambda: config_dir)

    config = speech_providers.load_speech_config(path)
    binding = config.providers["dashscope"]
    key = speech_providers._require_env_key(binding.api_key, "dashscope/model")

    assert key == secret


def test_deleting_an_env_referenced_provider_leaves_the_env_value(tmp_path):
    bridge = _bridge(tmp_path, providers={"dashscope": {
        "base_url": "https://speech.test/v1",
        "api_key": "${DASHSCOPE_API_KEY}",
    }})
    bridge._environ["DASHSCOPE_API_KEY"] = "admin-managed"

    status, _ = bridge.delete_provider("dashscope")

    assert status == 200
    assert bridge._environ["DASHSCOPE_API_KEY"] == "admin-managed"


def test_secret_write_failure_returns_safe_config_error(monkeypatch, tmp_path):
    bridge = _bridge(tmp_path)
    secret = "speech-write-failure-secret"

    def denied(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(bridge._secrets, "set", denied)
    status, body = bridge.add_provider({
        "name": "dashscope", "base_url": "https://speech.test/v1",
        "api_key": secret,
    })

    assert status == 503
    assert body["code"] == "config_write_failed"
    assert "secrets.local.yaml" in body["error"]
    assert secret not in str(body)
    assert str(tmp_path) not in body["error"]


def test_view_never_echoes_invalid_secret_shaped_ref(tmp_path):
    secret = "plaintext-speech-ref-must-not-return"
    bridge = _bridge(tmp_path, providers={"dashscope": {
        "base_url": "https://speech.test/v1", "api_key_ref": secret,
    }})

    rows = bridge.view_providers()

    assert rows[0]["api_key_ref"] is None
    assert secret not in str(rows)


def test_corrupt_store_write_returns_safe_503_and_delete_partial_note(tmp_path):
    registry = {"dashscope": {"tts": FakeTtsClient},
                "second": {"tts": FakeTtsClient}}
    bridge = _bridge(tmp_path, registry=registry, providers={"dashscope": {
        "base_url": "https://speech.test/v1",
        "api_key_ref": "runtime:speech/dashscope",
    }})
    (tmp_path / "secrets.local.yaml").write_text("speech: [broken\n", encoding="utf-8")

    status, body = bridge.add_provider({
        "name": "second", "base_url": "https://second.test/v1",
        "api_key": "new-secret",
    })
    assert status == 503 and body["code"] == "config_write_failed"
    assert "new-secret" not in str(body)

    status, body = bridge.update_provider("dashscope", {"api_key": "updated-secret"})
    assert status == 503 and body["code"] == "config_write_failed"
    assert "updated-secret" not in str(body)

    status, body = bridge.delete_provider("dashscope")
    assert status == 503 and body["code"] == "config_write_failed"
    assert "部分生效" in body["error"]


def test_hot_reload_rejects_dual_refs_and_normalizes_whitespace(monkeypatch, tmp_path):
    from src import main

    monkeypatch.setattr(main, "_LOCAL_CONFIG_DIR", tmp_path)
    store = runtime_secrets.RuntimeSecretStore(tmp_path / "secrets.local.yaml")
    store.set("speech", "dashscope", "normalized-speech-secret")
    registry = {"dashscope": {"tts": FakeTtsClient, "asr": FakeAsrClient}}
    doc = {
        "providers": {"dashscope": {
            "base_url": "https://speech.test/v1",
            "api_key": "${DASHSCOPE_API_KEY}",
            "api_key_ref": "runtime:speech/dashscope",
        }},
        "roles": {"tts": "dashscope/model"},
        "params": {"tts": {}},
    }
    with pytest.raises(speech_providers.SpeechConfigError, match="互斥"):
        main._sa_build_role_client("tts", doc, registry)

    doc["providers"]["dashscope"] = {
        "base_url": "https://speech.test/v1",
        "api_key_ref": "  runtime:speech/dashscope  ",
    }
    main._sa_build_role_client("tts", doc, registry)
    assert FakeTtsClient.init_kwargs["api_key"] == "normalized-speech-secret"


def test_url_only_update_rejects_dual_refs_before_write(tmp_path):
    bridge = _bridge(tmp_path, providers={"dashscope": {
        "base_url": "https://speech.test/v1",
        "api_key": "${ADMIN_KEY}", "api_key_ref": "runtime:speech/dashscope",
    }})
    before = (tmp_path / "speech.local.yaml").read_text(encoding="utf-8")

    status, body = bridge.update_provider(
        "dashscope", {"base_url": "https://speech-new.test/v1"})

    assert status == 400
    assert body["code"] == "invalid_key_reference"
    assert (tmp_path / "speech.local.yaml").read_text(encoding="utf-8") == before


def test_provider_with_an_invalid_name_update_and_delete_are_controlled(tmp_path):
    registry = {"dashscope": {"tts": FakeTtsClient, "asr": FakeAsrClient},
                "BadName": {"tts": FakeTtsClient, "asr": FakeAsrClient}}
    bridge = _bridge(tmp_path, registry=registry, providers={"BadName": {
        "base_url": "https://speech.test/v1", "api_key": "plain-key",
    }})

    status, body = bridge.update_provider("BadName", {"api_key": "new-key"})
    assert status == 400 and body["code"] == "invalid_key_reference"
    assert "new-key" not in str(body)

    status, _ = bridge.delete_provider("BadName")
    assert status == 200

    case_dir = tmp_path / "invalid-ref"
    case_dir.mkdir()
    bridge = _bridge(case_dir, registry=registry, providers={"BadName": {
        "base_url": "https://speech.test/v1",
        "api_key_ref": "runtime:speech/BadName",
    }})
    status, body = bridge.delete_provider("BadName")
    assert status == 400 and body["code"] == "invalid_key_reference"
    assert "部分生效" in body["error"]


def test_add_and_update_overlay_failure_both_report_partial(monkeypatch, tmp_path):
    registry = {"dashscope": {"tts": FakeTtsClient},
                "second": {"tts": FakeTtsClient}}

    def denied(*_args, **_kwargs):
        raise OSError(errno.EACCES, "Permission denied")

    for name, payload, existing in (
        ("second", {"name": "second", "base_url": "https://second.test/v1",
                    "api_key": "add-partial-secret"}, False),
        ("dashscope", {"api_key": "update-partial-secret"}, True),
    ):
        case_dir = tmp_path / name
        case_dir.mkdir()
        providers = {"dashscope": {
            "base_url": "https://speech.test/v1", "api_key": "old",
        }} if existing else {}
        bridge = _bridge(case_dir, registry=registry, providers=providers)
        monkeypatch.setattr(bridge, "_write_overlay_provider", denied)
        status, body = (bridge.update_provider(name, payload) if existing
                        else bridge.add_provider(payload))
        assert status == 503, body
        assert "部分生效" in body["error"]
        expected = payload["api_key"]
        assert runtime_secrets.RuntimeSecretStore(
            case_dir / "secrets.local.yaml").get(f"runtime:speech/{name}") == expected


def test_hot_reload_blank_ref_falls_back_to_admin_env(monkeypatch, tmp_path):
    from src import main

    monkeypatch.setattr(main, "_LOCAL_CONFIG_DIR", tmp_path)
    registry = {"dashscope": {"tts": FakeTtsClient}}
    doc = {
        "providers": {"dashscope": {
            "base_url": "https://speech.test/v1",
            "api_key": "${DASHSCOPE_API_KEY}",
            "api_key_ref": "   ",
        }},
        "roles": {"tts": "dashscope/model"}, "params": {"tts": {}},
    }
    monkeypatch.setenv("DASHSCOPE_API_KEY", "admin-env-secret")

    main._sa_build_role_client("tts", doc, registry)

    assert FakeTtsClient.init_kwargs["api_key"] == "admin-env-secret"


def test_missing_runtime_key_preview_is_safe(tmp_path):
    bridge = _bridge(tmp_path, providers={"dashscope": {
        "base_url": "https://speech.test/v1",
        "api_key_ref": "runtime:speech/dashscope",
    }}, roles={"tts": "dashscope/model"})

    import asyncio

    status, body = asyncio.run(bridge.test_tts("你好"))

    assert status == 502
    assert "runtime:speech/dashscope" in body["error"]
    assert "secret" not in body["error"].lower()


# ------------------------------------------------- ASR 识别测试与未装配细分原因


class _PreviewAsrClient:
    mode = "ok"
    instances: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False
        type(self).instances.append(self)

    def close(self):
        self.closed = True

    def transcribe(self, _audio, *, format):
        mode = type(self).mode
        if mode == "auth":
            raise speech_providers.SpeechUpstreamError(
                "ASR 转写", "401 Authentication Fails", status=401)
        if mode == "format":
            raise speech_providers.SpeechUpstreamError(
                "ASR 转写", "音频格式 mp3 不支持（DeepSeek 语音识别只支持 wav 或 ogg/opus）")
        if mode == "empty":
            return ""
        return "今天天气不错"


def _asr_bridge(tmp_path: Path, *, roles: dict | None = None, env_key: str | None = "ds-key") -> speech_admin.SpeechAdminBridge:
    _PreviewAsrClient.mode = "ok"
    _PreviewAsrClient.instances = []
    tmp_path.mkdir(parents=True, exist_ok=True)
    bridge = _bridge(
        tmp_path,
        providers={"dashscope": {"base_url": "https://speech.test/v1", "api_key": "${DS_TEST_KEY}"}},
        roles={"asr": "dashscope/paraformer"} if roles is None else roles,
        registry={"dashscope": {"tts": FakeTtsClient, "asr": _PreviewAsrClient}},
    )
    bridge._environ.clear()
    if env_key is not None:
        bridge._environ["DS_TEST_KEY"] = env_key
    return bridge


def test_asr_preview_bridge_success_empty_and_failures_never_touch_disk(tmp_path):
    """保护：设置页点「识别测试」能直接看出通不通、认出了什么，且不写聊天记录/配置、不触发热载。"""
    import asyncio

    reloaded = []
    bridge = _asr_bridge(tmp_path)
    bridge._reload_hook = lambda: reloaded.append(True)
    overlay_before = (tmp_path / "speech.local.yaml").read_text(encoding="utf-8")

    status, body = asyncio.run(bridge.test_asr(b"RIFFfake", "wav"))
    assert status == 200 and body == {"text": "今天天气不错", "empty": False}
    assert _PreviewAsrClient.instances[0].kwargs["api_key"] == "ds-key"
    assert _PreviewAsrClient.instances[0].closed is True, "测试客户端用完必须关闭底层连接"

    _PreviewAsrClient.mode = "empty"
    status, body = asyncio.run(bridge.test_asr(b"RIFFfake", "wav"))
    assert status == 200 and body["empty"] is True and body["text"] == ""

    _PreviewAsrClient.mode = "auth"
    status, body = asyncio.run(bridge.test_asr(b"RIFFfake", "wav"))
    assert status == 502 and body["code"] == "asr_auth_failed"
    assert "ds-key" not in str(body), "错误报文绝不能带出真实 API Key"

    _PreviewAsrClient.mode = "format"
    status, body = asyncio.run(bridge.test_asr(b"ID3fake", "mp3"))
    assert status == 502 and body["code"] == "asr_rejected" and "不支持" in body["error"]

    status, body = asyncio.run(bridge.test_asr(b"bad", "exe"))
    assert status == 400 and body["code"] == "unsupported_media"

    assert (tmp_path / "speech.local.yaml").read_text(encoding="utf-8") == overlay_before
    assert reloaded == [], "识别测试不应触发热重载或改写配置"


def test_asr_preview_bridge_missing_binding_and_key_are_told_apart(tmp_path):
    import asyncio

    unbound = _asr_bridge(tmp_path / "unbound", roles={})
    status, body = asyncio.run(unbound.test_asr(b"RIFF", "wav"))
    assert status == 503 and body["code"] == "asr_not_configured"

    no_key = _asr_bridge(tmp_path / "nokey", env_key=None)
    status, body = asyncio.run(no_key.test_asr(b"RIFF", "wav"))
    assert status == 503 and body["code"] == "asr_key_missing"


def test_asr_test_http_endpoint_uses_unified_envelope(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.adapters.web.errors import install_error_handlers
    from src.adapters.web.routers import model_config as model_config_router

    bridge = _asr_bridge(tmp_path)
    app = FastAPI()
    install_error_handlers(app)
    model_config_router.register(app, type("W", (), {"_speech_admin": bridge})())
    client = TestClient(app)

    ok = client.post("/config/speech/asr/test", files={"file": ("a.wav", b"RIFF", "audio/wav")})
    assert ok.status_code == 200 and ok.json()["text"] == "今天天气不错"

    _PreviewAsrClient.mode = "auth"
    bad = client.post("/config/speech/asr/test", files={"file": ("a.wav", b"RIFF", "audio/wav")})
    assert bad.status_code == 502, f"上游 401 必须映射为对客户端友好的 502，实得 {bad.status_code}"
    body = bad.json()
    assert body["error"] == "asr_auth_failed", f"统一错误码应在 error 字段，实得 {body}"
    assert "401" in body["detail"] or "Authentication" in body["detail"]
    assert "ds-key" not in str(body)


def test_unavailable_cause_and_reload_hook_publish_precise_reason(tmp_path, monkeypatch):
    """保护：服务端启动和热改配置后，界面上看到的「密钥没设 / 渠道配错 / 没绑定」与服务端真实状态一致。"""
    from types import SimpleNamespace

    from src import main

    monkeypatch.setattr(main, "_LOCAL_CONFIG_DIR", tmp_path)
    doc_unbound = {"roles": {}, "providers": {}}
    assert main._speech_unavailable_cause("asr", doc_unbound) == (None, "")

    doc_no_key = {
        "roles": {"asr": "dashscope/paraformer"},
        "providers": {"dashscope": {"base_url": "https://dashscope.test/api/v1",
                                    "api_key": "${SYNTHETIC_UNSET_DASHSCOPE_KEY}"}},
    }
    code_no_key, msg_no_key = main._speech_unavailable_cause("asr", doc_no_key)
    assert code_no_key == "asr_key_missing", f"密钥环境变量未设应识别为 asr_key_missing，实得 {code_no_key}"
    assert "SYNTHETIC_UNSET_DASHSCOPE_KEY" in msg_no_key or "密钥" in msg_no_key

    doc_bad_provider = {
        "roles": {"tts": "ghost/cosyvoice"},
        "providers": {},
    }
    code_bad, _ = main._speech_unavailable_cause("tts", doc_bad_provider)
    assert code_bad == "tts_not_ready"

    # 模拟热载时密钥缺失 → web._asr_client 换为 None 且原因属性同步写入
    fake_web = SimpleNamespace(_asr_client=object(), _tts_client=object())
    monkeypatch.setattr(main, "_sa_build_role_client",
                       lambda role, doc, registry: (_ for _ in ()).throw(
                           speech_providers.SpeechConfigError("缺少环境变量 SYNTHETIC_UNSET_DASHSCOPE_KEY")))
    monkeypatch.setattr(main, "_sa_swap_speech_params", lambda web, doc: None)

    class _Bridge:
        def merged_document(self):
            return doc_no_key

    cells = {"bridge": _Bridge(), "web": fake_web}
    main._sa_reload_hook(cells)()

    assert fake_web._asr_client is None
    assert fake_web._asr_unavailable_code == "asr_key_missing", (
        f"热载后 _asr_unavailable_code 未同步更新，实得 {fake_web._asr_unavailable_code!r}"
    )


def test_speech_hot_reload_keeps_asr_params_and_applies_edits(monkeypatch, tmp_path):
    """在设置页保存语音参数触发热更新后，配置里的 ASR 参数不被重置，手改 ASR 参数后保存也无需重启即生效。"""
    from types import SimpleNamespace

    from src import main

    monkeypatch.setattr(main, "_LOCAL_CONFIG_DIR", tmp_path)
    tracked = tmp_path / "speech.yaml"
    tracked.write_text(yaml.safe_dump({
        "config_version": 1,
        "providers": {"dashscope": {
            "base_url": "https://dashscope.test/api/v1",
            "api_key": "speech-test-key",
        }},
        "roles": {"tts": "dashscope/cosyvoice-v2", "asr": "dashscope/paraformer-v2"},
        "params": {
            "tts": {"voice": "longxiaochun"},
            "asr": {"stream": False, "min_audio_ms": 300,
                    "vad": "provider", "vad_silence_ms": 1600},
        },
    }), encoding="utf-8")
    overlay = tmp_path / "speech.local.yaml"
    overlay.write_text(yaml.safe_dump({
        "config_version": 1, "providers": {}, "roles": {},
        "params": {"asr": {"vad_silence_ms": 1500}},
    }), encoding="utf-8")
    web = SimpleNamespace(_tts_client=None, _asr_client=None, _speech_params=None,
                          _asr_params=speech_providers.AsrParams())
    cells = {"web": web, "bridge": None}
    bridge = speech_admin.SpeechAdminBridge(
        overlay, tracked_path=tracked,
        reload_hook=main._sa_reload_hook(cells), environ={},
        secrets_path=tmp_path / "secrets.local.yaml",
    )
    cells["bridge"] = bridge

    try:
        # 用户在桌面设置里改 TTS 音色保存 → 触发语音热重载
        status, body = bridge.set_params({"voice": "longwan"})
        assert status == 200, f"保存 TTS 参数失败：{body}"

        assert web._asr_params.stream is False, f"热载后 asr.stream 被改：{web._asr_params}"
        assert web._asr_params.min_audio_ms == 300, f"热载后 min_audio_ms 丢失：{web._asr_params}"
        assert web._asr_params.vad == "provider", f"热载后 asr.vad 被改：{web._asr_params}"
        assert web._asr_params.vad_silence_ms == 1500, (
            f"覆盖层 vad_silence_ms=1500 未保留（实得 {web._asr_params.vad_silence_ms}，{web._asr_params}）"
        )
        assert web._asr_params.vad_min_speech_ms == 200  # 未覆盖键仍为出厂默认
        assert web._asr_client.vad == "provider", f"重建 ASR 客户端 vad 被重置：{web._asr_client.vad}"
        assert web._asr_client.vad_silence_ms == 1500

        # 手改覆盖层 params.asr 后再在设置页保存一次 → 热载即生效
        overlay.write_text(yaml.safe_dump({
            "config_version": 1, "providers": {}, "roles": {},
            "params": {"asr": {"vad_silence_ms": 1500, "min_audio_ms": 350}},
        }), encoding="utf-8")
        status, body = bridge.set_params({"voice": "longxiaochun"})
        assert status == 200, f"第二次保存 TTS 参数失败：{body}"
        assert web._asr_params.min_audio_ms == 350, (
            f"手改 min_audio_ms=350 热载后未生效：{web._asr_params}"
        )
        assert web._asr_client.vad_silence_ms == 1500
    finally:
        for client in (web._tts_client, web._asr_client):
            close = getattr(client, "close", None)
            if callable(close):
                close()
