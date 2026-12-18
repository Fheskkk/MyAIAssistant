"""pytest 共享夹具：characterization 测试只使用合成数据与 tmp_path。

不读取真实 data/、不访问网络或外部模型服务。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.events import Event  # noqa: E402
from src.storage import reader as _storage_reader  # noqa: E402
from tests._memory_event_store import lookup_store, unregister_all  # noqa: E402

_ORIG_ITER_POSITIONS = _storage_reader.iter_event_positions
_ORIG_ITER_SESSION = _storage_reader.iter_session_events


def _has_explicit_pg() -> bool:
    return bool(os.environ.get("ASSISTANT_POSTGRES_DSN", "").strip())


def _routed_iter_event_positions(root, since=None):
    store = lookup_store(root)
    if store is not None:
        yield from store.iter_event_positions(since=since)
        return
    if not _has_explicit_pg():
        return
    yield from _ORIG_ITER_POSITIONS(root, since=since)


def _routed_iter_session_events(root, session_id):
    store = lookup_store(root)
    if store is not None:
        yield from store.iter_session_events(session_id)
        return
    if not _has_explicit_pg():
        return
    yield from _ORIG_ITER_SESSION(root, session_id)


@pytest.fixture(autouse=True)
def _memory_event_store_routing(monkeypatch):
    """为使用 MemoryEventStore(tmp_path) 的非 PG 单元测试路由事件读取。

    Docker PG 集成测试不构造 MemoryEventStore，自动走真正的 PostgreSQL 读取路径。
    """
    monkeypatch.setattr(_storage_reader, "iter_event_positions", _routed_iter_event_positions)
    monkeypatch.setattr(_storage_reader, "iter_session_events", _routed_iter_session_events)
    for mod_name, attr, target in (
        ("src.soul.refine", "iter_event_positions", _routed_iter_event_positions),
        ("src.kernel.replay", "iter_event_positions", _routed_iter_event_positions),
        ("src.tools.imagelook", "iter_session_events", _routed_iter_session_events),
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, attr):
            monkeypatch.setattr(mod, attr, target)
    try:
        yield
    finally:
        unregister_all()


@pytest.fixture
def make_event():
    """构造固定 envelope 的事件（不写盘、不触时钟）。"""

    def _make(
        event_id: str,
        type_: str,
        session_id: str | None,
        ts: str,
        **payload: object,
    ) -> Event:
        return Event(
            event_id=event_id,
            ts=ts,
            version=1,
            type=type_,
            session_id=session_id,
            payload=dict(payload),
        )

    return _make


@pytest.fixture
def data_root(tmp_path: Path) -> Path:
    """合成数据根（结构同 MemoryEventStore(root) 的 root：data/ 的父目录语义按调用面）。"""
    root = tmp_path / "data"
    root.mkdir()
    return root
