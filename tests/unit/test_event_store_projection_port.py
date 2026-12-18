"""会话读模型投影端口：storage 不导入 projections，映射由装配根注入。

A1 切断 storage → projections 后，PgEventStore 的 ``message_view`` 端口必须
由外部提供；端口缺席要显式失败（不做静默跳过），出厂装配（build_event_store）
只做透传。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.storage import config as storage_config
from src.storage import pg_event_store as event_store_module
from src.storage.pg_event_store import PgEventStore


class RecordingConn:
    def __init__(self, seq: int = 3) -> None:
        self.calls: list[tuple[str, tuple]] = []
        self._seq = seq

    def execute(self, sql: str, params=()):
        self.calls.append((" ".join(str(sql).split()), tuple(params)))
        return self

    def fetchone(self):
        return (self._seq,)


def _store(tmp_path, message_view=None) -> PgEventStore:
    return PgEventStore(
        "postgresql://u:p@127.0.0.1:1/db", root=tmp_path, schema="public",
        message_view=message_view)


def _message_event() -> SimpleNamespace:
    return SimpleNamespace(
        type="message", session_id="s1", event_id="evt_1",
        ts="2026-01-01T00:00:00+08:00", payload={"role": "user", "content": "hi"},
    )


@pytest.fixture(autouse=True)
def _no_migrations(monkeypatch):
    monkeypatch.setattr(event_store_module, "apply_migrations", lambda *a, **k: None)


def test_missing_port_fails_loudly(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(RuntimeError, match="投影端口未装配"):
        store._project_event(RecordingConn(), _message_event())


def test_injected_view_is_persisted(tmp_path):
    seen = []

    def view(event):
        seen.append(event.event_id)
        return {"role": "user", "content": event.payload["content"]}

    conn = RecordingConn(seq=9)
    _store(tmp_path, message_view=view)._project_event(conn, _message_event())

    assert seen == ["evt_1"]
    payload = conn.calls[1][1][-1]
    assert getattr(payload, "obj", payload) == {"role": "user", "content": "hi"}
    assert "conversation_messages" in conn.calls[1][0]


def test_non_message_events_need_no_port(tmp_path):
    event = SimpleNamespace(type="command", session_id="s1", event_id="evt_2")
    _store(tmp_path)._project_event(RecordingConn(), event)  # 不抛


def test_factory_passes_port_through(monkeypatch, tmp_path):
    captured = {}

    class FakeStore:
        def __init__(self, dsn, *, root, schema, message_view=None):
            captured.update(
                dsn=dsn, root=root, schema=schema, message_view=message_view)

    monkeypatch.setattr(
        storage_config, "resolve_storage_config",
        lambda environ=None: SimpleNamespace(
            dsn="postgresql://u:p@127.0.0.1:1/db", schema="public"))
    monkeypatch.setattr(event_store_module, "PgEventStore", FakeStore)

    def view(event):  # pragma: no cover - 只验证透传
        return {}

    storage_config.build_event_store(tmp_path, message_view=view)

    assert captured["message_view"] is view
    assert captured["schema"] == "public"
