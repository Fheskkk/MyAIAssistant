"""删除控制记录（storage/deletion_control）：代际单调、屏障单槽，以及撤销时的屏障交接。

只使用 tmp_path 合成数据根（flock，Linux/WSL 才有 fcntl）。
"""

from __future__ import annotations

import pytest

from src.storage import deletion_control
from src.storage import governance as durable


def request(request_id: str) -> dict:
    return {"request_id": request_id, "actor": "user", "trigger": "admin", "mode": "retire",
            "reason": "", "scope": {"source_event_ids": [request_id]}, "created_ts": 1.0,
            "assets": []}


def barrier(root) -> dict:
    return deletion_control.load(root)["barrier"]


def test_record_barrier_is_idempotent_per_request_and_the_generation_only_grows(tmp_path):
    first = deletion_control.record_barrier(tmp_path, request("a"))
    again = deletion_control.record_barrier(tmp_path, request("a"))
    second = deletion_control.record_barrier(tmp_path, request("b"))

    assert (first["generation"], again["generation"], second["generation"]) == (1, 1, 2)
    assert barrier(tmp_path) == {"active": True, "request_id": "b"}


def test_clear_barrier_releases_the_barrier_of_the_only_live_request(tmp_path):
    deletion_control.record_barrier(tmp_path, request("a"))

    record = deletion_control.clear_barrier(tmp_path, "a")

    assert record["status"] == "revoked"
    assert barrier(tmp_path) == {"active": False, "request_id": None}
    assert deletion_control.current_generation(tmp_path) == 1  # 撤销不回退代际


def test_clearing_a_request_that_does_not_own_the_barrier_leaves_it_alone(tmp_path):
    deletion_control.record_barrier(tmp_path, request("old"))
    deletion_control.record_barrier(tmp_path, request("new"))

    deletion_control.clear_barrier(tmp_path, "old")

    assert barrier(tmp_path) == {"active": True, "request_id": "new"}
    assert deletion_control.read_request(tmp_path, "old")["status"] == "revoked"


def test_clearing_a_request_never_revives_a_barrier_it_does_not_hold(tmp_path):
    # 账本里还有未撤销的请求、屏障却已经释放（active=False）时，
    # 撤销另一个请求只改自己的状态，不能把已经释放的屏障重新打开。
    deletion_control.record_barrier(tmp_path, request("old"))
    deletion_control.record_barrier(tmp_path, request("new"))
    state = deletion_control.load(tmp_path)
    state["barrier"] = {"active": False, "request_id": None}
    durable.write_state(tmp_path, deletion_control.STATE_NAME, state)

    deletion_control.clear_barrier(tmp_path, "old")

    assert barrier(tmp_path) == {"active": False, "request_id": None}
    assert deletion_control.read_request(tmp_path, "new")["status"] == "barrier_active"


def test_a_live_only_update_refuses_a_revoked_request_and_leaves_it_untouched(tmp_path):
    deletion_control.record_barrier(tmp_path, request("a"))
    deletion_control.update_request(tmp_path, "a", live_only=True, status="located")
    deletion_control.clear_barrier(tmp_path, "a")

    with pytest.raises(ValueError, match="^request_revoked$"):
        deletion_control.update_request(tmp_path, "a", live_only=True, status="located")

    assert deletion_control.read_request(tmp_path, "a")["status"] == "revoked"
    # 不带 live_only 的写入仍按原语义：调用方自己负责状态
    deletion_control.update_request(tmp_path, "a", note="kept")
    assert deletion_control.read_request(tmp_path, "a")["note"] == "kept"


def test_the_barrier_passes_to_the_latest_request_that_is_still_live(tmp_path):
    for name in ("a", "b", "c"):
        deletion_control.record_barrier(tmp_path, request(name))

    deletion_control.clear_barrier(tmp_path, "c")
    assert barrier(tmp_path) == {"active": True, "request_id": "b"}

    deletion_control.clear_barrier(tmp_path, "b")
    assert barrier(tmp_path) == {"active": True, "request_id": "a"}

    deletion_control.clear_barrier(tmp_path, "a")
    assert barrier(tmp_path) == {"active": False, "request_id": None}


def test_clearing_an_unknown_request_is_a_key_error(tmp_path):
    with pytest.raises(KeyError):
        deletion_control.clear_barrier(tmp_path, "missing")
