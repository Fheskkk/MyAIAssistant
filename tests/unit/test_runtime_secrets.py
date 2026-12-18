"""运行时 Provider 密钥：受限 YAML 存储、引用解析与并发安全。"""

from __future__ import annotations

import os
import stat
import threading
from pathlib import Path

import pytest

from src.common import runtime_secrets


def test_round_trip_update_delete_and_restart(tmp_path):
    path = tmp_path / "secrets.local.yaml"
    store = runtime_secrets.RuntimeSecretStore(path)

    store.set("providers", "custom", "first-secret")
    assert store.get("runtime:providers/custom") == "first-secret"
    assert runtime_secrets.reference("providers", "custom") == "runtime:providers/custom"

    restarted = runtime_secrets.RuntimeSecretStore(path)
    assert restarted.get("runtime:providers/custom") == "first-secret"
    restarted.set("providers", "custom", "second-secret")
    assert runtime_secrets.RuntimeSecretStore(path).get("runtime:providers/custom") == "second-secret"

    restarted.delete("providers", "custom")
    assert runtime_secrets.RuntimeSecretStore(path).get("runtime:providers/custom") is None
    assert "second-secret" not in path.read_text(encoding="utf-8")


def test_missing_file_and_missing_key_return_none(tmp_path):
    store = runtime_secrets.RuntimeSecretStore(tmp_path / "secrets.local.yaml")
    assert store.get("runtime:providers/missing") is None


@pytest.mark.parametrize("reference", [
    "",
    "providers/custom",
    "runtime:",
    "runtime:unknown/custom",
    "runtime:providers/",
    "runtime:providers/../escape",
    "runtime:providers/custom/extra",
    "runtime:providers/UPPER",
    "runtime:providers/custom?x=1",
])
def test_invalid_reference_is_rejected_without_echoing_value(reference):
    with pytest.raises(runtime_secrets.SecretReferenceError) as caught:
        runtime_secrets.parse_reference(reference)
    if reference:
        assert reference not in str(caught.value)


def test_corrupt_or_wrong_shape_file_fails_closed_without_secret(tmp_path):
    path = tmp_path / "secrets.local.yaml"
    path.write_text("providers: [broken\n", encoding="utf-8")
    store = runtime_secrets.RuntimeSecretStore(path)
    with pytest.raises(runtime_secrets.SecretStoreError) as caught:
        store.get("runtime:providers/custom")
    assert "broken" not in str(caught.value)

    path.write_text("providers: not-a-map\n", encoding="utf-8")
    with pytest.raises(runtime_secrets.SecretStoreError):
        store.get("runtime:providers/custom")


def test_invalid_stored_value_is_rejected_and_not_echoed(tmp_path):
    path = tmp_path / "secrets.local.yaml"
    path.write_text("providers:\n  custom: 12345\n", encoding="utf-8")
    store = runtime_secrets.RuntimeSecretStore(path)
    with pytest.raises(runtime_secrets.SecretStoreError) as caught:
        store.get("runtime:providers/custom")
    assert "12345" not in str(caught.value)


def test_set_rejects_multiline_and_empty_values_without_writing(tmp_path):
    path = tmp_path / "secrets.local.yaml"
    store = runtime_secrets.RuntimeSecretStore(path)
    for value in ("", "line-one\nline-two", "a\rb"):
        with pytest.raises(runtime_secrets.SecretReferenceError):
            store.set("providers", "custom", value)
    assert not path.exists()


def test_resolve_api_key_supports_env_and_runtime_and_rejects_dual_reference():
    environ = {"OPENAI_API_KEY": "env-secret"}
    store = runtime_secrets.RuntimeSecretStore(Path("/unused"))

    assert runtime_secrets.resolve_api_key(
        {"api_key": "${OPENAI_API_KEY}"}, provider="p", environ=environ,
        store=store, error_type=RuntimeError,
    ) == "env-secret"
    with pytest.raises(RuntimeError, match="runtime:providers/custom"):
        runtime_secrets.resolve_api_key(
            {"api_key_ref": "runtime:providers/custom"}, provider="p", environ=environ,
            store=store, error_type=RuntimeError,
        )

    with pytest.raises(RuntimeError, match="互斥"):
        runtime_secrets.resolve_api_key(
            {"api_key": "${OPENAI_API_KEY}",
             "api_key_ref": "runtime:providers/custom"},
            provider="p", environ=environ, store=store, error_type=RuntimeError,
        )


def test_concurrent_cross_namespace_updates_preserve_both(tmp_path):
    path = tmp_path / "secrets.local.yaml"
    store = runtime_secrets.RuntimeSecretStore(path)
    barrier = threading.Barrier(2)

    def write(namespace: str, name: str, value: str) -> None:
        barrier.wait()
        store.set(namespace, name, value)

    threads = [
        threading.Thread(target=write, args=("providers", "llm", "llm-secret")),
        threading.Thread(target=write, args=("speech", "tts", "speech-secret")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    restarted = runtime_secrets.RuntimeSecretStore(path)
    assert restarted.get("runtime:providers/llm") == "llm-secret"
    assert restarted.get("runtime:speech/tts") == "speech-secret"


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits")
def test_new_secret_file_is_owner_only(tmp_path):
    path = tmp_path / "secrets.local.yaml"
    runtime_secrets.RuntimeSecretStore(path).set("providers", "private", "value")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_writable_config_probes_secrets_not_env(monkeypatch, tmp_path):
    from src.common import config_lifecycle, paths

    rp = paths.RuntimePaths(
        profile="test", data_root=tmp_path / "data", log_dir=tmp_path / "logs",
        local_config_dir=tmp_path / "configs", env_file=tmp_path / ".env",
    )
    probed: list[str] = []

    def fake_probe(path):
        probed.append(Path(path).name)
        return None

    monkeypatch.setattr(config_lifecycle.config_io, "probe_writable", fake_probe)
    assert config_lifecycle.check_writable_paths(rp) == []
    assert "secrets.local.yaml" in probed
    assert ".env" not in probed


def test_config_semantic_check_understands_runtime_refs(tmp_path):
    from src.common import config_lifecycle

    store = runtime_secrets.RuntimeSecretStore(tmp_path / "secrets.local.yaml")
    doc = {
        "providers": {"custom": {
            "base_url": "http://127.0.0.1:19000/v1",
            "api_key_ref": "runtime:providers/custom",
        }},
        "roles": {"chat": "custom/model"},
    }
    problems = config_lifecycle.semantic_problems(
        "models", doc, set(), secret_store=store)
    assert any("runtime:providers/custom" in item for item in problems)

    store.set("providers", "custom", "present-secret")
    assert config_lifecycle.semantic_problems(
        "models", doc, set(), secret_store=store) == []


def test_config_check_reports_invalid_refs_on_unbound_providers(tmp_path):
    from src.common import config_lifecycle

    store = runtime_secrets.RuntimeSecretStore(tmp_path / "secrets.local.yaml")
    for family, namespace in (("models", "providers"), ("speech", "speech")):
        doc = {"providers": {"unbound": {
            "base_url": "http://127.0.0.1:19000/v1",
            "api_key": "${ADMIN_KEY}",
            "api_key_ref": f"runtime:{namespace}/unbound",
        }}}
        problems = config_lifecycle.semantic_problems(
            family, doc, set(), secret_store=store)
        assert any("互斥" in item for item in problems), (family, problems)


def test_gitignore_covers_nested_runtime_secret_files():
    root = Path(__file__).resolve().parents[2]
    ignored = (root / ".gitignore").read_text(encoding="utf-8")
    assert "secrets.local.yaml" in ignored
    assert ".secrets.local.yaml.*.tmp" in ignored


def test_literal_key_is_not_trimmed_and_blank_ref_does_not_shadow_env(tmp_path):
    store = runtime_secrets.RuntimeSecretStore(tmp_path / "secrets.local.yaml")
    environ = {"ADMIN_KEY": "env-value"}

    literal = runtime_secrets.resolve_key_reference(
        "  literal-key  ", provider="p", environ=environ, store=store,
        error_type=RuntimeError)
    assert literal == "  literal-key  "

    value = runtime_secrets.resolve_api_key(
        {"api_key": "${ADMIN_KEY}", "api_key_ref": "   "},
        provider="p", environ=environ, store=store, error_type=RuntimeError)
    assert value == "env-value"
