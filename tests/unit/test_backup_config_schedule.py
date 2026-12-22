"""备份设置（backup.local.yaml）、类别与调度计算（纯逻辑）。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
import yaml

from src.backup import config as backup_config
from src.backup import schedule as backup_schedule
from src.backup.categories import CATEGORY_KEYS, category_options
from src.backup.errors import BackupError
from src.common import config_lifecycle, paths
from src.common.timeutil import SHANGHAI


def test_defaults_and_category_boundaries():
    settings, sources = backup_config.load_settings()
    assert settings.repository_dir == ""
    assert settings.schedule_enabled is False
    assert settings.schedule_frequency == "daily"
    assert settings.schedule_time == "03:17"
    assert settings.categories == CATEGORY_KEYS
    assert len(CATEGORY_KEYS) == 7
    options = {item["key"]: item for item in category_options()}
    assert set(options) == set(CATEGORY_KEYS)
    assert "对话" in options["conversation"]["name"]
    assert "知识库" in options["knowledge"]["name"]
    assert "笔记" in options["notes"]["description"]
    assert sources.source in ("tracked", "local")


def test_save_preserves_legacy_and_unknown_keys(tmp_path):
    local = paths.local_config_dir() / "backup.local.yaml"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(
        "config_version: 1\nbackup:\n"
        "  local_dir: /old/mirror\n"
        "  remote_dir: user@host:/srv/old\n"
        "  custom_note: keep-me\n",
        encoding="utf-8",
    )
    settings, sources = backup_config.load_settings()
    assert sources.source == "local"
    assert settings.categories == CATEGORY_KEYS
    updated = backup_config.BackupSettings(
        repository_dir="/srv/backups/assistant",
        schedule_enabled=True,
        schedule_frequency="weekly",
        schedule_time="04:05",
        schedule_weekday=7,
        retention_keep=12,
        categories=("conversation", "knowledge", "notes"),
    )
    backup_config.save_settings(updated)
    doc = yaml.safe_load(local.read_text(encoding="utf-8"))
    section = doc["backup"]
    assert section["local_dir"] == "/old/mirror"
    assert section["remote_dir"] == "user@host:/srv/old"
    assert section["custom_note"] == "keep-me"
    assert section["repository_dir"] == "/srv/backups/assistant"
    assert section["schedule_weekday"] == 7
    assert section["categories"] == ["conversation", "knowledge", "notes"]
    loaded, _ = backup_config.load_settings()
    assert loaded == updated
    # tracked 出厂默认不被改写
    tracked = yaml.safe_load(
        (paths.TRACKED_CONFIG_DIR / "backup.yaml").read_text(encoding="utf-8"))
    assert tracked["backup"]["repository_dir"] == ""


def test_explicit_config_is_readonly(tmp_path, monkeypatch):
    explicit = tmp_path / "explicit-backup.yaml"
    explicit.write_text(
        "config_version: 1\nbackup:\n  local_dir: /tmp/x\n"
        "  repository_dir: /srv/backups/explicit\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ASSISTANT_BACKUP_YAML", str(explicit))
    settings, sources = backup_config.load_settings()
    assert sources.editable is False
    assert settings.repository_dir == "/srv/backups/explicit"
    assert settings.categories == CATEGORY_KEYS
    with pytest.raises(BackupError) as captured:
        backup_config.save_settings(settings)
    assert captured.value.code == "backup_settings_readonly"


@pytest.mark.parametrize(
    "patch, field",
    [
        ({"schedule_time": "25:00"}, "schedule_time"),
        ({"schedule_time": "3:17"}, "schedule_time"),
        ({"schedule_frequency": "hourly"}, "schedule_frequency"),
        ({"schedule_weekday": 8}, "schedule_weekday"),
        ({"schedule_weekday": 0}, "schedule_weekday"),
        ({"retention_keep": -1}, "retention_keep"),
        ({"retention_keep": "30"}, "retention_keep"),
        ({"schedule_enabled": "true"}, "schedule_enabled"),
        ({"categories": []}, "categories"),
        ({"categories": ["conversation", "conversation"]}, "categories"),
        ({"categories": ["unknown"]}, "categories"),
        ({"schedule_enabled": True, "repository_dir": ""}, "repository_dir"),
    ],
)
def test_validation_rejects_bad_fields(patch, field):
    payload = backup_config.BackupSettings().as_dict()
    payload.update(patch)
    with pytest.raises(BackupError) as captured:
        backup_config._validate_section(payload)
    assert captured.value.code == "invalid_parameter"
    assert captured.value.extra.get("field") == field


def test_config_lifecycle_validates_new_keys():
    doc = {
        "config_version": 1,
        "backup": {
            "local_dir": "backups/",
            "repository_dir": "/srv/backups/x",
            "schedule_enabled": True,
            "schedule_frequency": "daily",
            "schedule_time": "03:17",
            "schedule_weekday": 1,
            "retention_keep": 30,
            "categories": list(CATEGORY_KEYS),
        },
    }
    assert config_lifecycle.semantic_problems("backup", doc, set()) == []
    bad = {
        "config_version": 1,
        "backup": {
            "local_dir": "backups/",
            "repository_dir": "",
            "schedule_enabled": True,
            "schedule_time": "99:99",
            "retention_keep": 9999,
            "categories": ["nope"],
        },
    }
    problems = config_lifecycle.semantic_problems("backup", bad, set())
    assert any("schedule_time" in item for item in problems)
    assert any("retention_keep" in item for item in problems)
    assert any("categories" in item for item in problems)
    assert any("repository_dir" in item for item in problems)


def _dt(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=SHANGHAI)


def test_daily_due_anchor_and_success():
    now = _dt("2026-12-22 03:17:00")
    due, key, occ = backup_schedule.is_due(
        now, frequency="daily", time_text="03:17", weekday=1,
        anchor_at="2026-12-21 12:00:00", last_success_at=None)
    assert due and occ == _dt("2026-12-22 03:17:00")
    assert key == "daily:2026-12-22:03:17"

    # 窗口在 anchor 之前不补跑
    due, _key, _occ = backup_schedule.is_due(
        _dt("2026-12-21 03:17:00"), frequency="daily", time_text="03:17",
        weekday=1, anchor_at="2026-12-21 12:00:00")
    assert due is False

    # 当天已成功（含手动）则不再触发
    due, _key, _occ = backup_schedule.is_due(
        _dt("2026-12-22 10:00:00"), frequency="daily", time_text="03:17",
        weekday=1, anchor_at="2026-12-21 12:00:00",
        last_success_at="2026-12-22 03:20:00")
    assert due is False

    # 错过窗口：最近一次窗口未成功 → 启动后补一次
    due, _key, occ = backup_schedule.is_due(
        _dt("2026-12-22 09:00:00"), frequency="daily", time_text="03:17",
        weekday=1, anchor_at="2026-12-21 12:00:00", last_success_at=None)
    assert due and occ == _dt("2026-12-22 03:17:00")


def test_weekly_occurrence_and_next_run():
    monday = _dt("2026-12-21 03:16:00")  # 周一
    assert monday.isoweekday() == 1
    nxt = backup_schedule.next_occurrence(monday, "weekly", "03:17", 1)
    assert nxt == _dt("2026-12-21 03:17:00")
    assert backup_schedule.latest_occurrence(monday, "weekly", "03:17", 1) == \
        _dt("2026-12-14 03:17:00")
    nxt2 = backup_schedule.next_occurrence(_dt("2026-12-21 03:17:00"), "weekly", "03:17", 1)
    assert nxt2 == _dt("2026-12-28 03:17:00")


def test_failure_backoff_and_upgrade_to_next_window():
    key = "daily:2026-12-22:03:17"
    now = _dt("2026-12-22 03:17:00")
    failures = {}
    for attempt, delay in enumerate(backup_schedule.RETRY_DELAYS_S, start=1):
        failures = backup_schedule.record_failure(failures, key, now, error="x")
        assert failures[key]["attempts"] == attempt
        retry_at = _dt(failures[key]["next_retry_at"])
        assert retry_at == now + timedelta(seconds=delay)
        due, _k, _occ = backup_schedule.is_due(
            retry_at - timedelta(seconds=1), frequency="daily",
            time_text="03:17", weekday=1,
            anchor_at="2026-12-21 12:00:00", failures=failures)
        assert due is False
        due, _k, _occ = backup_schedule.is_due(
            retry_at, frequency="daily", time_text="03:17", weekday=1,
            anchor_at="2026-12-21 12:00:00", failures=failures)
        assert due is (attempt < backup_schedule.MAX_ATTEMPTS)
        now = retry_at
    # 三次失败后本窗口不再重试
    due, _k, _occ = backup_schedule.is_due(
        _dt("2026-12-22 23:00:00"), frequency="daily", time_text="03:17",
        weekday=1, anchor_at="2026-12-21 12:00:00", failures=failures)
    assert due is False


def test_next_run_and_clock_backwards():
    anchor = "2026-12-21 12:00:00"
    nxt = backup_schedule.next_run_at(
        _dt("2026-12-22 04:00:00"), enabled=True, configured=True,
        frequency="daily", time_text="03:17", weekday=1, anchor_at=anchor)
    assert nxt == _dt("2026-12-23 03:17:00")
    # 时钟回拨到同一窗口，已经成功过就不再重复
    due, _key, _occ = backup_schedule.is_due(
        _dt("2026-12-22 03:10:00"), frequency="daily", time_text="03:17",
        weekday=1, anchor_at=anchor, last_success_at="2026-12-22 03:20:00")
    assert due is False