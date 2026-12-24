"""渠道/模型启停（enabled）的装载、状态体检与运行时口径回归。

全部使用 tmp_path 合成配置，不发网络、不读真实 data/ 与真实 configs/。
"""

from __future__ import annotations

import asyncio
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


def test_config_check_reports_invalid_billing_and_price_currency(tmp_path):
    doc = _base_doc()
    doc["providers"]["alpha"]["billing"] = "free"
    doc["model_library"]["alpha/chat-model"]["price"] = {
        "currency": "EUR", "off_peak": "bad"}

    problems = _semantic_problems(tmp_path, doc)

    assert any("providers.alpha.billing" in p for p in problems)
    assert any("model_library[alpha/chat-model].price.currency" in p for p in problems)
    assert any("model_library[alpha/chat-model].price.off_peak" in p for p in problems)

    ok = _base_doc()
    ok["providers"]["alpha"]["billing"] = "plan"
    ok["model_library"]["alpha/chat-model"]["price"] = {
        "currency": "USD", "input": 1, "off_peak": {"input": 0.5}}
    assert _semantic_problems(tmp_path, ok) == []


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
    doc["roles"]["soul_refine"] = "alpha/chat-model"
    doc["roles"]["soul_review"] = "alpha/chat-model"
    doc["providers"]["alpha"]["api_key"] = "${MISSING_ALPHA_KEY}"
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
    assert isinstance(swapped.get("soul_refine"), llm_providers.UnconfiguredChatClient)
    assert swapped["soul_refine"].role == "soul_refine"
    assert "已停用" in swapped["soul_refine"].reason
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


def test_provider_admin_bridge_allows_rebinding_soul_review(tmp_path, monkeypatch):
    """装配根允许在设置页/接口把灵魂复核改绑到模型库里的模型。"""
    import src.main as main
    from src.common import paths

    configs = tmp_path / "configs"
    configs.mkdir()
    tracked_dir = tmp_path / "tracked"
    tracked_dir.mkdir()
    (tracked_dir / "models.yaml").write_text(yaml.safe_dump({
        "config_version": 1,
        "providers": {
            "custom": {"base_url": "http://127.0.0.1:19000/v1", "api_key": "local-noop"},
        },
        "roles": {"soul_review": "custom/review-a"},
    }, allow_unicode=True), encoding="utf-8")
    (configs / "models.local.yaml").write_text(yaml.safe_dump({
        "config_version": 1,
        "model_library": {
            "custom/review-a": {"category": "文本"},
            "custom/review-b": {"category": "文本"},
        },
    }, allow_unicode=True), encoding="utf-8")
    monkeypatch.setattr(main, "_LOCAL_CONFIG_DIR", configs)
    monkeypatch.setattr(paths, "TRACKED_CONFIG_DIR", tracked_dir)

    bridge = main._build_provider_admin_bridge({})
    assert bridge is not None
    status, body = bridge.set_role("soul_review", "custom/review-b")

    assert status == 200, body
    assert bridge.view_roles()["soul_review"] == "custom/review-b"


def test_disabled_binding_wins_over_missing_api_key_at_load(tmp_path):
    doc = _base_doc()
    doc["providers"]["alpha"]["api_key"] = "${MISSING_ALPHA_KEY}"
    doc["providers"]["alpha"]["enabled"] = False
    path = _write(tmp_path, doc)

    with pytest.raises(ModelDisabledError) as info:
        llm_providers.load_chat_config(path, role="chat")

    assert info.value.reason == "渠道 alpha 已停用"
    assert "MISSING_ALPHA_KEY" not in str(info.value)

    doc2 = _base_doc()
    doc2["providers"]["alpha"]["api_key"] = "${MISSING_ALPHA_KEY}"
    doc2["model_library"]["alpha/chat-model"]["enabled"] = False
    path2 = _write(tmp_path, doc2, "models-model-missing-key.yaml")
    with pytest.raises(ModelDisabledError) as info2:
        llm_providers.load_chat_config(path2, role="chat")
    assert info2.value.reason == "模型 alpha/chat-model 已停用"


def test_pa_helpers_check_disabled_before_key_expansion():
    import src.main as main

    doc = _main_doc()
    doc["providers"]["alpha"]["api_key"] = "${MISSING_ALPHA_KEY}"
    doc["providers"]["alpha"]["enabled"] = False

    with pytest.raises(ModelDisabledError) as info:
        main._pa_config_from_doc(doc, "chat")
    assert info.value.reason == "渠道 alpha 已停用"
    with pytest.raises(ModelDisabledError):
        main._pa_config_from_ref(doc, "alpha/chat-model")
    client = main._pa_build_client("chat", doc)
    assert isinstance(client, llm_providers.UnconfiguredChatClient)
    assert "渠道 alpha 已停用" in client.reason


def test_startup_task_runner_and_soul_review_disabled_with_missing_key_use_placeholders(
        tmp_path, monkeypatch):
    import src.main as main

    doc = _main_doc()
    doc["roles"]["soul_review"] = "alpha/chat-model"
    doc["providers"]["alpha"]["api_key"] = "${MISSING_ALPHA_KEY}"
    doc["providers"]["alpha"]["enabled"] = False
    path = _write(tmp_path, doc)
    monkeypatch.setenv("ASSISTANT_MODELS_YAML", path)
    monkeypatch.setenv("ASSISTANT_LOCAL_CONFIG_DIR", str(tmp_path / "configs"))

    task = main._build_task_runner_client()
    assert isinstance(task, llm_providers.UnconfiguredChatClient)
    assert task.role == "task_runner" and "已停用" in task.reason
    review = main._soul_review_client_or_none()
    assert isinstance(review, llm_providers.UnconfiguredChatClient)
    assert review.role == "soul_review" and "已停用" in review.reason


def test_rerank_binding_reports_model_disabled_even_with_missing_key(monkeypatch):
    import src.main as main

    monkeypatch.setattr(
        main.retrieval_config_unit, "load_retrieval_config",
        lambda *args, **kwargs: RetrievalConfig(rerank=True, rerank_protocol="cohere"))
    doc = _main_doc()
    doc["providers"]["alpha"]["api_key"] = "${MISSING_ALPHA_KEY}"
    doc["providers"]["alpha"]["enabled"] = False

    assert main._rerank_binding(SimpleNamespace(view_models=lambda: []), doc=doc) == (
        None, "model_disabled", "rerank-model", None)


def test_invalid_enabled_rejected_on_merged_paths_and_setup_status(tmp_path, monkeypatch):
    import src.main as main

    # 未绑定条目上的非法 enabled：解析 chat 的路径与 setup-status 都按同一口径拒绝
    unbound_bad = _main_doc()
    unbound_bad["providers"]["beta"]["enabled"] = "false"
    with pytest.raises(RuntimeError) as info:
        main._pa_config_from_doc(unbound_bad, "chat")
    assert not isinstance(info.value, ModelDisabledError)
    assert "providers.beta.enabled" in str(info.value)
    with pytest.raises(RuntimeError):
        main._pa_config_from_ref(unbound_bad, "alpha/chat-model")
    with pytest.raises(RuntimeError):
        main._pa_build_client("chat", unbound_bad)
    status = setup_unit.build_setup_status(doc=unbound_bad)
    assert status["ready"] is False
    assert all(
        item["code"] == "config_invalid" and "enabled" in item["reason"]
        for item in status["items"])

    lib_bad = _main_doc()
    lib_bad["model_library"]["alpha/unbound-model"] = {"category": "文本", "enabled": "no"}
    with pytest.raises(RuntimeError) as lib_info:
        main._pa_config_from_ref(lib_bad, "alpha/chat-model")
    assert "model_library[alpha/unbound-model].enabled" in str(lib_info.value)
    lib_status = setup_unit.build_setup_status(doc=lib_bad)
    assert all(
        item["code"] == "config_invalid" and "enabled" in item["reason"]
        for item in lib_status["items"])

    # 装载器拒绝后，_pa_role_config 的合并视图兜底也不能把非法值静默当 true
    path = _write(tmp_path, unbound_bad)
    monkeypatch.setenv("ASSISTANT_MODELS_YAML", path)
    monkeypatch.setenv("ASSISTANT_LOCAL_CONFIG_DIR", str(tmp_path / "configs"))
    with pytest.raises(RuntimeError) as role_info:
        main._pa_role_config("chat", pa=SimpleNamespace(merged_document=lambda: unbound_bad))
    assert "enabled" in str(role_info.value)


def test_guard_hot_swap_updates_kernel_and_web_caption_guard(tmp_path):
    from src.adapters.web import WebAdapter
    import src.main as main

    class Guard:
        def __init__(self):
            self.calls = 0

        async def scan(self, text):
            self.calls += 1
            return "flag"

    old = Guard()
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path)
    adapter.guard = old
    assert asyncio.run(adapter._caption_guard_flag("测试 caption")) is True
    assert old.calls == 1
    kernel = SimpleNamespace(guard=old)
    cells = {"kernel": kernel, "web": adapter}

    assert main._pa_swap_client_inner(cells, "injection_guard", None) is True
    assert cells["guard"] is None
    assert kernel.guard is None and adapter.guard is None
    assert asyncio.run(adapter._caption_guard_flag("测试 caption")) is False
    assert old.calls == 1, "停用后旧 caption 护栏不应再被调用"

    new = Guard()
    assert main._pa_swap_client_inner(cells, "injection_guard", new) is True
    assert cells["guard"] is new
    assert kernel.guard is new and adapter.guard is new
    assert asyncio.run(adapter._caption_guard_flag("测试 caption")) is True
    assert new.calls == 1


def test_task_runner_hot_swap_updates_live_slot_for_kernel_rebuild():
    import src.main as main

    old = object()
    kernel = SimpleNamespace(task_llm=old)
    cells = {"kernel": kernel}
    placeholder = llm_providers.unconfigured_client("task_runner", "停用")
    assert main._pa_swap_client_inner(cells, "task_runner", placeholder) is True
    assert kernel.task_llm is placeholder
    assert cells["task_llm"] is placeholder


def test_sync_retrieval_enhancers_stops_embedding_and_syncs_holders(monkeypatch):
    import src.main as main

    doc = _main_doc()
    doc["providers"]["alpha"]["enabled"] = False
    recall_swapped = []
    generated_cache = {"task_runner": object()}

    class _Admin:
        def __init__(self):
            self.embedder = object()
            self.calls = []

        def set_embedder(self, client):
            self.embedder = client
            self.calls.append(client)

    class _Retriever:
        def __init__(self):
            self.embedding_admin = _Admin()
            self.calls = []

        def set_embedder(self, client):
            self.calls.append(client)

    class _Diary:
        def __init__(self):
            self.embedder = object()
            self.calls = []

        def set_embedder(self, client):
            self.embedder = client
            self.calls.append(client)

    retriever = _Retriever()
    diary = _Diary()
    reranker = SimpleNamespace(
        client=object(), reason=None, bound_model="rerank-model",
        reset_cooldown=lambda: None)
    cells = {
        "bridge": SimpleNamespace(merged_document=lambda: doc),
        "reranker": reranker,
        "embedding": SimpleNamespace(model="old-embed"),
        "recall_indexer": SimpleNamespace(set_embedder=recall_swapped.append),
        "knowledge_retriever": retriever,
        "diary_indexer": diary,
        "library_generation_cache": generated_cache,
    }
    monkeypatch.setattr(main, "_build_embedding_client", lambda pa=None: None)
    monkeypatch.setattr(
        main, "_rerank_binding",
        lambda pa=None, doc=None: (None, "model_disabled", "rerank-model", None))

    main._sync_retrieval_enhancers(cells)

    assert cells["embedding"] is None
    assert recall_swapped == [None]
    assert retriever.embedding_admin.calls == [None]
    assert retriever.calls == [None]
    assert diary.calls == [None]
    assert generated_cache == {}
    assert reranker.client is None and reranker.reason == "model_disabled"


def test_disabled_embedding_retriever_reports_unavailable_and_sends_no_requests():
    from src.knowledge.config import GenerationPlan, LibraryPlan, RetrievalPlan
    from src.knowledge.retrieve_pg import PgKnowledgeRetriever

    class _Embedder:
        model = "fake-embed"
        dim = 2
        batch_size = 2

        def __init__(self):
            self.calls = 0

        def embed(self, texts):
            self.calls += 1
            return [[0.1, 0.2] for _ in texts]

    class _VectorStore:
        space_id = "sp_active"

        def __init__(self, embedder):
            self.embedder = embedder

        def existing_keys(self):
            return set()

        def upsert(self, chunks, vectors):
            return len(chunks)

        def search(self, *args, **kwargs):
            return []

        def space_info(self):
            return {"space_id": self.space_id}

    class _Store:
        def iter_chunks(self):
            return [{
                "doc_id": "doc_1", "version": 1, "seq": 0,
                "text": "服务器维护定在午夜", "library_id": "default",
                "filename": "ops.txt", "metadata": {},
            }]

    plans = {"default": LibraryPlan(
        library_id="default", name="默认知识库",
        retrieval=RetrievalPlan(), generation=GenerationPlan(),
    )}
    embedder = _Embedder()
    current = {"store": _VectorStore(embedder)}
    retriever = PgKnowledgeRetriever(
        _Store(), None, None,
        plans=plans, vector_store_provider=lambda: current["store"])
    assert retriever.retrieval_status()["vector_search"] == "ready"
    retriever.reindex()
    retriever.retrieve("服务器维护")
    calls_before = embedder.calls
    assert calls_before >= 1

    # 热载停用：向量空间 provider 不再返回有效 store，检索器同步清空旧引用
    current["store"] = None
    retriever.set_embedder(None)
    assert retriever.retrieval_status()["embedding_configured"] is False
    assert retriever.retrieval_status()["vector_search"] == "unavailable"
    assert "关键词" in retriever.retrieval_status()["embedding_reason"]
    assert retriever.space_info() is None
    report = retriever.reindex()
    assert report["space_id"] is None and report["embedded"] == 0
    hits = retriever.retrieve("服务器维护")
    assert [hit.metadata["doc_id"] for hit in hits] == ["doc_1"]  # BM25 仍可用
    assert embedder.calls == calls_before, "停用后检索/补嵌不得再调用 embedding"


def test_embedding_space_gate_blocks_cached_store_and_embedder(monkeypatch):
    import threading

    import src.storage.pg_embedding_spaces as spaces

    service = object.__new__(spaces.EmbeddingSpaceService)
    service.dsn = "postgresql://u:p@127.0.0.1:1/db"
    service.schema = "public"
    service._stores = {"sp": SimpleNamespace(embedder=object(), space_id="sp")}
    service._stores_guard = threading.Lock()
    service.embedder = object()
    service.embedder_factory = None
    service.embedder_enabled = lambda provider, model: False
    service._model_avail = {}
    service._model_avail_guard = threading.Lock()
    service._unavailable_warned = set()
    service._unavailable_warned_guard = threading.Lock()
    monkeypatch.setattr(spaces, "load_space", lambda dsn, *, schema, space_id: {
        "space_id": space_id, "provider": "alpha", "model": "embed",
        "dimensions": 2, "metric": "cosine", "normalization": "none",
        "preprocess_version": "v1",
    })

    with pytest.raises(ValueError) as info:
        service.vector_store("sp")
    assert str(info.value) == "embedder_unavailable"
    assert service._stores == {}, "停用后缓存里的旧 embedder store 必须清掉"
    assert service._make_embedder("alpha", "embed", 2) is None

    service.embedder_enabled = lambda provider, model: True
    monkeypatch.setattr(
        spaces, "PgVectorStore",
        lambda *args, **kwargs: SimpleNamespace(
            embedder=kwargs.get("embedder"), space_id=kwargs.get("space_id")))
    store = service.vector_store("sp")
    assert store.embedder is service.embedder
    assert service.vector_store("sp") is store
    service.set_embedder(None)
    assert service.embedder is None and service._stores == {}


def test_embedding_allowed_probe_tracks_enabled_and_invalid_values():
    import src.main as main

    doc = _main_doc()
    probe = main._embedding_allowed_probe(SimpleNamespace(merged_document=lambda: doc))
    assert probe("alpha", "chat-model") is True
    doc["providers"]["alpha"]["enabled"] = False
    assert probe("alpha", "chat-model") is False
    doc["providers"]["alpha"]["enabled"] = "false"
    assert probe("alpha", "chat-model") is False
    assert main._embedding_allowed_probe(None) is None


def test_roles_availability_marks_dangling_binding_disabled():
    import src.main as main

    doc = _main_doc()
    pa = SimpleNamespace(
        merged_document=lambda: doc,
        view_roles=lambda: {
            "chat": "ghost/model",
            "embedding": "beta/embed-model",
        },
    )

    roles = main._roles_availability(pa)

    assert roles["chat"]["state"] == "disabled"
    assert "不存在" in roles["chat"]["reason"]
    assert roles["embedding"]["state"] == "enabled"


def test_library_generation_client_disabled_returns_placeholder_not_chat_fallback(monkeypatch):
    import src.main as main

    def _disabled(*args, **kwargs):
        raise ModelDisabledError("task_runner", "alpha", "m", "渠道 alpha 已停用")

    monkeypatch.setattr(main, "_pa_build_role_client", _disabled)
    cache = {}
    built = main._build_library_generation_client("task_runner", cache=cache)
    assert isinstance(built, llm_providers.UnconfiguredChatClient)
    assert built.role == "task_runner" and "已停用" in built.reason
    assert cache["task_runner"] is built
    assert main._build_library_generation_client("chat", cache=cache) is None


def test_proactive_orchestrator_reads_live_llm_provider():
    from src.proactive.orchestrator import ProactiveOrchestrator

    class _Old:
        model = "old"

        def chat(self, ctx):
            raise AssertionError("停用后不应调用启动期旧客户端")

    class _New:
        model = "task-new"

        async def chat(self, ctx):
            yield SimpleNamespace(delta="你好", call=None)

    class _Disabled:
        model = ""

        def __init__(self):
            self.calls = 0

        async def chat(self, ctx):
            self.calls += 1
            raise RuntimeError("model disabled")
            yield  # pragma: no cover

    current = {"llm": _New()}
    orchestrator = ProactiveOrchestrator(
        None, None, _Old(), None,
        policy=SimpleNamespace(enabled=True, interval_minutes=1),
        llm_provider=lambda: current["llm"])
    decision = SimpleNamespace(source="intention", topic_key="intention:1")
    event = SimpleNamespace(event_id="evt_1")
    assert asyncio.run(orchestrator._compose(decision, event, "问候")) == "你好"

    disabled = _Disabled()
    current["llm"] = disabled
    with pytest.raises(RuntimeError):
        asyncio.run(orchestrator._compose(decision, event, "问候"))
    assert disabled.calls == 1


def test_in_flight_build_stops_when_embedder_disabled_midway():
    import threading

    import src.storage.pg_embedding_spaces as spaces

    allowed = {"ok": True}
    calls = []

    class _Embedder:
        model = "m"
        dim = 2
        provider = "alpha"
        batch_size = 2

        def embed(self, texts):
            calls.append(list(texts))
            allowed["ok"] = False  # 第一批返回后停用
            return [[0.1, 0.2] for _ in texts]

    class _Store:
        def iter_chunks(self):
            return [
                {"doc_id": f"d{i}", "version": 1, "seq": 0, "text": f"text-{i}",
                 "library_id": "default", "filename": "f", "metadata": {}}
                for i in range(5)
            ]

    class _VectorStore:
        def upsert(self, chunks, vectors):
            return len(chunks)

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, *args, **kwargs):
            return self

        def fetchone(self):
            return ("running", None)

        def fetchall(self):
            # 知识库 default 显式绑定到当前构建空间（逐库 embedding 的正文外发边界）
            return [("default", "sp")]

    service = object.__new__(spaces.EmbeddingSpaceService)
    service.dsn = "dsn"
    service.schema = "public"
    service.knowledge_store = _Store()
    service.embedder = None
    service.embedder_factory = lambda provider, model, dims=None: _Embedder()
    service.embedder_enabled = lambda provider, model: allowed["ok"]
    service.batch_size = 2
    service._stores = {}
    service._stores_guard = threading.Lock()
    service._pause_row = lambda space_id: None
    service._vector_map = lambda space_id: {}
    service._update_job = lambda *args, **kwargs: None
    service._load_job = lambda job_id: {"batch_size": 2}
    service.vector_store = lambda space_id, embedder=None: _VectorStore()
    service._connect = lambda: _Conn()
    space = {"space_id": "sp", "provider": "alpha", "model": "m",
             "dimensions": 2, "status": "building"}

    with pytest.raises(spaces._SpacePaused) as info:
        service._run_build("job_1", space)

    assert info.value.pause["code"] == "embedder_unavailable"
    assert len(calls) == 1, "停用后下一批不得再调用 embedding"
    assert len(calls[0]) == 2


def test_in_flight_switch_stops_when_embedder_disabled_midway(monkeypatch):
    import threading

    import src.storage.pg_embedding_spaces as spaces

    allowed = {"ok": True}
    calls = []
    statuses = []

    class _Embedder:
        model = "m"
        dim = 2
        provider = "alpha"
        batch_size = 2

        def embed(self, texts):
            calls.append(list(texts))
            allowed["ok"] = False
            return [[0.1, 0.2] for _ in texts]

    class _Store:
        def iter_chunks(self):
            return [
                {"doc_id": f"d{i}", "version": 1, "seq": 0, "text": f"text-{i}",
                 "library_id": "default", "filename": "f", "metadata": {}}
                for i in range(5)
            ]

    class _VectorStore:
        space_id = "sp"

        def upsert(self, chunks, vectors):
            return len(chunks)

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, *args, **kwargs):
            return self

        def fetchone(self):
            return ("knowledge",)

        def fetchall(self):
            return []

    service = object.__new__(spaces.EmbeddingSpaceService)
    service.dsn = "dsn"
    service.schema = "public"
    service.knowledge_store = _Store()
    service.embedder = None
    service.embedder_factory = lambda provider, model, dims=None: _Embedder()
    service.embedder_enabled = lambda provider, model: allowed["ok"]
    service.batch_size = 2
    service._stores = {}
    service._stores_guard = threading.Lock()
    service._pause_row = lambda space_id: None
    service._vector_map = lambda space_id: {}
    service._set_status = lambda space_id, status: statuses.append(status)
    service._update_job = lambda *args, **kwargs: None
    service._load_job = lambda job_id: {"batch_size": 2}
    service._fail_paused_job = lambda job_id, space_id, pause, keep_active=False: {
        "job_id": job_id, "space_id": space_id, "status": "failed",
        "error": "embedding_paused", "error_code": "embedding_paused",
    }
    service.vector_store = lambda space_id, embedder=None: _VectorStore()
    service._connect = lambda: _Conn()
    monkeypatch.setattr(spaces, "load_space", lambda dsn, *, schema, space_id: {
        "space_id": space_id, "provider": "alpha", "model": "m", "dimensions": 2,
        "status": "ready", "metric": "cosine", "normalization": "none",
        "preprocess_version": "v1",
    })

    target = {"space_id": "sp", "provider": "alpha", "model": "m", "dimensions": 2,
              "status": "ready", "is_default": False}
    result = service._run_switch("job_1", target)

    assert result["status"] == "failed"
    assert result["error_code"] == "embedding_paused"
    assert len(calls) == 1, "停用后补齐循环不得再发请求"
    assert statuses == ["building", "ready"], "停手后还原空间原状态、不激活"


def test_reindex_stops_when_embedder_disabled_between_batches():
    from src.knowledge.config import GenerationPlan, LibraryPlan, RetrievalPlan
    from src.knowledge.retrieve_pg import PgKnowledgeRetriever

    allowed = {"ok": True}
    calls = []

    class _Embedder:
        model = "m"
        dim = 2
        batch_size = 1

        def embed(self, texts):
            calls.append(list(texts))
            allowed["ok"] = False  # 第一批后停用
            return [[0.1, 0.2] for _ in texts]

    class _Store:
        def iter_chunks(self):
            return [
                {"doc_id": f"d{i}", "version": 1, "seq": 0, "text": f"text-{i}",
                 "library_id": "default", "filename": "f", "metadata": {}}
                for i in range(3)
            ]

    embedder = _Embedder()

    class _VectorStore:
        space_id = "sp"
        space = SimpleNamespace(provider="alpha", model="m")

        def __init__(self):
            self.embedder = embedder

        def existing_keys(self):
            return set()

        def upsert(self, chunks, vectors):
            return len(chunks)

        def search(self, *args, **kwargs):
            return []

    store = _VectorStore()
    plans = {"default": LibraryPlan(
        library_id="default", name="默认知识库",
        retrieval=RetrievalPlan(), generation=GenerationPlan())}
    retriever = PgKnowledgeRetriever(
        _Store(), None, embedder, plans=plans,
        vector_store_provider=lambda: store,
        embedder_enabled=lambda provider, model: allowed["ok"])

    report = retriever.reindex()

    assert len(calls) == 1, "停用后补嵌批次不得再调用 embedding"
    assert report["embedded"] == 1
    assert report.get("stopped") == "embedder_unavailable"


def test_roles_availability_marks_invalid_enabled_disabled():
    import src.main as main

    doc = _main_doc()
    doc["providers"]["beta"]["enabled"] = "false"
    pa = SimpleNamespace(
        merged_document=lambda: doc,
        view_roles=lambda: {"chat": "alpha/chat-model"},
    )
    roles = main._roles_availability(pa)
    assert roles["chat"]["state"] == "disabled"
    assert "enabled" in roles["chat"]["reason"]

    doc2 = _main_doc()
    doc2["model_library"]["alpha/chat-model"]["enabled"] = "no"
    pa2 = SimpleNamespace(
        merged_document=lambda: doc2,
        view_roles=lambda: {"chat": "alpha/chat-model"},
    )
    roles2 = main._roles_availability(pa2)
    assert roles2["chat"]["state"] == "disabled"
    assert "enabled" in roles2["chat"]["reason"]
