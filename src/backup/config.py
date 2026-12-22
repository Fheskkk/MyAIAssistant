"""备份设置装载、校验与原子写入（backup.local.yaml）。

设置存放在 ``backup:`` 段的扁平键里（与现有 backup 覆盖层浅合并规则兼容）：
``repository_dir``、``schedule_enabled``、``schedule_frequency``、``schedule_time``、
``schedule_weekday``、``retention_keep``、``categories``。旧 ``local_dir`` /
``remote_dir`` 与未知键原样保留，绝不改写 tracked 文件。

``ASSISTANT_BACKUP_YAML`` 显式指定文件时设置只读（保存会返回明确错误），避免
客户端保存后实际不生效。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from src.backup.categories import (
    CATEGORY_KEYS,
    DEFAULT_RETENTION_KEEP,
    DEFAULT_SCHEDULE_TIME,
)
from src.backup.errors import BackupConfigError

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_FREQUENCIES = ("daily", "weekly")
_MANAGED_KEYS = (
    "repository_dir",
    "schedule_enabled",
    "schedule_frequency",
    "schedule_time",
    "schedule_weekday",
    "retention_keep",
    "categories",
)


@dataclass(frozen=True)
class BackupSources:
    tracked: Path
    local: Path
    explicit: Path | None = None
    source: str = "tracked"
    editable: bool = True


@dataclass(frozen=True)
class BackupSettings:
    repository_dir: str = ""
    schedule_enabled: bool = False
    schedule_frequency: str = "daily"
    schedule_time: str = DEFAULT_SCHEDULE_TIME
    schedule_weekday: int = 1
    retention_keep: int = DEFAULT_RETENTION_KEEP
    categories: tuple[str, ...] = field(default_factory=lambda: CATEGORY_KEYS)

    def as_dict(self) -> dict:
        return {
            "repository_dir": self.repository_dir,
            "schedule_enabled": self.schedule_enabled,
            "schedule_frequency": self.schedule_frequency,
            "schedule_time": self.schedule_time,
            "schedule_weekday": self.schedule_weekday,
            "retention_keep": self.retention_keep,
            "categories": list(self.categories),
        }


def _backup_sources() -> BackupSources:
    from src.common import config_sources, paths

    tracked = paths.TRACKED_CONFIG_DIR / "backup.yaml"
    local_dir = paths.local_config_dir()
    src = config_sources.backup(
        default_path=tracked, local_fallback_dir=local_dir)
    explicit = src.explicit
    if explicit is not None:
        return BackupSources(tracked=tracked, local=src.local,
                             explicit=explicit, source="explicit", editable=False)
    if src.local.is_file():
        return BackupSources(tracked=tracked, local=src.local,
                             source="local", editable=True)
    return BackupSources(tracked=tracked, local=src.local,
                         source="tracked", editable=True)


def _read_doc(path: Path) -> dict:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise BackupConfigError("backup_config_invalid", f"备份配置文件不存在：{path.name}") from None
    except (OSError, yaml.YAMLError) as exc:
        raise BackupConfigError(
            "backup_config_invalid", f"备份配置文件不可读：{path.name}（{type(exc).__name__}）"
        ) from None
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise BackupConfigError("backup_config_invalid", f"备份配置文件顶层必须是映射：{path.name}")
    return raw


def _validate_section(section: dict) -> BackupSettings:
    if not isinstance(section, dict):
        raise BackupConfigError("backup_config_invalid", "backup: 段必须是映射")

    def _bad(field_name: str, message: str) -> BackupConfigError:
        return BackupConfigError(
            "invalid_parameter", message, extra={"field": field_name})

    raw_dir = section.get("repository_dir", "")
    if raw_dir is None:
        raw_dir = ""
    if not isinstance(raw_dir, str):
        raise _bad("repository_dir", "备份目录必须是字符串")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_dir):
        raise _bad("repository_dir", "备份目录包含非法控制字符")
    repository_dir = raw_dir.strip()

    enabled = section.get("schedule_enabled", False)
    if not isinstance(enabled, bool):
        raise _bad("schedule_enabled", "自动备份开关必须是布尔值")

    freq = section.get("schedule_frequency", "daily")
    if freq not in _FREQUENCIES:
        raise _bad("schedule_frequency", "备份频率只支持每天（daily）或每周（weekly）")

    time_value = section.get("schedule_time", DEFAULT_SCHEDULE_TIME)
    if not isinstance(time_value, str) or not _TIME_RE.fullmatch(time_value):
        raise _bad("schedule_time", "备份时间必须是 HH:MM（24 小时制）")

    weekday = section.get("schedule_weekday", 1)
    if isinstance(weekday, bool) or not isinstance(weekday, int) or not 1 <= weekday <= 7:
        raise _bad("schedule_weekday", "星期必须是 1（周一）到 7（周日）")
    if freq == "weekly" and weekday is None:
        raise _bad("schedule_weekday", "每周备份必须指定星期")

    keep = section.get("retention_keep", DEFAULT_RETENTION_KEEP)
    if isinstance(keep, bool) or not isinstance(keep, int) or not 0 <= keep <= 3650:
        raise _bad("retention_keep", "保留份数必须是 0 到 3650 的整数（0 表示不自动清理）")

    raw_categories = section.get("categories", list(CATEGORY_KEYS))
    if not isinstance(raw_categories, list) or not raw_categories:
        raise _bad("categories", "至少选择一个要备份的数据类别")
    categories: list[str] = []
    for item in raw_categories:
        if not isinstance(item, str) or item not in CATEGORY_KEYS:
            raise _bad("categories", f"未知的数据类别：{item!r}")
        if item in categories:
            raise _bad("categories", f"数据类别重复：{item}")
        categories.append(item)
    ordered = tuple(key for key in CATEGORY_KEYS if key in categories)

    if enabled and not repository_dir:
        raise _bad("repository_dir", "启用自动备份前需要先设置备份目录")

    return BackupSettings(
        repository_dir=repository_dir,
        schedule_enabled=enabled,
        schedule_frequency=freq,
        schedule_time=time_value,
        schedule_weekday=weekday,
        retention_keep=keep,
        categories=ordered,
    )


def load_settings() -> tuple[BackupSettings, BackupSources]:
    """读取有效设置与配置来源；配置损坏时抛 BackupConfigError。"""
    from src.common import config_version

    sources = _backup_sources()
    searcher: list[Path] = []
    tracked_doc: dict = {}
    if sources.tracked.is_file():
        tracked_doc = _read_doc(sources.tracked)
        config_version.ensure_supported(tracked_doc, sources.tracked)
        searcher.append(sources.tracked)
    if sources.explicit is not None:
        explicit_doc = _read_doc(sources.explicit)
        config_version.ensure_supported(explicit_doc, sources.explicit)
        section = explicit_doc.get("backup") or {}
    else:
        local_section: dict = {}
        if sources.local.is_file():
            local_doc = _read_doc(sources.local)
            config_version.ensure_supported(local_doc, sources.local)
            local_section = local_doc.get("backup") or {}
            if not isinstance(local_section, dict):
                raise BackupConfigError("backup_config_invalid", "backup.local.yaml 的 backup: 段必须是映射")
        base_section = tracked_doc.get("backup") or {}
        if not isinstance(base_section, dict):
            raise BackupConfigError("backup_config_invalid", "configs/backup.yaml 的 backup: 段必须是映射")
        section = {**base_section, **local_section}
    settings = _validate_section(section)
    return settings, sources


def _local_doc_for_write(local_path: Path) -> dict:
    if not local_path.is_file():
        return {"config_version": 1, "backup": {}}
    doc = _read_doc(local_path)
    if not isinstance(doc.get("backup"), dict):
        if "backup" in doc and doc.get("backup") is not None:
            raise BackupConfigError("backup_config_invalid", "backup.local.yaml 的 backup: 段必须是映射")
        doc["backup"] = {}
    doc.setdefault("config_version", 1)
    return doc


def save_settings(settings: BackupSettings) -> BackupSources:
    """原子写入 backup.local.yaml；保留 local_dir/remote_dir/未知键。

    只写受管键；显式配置（ASSISTANT_BACKUP_YAML）时拒绝写入。
    """
    from src.common import config_io

    sources = _backup_sources()
    if not sources.editable:
        raise BackupConfigError(
            "backup_settings_readonly",
            "备份配置由环境变量 ASSISTANT_BACKUP_YAML 指定，无法在客户端修改",
        )
    # 先验证一次（防止构造了非法 BackupSettings 直接写入）。
    validated = _validate_section(settings.as_dict())
    doc = _local_doc_for_write(sources.local)
    section = dict(doc.get("backup") or {})
    payload = validated.as_dict()
    for key in _MANAGED_KEYS:
        section[key] = payload[key]
    # 取消旧式 memory 等遗留键保持原样；这里只更新受管键。
    doc["backup"] = section
    doc.setdefault("config_version", 1)
    try:
        config_io.write_yaml_doc(sources.local, doc)
        try:
            sources.local.chmod(0o600)
        except OSError:
            pass
    except OSError as exc:
        hint = config_io.write_error_hint(exc)
        raise BackupConfigError("config_write_failed", f"备份配置写入失败：{hint}") from None
    return _backup_sources()


def settings_view(settings: BackupSettings, sources: BackupSources) -> dict:
    return {
        "settings": settings.as_dict(),
        "meta": {
            "editable": sources.editable,
            "source": sources.source,
            "timezone": "Asia/Shanghai",
            "config_error": None,
        },
    }