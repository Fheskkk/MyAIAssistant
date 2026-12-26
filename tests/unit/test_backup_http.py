"""服务端备份 HTTP 接口：状态/设置/立即备份/校验/历史/确认恢复与错误映射。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.backup.errors import BackupError
from src.backup.repository import GitCommandError


class _FakeAdmin:
    def __init__(self):
        self.calls: list[tuple] = []
        self.error: BackupError | None = None

    def _maybe_raise(self):
        if self.error is not None:
            raise self.error

    def _run(self, name, *args, result=None):
        self.calls.append((name, *args))
        self._maybe_raise()
        return result

    def get_view(self):
        return self._run("view", result={"settings": {}, "meta": {}, "repository": {}})

    def get_status(self):
        return self._run("status", result={"run": {"state": "idle"}})

    def preview_path(self, raw):
        return self._run("check", raw, result={"valid": True, "state": "new", "path": raw})

    def save_settings(self, payload):
        return self._run("save", payload, result={"settings": payload})

    def start_backup(self, trigger="manual"):
        return self._run("run", trigger, result={"run_id": "run_1", "state": "running"})

    def verify_latest(self):
        return self._run("verify", result={"ok": True, "tag": "backup-x"})

    def history(self, limit):
        return self._run("history", limit, result={"snapshots": [], "runs": []})

    def start_restore(self, snapshot, confirm=False):
        return self._run("restore", snapshot, confirm,
                         result={"restore_id": "r1", "state": "preparing"})

    def restore_status(self):
        return self._run("restore_status", result={"state": "idle", "pending": False})


def _client(tmp_path, admin=None, *, token: str | None = None) -> tuple[TestClient, WebAdapter]:
    adapter = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path)
    adapter.api_token = token
    adapter.backup_admin = admin
    return TestClient(adapter.app), adapter


def test_backup_service_absent_is_declarative_503(tmp_path):
    client, _ = _client(tmp_path, None)
    for method, path in (
        ("get", "/backup"), ("get", "/backup/status"), ("post", "/backup/check"),
        ("put", "/backup/settings"), ("post", "/backup/run"),
        ("post", "/backup/verify"), ("get", "/backup/history"),
        ("post", "/backup/restore"), ("get", "/backup/restore/status"),
    ):
        payload = {"repository_dir": "/x"} if path.endswith(("check", "settings")) else (
            {"snapshot": "backup-x", "confirm": True} if path.endswith("restore") else None)
        response = getattr(client, method)(path, json=payload) if payload is not None \
            else getattr(client, method)(path)
        assert response.status_code == 503, (path, response.text)
        assert response.json()["error"] == "backup_unavailable"


def test_full_backup_http_surface(tmp_path):
    admin = _FakeAdmin()
    client, _ = _client(tmp_path, admin)

    assert client.get("/backup").json()["repository"] == {}
    assert client.get("/backup/status").json()["run"]["state"] == "idle"

    checked = client.post("/backup/check", json={"repository_dir": "/srv/backups/x"})
    assert checked.status_code == 200
    assert checked.json()["state"] == "new"

    saved = client.put("/backup/settings", json={
        "repository_dir": "/srv/backups/x", "confirm_initialize": True,
        "categories": ["conversation", "notes"],
    })
    assert saved.status_code == 200
    assert admin.calls[-1][1]["categories"] == ["conversation", "notes"]

    run = client.post("/backup/run")
    assert run.status_code == 202
    assert run.json()["state"] == "running"
    assert admin.calls[-1][0] == "run"

    verified = client.post("/backup/verify")
    assert verified.status_code == 200
    assert verified.json()["ok"] is True

    history = client.get("/backup/history?limit=5")
    assert history.status_code == 200
    assert admin.calls[-1][1] == 5
    default_history = client.get("/backup/history")
    assert default_history.status_code == 200
    assert admin.calls[-1][1] == 30
    assert client.get("/backup/history?limit=200").json() == {"snapshots": [], "runs": []}
    assert admin.calls[-1][1] == 100
    bad = client.get("/backup/history?limit=abc")
    assert bad.status_code == 400
    assert bad.json()["error"] == "invalid_parameter"

    # 恢复必须显式确认
    unconfirmed = client.post("/backup/restore", json={"snapshot": "backup-x"})
    assert unconfirmed.status_code == 400
    assert unconfirmed.json()["error"] == "backup_confirm_required"
    assert not any(call[0] == "restore" for call in admin.calls)

    missing = client.post("/backup/restore", json={"snapshot": "", "confirm": True})
    assert missing.status_code == 400
    assert missing.json()["field"] == "snapshot"

    restore = client.post("/backup/restore", json={"snapshot": "backup-x", "confirm": True})
    assert restore.status_code == 202
    assert restore.json()["restore_id"] == "r1"
    assert admin.calls[-1] == ("restore", "backup-x", True)

    status = client.get("/backup/restore/status")
    assert status.status_code == 200
    assert status.json()["state"] == "idle"


def test_backup_error_mapping_and_auth(tmp_path):
    admin = _FakeAdmin()
    client, _ = _client(tmp_path, admin)

    admin.error = BackupError("backup_in_progress", "已有备份正在运行")
    response = client.post("/backup/run")
    assert response.status_code == 409
    assert response.json()["error"] == "backup_in_progress"
    assert response.json()["detail"] == "已有备份正在运行"

    admin.error = BackupError("backup_confirm_required", "需要确认")
    response = client.put("/backup/settings", json={"repository_dir": "/srv/x"})
    assert response.status_code == 400
    assert response.json()["error"] == "backup_confirm_required"

    admin.error = BackupError("backup_settings_readonly", "配置只读")
    response = client.put("/backup/settings", json={})
    assert response.status_code == 409
    assert response.json()["error"] == "backup_settings_readonly"

    admin.error = BackupError("invalid_parameter", "字段非法", extra={"field": "categories"})
    response = client.put("/backup/settings", json={"categories": []})
    assert response.status_code == 400
    assert response.json()["field"] == "categories"

    # 未知错误码按 backup_failed，不泄露内部细节
    class _Boom:
        def get_view(self):
            raise RuntimeError("secret /srv/path")
    client2, _ = _client(tmp_path, _Boom())
    response = client2.get("/backup")
    assert response.status_code == 409
    assert response.json()["error"] == "backup_failed"
    assert "secret" not in response.text

    # 令牌鉴权由统一中间件接管
    client3, _ = _client(tmp_path, _FakeAdmin(), token="tok")
    remote = TestClient(client3.app, client=("203.0.113.9", 54321))
    assert remote.get("/backup").status_code == 401
    ok = remote.get("/backup", headers={"Authorization": "Bearer tok"})
    assert ok.status_code == 200


def test_git_stderr_is_not_returned_to_client(tmp_path):
    """Git 失败时客户端只收到固定中文说明，看不到底层 stderr 里的路径与英文报错。"""
    admin = _FakeAdmin()
    admin.error = GitCommandError(
        "初始化 Git 仓库失败",
        stderr="fatal: cannot mkdir /root/private-backup: Permission denied",
    )
    client, _ = _client(tmp_path, admin)
    response = client.put("/backup/settings", json={
        "repository_dir": "/root/private-backup", "confirm_initialize": True,
    })
    assert response.status_code == 503
    assert response.json()["error"] == "backup_git_failed"
    assert response.json()["detail"] == "初始化 Git 仓库失败"
    assert "Permission denied" not in response.text and "private-backup" not in response.text