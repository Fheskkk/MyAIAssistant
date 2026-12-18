"""PG-only 存储形态配置：缺省、非法值拒绝与启动写回。"""

from __future__ import annotations

import pytest

from src.storage.config import (
    apply_storage_defaults,
    redact_dsn,
    resolve_storage_config,
)


def test_defaults_are_postgres_and_filesystem():
    config = resolve_storage_config({})

    assert config.event == "postgres"
    assert config.knowledge == "postgres"
    assert config.retrieval == "postgres"
    assert config.asset == "filesystem"
    assert config.schema == "public"
    assert config.dsn.startswith("postgresql://")
    assert "postgresql://" not in repr(config)  # DSN 不进入 repr/日志


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("ASSISTANT_EVENT_STORE", "sqlite"),
        ("ASSISTANT_KNOWLEDGE_STORE", "s3"),
        ("ASSISTANT_RETRIEVAL_STORE", "faiss"),
    ],
)
def test_unknown_storage_values_are_rejected(key, value):
    with pytest.raises(ValueError, match="仅支持 postgres"):
        resolve_storage_config({key: value})


def test_apply_storage_defaults_writes_missing_switches():
    env: dict[str, str] = {}
    apply_storage_defaults(env)

    assert env["ASSISTANT_EVENT_STORE"] == "postgres"
    assert env["ASSISTANT_KNOWLEDGE_STORE"] == "postgres"
    assert env["ASSISTANT_RETRIEVAL_STORE"] == "postgres"


def test_apply_storage_defaults_keeps_explicit_values_and_rejects_unknown():
    env = {"ASSISTANT_EVENT_STORE": "postgres", "ASSISTANT_RETRIEVAL_STORE": "postgres"}
    apply_storage_defaults(env)
    assert env["ASSISTANT_KNOWLEDGE_STORE"] == "postgres"

    with pytest.raises(ValueError, match="仅支持 postgres"):
        apply_storage_defaults({"ASSISTANT_EVENT_STORE": "sqlite"})


def test_redact_dsn_removes_credentials():
    text = "connect failed: postgresql://assistant:secret@127.0.0.1:55432/assistant"
    redacted = redact_dsn(text)

    assert "secret" not in redacted
    assert "assistant:secret" not in redacted
    assert "postgresql://***" in redacted
