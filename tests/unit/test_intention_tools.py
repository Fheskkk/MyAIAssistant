"""意图工具族（intention_create / intention_cancel）：直接生效、不走确认流，
落账后推一张安排变更通知卡片（notice_publisher），经真实 ToolExecutor 验证全链路。

不读仓库 data/、不联网、不依赖 PostgreSQL（内存事件表替身）。
"""

from __future__ import annotations

import asyncio

import pytest

from src.events import Event
from src.tools import builtin
from src.tools.registry import ToolExecutor


def _wire_iter_events_to_memory(monkeypatch, storage):
    """builtin._intention_t0_entries 直接 `from src.storage.reader import iter_events`
    导入到自己的命名空间；单测用内存事件表替身打在 builtin.iter_events 上。"""
    monkeypatch.setattr(builtin, "iter_events", lambda _root: iter(list(storage.events)))


class MemoryStorage:
    def __init__(self, root):
        self.root = root
        self.events: list[Event] = []

    async def append(self, event: Event) -> int:
        self.events.append(event)
        return len(self.events)


@pytest.fixture(autouse=True)
def _restore_runtime():
    """_RUNTIME 是模块级全局：每个用例结束后还原，避免串到下一个用例。"""
    snapshot = dict(builtin._RUNTIME)
    yield
    builtin._RUNTIME.clear()
    builtin._RUNTIME.update(snapshot)


def _executor(tmp_path):
    data_root = tmp_path / "data"
    data_root.mkdir(exist_ok=True)
    storage = MemoryStorage(data_root)
    return ToolExecutor(storage, base=tmp_path, allowed_roots=(data_root,)), storage


def _call(executor, name: str, args: dict) -> dict:
    event = asyncio.run(
        executor.execute(call_id="call_1", tool_name=name, args=args, session_id=None)
    )
    return event.payload


def _events(storage, kind: str) -> list[Event]:
    return [event for event in storage.events if event.type == kind]


def _bind_notices() -> list[dict]:
    notices: list[dict] = []

    async def collect(notice: dict) -> None:
        notices.append(dict(notice))

    builtin.bind(notice_publisher=collect)
    return notices


def test_create_month_and_year_take_effect_directly_with_notice(tmp_path):
    """月度/年度目标不再等用户确认：直接落账，并推一张「已添加安排」通知卡片。"""
    executor, storage = _executor(tmp_path)
    notices = _bind_notices()

    for horizon in ("month", "year"):
        result = _call(executor, "intention_create", {
            "title": f"目标-{horizon}", "horizon": horizon,
        })
        assert result["ok"] is True
        assert "pending_confirmation" not in result["result"]
        assert "提案" not in result["result"]

    created = _events(storage, "intention_created")
    assert [event.payload["horizon"] for event in created] == ["month", "year"]
    assert [notice["action"] for notice in notices] == ["created", "created"]
    assert [notice["title"] for notice in notices] == ["目标-month", "目标-year"]
    assert [notice["horizon"] for notice in notices] == ["month", "year"]
    assert [notice["intention_id"] for notice in notices] == [
        event.payload["intention_id"] for event in created
    ]
    # 通知帧带来源事件的 event_id / ts：在线端即时显示并与历史条目去重
    assert [notice["event_id"] for notice in notices] == [
        event.event_id for event in created
    ]
    assert [notice["ts"] for notice in notices] == [event.ts for event in created]


def test_create_notice_carries_due_at_and_recur_when_present(tmp_path):
    executor, storage = _executor(tmp_path)
    notices = _bind_notices()

    result = _call(executor, "intention_create", {
        "title": "每天喝水", "horizon": "today",
        "due_at": "2026-12-28T18:00:00+08:00", "recur": "daily",
    })

    assert result["ok"] is True
    assert len(_events(storage, "intention_created")) == 1
    assert len(notices) == 1
    assert notices[0]["due_at"] == "2026-12-28T18:00:00+08:00"
    assert notices[0]["recur"] == "daily"


def test_cancel_takes_effect_directly_with_notice(tmp_path, monkeypatch):
    """取消不再生成待确认提案：直接落账 intention_cancelled，并推「已取消安排」卡片。"""
    executor, storage = _executor(tmp_path)
    _wire_iter_events_to_memory(monkeypatch, storage)
    _call(executor, "intention_create", {"title": "医保方案", "horizon": "today"})
    intention_id = _events(storage, "intention_created")[0].payload["intention_id"]
    notices = _bind_notices()

    result = _call(executor, "intention_cancel", {
        "intention_id": intention_id, "reason": "不需要了",
    })

    assert result["ok"] is True
    assert "pending_confirmation" not in result["result"]
    assert "提案" not in result["result"]
    cancelled = _events(storage, "intention_cancelled")
    assert len(cancelled) == 1
    # 取消事件快照当时的名称与时间尺度（历史卡片据此渲染）
    assert cancelled[0].payload == {
        "intention_id": intention_id,
        "reason": "不需要了",
        "title": "医保方案",
        "horizon": "today",
    }
    assert notices == [{
        "action": "cancelled",
        "intention_id": intention_id,
        "title": "医保方案",
        "horizon": "today",
        "reason": "不需要了",
        "event_id": cancelled[0].event_id,
        "ts": cancelled[0].ts,
    }]


def test_cancel_unknown_intention_does_not_append_or_notify(tmp_path, monkeypatch):
    executor, storage = _executor(tmp_path)
    _wire_iter_events_to_memory(monkeypatch, storage)  # 空事件表：意图不存在
    notices = _bind_notices()

    result = _call(executor, "intention_cancel", {
        "intention_id": "int_不存在", "reason": "无所谓",
    })

    assert result["ok"] is True
    assert "未找到" in result["result"]
    assert _events(storage, "intention_cancelled") == []
    assert notices == []


def test_notice_publisher_failure_does_not_undo_the_change(tmp_path):
    """通知卡片只是展示面：推送失败不回滚已落账的取消/添加。"""
    executor, storage = _executor(tmp_path)

    def broken(_notice: dict) -> None:
        raise RuntimeError("web 面故障")

    builtin.bind(notice_publisher=broken)

    result = _call(executor, "intention_create", {"title": "买牛奶", "horizon": "today"})

    assert result["ok"] is True
    assert len(_events(storage, "intention_created")) == 1


def test_tools_work_without_notice_publisher(tmp_path, monkeypatch):
    """未挂接通知发布面（无 web 面）时照常落账，不发卡片。"""
    executor, storage = _executor(tmp_path)
    _wire_iter_events_to_memory(monkeypatch, storage)
    builtin._RUNTIME.pop("notice_publisher", None)

    created = _call(executor, "intention_create", {"title": "买牛奶", "horizon": "today"})
    intention_id = _events(storage, "intention_created")[0].payload["intention_id"]
    cancelled = _call(executor, "intention_cancel", {
        "intention_id": intention_id, "reason": "不需要了",
    })

    assert created["ok"] is True and cancelled["ok"] is True
    assert len(_events(storage, "intention_cancelled")) == 1
