"""统一运行目录与配置写盘失败的回归测试（全部使用临时目录）。"""

from __future__ import annotations

import asyncio
import errno
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.common import config_io, config_sources, paths
from src.llm.provider_admin import ProviderAdminBridge


def test_runtime_dir_defaults_use_the_standard_locations():
    # prod 身份不猜位置：未显式设置运行根时各路径保持原有缺省（部署必须显式）。
    env = {"ASSISTANT_PROFILE": "prod"}
    assert paths.data_root(env) == paths.DEFAULT_DATA_ROOT
    assert paths.log_dir(env) == Path("logs")
    assert paths.local_config_dir(env) == paths.TRACKED_CONFIG_DIR
    assert paths.env_file(env) == paths.DEFAULT_ENV_FILE
    assert paths.runtime_dir(env) is None


def test_runtime_dir_derives_standard_layout_and_explicit_paths_win(tmp_path):
    runtime = tmp_path / "runtime"
    env = {"ASSISTANT_RUNTIME_DIR": str(runtime)}

    assert paths.data_root(env) == runtime / "data"
    assert paths.log_dir(env) == runtime / "logs"
    assert paths.local_config_dir(env) == runtime / "configs"
    assert paths.env_file(env) == runtime / ".env"

    sources = config_sources.models(env)
    assert sources.local == runtime / "configs" / "models.local.yaml"

    custom_env = tmp_path / "custom.env"
    env["ASSISTANT_ENV_FILE"] = str(custom_env)
    assert paths.env_file(env) == custom_env
    # 其他未显式设置项仍来自统一运行根。
    assert paths.local_config_dir(env) == runtime / "configs"


def test_prod_accepts_single_runtime_dir(tmp_path):
    runtime = tmp_path / "runtime"
    rp = paths.resolve({
        "ASSISTANT_PROFILE": "prod",
        "ASSISTANT_RUNTIME_DIR": str(runtime),
    })

    assert paths.validate(rp) == []


def test_prod_without_a_runtime_dir_requires_every_path_to_be_explicit(tmp_path):
    rp = paths.RuntimePaths(
        profile="prod",
        data_root=tmp_path / "data",
        log_dir=tmp_path / "logs",
        local_config_dir=tmp_path / "configs",
        env_file=tmp_path / ".env",
    )

    problems = paths.validate(rp)
    assert any("生产身份必须显式设置 ASSISTANT_ENV_FILE" in item for item in problems)


def test_probe_writable_does_not_modify_existing_env(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("ASSISTANT_API_TOKEN=probe\n", encoding="utf-8")

    assert config_io.probe_writable(env_file) is None
    assert env_file.read_text(encoding="utf-8") == "ASSISTANT_API_TOKEN=probe\n"
    assert not list(tmp_path.glob(".*write-probe*"))
    assert not list(tmp_path.glob(".*replace-probe*"))


def test_probe_writable_reports_non_regular_target(tmp_path):
    env_file = tmp_path / ".env"
    env_file.mkdir()

    reason = config_io.probe_writable(env_file)
    assert reason is not None
    assert "不是普通文件" in reason


def test_probe_writable_reports_permission_error(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")

    def denied(*args, **kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(config_io.tempfile, "mkstemp", denied)
    reason = config_io.probe_writable(env_file)
    assert reason is not None
    assert "PermissionError" in reason
    assert "没有写权限" in reason


def test_probe_writable_stops_at_the_filesystem_anchor_when_no_ancestor_exists(monkeypatch, tmp_path):
    """Windows 上盘符或 UNC 根不存在（拔掉的移动盘、没挂上的网络盘）时，Path("Z:\\").parent 仍是它
    自己：向上找现存祖先的循环必须在锚点停下，否则 config_lifecycle check 永远不返回。
    这里让所有路径都「不存在」，超过祖先层数就让测试失败而不是挂住。"""
    target = tmp_path / "gone" / "deeper" / "config.yaml"
    calls = []

    def nothing_exists(self):
        calls.append(self)
        assert len(calls) <= len(target.parents) + 5, "向上找现存祖先没有在文件系统锚点停下"
        return False

    with monkeypatch.context() as patch:
        patch.setattr(Path, "exists", nothing_exists)
        reason = config_io.probe_writable(target)

    assert reason is not None
    assert "根目录都不存在" in reason
    assert str(tmp_path) not in reason  # 原因不回显路径
    assert list(tmp_path.iterdir()) == []  # 没有创建任何目录或探测文件


def _bridge(tmp_path: Path) -> ProviderAdminBridge:
    overlay = tmp_path / "models.local.yaml"
    tracked = tmp_path / "models.yaml"
    tracked.write_text(
        "config_version: 1\n"
        "providers:\n"
        "  zero_embedding:\n"
        "    base_url: http://127.0.0.1:18001/v1\n"
        "    api_key: ${ZERO_EMBEDDING_API_KEY}\n"
        "roles:\n"
        "  embedding: zero_embedding/bge-large-zh-v1.5\n",
        encoding="utf-8",
    )
    overlay.write_text("config_version: 1\nproviders: {}\nroles: {}\n", encoding="utf-8")
    return ProviderAdminBridge(
        overlay,
        tracked_path=tracked,
        environ={},
        reload_hook=lambda: None,
        client_factory=lambda **_kwargs: None,
    )


def test_update_provider_key_write_error_is_safe_json(monkeypatch, tmp_path):
    bridge = _bridge(tmp_path)
    secret = "super-secret-key-must-not-leak"

    def denied(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(bridge._secrets, "set", denied)
    status, body = bridge.update_provider(
        "zero_embedding",
        {"base_url": "http://127.0.0.1:18001/v1", "api_key": secret},
    )

    assert status == 503
    assert body["code"] == "config_write_failed"
    assert "secrets.local.yaml" in body["error"]
    assert "没有写权限" in body["error"]
    assert secret not in str(body)
    assert str(tmp_path) not in body["error"]


def test_update_provider_url_only_still_succeeds(tmp_path):
    bridge = _bridge(tmp_path)

    status, body = bridge.update_provider(
        "zero_embedding", {"base_url": "http://127.0.0.1:18002/v1"}
    )

    assert status == 200
    assert body == {"name": "zero_embedding", "status": "ok"}
    assert "18002" in (tmp_path / "models.local.yaml").read_text(encoding="utf-8")


def test_http_write_failure_json_keeps_cors_header(monkeypatch, tmp_path):
    bridge = _bridge(tmp_path)

    def denied(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(bridge._secrets, "set", denied)
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), provider_admin=bridge
    )
    adapter.cors_origins = ["http://tauri.localhost"]
    client = TestClient(adapter.app)

    response = client.put(
        "/config/providers/zero_embedding",
        json={
            "base_url": "http://127.0.0.1:18001/v1",
            "api_key": "super-secret-key-must-not-leak",
        },
        headers={
            "Origin": "http://tauri.localhost",
            "Access-Control-Request-Method": "PUT",
        },
    )

    assert response.status_code == 503
    assert response.headers["access-control-allow-origin"] == "http://tauri.localhost"
    body = response.json()
    assert body["code"] == "config_write_failed"
    assert "secrets.local.yaml" in body["detail"]
    assert "super-secret-key-must-not-leak" not in response.text
