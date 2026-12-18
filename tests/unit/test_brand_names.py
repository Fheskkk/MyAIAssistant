"""独立名称记录（src.brand.names）：校验、读写、revision 冲突与首次初始化。

只使用 tmp_path 合成数据根（flock，Linux/WSL 才有 fcntl）。
"""

from __future__ import annotations

import pytest

from src.brand import names as brand_names
from src.brand.names import (
    DEFAULT_AI_NAME,
    DEFAULT_USER_NAME,
    NameValidationError,
    ensure_names_record,
    read_names,
    validate_name,
    write_names,
)


# --------------------------------------------------------------- validate_name


@pytest.mark.parametrize("value", ["小助手", "a", "x" * 32])
def test_validate_name_accepts_simple_values(value):
    assert validate_name(value, field="ai_name") == value


@pytest.mark.parametrize(
    "value, reason",
    [
        (123, "not_string"),
        ("", "empty"),
        ("   ", "empty"),
        ("x" * 33, "too_long"),
        (".", "reserved"),
        ("..", "reserved"),
        ("a\nb", "forbidden_character"),
        ("a\x01b", "forbidden_character"),
        ("{name}", "forbidden_character"),
        ("a/b", "forbidden_character"),
        ("a\\b", "forbidden_character"),
        ("a\x00b", "forbidden_character"),
    ],
)
def test_validate_name_rejects_invalid_values(value, reason):
    with pytest.raises(NameValidationError) as excinfo:
        validate_name(value, field="ai_name")
    assert excinfo.value.field == "ai_name"
    assert excinfo.value.reason == reason
    assert str(excinfo.value) == "invalid_name"


def test_validate_name_rejects_format_control_category():
    # U+200B ZERO WIDTH SPACE 是 Cf 类别。
    with pytest.raises(NameValidationError) as excinfo:
        validate_name("a​b", field="user_name")
    assert excinfo.value.reason == "forbidden_character"
    assert excinfo.value.field == "user_name"


# --------------------------------------------------------------------- read_names


def test_read_names_missing_record_returns_defaults(tmp_path):
    names = read_names(tmp_path)
    assert names.ai_name == DEFAULT_AI_NAME
    assert names.user_name == DEFAULT_USER_NAME
    assert names.revision == 0
    assert names.state == "default"


def test_read_names_corrupt_record_without_prior_success_falls_back_to_defaults(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "identity_names.json").write_bytes(b"not json")

    names = read_names(tmp_path)
    assert names.ai_name == DEFAULT_AI_NAME
    assert names.user_name == DEFAULT_USER_NAME
    assert names.state == "degraded"


# --------------------------------------------------------------------- write_names


def test_write_names_requires_at_least_one_field(tmp_path):
    with pytest.raises(NameValidationError) as excinfo:
        write_names(tmp_path, actor="user")
    assert excinfo.value.field is None
    assert excinfo.value.reason == "empty_request"


def test_write_names_rejects_ai_name_equal_to_user_name(tmp_path):
    with pytest.raises(NameValidationError) as excinfo:
        write_names(tmp_path, ai_name="同名", user_name="同名", actor="user")
    assert excinfo.value.field == "user_name"
    assert excinfo.value.reason == "same_as_ai_name"


# ----------------------------------------------------------------- ensure_names_record


def test_ensure_names_record_creates_default_names(tmp_path):
    names, created = ensure_names_record(tmp_path)
    assert created is True
    assert names.ai_name == DEFAULT_AI_NAME
    assert names.user_name == DEFAULT_USER_NAME


def test_ensure_names_record_leaves_existing_unreadable_record_alone(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "identity_names.json").write_bytes(b"not json")

    names, created = ensure_names_record(tmp_path)
    assert created is False
    assert names.state == "degraded"
    assert (state_dir / "identity_names.json").read_bytes() == b"not json"


# --------------------------------------------------------- domain_lock contention (F1)


@pytest.fixture
def held_identity_lock(tmp_path, monkeypatch):
    """用第二个文件描述符持有 identity_names 域锁，模拟另一进程正在写入。

    同时把重试间隔/预算调小，让有界重试在测试里快速耗尽，不拖慢用例。
    """
    import fcntl
    import os

    monkeypatch.setattr(brand_names, "_LOCK_RETRY_INTERVAL_S", 0.01)
    monkeypatch.setattr(brand_names, "_LOCK_RETRY_BUDGET_S", 0.05)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(state_dir / "identity_names.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        yield
    finally:
        os.close(fd)


@pytest.mark.skipif(__import__("os").name != "posix", reason="fcntl.flock 仅 POSIX 可用")
def test_ensure_names_record_never_raises_when_lock_is_held(tmp_path, held_identity_lock):
    names, created = ensure_names_record(tmp_path)

    assert created is False
    # 记录尚不存在，锁又拿不到：按现状返回（这里是默认值），docstring 承诺绝不抛出。
    assert names.ai_name == DEFAULT_AI_NAME
