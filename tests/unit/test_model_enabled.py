"""渠道/模型启停（enabled）的装载、状态体检与运行时口径回归。

全部使用 tmp_path 合成配置，不发网络、不读真实 data/ 与真实 configs/。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

from src.common import config_lifecycle
from src.common import runtime_secrets
from src.llm import providers as llm_providers
from src.llm import setup as setup_unit
from src.llm.errors import ModelDisabledError
from src.retrieval import Reranker, RetrievalConfig


def _write(tmp_path, doc: dict, name: str = "models.yaml") -> str:
    path = tmp_path / name
    path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")
    return str(path)


def _env(tmp_path) -> dict:
    return {
        "ASSISTANT_LOCAL_CONFIG_DIR": str(tmp_path / "configs"),
        "ASSISTANT_DATA_DIR": str(tmp_path / "data"),
    }


def _base_doc(**overrides) -> dict:
    doc = {
        "config_version": 1,
        "providers": {
            "alpha": {
                "base_url": "http://127.0.0.1:19000/v1",
                "api_key": "local-noop",
            },
            "beta": {
                "base_url": "http://127.0.0.1:19001/v1",
                "api_key": "local-noop",
            },
        },
        "roles": {
            "chat": "alpha/chat-model",
            "soul_refine": "alpha/chat-model",
            "embedding": "beta/embed-model",
            "vision": "beta/vision-model",
        },
        "model_library": {
            "alpha/chat-model": {"category": "文本"},
            "beta/embed-model": {"category": "向量"},
            "beta/vision-model": {"category": "视觉"},
        },
    }
    doc.update(overrides)
    return doc


# ------------------------------------------------------------------ 装载器


def test_provider_and_model_enabled_default_true(tmp_path):
    path = _write(tmp_path, _base_doc())

    config = llm_providers.load_chat_config(path, role="chat")

    assert (config.provider, config.model) == ("alpha", "chat-model")
    assert llm_providers.disabled_binding_reason(
        _base_doc(), "alpha", "chat-model") is None


def test_disabled_provider_raises_model_disabled_without_fallback(tmp_path):
    doc = _base_doc()
    doc["providers"]["alpha"]["enabled"] = False
    path = _write(tmp_path, doc)

    with pytest.raises(ModelDisabledError) as info:
        llm_providers.load_chat_config(path, role="chat")

    assert info.value.role == "chat"
    assert info.value.provider == "alpha"
    assert info.value.model == "chat-model"
    assert info.value.reason == "渠道 alpha 已停用"
    assert "已停用" in str(info.value)
    # 显式绑定停用渠道的角色不回退到其他角色/渠道
    with pytest.raises(ModelDisabledError):
        llm_providers.load_role_config(path, role="soul_refine")
    # guard 装载同口径：不会改用其他模型
    doc["roles"]["injection_guard"] = "alpha/chat-model"
    guard_path = _write(tmp_path, doc, "models-guard.yaml")
    with pytest.raises(ModelDisabledError):
        llm_providers.load_guard_config(guard_path)


def test_disabled_model_in_library_raises_but_other_model_in_same_channel_works(tmp_path):
    doc = _base_doc()
    doc["model_library"]["alpha/chat-model"]["enabled"] = False
    path = _write(tmp_path, doc)

    with pytest.raises(ModelDisabledError) as info:
        llm_providers.load_chat_config(path, role="chat")

    assert info.value.reason == "模型 alpha/chat-model 已停用"
    # 模型级停用不波及同渠道其他模型
    doc["roles"]["chat"] = "alpha/other-model"
    assert llm_providers.load_chat_config(
        _write(tmp_path, doc, "models-other.yaml"), role="chat").model == "other-model"


def test_disabled_provider_takes_precedence_over_disabled_model(tmp_path):
    doc = _base_doc()
    doc["providers"]["alpha"]["enabled"] = False
    doc["model_library"]["alpha/chat-model"]["enabled"] = False
    path = _write(tmp_path, doc)

    with pytest.raises(ModelDisabledError) as info:
        llm_providers.load_chat_config(path, role="chat")

    assert info.value.reason == "渠道 alpha 已停用"


def test_explicit_enabled_true_is_accepted(tmp_path):
    doc = _base_doc()
    doc["providers"]["alpha"]["enabled"] = True
    doc["model_library"]["alpha/chat-model"]["enabled"] = True
    path = _write(tmp_path, doc)

    assert llm_providers.load_chat_config(path, role="chat").model == "chat-model"


@pytest.mark.parametrize("bad", ["false", 0, 1, None, [], {}])
def test_non_boolean_provider_enabled_is_rejected_not_coerced(tmp_path, bad):
    doc = _base_doc()
    doc["providers"]["alpha"]["enabled"] = bad
    path = _write(tmp_path, doc)

    with pytest.raises(RuntimeError) as info:
        llm_providers.load_chat_config(path, role="chat")

    assert not isinstance(info.value, ModelDisabledError)
    assert "providers.alpha.enabled" in str(info.value)
    assert "布尔" in str(info.value)


@pytest.mark.parametrize("bad", ["false", 0, 1, None])
def test_non_boolean_model_library_enabled_is_rejected_not_coerced(tmp_path, bad):
    doc = _base_doc()
    doc["model_library"]["alpha/chat-model"]["enabled"] = bad
    path = _write(tmp_path, doc)

    with pytest.raises(RuntimeError) as info:
        llm_providers.load_chat_config(path, role="chat")

    assert "model_library[alpha/chat-model].enabled" in str(info.value)
    assert "布尔" in str(info.value)


def test_model_library_section_must_be_mapping(tmp_path):
    doc = _base_doc(model_library=["bad"])
    path = _write(tmp_path, doc)

    with pytest.raises(RuntimeError) as info:
        llm_providers.load_chat_config(path, role="chat")

    assert "model_library" in str(info.value)


def test_overlay_enabled_false_overrides_tracked_default(tmp_path, monkeypatch):
    configs = tmp_path / "configs"
    configs.mkdir()
    tracked = configs / "models.yaml"
    tracked.write_text(yaml.safe_dump(_base_doc(), allow_unicode=True), encoding="utf-8")
    local = configs / "models.local.yaml"
    local.write_text(yaml.safe_dump({
        "config_version": 1,
        "providers": {
            "alpha": {
                "base_url": "http://127.0.0.1:19000/v1",
                "api_key": "local-noop",
                "enabled": False,
            },
        },
    }, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(llm_providers, "_DEFAULT_CONFIG_PATH", tracked)
    monkeypatch.setenv("ASSISTANT_LOCAL_CONFIG_DIR", str(configs))

    with pytest.raises(ModelDisabledError) as info:
        llm_providers.load_chat_config()

    assert info.value.reason == "渠道 alpha 已停用"


# --------------------------------------------------------------- setup-status


def test_setup_status_reports_disabled_provider_as_disabled_state(tmp_path):
    doc = _base_doc()
    doc["providers"]["alpha"]["enabled"] = False
    path = _write(tmp_path, doc)

    status = setup_unit.build_setup_status(path=path, environ=_env(tmp_path))

    assert status["ready"] is False
    assert status["required_missing"] == ["chat"]
    chat = next(item for item in status["items"] if item["role"] == "chat")
    assert chat["state"] == "disabled"
    assert chat["code"] == "provider_disabled"
    assert "alpha" in chat["reason"] and "停用" in chat["reason"]
    assert chat["provider"] == "alpha" and chat["model"] == "chat-model"
    assert chat["fix"]
    # 其他未停用渠道的用途照常就绪
    embedding = next(item for item in status["items"] if item["role"] == "embedding")
    assert embedding["state"] == "ready"


def test_setup_status_reports_disabled_model_and_optional_roles(tmp_path):
    doc = _base_doc()
    doc["model_library"]["beta/embed-model"]["enabled"] = False
    doc["model_library"]["beta/vision-model"]["enabled"] = False
    path = _write(tmp_path, doc)

    status = setup_unit.build_setup_status(path=path, environ=_env(tmp_path))

    assert status["ready"] is False
    assert status["required_missing"] == ["embedding"]
    embedding = next(item for item in status["items"] if item["role"] == "embedding")
    assert embedding["state"] == "disabled"
    assert embedding["code"] == "model_disabled"
    assert "beta/embed-model" in embedding["reason"]
    vision = next(item for item in status["items"] if item["role"] == "vision")
    assert vision["optional"] is True
    assert vision["state"] == "disabled"
    assert vision["code"] == "model_disabled"
    assert vision in status["missing"]
    chat = next(item for item in status["items"] if item["role"] == "chat")
    assert chat["state"] == "ready"


def test_setup_status_disabled_reason_wins_over_missing_key(tmp_path):
    doc = _base_doc()
    doc["providers"]["alpha"]["api_key"] = "${MISSING_ALPHA_KEY}"
    doc["providers"]["alpha"]["enabled"] = False
    path = _write(tmp_path, doc)

    status = setup_unit.build_setup_status(path=path, environ=_env(tmp_path))

    chat = next(item for item in status["items"] if item["role"] == "chat")
    assert chat["code"] == "provider_disabled"
    assert "停用" in chat["reason"]
    assert "MISSING_ALPHA_KEY" not in chat["reason"]


def test_setup_status_reports_invalid_enabled_as_config_invalid(tmp_path):
    doc = _base_doc()
    doc["providers"]["alpha"]["enabled"] = "false"
    doc["model_library"]["beta/embed-model"]["enabled"] = "no"
    path = _write(tmp_path, doc)

    status = setup_unit.build_setup_status(path=path, environ=_env(tmp_path))

    chat = next(item for item in status["items"] if item["role"] == "chat")
    embedding = next(item for item in status["items"] if item["role"] == "embedding")
    assert chat["code"] == "config_invalid" and "enabled" in chat["reason"]
    assert embedding["code"] == "config_invalid" and "enabled" in embedding["reason"]


def test_setup_status_reports_non_mapping_model_library(tmp_path):
    doc = _base_doc(model_library=["bad"])
    path = _write(tmp_path, doc)

    status = setup_unit.build_setup_status(path=path, environ=_env(tmp_path))

    assert status["ready"] is False
    assert all(item["code"] == "config_invalid" for item in status["items"])
    assert all("model_library" in item["reason"] for item in status["items"])


# ------------------------------------------------------------ config_lifecycle


def _semantic_problems(tmp_path, doc: dict) -> list[str]:
    store = runtime_secrets.RuntimeSecretStore(tmp_path / "secrets.local.yaml")
    return config_lifecycle.semantic_problems(
        "models", doc, env_names=set(["OPENAI_API_KEY"]), secret_store=store)


def test_config_check_accepts_valid_enabled_flags(tmp_path):
    doc = _base_doc()
    doc["providers"]["alpha"]["enabled"] = True
    doc["model_library"]["alpha/unused-model"] = {"category": "文本", "enabled": False}

    assert _semantic_problems(tmp_path, doc) == []


def test_config_check_reports_invalid_enabled_and_library_shape(tmp_path):
    doc = _base_doc()
    doc["providers"]["alpha"]["enabled"] = "false"
    doc["model_library"]["alpha/chat-model"]["enabled"] = "no"
    problems = _semantic_problems(tmp_path, doc)
    assert any("providers.alpha.enabled" in p and "布尔" in p for p in problems)
    assert any("model_library[alpha/chat-model].enabled" in p for p in problems)

    bad_section = _base_doc(model_library=["bad"])
    assert any("model_library" in p for p in _semantic_problems(tmp_path, bad_section))


def test_config_check_reports_disabled_bindings_without_env_noise(tmp_path):
    doc = _base_doc()
    doc["providers"]["alpha"]["enabled"] = False
    doc["providers"]["alpha"]["api_key"] = "${MISSING_ALPHA_KEY}"
    doc["model_library"]["beta/embed-model"]["enabled"] = False

    problems = _semantic_problems(tmp_path, doc)

    assert any("roles.chat 绑定的渠道 alpha 已停用" in p for p in problems)
    assert any("roles.soul_refine 绑定的渠道 alpha 已停用" in p for p in problems)
    assert any("roles.embedding 绑定的模型 beta/embed-model 已停用" in p for p in problems)
    assert not any("MISSING_ALPHA_KEY" in p for p in problems)
    # 未停用的 vision 照常通过
    assert not any("roles.vision" in p for p in problems)


# --------------------------------------------------------------- 装配根运行时


def _main_doc() -> dict:
    return {
        "providers": {
            "alpha": {"base_url": "http://127.0.0.1:19000/v1", "api_key": "local-noop"},
            "beta": {"base_url": "http://127.0.0.1:19001/v1", "api_key": "local-noop"},
        },
        "roles": {
            "chat": "alpha/chat-model",
            "task_runner": "alpha/chat-model",
            "injection_guard": "alpha/chat-model",
            "rerank": "alpha/rerank-model",
            "vision": "beta/vision-model",
            "embedding": "beta/embed-model",
        },
        "model_library": {
            "alpha/chat-model": {"category": "文本"},
            "alpha/rerank-model": {"category": "重排"},
            "beta/vision-model": {"category": "视觉"},
            "beta/embed-model": {"category": "向量"},
        },
    }


def test_pa_config_from_doc_and_ref_reject_disabled_binding():
    import src.main as main

    doc = _main_doc()
    doc["providers"]["alpha"]["enabled"] = False
    with pytest.raises(ModelDisabledError) as info:
        main._pa_config_from_doc(doc, "chat")
    assert info.value.role == "chat" and info.value.reason == "渠道 alpha 已停用"

    with pytest.raises(ModelDisabledError):
        main._pa_config_from_ref(doc, "alpha/chat-model")

    doc["model_library"]["beta/embed-model"]["enabled"] = False
    with pytest.raises(ModelDisabledError) as info:
        main._pa_config_from_ref(doc, "beta/embed-model", role="embedding")
    assert info.value.model == "embed-model"
    assert info.value.reason == "模型 beta/embed-model 已停用"

    doc["model_library"]["beta/embed-model"]["enabled"] = True
    doc["providers"]["beta"]["enabled"] = False
    with pytest.raises(ModelDisabledError) as info:
        main._pa_config_from_ref(doc, "beta/embed-model", role="embedding")
    assert info.value.reason == "渠道 beta 已停用"


def test_pa_build_client_swaps_placeholders_instead_of_falling_back():
    import src.main as main

    doc = _main_doc()
    doc["providers"]["alpha"]["enabled"] = False
    doc["providers"]["beta"]["enabled"] = False

    chat = main._pa_build_client("chat", doc)
    assert isinstance(chat, llm_providers.UnconfiguredChatClient)
    assert chat.role == "chat" and "已停用" in chat.reason

    task = main._pa_build_client("task_runner", doc)
    assert isinstance(task, llm_providers.UnconfiguredChatClient)
    assert task.role == "task_runner" and "已停用" in task.reason

    compress = main._pa_build_client("compress", doc)
    assert isinstance(compress, llm_providers.UnconfiguredChatClient)
    assert compress.role == "compress"

    # 可选感官角色降级缺席，不回退其他模型
    assert main._pa_build_client("injection_guard", doc) is None
    assert main._pa_build_client("vision", doc) is None


def test_disabled_model_swaps_placeholder_with_model_reason():
    import src.main as main

    doc = _main_doc()
    doc["model_library"]["alpha/chat-model"]["enabled"] = False

    chat = main._pa_build_client("chat", doc)

    assert isinstance(chat, llm_providers.UnconfiguredChatClient)
    assert "模型 alpha/chat-model 已停用" in chat.reason


def test_startup_assembly_uses_disabled_placeholder_for_chat_and_task_runner(
        tmp_path, monkeypatch):
    import src.main as main

    doc = _main_doc()
    doc["providers"]["alpha"]["enabled"] = False
    path = _write(tmp_path, doc)
    monkeypatch.setenv("ASSISTANT_MODELS_YAML", path)
    monkeypatch.setenv("ASSISTANT_LOCAL_CONFIG_DIR", str(tmp_path / "configs"))

    chat = main._build_chat_client()
    assert isinstance(chat, llm_providers.UnconfiguredChatClient)
    assert "渠道 alpha 已停用" in chat.reason

    task = main._build_task_runner_client()
    assert isinstance(task, llm_providers.UnconfiguredChatClient), (
        "停用的 task_runner 必须换入占位，不能返回 None 让内核回落对话模型")
    assert task.role == "task_runner" and "已停用" in task.reason

    # 护栏角色停用 = 降级缺席（不换模型）
    assert main._build_guard() is None


def test_rerank_binding_reports_model_disabled_and_state_is_unconfigured(monkeypatch):
    import src.main as main

    monkeypatch.setattr(
        main.retrieval_config_unit, "load_retrieval_config",
        lambda *args, **kwargs: RetrievalConfig(rerank=True, rerank_protocol="cohere"))
    doc = _main_doc()
    doc["providers"]["alpha"]["enabled"] = False
    pa = SimpleNamespace(view_models=lambda: [])

    assert main._rerank_binding(pa, doc=doc) == (
        None, "model_disabled", "rerank-model", None)

    reranker = Reranker(None, reason="model_disabled", bound_model="rerank-model")
    status = reranker.status()
    assert status["state"] == "unconfigured"
    assert status["reason"] == "model_disabled"
    assert status["model"] == "rerank-model"
    assert reranker.available is False


def test_roles_availability_reports_disabled_state_and_reason():
    import src.main as main

    doc = _main_doc()
    doc["providers"]["alpha"]["enabled"] = False
    doc["model_library"]["beta/embed-model"]["enabled"] = False
    pa = SimpleNamespace(
        merged_document=lambda: doc,
        view_roles=lambda: {
            "chat": "alpha/chat-model",
            "embedding": "beta/embed-model",
        },
    )

    roles = main._roles_availability(pa)

    assert roles["chat"] == {
        "state": "disabled", "provider": "alpha", "model": "chat-model",
        "reason": "渠道 alpha 已停用",
    }
    assert roles["embedding"] == {
        "state": "disabled", "provider": "beta", "model": "embed-model",
        "reason": "模型 beta/embed-model 已停用",
    }

    availability = main._role_availability(
        SimpleNamespace(retrieval_status=lambda: {"rerank": "unconfigured"}), pa)
    assert availability["rerank"]["state"] == "unconfigured"
    assert availability["roles"] == roles
    assert main._roles_availability(None) == {}


def test_pa_client_factory_skips_non_reload_roles_without_raising():
    import src.main as main

    class _Pa:
        def merged_document(self):
            raise AssertionError("非热载角色不应读取合并文档")

    factory = main._pa_client_factory({"bridge": _Pa()})
    assert factory(role="embedding") is None
    assert factory(role="rerank") is None


def test_pa_client_factory_swaps_disabled_placeholder_for_bound_role(monkeypatch):
    import src.main as main

    doc = _main_doc()
    doc["providers"]["alpha"]["enabled"] = False
    pa = SimpleNamespace(merged_document=lambda: doc)
    swapped = []
    monkeypatch.setattr(
        main, "_pa_swap_client",
        lambda cells, role, client: swapped.append((role, client)) or True)
    factory = main._pa_client_factory({"bridge": pa})

    client = factory(role="chat", provider="alpha", model="chat-model")

    assert isinstance(client, llm_providers.UnconfiguredChatClient)
    assert "渠道 alpha 已停用" in client.reason
    assert len(swapped) == 1 and swapped[0][0] == "chat" and swapped[0][1] is client


def test_startup_embedding_disabled_degrades_without_affecting_other_roles(
        tmp_path, monkeypatch):
    import src.main as main

    doc = _main_doc()
    doc["model_library"]["beta/embed-model"]["enabled"] = False
    path = _write(tmp_path, doc)
    monkeypatch.setenv("ASSISTANT_MODELS_YAML", path)
    monkeypatch.setenv("ASSISTANT_LOCAL_CONFIG_DIR", str(tmp_path / "configs"))

    assert main._build_embedding_client() is None
    assert main._build_vision_client() is not None


def test_startup_soul_review_disabled_uses_placeholder_not_soul_refine_fallback(
        tmp_path, monkeypatch):
    import src.main as main

    doc = _main_doc()
    doc["roles"]["soul_review"] = "alpha/chat-model"
    doc["providers"]["alpha"]["enabled"] = False
    path = _write(tmp_path, doc)
    monkeypatch.setenv("ASSISTANT_MODELS_YAML", path)
    monkeypatch.setenv("ASSISTANT_LOCAL_CONFIG_DIR", str(tmp_path / "configs"))

    review = main._soul_review_client_or_none()

    assert isinstance(review, llm_providers.UnconfiguredChatClient)
    assert review.role == "soul_review" and "渠道 alpha 已停用" in review.reason


def test_pa_reload_hook_swaps_disabled_soul_review_and_compress_holders(monkeypatch):
    import src.main as main

    doc = _main_doc()
    doc["roles"]["soul_review"] = "alpha/chat-model"
    doc["providers"]["alpha"]["enabled"] = False
    doc["model_library"]["beta/vision-model"]["enabled"] = False
    pa = SimpleNamespace(merged_document=lambda: doc)
    soul_refiner = SimpleNamespace(_llm=object(), _llm_review=object())
    summary_refiner = SimpleNamespace(_llm=object())
    kernel = SimpleNamespace(compressor=SimpleNamespace(llm=object()))
    cells = {
        "bridge": pa, "kernel": kernel,
        "soul_refiner": soul_refiner, "summary_refiner": summary_refiner,
    }
    swapped = {}
    monkeypatch.setattr(
        main, "_pa_swap_client",
        lambda c, role, client: swapped.setdefault(role, client) is not None)
    monkeypatch.setattr(main, "_sync_retrieval_enhancers", lambda c: None)

    main._pa_reload_hook(cells)()

    assert isinstance(swapped.get("chat"), llm_providers.UnconfiguredChatClient)
    assert isinstance(swapped.get("soul_review"), llm_providers.UnconfiguredChatClient)
    assert isinstance(swapped.get("compress"), llm_providers.UnconfiguredChatClient)
    assert swapped.get("task_runner").role == "task_runner"
    assert swapped.get("injection_guard") is None
    assert swapped.get("vision") is None

    # 换入函数把 compress 客户端同步给摘要精炼器、把 soul_review 放进灵魂复核位
    monkeypatch.setattr(main, "_sync_look_image", lambda c: None)
    monkeypatch.setattr(main, "_sync_look_at_screen", lambda c: None)
    monkeypatch.setattr(main.tools_builtin, "bind", lambda **kwargs: None)
    cells["kernel"].compressor = kernel.compressor
    review = llm_providers.unconfigured_client("soul_review", "停用")
    compress = llm_providers.unconfigured_client("compress", "停用")
    assert main._pa_swap_client_inner(cells, "soul_review", review) is True
    assert soul_refiner._llm_review is review
    assert main._pa_swap_client_inner(cells, "compress", compress) is True
    assert kernel.compressor.llm is compress
    assert summary_refiner._llm is compress
