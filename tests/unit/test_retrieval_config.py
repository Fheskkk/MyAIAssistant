"""共享检索配置（retrieval/config）：默认值、tracked 与本机覆盖层逐键继承、非法值回落。

只读 tmp_path 里的合成文件；按环境解析路径的用例把覆盖层根指向 tmp_path，
不会读到本机真实的 memory.local.yaml。
"""

from __future__ import annotations

import pytest
import yaml
from loguru import logger

from src.common import config_version
from src.retrieval.config import RetrievalConfig, load_retrieval_config


def _write(path, retrieval: dict | None = None, **sections) -> None:
    doc: dict = {"config_version": 1, **sections}
    if retrieval is not None:
        doc["retrieval"] = retrieval
    path.write_text(yaml.safe_dump(doc, allow_unicode=True), encoding="utf-8")


def _load(tmp_path, tracked: dict | None = None, local: dict | None = None, **tracked_sections):
    tracked_path, local_path = tmp_path / "memory.yaml", tmp_path / "memory.local.yaml"
    if tracked is not None or tracked_sections:
        _write(tracked_path, tracked, **tracked_sections)
    if local is not None:
        _write(local_path, local)
    return load_retrieval_config(tracked_path=tracked_path, local_path=local_path)


def _warnings():
    messages: list[str] = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")
    return messages, sink


def test_missing_files_give_the_factory_defaults(tmp_path):
    assert _load(tmp_path) == RetrievalConfig()


def test_local_overlay_wins_per_key_and_inherits_the_rest_from_tracked(tmp_path):
    config = _load(
        tmp_path,
        tracked={"rerank": False, "rerank_candidates": 20, "rerank_timeout": 5},
        local={"rerank": True, "embedding_batch_size": 16},
    )

    assert config == RetrievalConfig(
        rerank=True, rerank_candidates=20, rerank_oversample=3, rerank_timeout=5,
        embedding_batch_size=16)


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("rerank", "yes"), ("rerank", 1),
        ("rerank_candidates", 0), ("rerank_candidates", True), ("rerank_candidates", 2.5),
        ("rerank_oversample", -1), ("rerank_oversample", "3"),
        ("rerank_timeout", 0), ("rerank_timeout", "8"), ("rerank_timeout", False),
        ("rerank_protocol", "cohere2"), ("rerank_protocol", 1),
        ("rerank_path", "v1/rerank"), ("rerank_path", 3),
        ("rerank_auth", "token"), ("rerank_auth_header", 7),
        ("embedding_batch_size", None), ("embedding_batch_size", "64"),
        ("embedding_max_input_tokens", None), ("embedding_max_input_tokens", 0),
        ("embedding_max_input_tokens", "512"), ("embedding_max_input_tokens", True),
    ],
)
def test_invalid_value_falls_back_for_that_key_only_and_never_echoes_the_value(tmp_path, key, bad):
    sibling = "rerank_candidates" if key != "rerank_candidates" else "rerank_oversample"
    messages, sink = _warnings()
    try:
        config = _load(tmp_path, tracked={key: bad, sibling: 7})
    finally:
        logger.remove(sink)

    assert getattr(config, key) == getattr(RetrievalConfig(), key)
    assert getattr(config, sibling) == 7
    assert any(f"retrieval.{key} " in message for message in messages)
    if isinstance(bad, str):
        assert not any(bad in message for message in messages)


def test_rerank_protocol_keys_default_to_off_and_are_loaded_verbatim(tmp_path):
    """缺省 = 未配置（协议空串），绝不默认成聊天模型打分；显式配置原样装载。"""
    assert RetrievalConfig().rerank_protocol == ""
    assert RetrievalConfig().rerank_path == ""
    assert RetrievalConfig().rerank_auth == "bearer"

    config = _load(tmp_path, tracked={
        "rerank_protocol": "tei", "rerank_path": "/rerank",
        "rerank_auth": "header", "rerank_auth_header": "api-key"})

    assert (config.rerank_protocol, config.rerank_path, config.rerank_auth,
            config.rerank_auth_header) == ("tei", "/rerank", "header", "api-key")


def test_a_broken_tracked_file_degrades_to_defaults_and_the_overlay_still_applies(tmp_path):
    (tmp_path / "memory.yaml").write_text("retrieval: [unclosed", encoding="utf-8")
    _write(tmp_path / "memory.local.yaml", {"rerank_oversample": 5})
    messages, sink = _warnings()
    try:
        config = load_retrieval_config(
            tracked_path=tmp_path / "memory.yaml", local_path=tmp_path / "memory.local.yaml")
    finally:
        logger.remove(sink)

    assert config == RetrievalConfig(rerank_oversample=5)
    assert any("检索配置不可读" in message for message in messages)


def test_a_non_mapping_file_is_treated_as_empty(tmp_path):
    (tmp_path / "memory.yaml").write_text("- a\n- b\n", encoding="utf-8")

    config = load_retrieval_config(
        tracked_path=tmp_path / "memory.yaml", local_path=tmp_path / "absent.yaml")

    assert config == RetrievalConfig()


def test_a_future_config_version_is_refused_instead_of_silently_downgraded(tmp_path):
    (tmp_path / "memory.yaml").write_text(
        f"config_version: {config_version.CURRENT_CONFIG_VERSION + 1}\nretrieval:\n  rerank: false\n",
        encoding="utf-8")

    with pytest.raises(config_version.ConfigVersionError):
        load_retrieval_config(
            tracked_path=tmp_path / "memory.yaml", local_path=tmp_path / "absent.yaml")


def test_files_are_located_through_the_memory_family_sources(tmp_path):
    """覆盖层根来自环境；tracked 取包内 configs/memory.yaml，它的共享键与代码默认一致。"""
    _write(tmp_path / "memory.local.yaml", {"rerank_candidates": 4})

    config = load_retrieval_config({"ASSISTANT_LOCAL_CONFIG_DIR": str(tmp_path)})

    assert config == RetrievalConfig(rerank_candidates=4)


def test_embedding_input_char_budget_leaves_margin_below_model_limit():
    from src.retrieval.config import embedding_input_char_budget

    assert RetrievalConfig().embedding_max_input_tokens == 512
    assert embedding_input_char_budget(512) == int(512 * 0.9)
    assert embedding_input_char_budget(512) < 512
    assert embedding_input_char_budget(1000) == 900
