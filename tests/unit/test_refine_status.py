"""common/refine_status.py 单元测试：灵魂演化运行状态镜像。"""

from __future__ import annotations

import json

from src.common import refine_status


def test_snapshot_without_state_is_idle(tmp_path):
    body = refine_status.snapshot(tmp_path)

    assert body["nightly_at"] == "03:33"
    assert set(body["pipelines"]) == {"soul"}
    assert all(p["state"] == "idle" for p in body["pipelines"].values())
    assert body["updated_at"] is None


def test_start_progress_finish_roundtrip(tmp_path):
    refine_status.start(tmp_path, "soul", total=4, message="导入后补读")
    started = refine_status.snapshot(tmp_path)["pipelines"]["soul"]
    assert started["state"] == "running"
    assert started["processed"] == 0
    assert started["total"] == 4
    assert started["pending"] == 4
    assert started["started_at"]

    refine_status.progress(tmp_path, "soul", processed=2, total=4, pending=2)
    running = refine_status.snapshot(tmp_path)["pipelines"]["soul"]
    assert running["processed"] == 2
    assert running["pending"] == 2

    refine_status.finish(tmp_path, "soul", state="idle", pending=0)
    finished = refine_status.snapshot(tmp_path)["pipelines"]["soul"]
    assert finished["state"] == "idle"
    assert finished["processed"] == 2
    assert finished["finished_at"]


def test_waiting_and_attention_states_are_preserved(tmp_path):
    refine_status.start(tmp_path, "soul", total=3)
    refine_status.finish(tmp_path, "soul", state="waiting",
                         message="渠道冷却，等待自动续跑", pending=2)
    waiting = refine_status.snapshot(tmp_path)["pipelines"]["soul"]
    assert waiting["state"] == "waiting"
    assert waiting["message"] == "渠道冷却，等待自动续跑"

    refine_status.start(tmp_path, "soul")
    refine_status.finish(tmp_path, "soul", state="attention", error="extraction_failed")
    attention = refine_status.snapshot(tmp_path)["pipelines"]["soul"]
    assert attention["state"] == "attention"
    assert attention["error"] == "extraction_failed"


def test_corrupt_state_falls_back_to_idle(tmp_path):
    path = tmp_path / "state" / "refine_runtime.json"
    path.parent.mkdir(parents=True)
    path.write_text("{broken", encoding="utf-8")

    body = refine_status.snapshot(tmp_path)

    assert all(p["state"] == "idle" for p in body["pipelines"].values())


def test_clear_stale_marks_previous_run_interrupted(tmp_path):
    refine_status.start(tmp_path, "soul", total=5)

    refine_status.clear_stale(tmp_path)

    soul = refine_status.snapshot(tmp_path)["pipelines"]["soul"]
    assert soul["state"] == "attention"
    assert "重启" in (soul["message"] or "")

    # 已正常结束的一轮不会被误标为中断
    refine_status.start(tmp_path, "soul", total=2)
    refine_status.finish(tmp_path, "soul", state="idle", pending=0)
    refine_status.clear_stale(tmp_path)
    assert refine_status.snapshot(tmp_path)["pipelines"]["soul"]["state"] == "idle"


def test_unknown_pipeline_entries_in_state_file_are_ignored(tmp_path):
    # 保护：状态文件里出现不认识的管道条目（即使停在 running）时，
    # 监测页和顶栏不会显示不存在的管道，启动清理也不会把它变成“异常”，灵魂管道不受影响。
    path = tmp_path / "state" / "refine_runtime.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "updated_at": "2026-12-12T21:00:00+08:00",
        "pipelines": {
            "legacy_x": {"state": "running", "processed": 1, "total": 9},
            "soul": {"state": "idle", "processed": 4},
        },
    }), encoding="utf-8")

    pipelines = refine_status.snapshot(tmp_path)["pipelines"]
    assert set(pipelines) == {"soul"}, f"读出了不认识的管道：{sorted(pipelines)}"
    assert pipelines["soul"]["state"] == "idle"
    assert pipelines["soul"]["processed"] == 4

    refine_status.clear_stale(tmp_path)
    after = refine_status.snapshot(tmp_path)["pipelines"]
    assert set(after) == {"soul"}, f"启动清理后出现了不认识的管道：{sorted(after)}"
    assert after["soul"]["state"] == "idle"
