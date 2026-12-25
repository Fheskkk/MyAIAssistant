"""LLM 渠道、模型库与用途绑定的写面约束（全部使用临时目录）。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.common import paths
from src.common import runtime_secrets
from src.llm.provider_admin import ProviderAdminBridge


def _bridge(tmp_path: Path) -> tuple[ProviderAdminBridge, list[dict]]:
    tracked = tmp_path / "models.yaml"
    tracked.write_text(
        yaml.safe_dump({
            "config_version": 1,
            "providers": {
                "custom": {
                    "base_url": "http://127.0.0.1:19000/v1",
                    "api_key": "",
                },
            },
            "roles": {},
        }, allow_unicode=True),
        encoding="utf-8",
    )
    overlay = tmp_path / "models.local.yaml"
    overlay.write_text(
        "config_version: 1\nproviders: {}\nroles: {}\n", encoding="utf-8")
    callbacks: list[dict] = []
    bridge = ProviderAdminBridge(
        overlay,
        tracked_path=tracked,
        environ={},
        reload_hook=lambda: callbacks.append({"reload": True}),
        client_factory=lambda **kwargs: callbacks.append(kwargs),
    )
    return bridge, callbacks


def test_set_role_rejects_model_outside_library_without_write_or_reload(tmp_path):
    bridge, callbacks = _bridge(tmp_path)

    status, body = bridge.set_role("chat", "custom/not-in-library")

    assert status == 400, body
    assert "模型库" in body["error"]
    overlay = yaml.safe_load(
        (tmp_path / "models.local.yaml").read_text(encoding="utf-8"))
    assert overlay["roles"] == {}
    assert callbacks == []


def test_set_role_accepts_model_added_to_library(tmp_path):
    bridge, _callbacks = _bridge(tmp_path)
    status, body = bridge.upsert_model({
        "provider": "custom",
        "model": "manual-model",
    })
    assert status == 201, body

    status, body = bridge.set_role("chat", "custom/manual-model")

    assert status == 200, body
    overlay = yaml.safe_load(
        (tmp_path / "models.local.yaml").read_text(encoding="utf-8"))
    assert overlay["roles"]["chat"] == "custom/manual-model"


def test_set_role_rejects_a_chat_model_for_the_rerank_purpose(tmp_path):
    """重排是标准 Rerank 协议 + 专用重排模型：聊天/向量类模型写面直接拒绝。"""
    bridge, callbacks = _bridge(tmp_path)
    assert bridge.upsert_model({"provider": "custom", "model": "chat-model",
                                "category": "文本"})[0] == 201

    status, body = bridge.set_role("rerank", "custom/chat-model")

    assert status == 400, body
    assert "重排" in body["error"] and "文本" in body["error"]
    overlay = yaml.safe_load(
        (tmp_path / "models.local.yaml").read_text(encoding="utf-8"))
    assert overlay["roles"] == {}
    assert callbacks == []


def test_set_role_accepts_a_rerank_category_model_for_the_rerank_purpose(tmp_path):
    bridge, _callbacks = _bridge(tmp_path)
    assert bridge.upsert_model({"provider": "custom", "model": "bge-reranker-v2-m3",
                                "category": "重排"})[0] == 201

    status, body = bridge.set_role("rerank", "custom/bge-reranker-v2-m3")

    assert status == 200, body
    overlay = yaml.safe_load(
        (tmp_path / "models.local.yaml").read_text(encoding="utf-8"))
    assert overlay["roles"]["rerank"] == "custom/bge-reranker-v2-m3"


def test_provider_and_model_views_expose_channel_health(tmp_path):
    from src.llm import health

    health.configure(tmp_path)
    try:
        bridge, _callbacks = _bridge(tmp_path)
        status, body = bridge.upsert_model({
            "provider": "custom",
            "model": "manual-model",
        })
        assert status == 201, body
        health.record_failure("custom", "manual-model", health.FailureInfo(
            error_code="insufficient_quota",
            error_source="billing",
            retryable=False,
            pause=True,
            http_status=403,
            provider_code="insufficient_quota",
            message="Free quota exhausted",
            retry_after_s=60,
        ))

        providers = bridge.view_providers()
        provider = next(row for row in providers if row["name"] == "custom")
        assert provider["health"]["status"] == "paused"
        assert provider["health"]["errors"][0]["error_code"] == "insufficient_quota"

        models = bridge.view_models()
        model = next(row for row in models if row["ref"] == "custom/manual-model")
        assert model["health"]["status"] == "paused"
        assert model["health"]["next_probe_at"]

        # 改配渠道后旧冷却立即复位，下一次调用可立即探测。
        status, body = bridge.update_provider(
            "custom", {"base_url": "http://127.0.0.1:19001/v1"})
        assert status == 200, body
        assert health.provider_health("custom")["status"] == "ok"
        assert health.model_state("custom", "manual-model") is None
    finally:
        health.configure(None)


def test_set_role_rejects_an_unknown_role(tmp_path):
    bridge, callbacks = _bridge(tmp_path)
    status, body = bridge.upsert_model({"provider": "custom", "model": "manual-model"})
    assert status == 201, body
    callbacks.clear()

    status, body = bridge.set_role("memory_extract", "custom/manual-model")

    assert status == 400, body
    assert body["error"].startswith("未知 role：memory_extract")
    assert "memory_extract" not in body["error"].partition("装配根已知角色：")[2]
    overlay = yaml.safe_load(
        (tmp_path / "models.local.yaml").read_text(encoding="utf-8"))
    assert "memory_extract" not in overlay["roles"]
    assert callbacks == []


# ----------------------------------------------------- 渠道显示名（display_name）
#
# 纪律：name 是内部 ID（配置键/密钥键/模型 ref/健康键/向量空间身份/URL 路径），
# 创建后不可改；display_name 只进视图与 UI，可中文、可空（回落 id）、可重名。


def _display_bridge(tmp_path: Path, *, providers=None, roles=None):
    """带既有 provider 的桥：tracked 提供渠道，overlay 为空。"""
    tracked = tmp_path / "models.yaml"
    tracked.write_text(
        yaml.safe_dump({
            "config_version": 1,
            "providers": providers or {
                "custom": {
                    "base_url": "http://127.0.0.1:19000/v1",
                    "api_key": "",
                },
            },
            "roles": roles or {},
        }, allow_unicode=True),
        encoding="utf-8",
    )
    overlay = tmp_path / "models.local.yaml"
    overlay.write_text(
        "config_version: 1\nproviders: {}\nroles: {}\n", encoding="utf-8")
    callbacks: list[dict] = []
    bridge = ProviderAdminBridge(
        overlay,
        tracked_path=tracked,
        environ={},
        reload_hook=lambda: callbacks.append({"reload": True}),
        client_factory=lambda **kwargs: callbacks.append(kwargs),
    )
    return bridge, callbacks


def _row(bridge: ProviderAdminBridge, provider_id: str) -> dict:
    return next(row for row in bridge.view_providers() if row["id"] == provider_id)


def _overlay_doc(tmp_path: Path) -> dict:
    return yaml.safe_load(
        (tmp_path / "models.local.yaml").read_text(encoding="utf-8"))


def test_display_name_defaults_to_the_internal_id_for_old_configs(tmp_path):
    """旧配置（无 display_name）零迁移：显示名回落 id，行里同时给出 id。"""
    bridge, _callbacks = _display_bridge(tmp_path)

    row = _row(bridge, "custom")

    assert row["name"] == "custom"
    assert row["id"] == "custom"
    assert row["display_name"] == "custom"


def test_rename_only_changes_display_name_and_keeps_every_identity(tmp_path):
    """改名 = 只写 display_name：密钥键/模型绑定/健康键/向量空间身份全不动。"""
    from src.storage.pg_vector_store import VectorSpace

    runtime_secrets.RuntimeSecretStore(
        tmp_path / "secrets.local.yaml").set("providers", "custom", "sk-keep-me")
    bridge, callbacks = _display_bridge(
        tmp_path,
        providers={"custom": {
            "base_url": "http://127.0.0.1:19000/v1",
            "api_key_ref": "runtime:providers/custom",
        }},
        roles={"chat": "custom/model-a"},
    )
    assert bridge.upsert_model({"provider": "custom", "model": "model-a"})[0] == 201
    callbacks.clear()
    before = bridge.merged_document()
    space_before = VectorSpace(
        model="model-a", dimensions=8, provider=_row(bridge, "custom")["id"]).space_id

    status, body = bridge.update_provider("custom", {"display_name": "  我的 Kimi 主力  "})

    assert status == 200, body
    row = _row(bridge, "custom")
    assert row["display_name"] == "我的 Kimi 主力"  # trim 后落盘
    assert row["name"] == row["id"] == "custom"
    assert row["api_key_set"] is True  # 密钥键仍是 id，Key 照旧可解析
    after = bridge.merged_document()
    assert after["roles"] == before["roles"] == {"chat": "custom/model-a"}
    assert set(after["providers"]) == set(before["providers"]) == {"custom"}
    for doc in (before, after):
        doc["providers"]["custom"].pop("display_name", None)
    assert after == before  # base_url/api_key_ref/其余顶层键逐字不变
    assert _overlay_doc(tmp_path)["providers"]["custom"]["api_key_ref"] == \
        "runtime:providers/custom"
    assert runtime_secrets.RuntimeSecretStore(
        tmp_path / "secrets.local.yaml").get("runtime:providers/custom") == "sk-keep-me"
    assert [model["ref"] for model in bridge.view_models()] == ["custom/model-a"]
    assert VectorSpace(
        model="model-a", dimensions=8, provider=row["id"]).space_id == space_before
    assert callbacks == []  # 不触发 client_factory / reload_hook


def test_display_name_update_does_not_clear_health_or_reload(tmp_path):
    from src.llm import health

    health.configure(tmp_path)
    try:
        bridge, callbacks = _display_bridge(tmp_path)
        health.record_failure("custom", "model-a", health.FailureInfo(
            error_code="insufficient_quota",
            error_source="billing",
            retryable=False,
            pause=True,
            http_status=403,
            provider_code="insufficient_quota",
            message="Free quota exhausted",
            retry_after_s=60,
        ))
        callbacks.clear()

        status, body = bridge.update_provider("custom", {"display_name": "备用渠道"})

        assert status == 200, body
        assert callbacks == []
        assert health.provider_health("custom")["status"] == "paused"
    finally:
        health.configure(None)


def test_blank_display_name_falls_back_to_the_internal_id(tmp_path):
    bridge, _callbacks = _display_bridge(tmp_path)
    assert bridge.update_provider("custom", {"display_name": "别名"})[0] == 200

    status, body = bridge.update_provider("custom", {"display_name": "   "})

    assert status == 200, body
    assert "display_name" not in _overlay_doc(tmp_path)["providers"]["custom"]
    assert _row(bridge, "custom")["display_name"] == "custom"


def test_duplicate_display_names_are_allowed_and_disambiguated_by_id(tmp_path):
    """重名策略（设计文档 §3.1）：显示名不要求唯一，前端用 id 消歧。"""
    bridge, _callbacks = _display_bridge(tmp_path, providers={
        "kimi": {"base_url": "https://api.moonshot.cn/v1", "api_key": ""},
        "kimi_2": {"base_url": "https://api.moonshot.ai/v1", "api_key": ""},
    })
    assert bridge.update_provider("kimi", {"display_name": "Kimi"})[0] == 200
    assert bridge.update_provider("kimi_2", {"display_name": "Kimi"})[0] == 200

    rows = {row["id"]: row["display_name"] for row in bridge.view_providers()}

    assert rows == {"kimi": "Kimi", "kimi_2": "Kimi"}


@pytest.mark.parametrize(("value", "expected"), [
    ("换行\n注入", "控制字符"),
    ("制表\t符", "控制字符"),
    ("x" * 41, "过长"),
    (123, "字符串"),
])
def test_display_name_validation_rejects_control_chars_and_overlong(
        tmp_path, value, expected):
    bridge, callbacks = _display_bridge(tmp_path)

    status, body = bridge.update_provider("custom", {"display_name": value})

    assert status == 400, body
    assert expected in body["error"]
    # 拒绝路径零落盘（覆盖层 providers 段不新增条目）
    assert "custom" not in (_overlay_doc(tmp_path).get("providers") or {})
    assert callbacks == []


def test_internal_id_cannot_be_renamed_through_put(tmp_path):
    bridge, _callbacks = _display_bridge(tmp_path)

    for field in ("name", "id"):
        status, body = bridge.update_provider("custom", {field: "other"})
        assert status == 400, body
        assert "不可修改" in body["error"] and "display_name" in body["error"]

    # 与路径相同的 name 不算改 ID（旧客户端回显整行也不被拒）
    status, body = bridge.update_provider(
        "custom", {"name": "custom", "display_name": "别名"})
    assert status == 200, body


def test_add_provider_accepts_optional_display_name_and_old_payload(tmp_path):
    bridge, _callbacks = _display_bridge(tmp_path)

    status, body = bridge.add_provider({
        "name": "kimi",
        "base_url": "https://api.moonshot.cn/v1",
        "api_key": "sk-kimi-secret",
        "display_name": "Kimi 主力",
    })
    assert status == 201, body
    row = _row(bridge, "kimi")
    assert row["display_name"] == "Kimi 主力"
    assert "sk-kimi-secret" not in str(bridge.view_providers())

    # 旧客户端只传 name/base_url/api_key：照旧可用，显示名回落 id
    status, body = bridge.add_provider({
        "name": "dashscope",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "api_key": "sk-dashscope-secret",
    })
    assert status == 201, body
    assert _row(bridge, "dashscope")["display_name"] == "dashscope"


# ----------------------------------------------------- 渠道预设（数据层）


def test_tracked_channel_presets_are_flat_and_ordered(tmp_path):
    """tracked 预设：API 与套餐平铺同一数组，顺序固定，只含事实字段。"""
    bridge, _callbacks = _display_bridge(tmp_path)

    data = bridge.view_channel_presets()

    assert data["schema_version"] == 1
    assert [preset["id"] for preset in data["presets"]] == [
        "kimi", "kimi_code", "deepseek", "qwen", "qwen_coding", "glm", "glm_coding"]
    assert [preset["label"] for preset in data["presets"]] == [
        "Kimi API", "Kimi Code", "DeepSeek API", "Qwen API", "Qwen Coding",
        "GLM API", "GLM Coding"]
    kimi = data["presets"][0]
    assert kimi["vendor"] == "moonshot"
    assert kimi["base_url"] == "https://api.moonshot.cn/v1"
    assert kimi["auth"] == "bearer"
    assert kimi["model_list"]["endpoint"] == "/v1/models"
    assert kimi["model_list"]["confirmed"] is True
    # 套餐是普通预设：专用地址，靠 label 区分，没有说明/推荐式字段
    kimi_code = next(item for item in data["presets"] if item["id"] == "kimi_code")
    assert kimi_code["base_url"] == "https://api.kimi.com/coding/v1"
    for preset in data["presets"]:
        assert set(preset) == {
            "id", "label", "vendor", "base_url", "auth", "model_list"}
        assert set(preset["model_list"]) == {
            "strategy", "endpoint", "models", "confirmed"}
    # 未核实的模型列表接口必须留空（不猜）
    for preset_id in ("qwen", "glm", "kimi_code", "qwen_coding", "glm_coding"):
        preset = next(item for item in data["presets"] if item["id"] == preset_id)
        assert preset["model_list"]["endpoint"] is None
        assert preset["model_list"]["confirmed"] is False
    assert "plans" not in data
    text = (paths.TRACKED_CONFIG_DIR / "channel_presets.yaml").read_text(encoding="utf-8")
    assert "sk-" not in text  # 预设零密钥


def test_channel_presets_degrade_to_empty_on_bad_file(tmp_path):
    presets = tmp_path / "channel_presets.yaml"
    presets.write_text("presets: [broken\n", encoding="utf-8")
    bridge = ProviderAdminBridge(
        tmp_path / "models.local.yaml", presets_path=presets, environ={})

    assert bridge.view_channel_presets() == {"schema_version": 1, "presets": []}


def test_channel_presets_reject_an_unconfirmed_model_list_endpoint(tmp_path):
    """schema 层兜底：未核实（confirmed=false）的模型列表接口不许写 endpoint。"""
    presets = tmp_path / "channel_presets.yaml"
    presets.write_text(
        "schema_version: 1\n"
        "presets:\n"
        "  - id: kimi\n"
        "    label: Kimi API\n"
        "    vendor: moonshot\n"
        "    base_url: https://api.moonshot.cn/v1\n"
        "    auth: bearer\n"
        "    model_list:\n"
        "      strategy: manual\n"
        "      endpoint: /models\n"
        "      models: []\n"
        "      confirmed: false\n",
        encoding="utf-8",
    )
    bridge = ProviderAdminBridge(
        tmp_path / "models.local.yaml", presets_path=presets, environ={})

    assert bridge.view_channel_presets()["presets"] == []


def test_channel_presets_reject_extra_explanatory_fields(tmp_path):
    """只收事实字段：note/docs_url/warning/terms_url 等说明字段属 schema 外键。"""
    presets = tmp_path / "channel_presets.yaml"
    presets.write_text(
        "schema_version: 1\n"
        "presets:\n"
        "  - id: kimi\n"
        "    label: Kimi API\n"
        "    vendor: moonshot\n"
        "    base_url: https://api.moonshot.cn/v1\n"
        "    auth: bearer\n"
        "    note: 说明字段已移除\n"
        "    model_list:\n"
        "      strategy: api\n"
        "      endpoint: /v1/models\n"
        "      models: []\n"
        "      confirmed: true\n",
        encoding="utf-8",
    )
    bridge = ProviderAdminBridge(
        tmp_path / "models.local.yaml", presets_path=presets, environ={})

    assert bridge.view_channel_presets()["presets"] == []


def test_channel_presets_http_endpoint_returns_the_schema(tmp_path):
    bridge, _callbacks = _display_bridge(tmp_path)
    client = TestClient(WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), provider_admin=bridge).app)

    response = client.get("/config/channel-presets")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"schema_version", "presets"}
    assert [preset["id"] for preset in body["presets"]] == [
        "kimi", "kimi_code", "deepseek", "qwen", "qwen_coding", "glm", "glm_coding"]
    assert all(set(preset) == {
        "id", "label", "vendor", "base_url", "auth", "model_list",
    } for preset in body["presets"])
    assert all(set(preset["model_list"]) == {
        "strategy", "endpoint", "models", "confirmed",
    } for preset in body["presets"])
    assert "api_key" not in response.text


# ----------------------------------------------------- 渠道/模型启停（enabled）


def test_views_expose_enabled_defaulting_true_for_old_configs(tmp_path):
    bridge, _callbacks = _bridge(tmp_path)
    assert _row(bridge, "custom")["enabled"] is True

    status, body = bridge.upsert_model({"provider": "custom", "model": "m1"})
    assert status == 201, body
    assert body["model"]["enabled"] is True
    assert bridge.view_models()[0]["enabled"] is True
    # 新建且未指定 enabled 不写键：旧配置形状零迁移
    assert "enabled" not in _overlay_doc(tmp_path)["model_library"]["custom/m1"]

    # 编辑旧条目（无 enabled 键）的标签/价格也不会凭空写 enabled 键
    status, body = bridge.upsert_model({
        "provider": "custom", "model": "m1", "category": "视觉",
        "input_modalities": ["文本", "图片"], "output_modalities": ["文本"],
        "price": {"input": 2},
    })
    assert status == 200, body
    assert body["model"]["enabled"] is True
    assert "enabled" not in _overlay_doc(tmp_path)["model_library"]["custom/m1"]


def test_provider_enabled_toggle_persists_reloads_and_clears_health(tmp_path):
    from src.llm import health

    health.configure(tmp_path)
    try:
        bridge, callbacks = _bridge(tmp_path)
        assert bridge.upsert_model({"provider": "custom", "model": "m1"})[0] == 201
        health.record_failure("custom", "m1", health.FailureInfo(
            error_code="insufficient_quota", error_source="billing",
            retryable=False, pause=True, http_status=403,
        ))
        callbacks.clear()

        status, body = bridge.update_provider("custom", {"enabled": False})

        assert status == 200, body
        assert _row(bridge, "custom")["enabled"] is False
        assert _overlay_doc(tmp_path)["providers"]["custom"]["enabled"] is False
        assert callbacks == [{"reload": True}]
        assert health.provider_health("custom")["status"] == "ok"

        callbacks.clear()
        status, body = bridge.update_provider("custom", {"enabled": True})

        assert status == 200, body
        assert _row(bridge, "custom")["enabled"] is True
        assert _overlay_doc(tmp_path)["providers"]["custom"]["enabled"] is True
        assert callbacks == [{"reload": True}]
    finally:
        health.configure(None)


@pytest.mark.parametrize("bad", ["false", 0, 1, None, [], {}])
def test_provider_enabled_rejects_non_boolean_without_write_or_reload(tmp_path, bad):
    bridge, callbacks = _bridge(tmp_path)

    status, body = bridge.update_provider("custom", {"enabled": bad})

    assert status == 400, body
    assert "enabled" in body["error"] and "布尔" in body["error"]
    assert "custom" not in (_overlay_doc(tmp_path).get("providers") or {})
    assert callbacks == []


def test_provider_update_without_enabled_keeps_existing_value(tmp_path):
    bridge, callbacks = _bridge(tmp_path)
    assert bridge.update_provider("custom", {"enabled": False})[0] == 200
    callbacks.clear()

    # 只改显示名：保留停用状态，且不触发热载
    status, body = bridge.update_provider("custom", {"display_name": "备用渠道"})

    assert status == 200, body
    row = _row(bridge, "custom")
    assert row["enabled"] is False
    assert row["display_name"] == "备用渠道"
    assert callbacks == []
    overlay_entry = _overlay_doc(tmp_path)["providers"]["custom"]
    assert overlay_entry["enabled"] is False
    assert overlay_entry["display_name"] == "备用渠道"

    # 改地址：同样不能悄悄重新启用
    status, body = bridge.update_provider("custom", {"base_url": "http://127.0.0.1:19001/v1"})
    assert status == 200, body
    assert _row(bridge, "custom")["enabled"] is False
    assert _overlay_doc(tmp_path)["providers"]["custom"]["enabled"] is False


def test_add_provider_accepts_enabled_and_rejects_non_boolean(tmp_path):
    bridge, _callbacks = _bridge(tmp_path)

    status, body = bridge.add_provider({
        "name": "kimi", "base_url": "https://api.moonshot.cn/v1",
        "api_key": "sk-test", "enabled": False,
    })
    assert status == 201, body
    assert _row(bridge, "kimi")["enabled"] is False
    assert _overlay_doc(tmp_path)["providers"]["kimi"]["enabled"] is False

    status, body = bridge.add_provider({
        "name": "glm", "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "api_key": "sk-test", "enabled": "false",
    })
    assert status == 400, body
    assert "enabled" in body["error"]
    assert all(row["id"] != "glm" for row in bridge.view_providers())
    assert "glm" not in (_overlay_doc(tmp_path).get("providers") or {})


def test_model_enabled_toggle_persists_and_only_changed_toggle_reloads(tmp_path):
    from src.llm import health

    health.configure(tmp_path)
    try:
        bridge, callbacks = _bridge(tmp_path)
        callbacks.clear()

        status, body = bridge.upsert_model({
            "provider": "custom", "model": "m1", "category": "文本",
            "input_modalities": ["文本"], "output_modalities": ["文本"],
            "price": {"input": 1}, "enabled": False,
        })

        assert status == 201, body
        assert body["model"]["enabled"] is False
        assert _overlay_doc(tmp_path)["model_library"]["custom/m1"]["enabled"] is False
        assert callbacks == [{"reload": True}]

        # 编辑标签/价格（不带 enabled）必须保留停用状态，且不触发热载
        callbacks.clear()
        status, body = bridge.upsert_model({
            "provider": "custom", "model": "m1", "category": "视觉",
            "input_modalities": ["文本", "图片"], "output_modalities": ["文本"],
            "price": {"input": 2},
        })
        assert status == 200, body
        assert body["model"]["enabled"] is False
        assert body["model"]["category"] == "视觉"
        overlay_entry = _overlay_doc(tmp_path)["model_library"]["custom/m1"]
        assert overlay_entry["enabled"] is False
        assert overlay_entry["price"]["input"] == 2
        assert callbacks == []

        # 重新启用：触发重载并清该模型健康
        health.record_failure("custom", "m1", health.FailureInfo(
            error_code="insufficient_quota", error_source="billing",
            retryable=False, pause=True, http_status=403,
        ))
        status, body = bridge.upsert_model({
            "provider": "custom", "model": "m1", "category": "视觉",
            "input_modalities": ["文本", "图片"], "output_modalities": ["文本"],
            "price": {"input": 2}, "enabled": True,
        })
        assert status == 200, body
        assert body["model"]["enabled"] is True
        assert callbacks == [{"reload": True}]
        assert health.model_state("custom", "m1") is None
    finally:
        health.configure(None)


@pytest.mark.parametrize("bad", ["false", 0, 1, None, [], {}])
def test_model_enabled_rejects_non_boolean_without_write_or_reload(tmp_path, bad):
    bridge, callbacks = _bridge(tmp_path)
    callbacks.clear()

    status, body = bridge.upsert_model({
        "provider": "custom", "model": "m1", "enabled": bad,
    })

    assert status == 400, body
    assert "enabled" in body["error"] and "布尔" in body["error"]
    assert "model_library" not in _overlay_doc(tmp_path)
    assert callbacks == []


def test_set_role_refuses_disabled_provider_or_model(tmp_path):
    bridge, callbacks = _bridge(tmp_path)
    assert bridge.upsert_model({"provider": "custom", "model": "m1"})[0] == 201
    assert bridge.update_provider("custom", {"enabled": False})[0] == 200
    callbacks.clear()

    status, body = bridge.set_role("chat", "custom/m1")

    assert status == 400, body
    assert "已停用" in body["error"] and "custom" in body["error"]
    assert _overlay_doc(tmp_path)["roles"] == {}
    assert callbacks == []

    assert bridge.update_provider("custom", {"enabled": True})[0] == 200
    assert bridge.upsert_model({
        "provider": "custom", "model": "m1", "enabled": False,
    })[0] == 200
    callbacks.clear()

    status, body = bridge.set_role("chat", "custom/m1")

    assert status == 400, body
    assert "custom/m1 已停用" in body["error"]
    assert _overlay_doc(tmp_path)["roles"] == {}
    assert callbacks == []

    assert bridge.upsert_model({
        "provider": "custom", "model": "m1", "enabled": True,
    })[0] == 200
    status, body = bridge.set_role("chat", "custom/m1")
    assert status == 200, body
    assert _overlay_doc(tmp_path)["roles"]["chat"] == "custom/m1"


def test_list_models_reports_provider_enabled_flag(tmp_path):
    def _make(enabled=None):
        tracked = tmp_path / "models.yaml"
        provider = {"base_url": "http://127.0.0.1:19000/v1", "api_key": "local-noop"}
        if enabled is not None:
            provider["enabled"] = enabled
        tracked.write_text(yaml.safe_dump({
            "config_version": 1, "providers": {"custom": provider}, "roles": {},
        }, allow_unicode=True), encoding="utf-8")
        overlay = tmp_path / "models.local.yaml"
        overlay.write_text("config_version: 1\nproviders: {}\nroles: {}\n", encoding="utf-8")
        bridge = ProviderAdminBridge(
            overlay, tracked_path=tracked, environ={},
            http_get=lambda url, **kwargs: {"data": [{"id": "m1"}, {"id": "m2"}]},
        )
        return bridge

    status, body = asyncio.run(_make().list_models("custom"))
    assert status == 200, body
    assert body == {"models": ["m1", "m2"], "enabled": True}

    status, body = asyncio.run(_make(enabled=False).list_models("custom"))
    assert status == 200, body
    assert body["models"] == ["m1", "m2"]
    assert body["enabled"] is False


# ------------------------------------------- 价格币种 / 谷时价 / 渠道计费方式


def test_model_price_currency_and_off_peak_persist_and_round_trip(tmp_path):
    bridge, _callbacks = _bridge(tmp_path)

    status, body = bridge.upsert_model({
        "provider": "custom", "model": "m1", "category": "文本",
        "price": {
            "currency": "USD", "input": 0.66, "output": 1.98,
            "cache_hit_5m": 0.022,
            "off_peak": {"input": 0.33, "output": 0.99, "cache_hit_5m": 0.011},
        },
    })

    assert status == 201, body
    price = body["model"]["price"]
    assert price["currency"] == "USD"
    assert price["off_peak"]["input"] == 0.33
    stored = _overlay_doc(tmp_path)["model_library"]["custom/m1"]["price"]
    assert stored["currency"] == "USD"
    assert stored["off_peak"]["output"] == 0.99
    assert bridge.view_models()[0]["price"]["currency"] == "USD"

    # 旧配置/旧客户端缺 currency → 默认人民币；缺 off_peak → 无谷时价
    status, body = bridge.upsert_model({
        "provider": "custom", "model": "m2", "price": {"input": 2}})
    assert status == 201, body
    assert body["model"]["price"]["currency"] == "CNY"
    assert body["model"]["price"]["off_peak"] is None


def test_old_client_editing_price_keeps_currency_and_off_peak(tmp_path):
    bridge, _callbacks = _bridge(tmp_path)
    assert bridge.upsert_model({
        "provider": "custom", "model": "m1",
        "price": {"currency": "USD", "input": 1, "output": 2,
                  "off_peak": {"input": 0.5, "output": 1}},
    })[0] == 201

    # 旧客户端（0.11.0）只提交五档数字：保留币种与谷时价
    status, body = bridge.upsert_model({
        "provider": "custom", "model": "m1",
        "price": {"input": 3, "output": 4,
                  "cache_write": None, "cache_hit_5m": None, "cache_hit_1h": None},
    })
    assert status == 200, body
    assert body["model"]["price"]["currency"] == "USD"
    assert body["model"]["price"]["off_peak"]["input"] == 0.5
    assert body["model"]["price"]["input"] == 3

    # 新客户端显式给 off_peak: null 才清空；显式 currency 才切换
    status, body = bridge.upsert_model({
        "provider": "custom", "model": "m1",
        "price": {"currency": "CNY", "input": 2, "output": 8, "off_peak": None},
    })
    assert status == 200, body
    assert body["model"]["price"]["currency"] == "CNY"
    assert body["model"]["price"]["off_peak"] is None
    assert "off_peak" not in _overlay_doc(tmp_path)["model_library"]["custom/m1"]["price"]


@pytest.mark.parametrize("price,needle", [
    ({"currency": "EUR"}, "currency"),
    ({"off_peak": "bad"}, "off_peak"),
    ({"off_peak": {"input": -1}}, "off_peak.input"),
])
def test_model_price_rejects_bad_currency_or_off_peak(tmp_path, price, needle):
    bridge, callbacks = _bridge(tmp_path)

    status, body = bridge.upsert_model({
        "provider": "custom", "model": "m1", "price": price})

    assert status == 400, body
    assert needle in body["error"]
    assert "model_library" not in _overlay_doc(tmp_path)
    assert callbacks == []


def test_provider_billing_defaults_api_and_persists_without_reload(tmp_path):
    bridge, callbacks = _bridge(tmp_path)
    assert _row(bridge, "custom")["billing"] == "api"

    status, body = bridge.update_provider("custom", {"billing": "plan"})
    assert status == 200, body
    assert _row(bridge, "custom")["billing"] == "plan"
    assert _overlay_doc(tmp_path)["providers"]["custom"]["billing"] == "plan"
    assert callbacks == []  # 计费方式只影响统计，不触发热载

    status, body = bridge.update_provider("custom", {"billing": "api"})
    assert status == 200, body
    assert _row(bridge, "custom")["billing"] == "api"
    assert "billing" not in _overlay_doc(tmp_path)["providers"]["custom"]
    assert callbacks == []

    status, body = bridge.update_provider("custom", {"billing": "free"})
    assert status == 400, body
    assert "billing" in body["error"]


def test_add_provider_accepts_billing_and_rejects_invalid(tmp_path):
    bridge, _callbacks = _bridge(tmp_path)

    status, body = bridge.add_provider({
        "name": "kimi_code", "base_url": "https://api.kimi.com/coding/v1",
        "api_key": "sk-test", "billing": "plan",
    })
    assert status == 201, body
    assert _row(bridge, "kimi_code")["billing"] == "plan"

    status, body = bridge.add_provider({
        "name": "bad", "base_url": "https://api.example.test/v1",
        "api_key": "sk-test", "billing": "free",
    })
    assert status == 400, body
    assert "bad" not in (_overlay_doc(tmp_path).get("providers") or {})


# ---------------------------------------------------------- 参考价与价目快照


_REFERENCE_DOC = {
    "deepseek": {
        "id": "deepseek", "api": "https://api.deepseek.com",
        "models": {
            "deepseek-v4-pro": {"cost": {
                "input": 0.66, "output": 1.98, "cache_read": 0.022}},
        },
    },
    "moonshotai-cn": {
        "id": "moonshotai-cn", "api": "https://api.moonshot.cn/v1",
        "models": {
            "kimi-k3.1-pro": {"cost": {
                "input": 1.94, "output": 10.1, "cache_read": 0.19,
                "cache_write": 1.94}},
        },
    },
}


def _reference_bridge(tmp_path: Path, http_get):
    tracked = tmp_path / "models.yaml"
    tracked.write_text(yaml.safe_dump({
        "config_version": 1, "providers": {}, "roles": {},
    }, allow_unicode=True), encoding="utf-8")
    overlay = tmp_path / "models.local.yaml"
    overlay.write_text("config_version: 1\nproviders: {}\nroles: {}\n", encoding="utf-8")
    bridge = ProviderAdminBridge(
        overlay, tracked_path=tracked, environ={}, http_get=http_get)
    assert bridge.add_provider({
        "name": "deepseek", "base_url": "https://api.deepseek.com",
        "api_key": "sk-test"})[0] == 201
    assert bridge.add_provider({
        "name": "kimi", "base_url": "https://api.moonshot.cn/v1",
        "api_key": "sk-test"})[0] == 201
    return bridge


def test_lookup_prices_maps_models_dev_and_caches(tmp_path):
    calls: list[dict] = []

    def fake_get(url, **kwargs):
        calls.append({"url": url, **kwargs})
        return 200, _REFERENCE_DOC

    bridge = _reference_bridge(tmp_path, fake_get)

    status, body = asyncio.run(bridge.lookup_prices({
        "provider": "deepseek", "models": ["deepseek-v4-pro", "missing"]}))
    assert status == 200, body
    assert body["source"] == "models.dev" and body["available"] is True
    assert body["matched_provider"] == "deepseek"
    assert body["missing"] == ["missing"]
    entry = body["prices"]["deepseek-v4-pro"]
    assert entry["currency"] == "USD"
    # 峰时 = models.dev 基础价（谷时）×2
    assert entry["price"]["input"] == 1.32
    assert entry["price"]["output"] == 3.96
    assert entry["price"]["cache_hit_5m"] == 0.044
    assert entry["off_peak"]["input"] == 0.66
    assert entry["off_peak"]["output"] == 1.98
    assert entry["off_peak"]["cache_hit_5m"] == 0.022
    assert len(calls) == 1 and calls[0]["url"] == "https://models.dev/api.json"

    status, body = asyncio.run(bridge.lookup_prices({
        "provider": "kimi", "models": ["kimi-k3.1-pro"]}))
    assert status == 200, body
    assert body["matched_provider"] == "moonshotai-cn"
    kimi = body["prices"]["kimi-k3.1-pro"]
    assert kimi["price"]["input"] == 1.94
    assert kimi["price"]["cache_hit_5m"] == 0.19
    assert kimi["price"]["cache_write"] == 1.94
    assert kimi["off_peak"] is None
    assert len(calls) == 1  # 进程内缓存命中，不重复拉取


def test_lookup_prices_degrades_when_source_unavailable_or_bad_payload(tmp_path):
    attempts: list[int] = []

    def failing_get(url, **kwargs):
        attempts.append(1)
        raise RuntimeError("network down")

    bridge = _reference_bridge(tmp_path, failing_get)
    status, body = asyncio.run(bridge.lookup_prices({
        "provider": "deepseek", "models": ["deepseek-v4-pro"]}))
    assert status == 200, body
    assert body["available"] is False and body["prices"] == {}
    assert body["missing"] == ["deepseek-v4-pro"]
    assert body["note"]
    # 失败后的冷却窗口内不再重复等待上游
    asyncio.run(bridge.lookup_prices({
        "provider": "deepseek", "models": ["deepseek-v4-pro"]}))
    assert len(attempts) == 1

    status, body = asyncio.run(bridge.lookup_prices({
        "provider": "ghost", "models": ["m"]}))
    assert status == 404, body
    status, body = asyncio.run(bridge.lookup_prices({
        "provider": "deepseek", "models": "not-a-list"}))
    assert status == 400, body


def test_lookup_prices_http_endpoint(tmp_path):
    bridge = _reference_bridge(tmp_path, lambda url, **kwargs: (200, _REFERENCE_DOC))
    client = TestClient(WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), provider_admin=bridge).app)

    response = client.post("/config/models/lookup-prices", json={
        "provider": "kimi", "models": ["kimi-k3.1-pro"]})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["matched_provider"] == "moonshotai-cn"
    assert body["prices"]["kimi-k3.1-pro"]["currency"] == "USD"


def test_pricing_snapshot_includes_billing_and_prices(tmp_path):
    bridge, _callbacks = _bridge(tmp_path)
    assert bridge.update_provider("custom", {"billing": "plan"})[0] == 200
    assert bridge.upsert_model({
        "provider": "custom", "model": "m1",
        "price": {"currency": "USD", "input": 1, "output": 2,
                  "off_peak": {"input": 0.5}},
    })[0] == 201

    snapshot = bridge.pricing_snapshot()

    assert snapshot["providers"]["custom"]["billing"] == "plan"
    assert snapshot["models"]["custom/m1"]["currency"] == "USD"
    assert snapshot["models"]["custom/m1"]["off_peak"]["input"] == 0.5


def test_views_reuse_cached_yaml_until_files_change(tmp_path, monkeypatch):
    """配置没变时多个视图共用同一份解析结果；文件内容变了才重新解析。"""
    import src.llm.provider_admin as admin

    bridge, _callbacks = _bridge(tmp_path)
    real_load = admin.yaml.safe_load
    calls: list[int] = []

    def counting_load(text):
        calls.append(1)
        return real_load(text)

    monkeypatch.setattr(admin.yaml, "safe_load", counting_load)
    bridge.merged_document()
    bridge.view_providers()
    bridge.view_models()
    bridge.view_roles()
    assert len(calls) == 2  # 覆盖层与 tracked 各解析一次

    overlay = tmp_path / "models.local.yaml"
    overlay.write_text(
        "config_version: 1\nproviders: {}\nroles:\n  chat: custom/model-a\n",
        encoding="utf-8",
    )
    assert bridge.view_roles() == {"chat": "custom/model-a"}
    assert len(calls) == 3  # 外部改动覆盖层后重新解析一次


def test_cached_views_follow_writes_without_stale_data(tmp_path):
    """写入后下一次读取立即看到新内容（缓存不能被旧数据或写入中的对象污染）。"""
    bridge, _callbacks = _bridge(tmp_path)
    assert bridge.view_providers()[0]["name"] == "custom"

    assert bridge.upsert_model({"provider": "custom", "model": "m1"})[0] == 201
    assert [model["ref"] for model in bridge.view_models()] == ["custom/m1"]
    assert bridge.set_role("chat", "custom/m1")[0] == 200
    assert bridge.view_roles() == {"chat": "custom/m1"}
    assert bridge.update_provider("custom", {"display_name": "改名"})[0] == 200
    row = next(row for row in bridge.view_providers() if row["name"] == "custom")
    assert row["display_name"] == "改名"
