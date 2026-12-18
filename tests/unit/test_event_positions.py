"""游标位点类型与快照 position_type 校验（PG-only: postgres_seq）。"""

from __future__ import annotations

import json
from datetime import date

import pytest

from src.storage import state_store


def test_cursor_roundtrip_carries_version_and_postgres_seq_type(tmp_path):
    state_store.write_soul_cursor(tmp_path, date(2026, 1, 2), 3)
    payload = json.loads(
        state_store.soul_cursor_path(tmp_path).read_text(encoding="utf-8"))
    assert payload == {
        "version": 2,
        "position_type": "postgres_seq",
        "date": "2026-01-02",
        "line": 3,
    }
    assert state_store.read_soul_cursor(tmp_path) == (date(2026, 1, 2), 3)


def test_non_postgres_cursor_is_invalidated(tmp_path):
    path = state_store.soul_cursor_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"date": "2026-05-04", "line": 1}), encoding="utf-8")
    assert state_store.read_soul_cursor(tmp_path) is None

    path.write_text(
        json.dumps({
            "version": 2,
            "position_type": "unknown_type",
            "date": "2026-05-04",
            "line": 1,
        }),
        encoding="utf-8",
    )
    assert state_store.read_soul_cursor(tmp_path) is None


def test_snapshot_position_type_must_be_postgres_seq():
    state_store._validate_last_applied({
        "date": "2026-01-02", "line": 3, "position_type": "postgres_seq",
    })
    with pytest.raises(ValueError, match="position_type"):
        state_store._validate_last_applied({
            "date": "2026-01-02", "line": 3, "position_type": "unknown_type",
        })
    with pytest.raises(ValueError, match="position_type"):
        state_store._validate_last_applied({"date": "2026-01-02", "line": 3})
