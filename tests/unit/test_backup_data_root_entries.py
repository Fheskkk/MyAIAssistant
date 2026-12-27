"""启动时写进数据根的缓存文件不得让备份失败。

备份遇到数据根顶层有没登记的文件会整个失败；新增缓存文件时靠这里拦住漏登记。
"""

from __future__ import annotations

from src import main as main_module
from src.backup.package import _data_root_unknown_entries


def test_startup_view_caches_do_not_break_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(
        main_module.intention_view_unit, "iter_events", lambda _root: iter([]))
    monkeypatch.setattr(
        main_module.scheduled_task_view_unit, "iter_events", lambda _root: iter([]))

    main_module._build_intention_view(tmp_path)
    main_module._build_scheduled_task_view(tmp_path)

    assert (tmp_path / "scheduled_tasks.json").exists()
    assert _data_root_unknown_entries(tmp_path) == []
