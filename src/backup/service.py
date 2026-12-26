"""备份服务：设置、运行、调度、历史、校验与恢复启动编排。"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from loguru import logger

from src.backup import config as config_unit
from src.backup import package as package_unit
from src.backup import schedule as schedule_unit
from src.backup.categories import (
    ALL_BUSINESS_TABLES,
    CATEGORY_KEYS,
    CATEGORY_SPECS,
    DEFAULT_RETENTION_KEEP,
    DEFAULT_SCHEDULE_TIME,
    category_options,
)
from src.backup.errors import (
    BackupConfigError,
    BackupError,
    BackupPackageError,
    BackupPathError,
    BackupRepositoryError,
    BackupRestoreError,
    BackupStartupBlocked,
)
from src.backup.repository import (
    MARKER_NAME,
    SAFETY_TAG_PREFIX,
    TAG_PREFIX,
    WRITE_PERMISSION_MESSAGE,
    BackupRepository,
    GitCommandError,
    PathPolicy,
    _mount_info,
    _read_marker_file,
    git_capability,
    inspect_repository_path,
    validate_repository_path,
)
from src.backup.restore import restore_package
from src.common import config_io, paths as common_paths
from src.common.timeutil import SHANGHAI

STATE_FILENAME = "backup.state.json"
LOG_FILENAME = "backup.jsonl"
DEFAULT_SCHEDULER_INTERVAL_S = 15.0
DEFAULT_STARTUP_GRACE_S = 30.0


def _now_default() -> datetime:
    return datetime.now(SHANGHAI)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=SHANGHAI)
    return value.astimezone(SHANGHAI).isoformat(timespec="seconds")


def _parse_iso(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI)
    return parsed.astimezone(SHANGHAI)


class BackupService:
    def __init__(
        self,
        *,
        data_root: Path,
        dsn: str,
        schema: str = "public",
        local_configs_dir: Path,
        tracked_configs_dir: Path | None = None,
        log_dir: Path,
        now_fn=None,
        start_background: bool = True,
        startup_grace_s: float = DEFAULT_STARTUP_GRACE_S,
        scheduler_interval_s: float = DEFAULT_SCHEDULER_INTERVAL_S,
        allow_tmp_paths: bool = False,
        restart_callback=None,
    ) -> None:
        self.data_root = Path(data_root)
        self.dsn = str(dsn or "")
        self.schema = str(schema or "public")
        self.local_configs_dir = Path(local_configs_dir)
        self.tracked_configs_dir = Path(tracked_configs_dir) if tracked_configs_dir is not None \
            else common_paths.TRACKED_CONFIG_DIR
        self.log_dir = Path(log_dir)
        self._now = now_fn or _now_default
        self._state_path = self.local_configs_dir / STATE_FILENAME
        self._log_path = self.log_dir / LOG_FILENAME
        self.startup_grace_s = float(startup_grace_s)
        self.scheduler_interval_s = max(1.0, float(scheduler_interval_s))
        self.allow_tmp_paths = bool(allow_tmp_paths)
        self.restart_callback = restart_callback
        self._state_lock = threading.RLock()
        self._op_lock = threading.Lock()
        self._idle = threading.Event()
        self._idle.set()
        self._state = self._load_state()

    # ------------------------------------------------------------------ 状态
    def _default_state(self) -> dict:
        return {
            "version": 1,
            "server_id": self._read_server_id_or_none(),
            "data_root": str(self.data_root.resolve(strict=False)),
            "repository": {},
            "schedule": {"anchor_at": None, "last_success_at": None,
                         "last_failure": None, "failures": {}},
            "run": {"state": "idle"},
            "restore": {"state": "idle"},
            "last_verify": None,
        }

    def _load_state(self) -> dict:
        state = self._default_state()
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return state
        if not isinstance(raw, dict):
            return state
        for key in ("repository", "schedule", "run", "restore"):
            if isinstance(raw.get(key), dict):
                state[key] = raw[key]
        for key in ("server_id", "data_root", "last_verify", "version"):
            if key in raw:
                state[key] = raw[key]
        return state

    def _save_state(self) -> None:
        with self._state_lock:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            text = json.dumps(self._state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            try:
                config_io.atomic_write_text(self._state_path, text, 0o600)
            except OSError as exc:
                logger.warning("备份状态写入失败：{}", type(exc).__name__)

    def _update_state(self, fn) -> None:
        with self._state_lock:
            fn(self._state)
            self._save_state()

    def _state_copy(self) -> dict:
        with self._state_lock:
            return copy.deepcopy(self._state)

    def _read_server_id_or_none(self) -> str | None:
        path = self.data_root / "server_identity.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        value = str(payload.get("server_id") or "").strip()
        return value or None

    def _server_id(self) -> str:
        value = self._read_server_id_or_none()
        if not value:
            raise BackupError("backup_incomplete", "服务端身份尚未生成，无法使用备份")
        return value

    def _now_dt(self) -> datetime:
        value = self._now()
        if value.tzinfo is None:
            value = value.replace(tzinfo=SHANGHAI)
        return value.astimezone(SHANGHAI)

    def _log_record(self, record: dict) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        with open(self._log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")

    def _read_runs(self, limit: int = 50) -> list[dict]:
        if not self._log_path.is_file():
            return []
        rows: list[dict] = []
        try:
            with open(self._log_path, "r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(item, dict):
                        rows.append(item)
        except OSError:
            return []
        rows.reverse()
        return rows[:max(1, limit)]

    # ------------------------------------------------------------------ 配置/路径
    def _policy(self) -> PathPolicy:
        legacy = {
            common_paths.REPO_ROOT / "backup",
            common_paths.REPO_ROOT / "backups",
            common_paths.REPO_ROOT / "backup" / "joint",
        }
        try:
            _, sources = config_unit.load_settings()
            from src.common import config_sources
            import yaml

            doc_paths = [sources.tracked, sources.local]
            for path in doc_paths:
                if not path.is_file():
                    continue
                try:
                    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
                except (OSError, yaml.YAMLError):
                    continue
                section = raw.get("backup") if isinstance(raw, dict) else None
                local_dir = section.get("local_dir") if isinstance(section, dict) else None
                if isinstance(local_dir, str) and local_dir.strip():
                    candidate = Path(local_dir.strip())
                    if not candidate.is_absolute():
                        candidate = common_paths.REPO_ROOT / candidate
                    legacy.add(candidate)
        except BackupError:
            pass
        return PathPolicy(
            data_root=self.data_root,
            log_dir=self.log_dir,
            config_dir=self.local_configs_dir,
            code_root=common_paths.REPO_ROOT,
            legacy_targets=tuple(sorted(legacy, key=str)),
            allow_tmp=self.allow_tmp_paths,
        )

    def _current_repo_identity(self) -> dict:
        state = self._state_copy()
        return dict(state.get("repository") or {})

    def preview_path(self, raw: object, *, probe_write: bool = True) -> dict:
        preview = inspect_repository_path(raw, self._policy(), probe_write=probe_write)
        if not preview.get("valid"):
            return preview
        server_id = self._read_server_id_or_none()
        state_repo = self._current_repo_identity()
        current_path = state_repo.get("path")
        resolved = preview.get("path")
        if preview.get("managed"):
            if server_id and preview.get("server_id") and preview.get("server_id") != server_id:
                preview.update({
                    "valid": False, "state": "identity_mismatch",
                    "error": "backup_repository_invalid",
                    "message": "备份目录属于另一个服务端，不能复用",
                    "requires_confirm": False, "requires_reinitialize": False,
                })
                return preview
            if current_path and current_path == resolved:
                expected_uuid = state_repo.get("uuid")
                if expected_uuid and preview.get("repository_uuid") != expected_uuid:
                    preview.update({
                        "state": "identity_mismatch",
                        "requires_reinitialize": True,
                        "requires_confirm": True,
                        "message": "备份目录里的仓库与记录不一致（可能被重建或替换）",
                    })
            return preview
        if current_path and current_path == resolved:
            preview.update({
                "state": "missing_marker",
                "requires_confirm": True,
                "requires_reinitialize": True,
                "message": "原备份目录里的仓库标记不见了（磁盘可能未挂载或被清空）；"
                           "确认磁盘已挂载/数据已清空后才可重新初始化",
            })
        return preview

    def _verify_repo_matches_state(self, repo: BackupRepository, state_repo: dict) -> dict:
        marker = repo.verify_managed()
        expected_uuid = state_repo.get("uuid")
        if expected_uuid and marker.get("repository_uuid") != expected_uuid:
            raise BackupRepositoryError(
                "backup_repository_invalid",
                "备份仓库身份与本地记录不一致（目录被更换或重新初始化）；请重新保存备份设置",
            )
        expected_device = state_repo.get("device")
        if expected_device is not None:
            current = _mount_info(repo.path)
            if current.get("device") is not None and int(current["device"]) != int(expected_device):
                raise BackupRepositoryError(
                    "backup_repository_invalid",
                    "备份目录所在磁盘/挂载点已变化；请确认挂载后再操作或重新保存设置",
                )
        return marker

    def _repo_for_settings(self, settings: config_unit.BackupSettings) -> BackupRepository:
        if not settings.repository_dir:
            raise BackupError("backup_not_configured", "尚未设置备份目录")
        path = Path(settings.repository_dir)
        validate_repository_path(str(path), self._policy())
        return BackupRepository(path, self._server_id())

    def _active_restore(self, state: dict | None = None) -> bool:
        state = state or self._state_copy()
        restore = state.get("restore") or {}
        return bool(restore.get("pending") or restore.get("state") in
                    ("preparing", "restarting", "restoring"))

    def _busy(self, state: dict | None = None) -> bool:
        state = state or self._state_copy()
        run = state.get("run") or {}
        return bool(run.get("state") == "running" or self._active_restore(state))

    # ------------------------------------------------------------------ 设置
    def _load_settings_or_defaults(self) -> tuple[config_unit.BackupSettings, config_unit.BackupSources | None, str | None]:
        try:
            settings, sources = config_unit.load_settings()
            return settings, sources, None
        except BackupConfigError as exc:
            return config_unit.BackupSettings(), None, exc.detail
        except Exception as exc:  # noqa: BLE001
            logger.warning("备份配置读取异常：{!r}", exc)
            return config_unit.BackupSettings(), None, "备份配置读取失败"

    def save_settings(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise BackupError("invalid_parameter", "请求体必须是 JSON 对象")
        allowed = {
            "repository_dir", "schedule_enabled", "schedule_frequency",
            "schedule_time", "schedule_weekday", "retention_keep", "categories",
            "confirm_initialize", "confirm_reinitialize",
        }
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise BackupError("invalid_parameter", f"不支持的设置字段：{unknown[0]}",
                              extra={"field": unknown[0]})
        confirm_init = bool(payload.get("confirm_initialize"))
        confirm_reinit = bool(payload.get("confirm_reinitialize"))
        current, sources = config_unit.load_settings()
        if not sources.editable:
            raise BackupConfigError(
                "backup_settings_readonly",
                "备份配置由环境变量 ASSISTANT_BACKUP_YAML 指定，无法在客户端修改",
            )
        if self._busy():
            state = self._state_copy()
            if self._active_restore(state):
                raise BackupError("backup_restore_in_progress", "恢复任务正在进行，暂时不能修改设置")
            raise BackupError("backup_in_progress", "备份正在运行，暂时不能修改设置")
        if not self._op_lock.acquire(blocking=False):
            raise BackupError("backup_in_progress", "备份任务正在进行，暂时不能修改设置")
        try:
            merged = current.as_dict()
            for key in ("repository_dir", "schedule_enabled", "schedule_frequency",
                        "schedule_time", "schedule_weekday", "retention_keep",
                        "categories"):
                if key in payload:
                    merged[key] = payload[key]
            merged["schedule_weekday"] = merged.get("schedule_weekday") or 1
            validated = config_unit._validate_section(merged)
            now = self._now_dt()
            raw_dir = validated.repository_dir
            resolved_path: Path | None = None
            repo_init = False
            server_id = None
            if raw_dir:
                server_id = self._server_id()
                capability = git_capability()
                if not capability.get("available"):
                    raise BackupRepositoryError(
                        "backup_git_unavailable",
                        capability.get("message") or "服务器未安装可用的 git")
                resolved_path = validate_repository_path(raw_dir, self._policy())
                writable_preview = inspect_repository_path(
                    str(resolved_path), self._policy(), probe_write=True)
                if not writable_preview.get("valid"):
                    raise BackupPathError(
                        writable_preview.get("error") or "backup_path_conflict",
                        writable_preview.get("message") or "备份目录不可用",
                    )
                state = self._state_copy()
                state_repo = state.get("repository") or {}
                previous_path = state_repo.get("path")
                managed = inspect_repository_path(str(resolved_path), self._policy()).get("managed")
                repo = BackupRepository(resolved_path, server_id)
                if managed:
                    marker = repo.verify_managed()
                    if previous_path == str(resolved_path):
                        expected_uuid = state_repo.get("uuid")
                        if expected_uuid and marker.get("repository_uuid") != expected_uuid:
                            if not confirm_reinit:
                                raise BackupPathError(
                                    "backup_confirm_required",
                                    "备份目录里的仓库与本地记录不一致；确认要重新采用后再保存",
                                )
                    else:
                        if not confirm_init:
                            raise BackupPathError(
                                "backup_confirm_required",
                                "目标目录已有备份仓库；确认使用它后再保存",
                            )
                else:
                    preview = inspect_repository_path(str(resolved_path), self._policy())
                    if not preview.get("valid"):
                        raise BackupPathError(preview.get("error") or "backup_path_conflict",
                                              preview.get("message") or "备份目录不可用")
                    if previous_path == str(resolved_path):
                        if not confirm_reinit:
                            raise BackupPathError(
                                "backup_confirm_required",
                                "原备份目录里的仓库标记不见了；确认磁盘已挂载且要重新初始化后再保存",
                            )
                    elif not confirm_init:
                        raise BackupPathError(
                            "backup_confirm_required",
                            "首次使用该备份目录需要确认初始化",
                        )
                    try:
                        marker = repo.initialize()
                    except PermissionError:
                        raise BackupPathError(
                            "backup_path_conflict", WRITE_PERMISSION_MESSAGE) from None
                    repo_init = True
            # 初始化/校验通过后保存设置（保留旧键）
            if resolved_path is not None and str(resolved_path) != validated.repository_dir:
                from dataclasses import replace
                validated = replace(validated, repository_dir=str(resolved_path))
            new_sources = config_unit.save_settings(validated)
            # 调度锚点：启用变化/时间变化时重置；其他保存保持不变
            schedule_changed = (
                current.schedule_enabled != validated.schedule_enabled
                or current.schedule_frequency != validated.schedule_frequency
                or current.schedule_time != validated.schedule_time
                or current.schedule_weekday != validated.schedule_weekday
            )
            repo_meta = {}
            if resolved_path is not None:
                marker = BackupRepository(resolved_path, server_id or "").verify_managed()
                mount = _mount_info(resolved_path)
                repo_meta = {
                    "path": str(resolved_path),
                    "uuid": marker.get("repository_uuid"),
                    "server_id": marker.get("server_id"),
                    "device": mount.get("device"),
                    "mount_point": mount.get("mount_point"),
                    "fs_type": mount.get("fs_type"),
                    "initialized_at": marker.get("created_at"),
                }

            def mutate(st: dict) -> None:
                if repo_meta:
                    st["repository"] = repo_meta
                elif not validated.repository_dir:
                    st["repository"] = {}
                sched = st.setdefault("schedule", {})
                if schedule_changed or not sched.get("anchor_at"):
                    sched["anchor_at"] = _iso(now)
                if not validated.schedule_enabled:
                    sched["failures"] = {}
                if new_sources.local != sources.local:
                    pass
                st["server_id"] = self._read_server_id_or_none()
                st["data_root"] = str(self.data_root.resolve(strict=False))

            self._update_state(mutate)
            return self.get_view()
        finally:
            self._op_lock.release()

    # ------------------------------------------------------------------ 视图
    def _repository_status(self, settings: config_unit.BackupSettings) -> dict:
        state = self._state_copy()
        state_repo = state.get("repository") or {}
        result = {
            "state": "unconfigured",
            "path": settings.repository_dir or None,
            "initialized": False,
            "latest_tag": None,
            "snapshots_count": 0,
            "message": None,
        }
        if not settings.repository_dir:
            return result
        preview = self.preview_path(settings.repository_dir, probe_write=False)
        if preview.get("managed") and preview.get("valid"):
            st = dict(preview)
            st.update({"state": "managed", "initialized": True})
            if state_repo.get("uuid") and st.get("repository_uuid") != state_repo.get("uuid"):
                st.update({"state": "error",
                           "message": "仓库身份与本地记录不一致"})
            try:
                repo = BackupRepository(Path(preview["path"]), self._server_id())
                usage = repo.usage()
                st["usage"] = usage
                latest = repo.latest_snapshot()
                if latest:
                    st["latest_tag"] = latest.get("tag")
                    st["latest_snapshot"] = latest
                st["snapshots_count"] = len(repo.list_snapshots(limit=500))
            except Exception as exc:  # noqa: BLE001
                st["state"] = "error"
                st["message"] = getattr(exc, "detail", "备份仓库状态读取失败")
            return st
        if not preview.get("valid"):
            result.update({
                "state": preview.get("state") or "error",
                "message": preview.get("message"),
                "error": preview.get("error"),
            })
            return result
        state_name = preview.get("state")
        result.update({
            "state": "missing" if state_name in ("new", "empty", "missing_marker") else state_name,
            "message": preview.get("message"),
            "preview": preview,
        })
        return result

    def _schedule_status(self, settings: config_unit.BackupSettings, state: dict) -> dict:
        sched = state.get("schedule") or {}
        now = self._now_dt()
        next_at = schedule_unit.next_run_at(
            now,
            enabled=bool(settings.schedule_enabled),
            configured=bool(settings.repository_dir),
            frequency=settings.schedule_frequency,
            time_text=settings.schedule_time,
            weekday=settings.schedule_weekday,
            anchor_at=sched.get("anchor_at"),
            last_success_at=sched.get("last_success_at"),
            failures=sched.get("failures"),
        )
        return {
            "enabled": bool(settings.schedule_enabled),
            "next_run_at": _iso(next_at),
            "anchor_at": sched.get("anchor_at"),
            "last_success_at": sched.get("last_success_at"),
            "last_failure": sched.get("last_failure"),
            "failures": sched.get("failures") or {},
        }

    def get_status(self) -> dict:
        settings, _, config_error = self._load_settings_or_defaults()
        state = self._state_copy()
        run = dict(state.get("run") or {"state": "idle"})
        restore = self.restore_status()
        return {
            "configured": bool(settings.repository_dir),
            "run": run,
            "schedule": self._schedule_status(settings, state),
            "restore": restore,
            "last_verify": state.get("last_verify"),
            "config_error": config_error,
            "timezone": "Asia/Shanghai",
        }

    def get_view(self) -> dict:
        settings, sources, config_error = self._load_settings_or_defaults()
        state = self._state_copy()
        repo_status = self._repository_status(settings) if not config_error else {
            "state": "error", "initialized": False, "message": config_error,
        }
        view = config_unit.settings_view(
            settings, sources or config_unit.BackupSources(
                tracked=self.tracked_configs_dir / "backup.yaml",
                local=self.local_configs_dir / "backup.local.yaml",
                source="tracked", editable=False))
        if config_error:
            view["meta"]["config_error"] = config_error
            view["meta"]["editable"] = False
        view["meta"]["category_options"] = category_options()
        view["meta"]["categories"] = [
            {"key": spec.key, "name": spec.name, "description": spec.description}
            for spec in CATEGORY_SPECS
        ]
        view["capabilities"] = {"git": git_capability()}
        view["repository"] = repo_status
        view["run"] = dict(state.get("run") or {"state": "idle"})
        view["schedule"] = self._schedule_status(settings, state)
        view["restore"] = self.restore_status()
        view["last_verify"] = state.get("last_verify")
        return view

    # ------------------------------------------------------------------ 备份执行
    def _finish_run_state(self, run_id: str, *, ok: bool, record: dict) -> None:
        def mutate(st: dict) -> None:
            st["run"] = {
                "state": "idle",
                "run_id": run_id,
                "last_result": "ok" if ok else "failed",
                "finished_at": record.get("finished_at"),
                "tag": record.get("tag"),
                "error": record.get("error"),
            }
            sched = st.setdefault("schedule", {})
            if ok:
                sched["last_success_at"] = record.get("finished_at")
                sched["last_failure"] = None
                sched["failures"] = {}
            else:
                sched["last_failure"] = {
                    "ts": record.get("finished_at"),
                    "error": record.get("error"),
                    "trigger": record.get("trigger"),
                }
        self._update_state(mutate)

    def _execute_backup(self, run_id: str, trigger: str, occurrence_key: str | None,
                        started_at: datetime) -> dict:
        staging: Path | None = None
        repo: BackupRepository | None = None
        record: dict = {
            "run_id": run_id, "trigger": trigger,
            "started_at": _iso(started_at),
            "status": "failed", "ok": False,
        }
        try:
            with self._op_lock:
                settings, sources = config_unit.load_settings()
                if not settings.repository_dir:
                    raise BackupError("backup_not_configured", "尚未设置备份目录")
                server_id = self._server_id()
                resolved = validate_repository_path(settings.repository_dir, self._policy())
                repo = BackupRepository(resolved, server_id)
                state_repo = self._current_repo_identity()
                with repo.lock():
                    self._verify_repo_matches_state(repo, state_repo)
                    repo.cleanup_staging()
                    staging = repo.make_staging_dir()
                    self._set_run_phase("building")
                    manifest = package_unit.build_package(
                        data_root=self.data_root,
                        dsn=self.dsn,
                        schema=self.schema,
                        local_configs_dir=self.local_configs_dir,
                        tracked_configs_dir=self.tracked_configs_dir,
                        categories=settings.categories,
                        out_dir=staging,
                        mode="normal",
                    )
                    self._set_run_phase("committing")
                    commit = repo.commit_package(
                        staging, tag_prefix=TAG_PREFIX,
                        now=self._now_dt(),
                        message=(
                            f"备份 {manifest.get('created_at')} "
                            f"类别 {','.join(manifest.get('categories') or [])}"
                        ),
                    )
                    self._set_run_phase("pruning")
                    try:
                        prune = repo.prune(settings.retention_keep)
                    except Exception as exc:  # noqa: BLE001 — 清理失败不影响快照成功
                        logger.warning("备份旧版本清理失败：{!r}", exc)
                        prune = {"removed": [], "gc_ok": False}
                    record.update({
                        "status": "ok", "ok": True,
                        "tag": commit.get("tag"), "commit": commit.get("commit"),
                        "finished_at": _iso(self._now_dt()),
                        "files": manifest.get("files"),
                        "tables": len(manifest.get("tables") or {}),
                        "categories": manifest.get("categories"),
                        "pruned": prune.get("removed") or [],
                    })
                    shutil.rmtree(staging, ignore_errors=True)
                    staging = None
                    self._run_log(record, started_at)
                    self._finish_run_state(run_id, ok=True, record=record)
                    return record
        except Exception as exc:  # noqa: BLE001 — 失败转状态与日志
            detail = self._safe_error(exc)
            logger.warning("备份失败（run={} trigger={}）：{}", run_id, trigger, detail)
            record.update({"error": detail, "finished_at": _iso(self._now_dt())})
            if trigger == "scheduled" and occurrence_key:
                def mutate_schedule(st: dict) -> None:
                    sched = st.setdefault("schedule", {})
                    sched["failures"] = schedule_unit.record_failure(
                        sched.get("failures"), occurrence_key, self._now_dt(),
                        error=detail)
                self._update_state(mutate_schedule)
            self._finish_run_state(run_id, ok=False, record=record)
            self._run_log(record, started_at)
            return record
        finally:
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
            if repo is not None:
                repo.cleanup_staging()
            with self._state_lock:
                self._idle.set()

    def _set_run_phase(self, phase: str) -> None:
        def mutate(st: dict) -> None:
            run = st.setdefault("run", {})
            if run.get("state") == "running":
                run["phase"] = phase
        self._update_state(mutate)

    def _run_log(self, record: dict, started_at: datetime) -> None:
        done_at = _parse_iso(record.get("finished_at")) or self._now_dt()
        entry = {
            "ts": _iso(done_at),
            "run_id": record.get("run_id"),
            "trigger": record.get("trigger"),
            "status": record.get("status"),
            "duration_s": round((done_at - started_at).total_seconds(), 3),
            "tag": record.get("tag"),
            "commit": record.get("commit"),
            "categories": record.get("categories"),
            "files": record.get("files"),
            "tables": record.get("tables"),
            "bytes": ((record.get("files") or {}).get("bytes") if isinstance(record.get("files"), dict) else None),
            "error": record.get("error"),
            "pruned": record.get("pruned"),
        }
        try:
            self._log_record(entry)
        except OSError as exc:
            logger.warning("备份日志写入失败：{!r}", exc)

    def _safe_error(self, exc: BaseException) -> str:
        if isinstance(exc, GitCommandError):
            logger.warning("Git 错误详情：{}", exc.stderr)
            return "Git 仓库操作失败"
        if isinstance(exc, BackupError):
            return exc.detail or exc.code
        logger.exception("备份未预期异常：{!r}", exc)
        return "备份失败（内部错误）"

    def start_backup(self, trigger: str = "manual", *, now: datetime | None = None,
                     occurrence_key: str | None = None) -> dict:
        now = now or self._now_dt()
        run_id = f"run_{uuid.uuid4().hex[:16]}"
        with self._state_lock:
            state = self._state_copy()
            if self._active_restore(state):
                raise BackupError("backup_restore_in_progress", "恢复任务正在进行")
            if (state.get("run") or {}).get("state") == "running":
                raise BackupError("backup_in_progress", "已有备份正在运行")
            settings, _ = config_unit.load_settings()
            if not settings.repository_dir:
                raise BackupError("backup_not_configured", "尚未设置备份目录")
            self._idle.clear()
            self._state["run"] = {
                "state": "running", "run_id": run_id, "trigger": trigger,
                "phase": "preparing", "started_at": _iso(now),
            }
            self._save_state()
        if trigger == "scheduled" and not occurrence_key:
            occurrence = schedule_unit.latest_occurrence(
                now, settings.schedule_frequency, settings.schedule_time,
                settings.schedule_weekday)
            occurrence_key = schedule_unit.occurrence_key(
                settings.schedule_frequency, settings.schedule_time,
                settings.schedule_weekday, occurrence)
        thread = threading.Thread(
            target=self._execute_backup,
            args=(run_id, trigger, occurrence_key, now),
            name=f"backup-{run_id}", daemon=True,
        )
        thread.start()
        return {"run_id": run_id, "state": "running", "trigger": trigger,
                "started_at": _iso(now)}

    def run_backup_blocking(self, trigger: str = "manual", *,
                            now: datetime | None = None,
                            occurrence_key: str | None = None) -> dict:
        """同步执行一次备份（测试/CLI 用）。"""
        now = now or self._now_dt()
        run_id = f"run_{uuid.uuid4().hex[:16]}"
        with self._state_lock:
            state = self._state_copy()
            if self._active_restore(state):
                raise BackupError("backup_restore_in_progress", "恢复任务正在进行")
            if (state.get("run") or {}).get("state") == "running":
                raise BackupError("backup_in_progress", "已有备份正在运行")
            settings, _ = config_unit.load_settings()
            if not settings.repository_dir:
                raise BackupError("backup_not_configured", "尚未设置备份目录")
            self._state["run"] = {
                "state": "running", "run_id": run_id, "trigger": trigger,
                "phase": "preparing", "started_at": _iso(now),
            }
            self._save_state()
        if trigger == "scheduled" and not occurrence_key:
            occurrence = schedule_unit.latest_occurrence(
                now, settings.schedule_frequency, settings.schedule_time,
                settings.schedule_weekday)
            occurrence_key = schedule_unit.occurrence_key(
                settings.schedule_frequency, settings.schedule_time,
                settings.schedule_weekday, occurrence)
        return self._execute_backup(run_id, trigger, occurrence_key, now)

    def wait_idle(self, timeout: float = 60.0) -> bool:
        return self._idle.wait(timeout)

    # ------------------------------------------------------------------ 安全备份/恢复
    def _create_safety_backup(self, repo: BackupRepository,
                              settings: config_unit.BackupSettings,
                              now: datetime) -> str:
        staging = repo.make_staging_dir()
        try:
            manifest = package_unit.build_package(
                data_root=self.data_root,
                dsn=self.dsn,
                schema=self.schema,
                local_configs_dir=self.local_configs_dir,
                tracked_configs_dir=self.tracked_configs_dir,
                categories=CATEGORY_KEYS,
                out_dir=staging,
                mode="safety",
            )
            commit = repo.commit_package(
                staging, tag_prefix=SAFETY_TAG_PREFIX, now=now,
                message=f"恢复前安全备份 {manifest.get('created_at')}",
            )
            self._run_log({
                "run_id": f"safety_{uuid.uuid4().hex[:12]}",
                "trigger": "safety",
                "status": "ok",
                "tag": commit.get("tag"),
                "commit": commit.get("commit"),
                "files": manifest.get("files"),
                "tables": len(manifest.get("tables") or {}),
                "categories": manifest.get("categories"),
                "finished_at": _iso(now),
            }, now)
            return str(commit.get("tag"))
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def restore_status(self) -> dict:
        state = self._state_copy()
        restore = state.get("restore")
        if not isinstance(restore, dict) or not restore:
            return {"state": "idle", "pending": False}
        result = dict(restore)
        result.setdefault("pending", False)
        return result

    def start_restore(self, snapshot: str, confirm: bool = False) -> dict:
        if confirm is not True:
            raise BackupError("backup_confirm_required", "恢复会替换现有数据，需要显式确认")
        snapshot = str(snapshot or "").strip()
        if not snapshot:
            raise BackupError("backup_snapshot_not_found", "需要指定要恢复的备份版本")
        with self._state_lock:
            state = self._state_copy()
            if self._active_restore(state):
                raise BackupError("backup_restore_in_progress", "已有恢复任务正在进行")
            if (state.get("run") or {}).get("state") == "running":
                raise BackupError("backup_in_progress", "备份正在运行，暂时不能恢复")
            settings, _ = config_unit.load_settings()
            if not settings.repository_dir:
                raise BackupError("backup_not_configured", "尚未设置备份目录")
            server_id = self._server_id()
            resolved = validate_repository_path(settings.repository_dir, self._policy())
            repo = BackupRepository(resolved, server_id)
            self._verify_repo_matches_state(repo, self._current_repo_identity())
            if not repo.tag_exists(snapshot):
                raise BackupError("backup_snapshot_not_found", "找不到指定的备份版本")
            manifest = repo.read_manifest(snapshot)
            categories = manifest.get("categories")
            if not isinstance(categories, list) or not categories:
                raise BackupError("backup_snapshot_not_found", "备份版本信息不可用")
            now = self._now_dt()
            restore_id = f"restore_{uuid.uuid4().hex[:16]}"
            self._idle.clear()
            self._state["restore"] = {
                "state": "preparing", "pending": False,
                "restore_id": restore_id, "snapshot": snapshot,
                "categories": categories,
                "started_at": _iso(now), "phase": "saving_current",
                "server_id": server_id,
            }
            self._save_state()
        thread = threading.Thread(
            target=self._restore_prepare_worker,
            args=(restore_id, snapshot, now),
            name=f"restore-{restore_id}", daemon=True,
        )
        thread.start()
        return {"restore_id": restore_id, "state": "preparing", "snapshot": snapshot}

    def _restore_prepare_worker(self, restore_id: str, snapshot: str,
                                started: datetime) -> None:
        verify_dir: Path | None = None
        try:
            with self._op_lock:
                settings, _ = config_unit.load_settings()
                repo = BackupRepository(Path(settings.repository_dir), self._server_id())
                state_repo = self._current_repo_identity()
                with repo.lock():
                    self._verify_repo_matches_state(repo, state_repo)
                    self._set_restore_phase("saving_current")
                    safety_tag = self._create_safety_backup(repo, settings, self._now_dt())
                    self._set_restore_phase("validating")
                    verify_dir = Path(tempfile.mkdtemp(
                        prefix=".assistant-restore-verify-", dir=self.local_configs_dir))
                    repo.export_snapshot(snapshot, verify_dir / "package")
                    manifest = package_unit.verify_package(verify_dir / "package")
                    if [str(c) for c in manifest.get("categories") or []] != \
                            [str(c) for c in (self._state_copy().get("restore") or {}).get("categories") or []]:
                        raise BackupRestoreError("backup_restore_failed", "备份类别清单发生变化")
                    # 写 pending 标记：此后即使进程立即退出，下次启动也会先恢复
                    def mutate(st: dict) -> None:
                        restore = st.setdefault("restore", {})
                        restore.update({
                            "state": "restarting", "phase": "restarting",
                            "pending": True, "safety_tag": safety_tag,
                            "snapshot": snapshot, "restore_id": restore_id,
                            "categories": manifest.get("categories") or [],
                            "validated_at": _iso(self._now_dt()),
                        })
                    self._update_state(mutate)
                if callable(self.restart_callback):
                    try:
                        self.restart_callback()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("触发服务重启失败：{!r}", exc)
                        self._fail_restore("restore_failed", "无法触发服务重启，恢复未开始")
                        return
                else:
                    self._fail_restore("restore_failed", "服务未接入重启控制，恢复未开始")
        except Exception as exc:  # noqa: BLE001
            logger.warning("恢复准备失败（{}）：{!r}", restore_id, exc)
            self._fail_restore(
                getattr(exc, "code", "backup_restore_failed"),
                self._safe_error(exc))
        finally:
            if verify_dir is not None:
                shutil.rmtree(verify_dir, ignore_errors=True)
            with self._state_lock:
                self._idle.set()

    def _fail_restore(self, code: str, detail: str, *,
                      rolled_back: bool | None = None,
                      extra: dict | None = None) -> None:
        def mutate(st: dict) -> None:
            restore = st.setdefault("restore", {})
            restore.update({
                "state": "failed",
                "pending": False,
                "error": detail,
                "error_code": code,
                "finished_at": _iso(self._now_dt()),
            })
            if rolled_back is not None:
                restore["rolled_back"] = bool(rolled_back)
            if extra:
                restore.update(extra)
        self._update_state(mutate)

    def _set_restore_phase(self, phase: str) -> None:
        def mutate(st: dict) -> None:
            restore = st.setdefault("restore", {})
            restore["phase"] = phase
            if restore.get("state") not in ("idle", None):
                pass
        self._update_state(mutate)

    def startup_restore(self) -> dict:
        """在启动正常服务之前检查并执行待恢复任务。"""
        state = self._state_copy()
        if state.get("data_root") and state.get("data_root") != str(self.data_root.resolve(strict=False)):
            # 状态文件属于另一个数据根：不执行恢复，避免错用
            restore = state.get("restore") or {}
            if restore.get("pending"):
                raise BackupStartupBlocked(
                    "backup_restore_failed", "待恢复状态与当前数据根不一致，拒绝启动")
        restore = state.get("restore") or {}
        if restore.get("blocked"):
            raise BackupStartupBlocked(
                "backup_restore_failed",
                "上次恢复失败且未能退回安全备份；请使用命令行恢复工具处理后再启动")
        if not restore.get("pending"):
            # 清理上次异常中断的运行标记
            with self._state_lock:
                run = self._state.get("run") or {}
                if run.get("state") == "running":
                    self._state["run"] = {
                        **run, "state": "idle", "last_result": "failed",
                        "error": "上次备份被中断", "finished_at": _iso(self._now_dt()),
                    }
                if restore.get("state") in ("preparing", "restarting", "restoring") and not restore.get("pending"):
                    restore["state"] = "failed"
                    restore["error"] = "上次恢复准备被中断，未修改数据"
                    restore["finished_at"] = _iso(self._now_dt())
                    restore["pending"] = False
                self._save_state()
            self._cleanup_repo_staging_best_effort()
            return {"performed": False, "ok": True}

        snapshot = str(restore.get("snapshot") or "")
        safety_tag = restore.get("safety_tag")
        expected_server = restore.get("server_id")
        if expected_server and expected_server != self._read_server_id_or_none():
            raise BackupStartupBlocked(
                "backup_restore_failed", "待恢复记录的 server_id 与当前数据根不一致")
        self._update_state(lambda st: st.setdefault("restore", {}).update({
            "state": "restoring", "phase": "restoring"}))
        package_dir: Path | None = None
        try:
            with self._op_lock:
                settings, _ = config_unit.load_settings()
                if not settings.repository_dir:
                    raise BackupRestoreError("backup_not_configured", "备份目录配置缺失")
                resolved = validate_repository_path(settings.repository_dir, self._policy())
                repo = BackupRepository(resolved, self._server_id())
                with repo.lock():
                    self._verify_repo_matches_state(repo, self._current_repo_identity())
                    package_dir = self._export_and_restore(repo, snapshot)
                    result = self._finalize_restore_success(restore, package_dir)
                    return result
        except Exception as exc:  # noqa: BLE001
            logger.warning("启动恢复失败：{!r}", exc)
            error_detail = self._safe_error(exc)
            # 尝试退回安全备份
            if safety_tag:
                try:
                    with self._op_lock:
                        settings, _ = config_unit.load_settings()
                        repo = BackupRepository(Path(settings.repository_dir), self._server_id())
                        with repo.lock():
                            self._verify_repo_matches_state(repo, self._current_repo_identity())
                            package_dir = self._export_and_restore(repo, str(safety_tag))
                            self._finalize_restore_failure(
                                restore, error_detail, rolled_back=True)
                            return {
                                "performed": True, "ok": False, "rolled_back": True,
                                "error": error_detail,
                            }
                except Exception as fallback_exc:  # noqa: BLE001
                    logger.error("恢复失败且安全备份退回失败：{!r}", fallback_exc)
                    detail = f"{error_detail}；安全备份退回也失败：{self._safe_error(fallback_exc)}"
                    self._finalize_restore_failure(
                        restore, detail, rolled_back=False, blocked=True)
                    raise BackupStartupBlocked("backup_restore_failed", detail) from None
            self._finalize_restore_failure(restore, error_detail, rolled_back=False, blocked=True)
            raise BackupStartupBlocked("backup_restore_failed", error_detail) from None
        finally:
            if package_dir is not None:
                shutil.rmtree(package_dir.parent, ignore_errors=True)

    def _export_and_restore(self, repo: BackupRepository, tag: str) -> Path:
        temp_root = Path(tempfile.mkdtemp(
            prefix=".assistant-restore-run-", dir=self.local_configs_dir))
        try:
            package_dir = repo.export_snapshot(tag, temp_root / "package")
            package_unit.verify_package(package_dir)
            restore_package(
                package_dir,
                data_root=self.data_root,
                dsn=self.dsn,
                schema=self.schema,
                configs_dir=self.local_configs_dir,
                in_place=True,
                allow_restore_deletion_control=False,
            )
            return package_dir
        except Exception:
            shutil.rmtree(temp_root, ignore_errors=True)
            raise

    def _finalize_restore_success(self, restore: dict, package_dir: Path) -> dict:
        now = _iso(self._now_dt())
        def mutate(st: dict) -> None:
            current = st.setdefault("restore", {})
            current.update({
                "state": "succeeded", "pending": False, "phase": "done",
                "snapshot": restore.get("snapshot"),
                "safety_tag": restore.get("safety_tag"),
                "categories": restore.get("categories") or [],
                "finished_at": now, "error": None,
                "rolled_back": False,
            })
            sched = st.setdefault("schedule", {})
            # 恢复后不因旧 last_success 跳过当前窗口；保持锚点，下一窗口照常
            sched["anchor_at"] = _iso(self._now_dt())
            sched["failures"] = {}
        self._update_state(mutate)
        logger.info("备份恢复完成：snapshot={} safety={}",
                    restore.get("snapshot"), restore.get("safety_tag"))
        self._log_record({
            "ts": now, "run_id": restore.get("restore_id"), "trigger": "restore",
            "status": "ok", "tag": restore.get("snapshot"),
            "safety_tag": restore.get("safety_tag"),
            "categories": restore.get("categories"),
        })
        return {"performed": True, "ok": True, "rolled_back": False,
                "snapshot": restore.get("snapshot"),
                "safety_tag": restore.get("safety_tag")}

    def _finalize_restore_failure(self, restore: dict, detail: str, *,
                                  rolled_back: bool, blocked: bool = False) -> None:
        now = _iso(self._now_dt())
        def mutate(st: dict) -> None:
            current = st.setdefault("restore", {})
            current.update({
                "state": "failed", "pending": False, "phase": "failed",
                "snapshot": restore.get("snapshot"),
                "safety_tag": restore.get("safety_tag"),
                "categories": restore.get("categories") or [],
                "finished_at": now, "error": detail,
                "rolled_back": bool(rolled_back),
            })
            if blocked:
                current["blocked"] = True
        self._update_state(mutate)
        self._log_record({
            "ts": now, "run_id": restore.get("restore_id"), "trigger": "restore",
            "status": "failed", "tag": restore.get("snapshot"),
            "safety_tag": restore.get("safety_tag"),
            "categories": restore.get("categories"), "error": detail,
            "rolled_back": bool(rolled_back), "blocked": bool(blocked),
        })

    def _cleanup_repo_staging_best_effort(self) -> None:
        try:
            settings, _ = config_unit.load_settings()
            if settings.repository_dir and Path(settings.repository_dir).is_dir():
                repo = BackupRepository(Path(settings.repository_dir), self._read_server_id_or_none() or "")
                with contextlib.suppress(Exception):
                    repo.cleanup_staging()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ 校验/历史
    def verify_latest(self) -> dict:
        if self._busy():
            raise BackupError("backup_in_progress", "备份或恢复正在进行，暂时不能校验")
        if not self._op_lock.acquire(blocking=False):
            raise BackupError("backup_in_progress", "备份或恢复正在进行，暂时不能校验")
        temp_root: Path | None = None
        try:
            settings, _ = config_unit.load_settings()
            repo = self._repo_for_settings(settings)
            self._verify_repo_matches_state(repo, self._current_repo_identity())
            with repo.lock():
                repo.fsck()
                latest = repo.latest_snapshot()
                if latest is None:
                    result = {"ok": True, "tag": None, "message": "仓库尚无备份版本"}
                else:
                    tag = str(latest.get("tag"))
                    temp_root = Path(tempfile.mkdtemp(
                        prefix=".assistant-verify-", dir=self.local_configs_dir))
                    package_dir = repo.export_snapshot(tag, temp_root / "package")
                    manifest = package_unit.verify_package(package_dir)
                    result = {
                        "ok": True, "tag": tag,
                        "commit": latest.get("commit"),
                        "categories": manifest.get("categories") or [],
                        "verified_at": _iso(self._now_dt()),
                    }
            self._update_state(lambda st: st.__setitem__("last_verify", result))
            return result
        finally:
            if temp_root is not None:
                shutil.rmtree(temp_root, ignore_errors=True)
            self._op_lock.release()

    def history(self, limit: int = 30) -> dict:
        settings, _, config_error = self._load_settings_or_defaults()
        snapshots: list[dict] = []
        if not config_error and settings.repository_dir:
            preview = self.preview_path(settings.repository_dir, probe_write=False)
            if preview.get("managed") and preview.get("valid"):
                try:
                    repo = BackupRepository(Path(preview["path"]), self._server_id())
                    snapshots = repo.list_snapshots(limit=limit)
                    latest = repo.latest_snapshot()
                    latest_tag = latest.get("tag") if latest else None
                    for item in snapshots:
                        item["is_latest"] = item.get("tag") == latest_tag
                except Exception as exc:  # noqa: BLE001
                    logger.warning("读取备份历史失败：{!r}", exc)
        return {
            "snapshots": snapshots,
            "runs": self._read_runs(limit),
            "restore": self.restore_status(),
        }

    # ------------------------------------------------------------------ 调度
    def _scheduler_tick(self) -> bool:
        try:
            settings, _ = config_unit.load_settings()
        except Exception as exc:  # noqa: BLE001
            logger.warning("备份调度读取配置失败：{!r}", exc)
            return False
        if not settings.schedule_enabled or not settings.repository_dir:
            return False
        state = self._state_copy()
        if self._busy(state):
            return False
        sched = state.get("schedule") or {}
        now = self._now_dt()
        due, key, occurrence = schedule_unit.is_due(
            now,
            frequency=settings.schedule_frequency,
            time_text=settings.schedule_time,
            weekday=settings.schedule_weekday,
            anchor_at=sched.get("anchor_at"),
            last_success_at=sched.get("last_success_at"),
            failures=sched.get("failures"),
        )
        if not due:
            return False
        try:
            self.start_backup("scheduled", now=now, occurrence_key=key)
            return True
        except BackupError as exc:
            logger.warning("定时备份启动失败：{}", exc.detail or exc.code)
            self._update_state(lambda st: st.setdefault("schedule", {}).__setitem__(
                "failures",
                schedule_unit.record_failure(
                    (st.get("schedule") or {}).get("failures"), key, now,
                    error=exc.detail or exc.code),
            ))
            return False

    async def scheduler_loop(self) -> None:
        if self.startup_grace_s > 0:
            try:
                await asyncio.sleep(self.startup_grace_s)
            except asyncio.CancelledError:
                return
        while True:
            try:
                self._scheduler_tick()
            except Exception as exc:  # noqa: BLE001 — 调度循环单轮异常不退出
                logger.warning("备份调度循环异常：{!r}", exc)
            try:
                await asyncio.sleep(self.scheduler_interval_s)
            except asyncio.CancelledError:
                return

    # ------------------------------------------------------------------ 工具
    def export_snapshot_for_restore(self, tag: str, dest: Path) -> tuple[Path, dict]:
        settings, _ = config_unit.load_settings()
        repo = self._repo_for_settings(settings)
        repo.verify_managed()
        package_dir = repo.export_snapshot(tag, dest)
        manifest = package_unit.verify_package(package_dir)
        return package_dir, manifest