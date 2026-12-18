"""灵魂演化运行时装配与手动入口（运行时只装配灵魂管道）。

只用内存替身与 tmp_path：不读真实配置、不连 PostgreSQL、不启动后端。
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest

from src.common.timeutil import SHANGHAI
from tests._memory_event_store import MemoryEventStore


@pytest.fixture(scope="module")
def main_module():
    import src.main as main

    return main


def test_refinement_runtime_only_carries_the_soul_pipeline(tmp_path):
    from src.kernel import assembly

    runtime = assembly.build_refinement_runtime(
        writer=MemoryEventStore(tmp_path), soul_llm=object(), diary_dir=tmp_path / "diary",
        now_fn=lambda: datetime(2026, 12, 13, 9, 0, tzinfo=SHANGHAI))

    assert set(vars(runtime)) == {"soul_refiner", "soul_operations", "clock"}
    assert runtime.clock._soul_refiner is runtime.soul_refiner


def test_refine_now_runs_the_soul_pipeline_then_the_snapshot_and_nothing_else(
    main_module, monkeypatch
):
    calls = []

    class FakeSoul:
        async def refine(self):
            calls.append("soul")
            return 2

    def fake_runtime(**kwargs):
        calls.append(sorted(kwargs))
        return SimpleNamespace(soul_refiner=FakeSoul())

    def fake_names():
        calls.append("names")

    for name in ("_check_runtime_profile", "_preflight_config_versions", "setup_logging",
                 "_load_dotenv"):
        monkeypatch.setattr(main_module, name, lambda *args, **kwargs: None)
    monkeypatch.setattr("src.storage.config.apply_storage_defaults", lambda: None)
    monkeypatch.setattr(main_module, "_build_event_runtime", lambda: (object(), None))
    monkeypatch.setattr(main_module, "_build_soul_client", lambda: object())
    monkeypatch.setattr(main_module, "_soul_review_client_or_none", lambda *args, **kwargs: None)
    monkeypatch.setattr(main_module, "_ensure_names_at_startup", fake_names)
    monkeypatch.setattr(main_module, "_manual_diary_access_check", lambda: (lambda: True))
    monkeypatch.setattr("src.kernel.assembly.build_refinement_runtime", fake_runtime)
    monkeypatch.setattr(main_module, "_write_snapshot_manual", lambda: calls.append("snapshot"))

    asyncio.run(main_module._refine_once())

    # 装配只收灵魂管道需要的依赖（没有记忆 LLM/存储/embedding）；--refine-now 与
    # 服务路径一样传入 soul_review_llm 与 diary_access_check（手动档也要按授权门禁
    # 读日记），不装配回看（lookback 缺省 None）；名称记录先于演化创建，演化后
    # 收尾快照。
    assert calls == ["names",
                     ["diary_access_check", "diary_dir", "now_fn", "soul_llm",
                      "soul_review_llm", "writer"],
                     "soul", "snapshot"]


def test_manual_diary_access_check_fails_closed_when_pg_store_unavailable(
    main_module, monkeypatch
):
    """`--refine-now` 装配日记授权门禁时 PG 不可用（或任何
    装配步骤异常）→ 门禁恒返回 False（失败关闭），不是"没有授权模块就放行"。"""
    from src.storage import pg_knowledge as pg_knowledge_module

    def boom(*_args, **_kwargs):
        raise RuntimeError("PG 不可用")

    monkeypatch.setattr(pg_knowledge_module, "PGKnowledgeStore", boom)

    check = main_module._manual_diary_access_check()

    assert check() is False
