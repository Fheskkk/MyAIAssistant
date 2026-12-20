"""companion/default_avatar.py —— 初始形象（日和）首次启动后台下载与幂等状态面。

我是：默认形象自动下载的唯一域服务——读 companion.yaml 的 ``default_avatar``
块，HTTPS 流式下载到 ``avatars/`` 下的隐藏临时目录，校验声明大小与 SHA-256，
校验通过后**复用** ``avatar_import.import_avatar_zip`` 做结构校验并原子发布
``avatars/<id>``；随后按「全新安装」条件决定是否自动激活一次。我不是：渲染
运行时、不是第二套解压/注册实现、不接收客户端传入的下载地址、不写 PostgreSQL。

官方样例 ZIP 有多个顶层目录且没有 ``avatar.json``：仅内置默认形象通过
``archive_root`` + ``model_entry`` 选定单一根，并由 ``AvatarManifestPreset``
在临时解压目录生成 manifest；用户手动上传路径不经过预设、规则不放宽。

状态机（持久化在 ``<data_root>/state/default_avatar.json``，同目录 tmp +
``os.replace`` 原子替换）：

- ``idle``：未开始（配置关闭/未配置/全新可下载）；
- ``downloading``：下载中（进度在内存实时更新，落盘节流）；
- ``ready``：已发布（同 id 目录存在即 ready，永不重下/覆盖）；
- ``failed``：失败（指数退避 30s 起、24h 上限、带抖动自动重试；连续失败 6 次
  后停止自动重试，只能手动 retry 或 skip）；
- ``skipped``：跳过（用户显式 skip，或用户删除内置形象后的持久 tombstone）。

已有形象/当前选择只影响自动激活：
- 同 id 目录已存在 → ready，不重下、不覆盖（坏目录也算用户数据）；
- ``avatars/`` 非空或 ``active_skin`` 非空时仍下载并注册为可选项，但不自动切换；
- 下载期间用户启用/导入别的形象 → 允许本次下载完成，但绝不自动切换；
- 只有开始下载时 ``avatars/`` 为空、``active_skin`` 为空、未处于「恢复默认形象」
  且此前从未自动激活过，才在发布后自动激活一次（状态记录 ``auto_activated``）；
- 用户删除内置形象后写 ``removed_by_user`` tombstone：重启/ensure 不自动重下，
  只有显式 retry（恢复默认形象）才清除标记；恢复后不自动切换。

许可与来源：发布后向形象目录写 ``LICENSE.txt`` / ``SOURCE.txt``，并只在
``avatar.json`` 缺席时追加 ``license`` / ``author`` / ``source_url`` 三个可选键
（现有 manifest 校验忽略未知键，不破坏用户自带值）。

依赖方向：本单元只依赖 stdlib、httpx 与 companion 内部单元（skins /
avatar_store / avatar_import），不反向依赖 web/kernel。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from loguru import logger

from src.common import config_io as _config_io
from src.companion import skins as _skins
from src.companion.avatar_import import (
    AvatarDuplicateError,
    AvatarLimitError,
    AvatarManifestPreset,
    import_avatar_zip,
)
from src.companion.avatar_store import (
    AvatarError,
    AvatarStore,
    _AVATAR_ID_RE,
)

# ---------------------------------------------------------------- 常量

STATUS_IDLE = "idle"
STATUS_DOWNLOADING = "downloading"
STATUS_READY = "ready"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
_STATUSES = frozenset(
    {STATUS_IDLE, STATUS_DOWNLOADING, STATUS_READY, STATUS_FAILED, STATUS_SKIPPED}
)

DEFAULT_AVATAR_ID = "hiyori"
STATE_FILENAME = "default_avatar.json"
_STAGING_PREFIX = ".default-avatar-"
_LICENSE_FILENAME = "LICENSE.txt"
_SOURCE_FILENAME = "SOURCE.txt"
_DOWNLOAD_CHUNK = 64 * 1024
_PROGRESS_PERSIST_SECONDS = 0.5
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class DefaultAvatarError(ValueError):
    """默认形象下载面基类异常（ValueError 子类，与 companion 既有约定一致）。"""


class DefaultAvatarConfigError(DefaultAvatarError):
    """``default_avatar`` 子块结构非法（类型错/不是映射）。"""


class DefaultAvatarUnconfigured(DefaultAvatarError):
    """下载源未启用或字段不完整（手动 retry 时拒绝）。"""


class _DownloadError(DefaultAvatarError):
    """下载校验失败（稳定短码 + 面向用户的短消息）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------- 配置


@dataclass(frozen=True)
class DefaultAvatarConfig:
    """``default_avatar`` 子块（字段全部为可选追加；启用时校验完整性）。"""

    enabled: bool
    avatar_id: str
    display_name: str
    download_url: str
    size_bytes: int
    sha256: str
    version: str
    license: str
    license_url: str
    author: str
    source_url: str
    archive_root: str = ""
    model_entry: str = ""
    problem: str | None = None

    @property
    def configured(self) -> bool:
        return self.problem is None

    @property
    def ready(self) -> bool:
        """启用且字段完整 = 可以开始下载。"""
        return self.enabled and self.problem is None


def _is_loopback_host(host: str | None) -> bool:
    return bool(host) and host.strip().lower() in _LOOPBACK_HOSTS


def _url_problem(value: str) -> str | None:
    """下载地址：只接受 HTTPS；回环地址额外放行 HTTP（本地假源测试/内网自建）。"""
    if not value:
        return "download_url_missing"
    parts = urlsplit(value)
    if not parts.netloc:
        return "download_url_invalid"
    if parts.scheme == "https":
        return None
    if parts.scheme == "http" and _is_loopback_host(parts.hostname):
        return None
    return "download_url_not_https"


def _preset_problem(archive_root: str, model_entry: str) -> str | None:
    """内置默认形象预设：两个字段要么都空（走包内 avatar.json），要么都合法。"""
    if not archive_root and not model_entry:
        return None
    if not archive_root or not model_entry:
        return "preset_fields_incomplete"
    if "/" in archive_root or "\\" in archive_root or archive_root in (".", ".."):
        return "archive_root_invalid"
    if not _AVATAR_ID_RE.fullmatch(archive_root):
        return "archive_root_invalid"
    text = model_entry
    if (
        not text
        or text.startswith("/")
        or "\\" in text
        or "\x00" in text
        or "://" in text
        or any(part == ".." for part in text.split("/"))
        or not text.lower().endswith(".model3.json")
    ):
        return "model_entry_invalid"
    return None


def _string(raw: dict, key: str, default: str = "") -> str:
    value = raw.get(key, default)
    return value if isinstance(value, str) else default


def parse_default_avatar(raw: object) -> DefaultAvatarConfig:
    """子块映射 → DefaultAvatarConfig（结构错抛异常；启用但不完整记 problem）。"""
    if not isinstance(raw, dict):
        raise DefaultAvatarConfigError("default_avatar 必须是映射")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise DefaultAvatarConfigError("default_avatar.enabled 必须是布尔")
    size_raw = raw.get("size_bytes", 0)
    if isinstance(size_raw, bool) or not isinstance(size_raw, int):
        raise DefaultAvatarConfigError("default_avatar.size_bytes 必须是整数")

    avatar_id = _string(raw, "id", DEFAULT_AVATAR_ID).strip() or DEFAULT_AVATAR_ID
    display_name = _string(raw, "display_name", "").strip()
    download_url = _string(raw, "download_url", "").strip()
    sha256 = _string(raw, "sha256", "").strip().lower()
    version = _string(raw, "version", "").strip()
    license_name = _string(raw, "license", "").strip()
    license_url = _string(raw, "license_url", "").strip()
    author = _string(raw, "author", "").strip()
    source_url = _string(raw, "source_url", "").strip()
    archive_root = _string(raw, "archive_root", "").strip()
    model_entry = _string(raw, "model_entry", "").strip()

    problems: list[str] = []
    if not _AVATAR_ID_RE.fullmatch(avatar_id):
        problems.append("avatar_id_invalid")
    preset_problem = _preset_problem(archive_root, model_entry)
    if preset_problem:
        problems.append(preset_problem)
    if enabled:
        url_problem = _url_problem(download_url)
        if url_problem:
            problems.append(url_problem)
        if size_raw <= 0:
            problems.append("size_bytes_missing")
        if not _SHA256_RE.fullmatch(sha256):
            problems.append("sha256_missing")
        if not display_name:
            problems.append("display_name_missing")
        if not license_name:
            problems.append("license_missing")
        if not source_url:
            problems.append("source_url_missing")
        elif not source_url.startswith("https://"):
            problems.append("source_url_not_https")

    return DefaultAvatarConfig(
        enabled=enabled,
        avatar_id=avatar_id,
        display_name=display_name,
        download_url=download_url,
        size_bytes=size_raw,
        sha256=sha256,
        version=version,
        license=license_name,
        license_url=license_url,
        author=author,
        source_url=source_url,
        archive_root=archive_root,
        model_entry=model_entry,
        problem=",".join(problems) if problems else None,
    )


def load_default_avatar(configs_dir=None) -> DefaultAvatarConfig | None:
    """从 companion 合并配置读取 ``default_avatar``（缺席 → None）。"""
    try:
        cfg = _skins.load_companion(configs_dir)
    except _skins.CompanionConfigError as exc:
        raise DefaultAvatarConfigError(str(exc)) from None
    raw = cfg.get("default_avatar")
    if raw is None:
        return None
    return parse_default_avatar(raw)


# ---------------------------------------------------------------- 状态持久化


def state_path(data_root) -> Path:
    """默认形象状态文件（数据根 state/ 下；随备份的 data_dirs 一起走）。"""
    return Path(data_root) / "state" / STATE_FILENAME


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def empty_state(avatar_id: str = DEFAULT_AVATAR_ID) -> dict:
    return {
        "status": STATUS_IDLE,
        "avatar_id": avatar_id,
        "attempts": 0,
        "next_retry_at": None,
        "downloaded_bytes": 0,
        "total_bytes": 0,
        "error": None,
        "reason": None,
        "skipped": False,
        "auto_activated": False,
        "removed_by_user": False,
        "manual_restore": False,
        "started_at": None,
        "completed_at": None,
        "last_attempt_at": None,
        "last_error_at": None,
        "updated_at": None,
    }


def _normalise_state(raw: object, avatar_id: str) -> dict:
    state = empty_state(avatar_id)
    if not isinstance(raw, dict):
        return state
    if isinstance(raw.get("avatar_id"), str) and raw["avatar_id"]:
        state["avatar_id"] = raw["avatar_id"]
    if raw.get("status") in _STATUSES:
        state["status"] = raw["status"]
    for key in ("attempts", "downloaded_bytes", "total_bytes"):
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            state[key] = value
    for key in ("next_retry_at", "reason", "started_at", "completed_at",
                "last_attempt_at", "last_error_at", "updated_at"):
        value = raw.get(key)
        if isinstance(value, str) and value:
            state[key] = value
    error = raw.get("error")
    if isinstance(error, dict) and isinstance(error.get("code"), str):
        state["error"] = {
            "code": error["code"],
            "message": str(error.get("message") or ""),
        }
    for key in ("skipped", "auto_activated", "removed_by_user", "manual_restore"):
        if isinstance(raw.get(key), bool):
            state[key] = raw[key]
    return state


class _StateStore:
    """状态文件读写（原子替换；损坏/IO 错按空状态降级，不阻断服务启动）。"""

    def __init__(self, data_root) -> None:
        self.path = state_path(data_root)

    def load(self, avatar_id: str) -> dict:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return empty_state(avatar_id)
        except (OSError, ValueError) as exc:
            logger.warning("默认形象状态读取失败（按空状态处理）：{!r}", exc)
            return empty_state(avatar_id)
        return _normalise_state(raw, avatar_id)

    def save(self, state: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _config_io.atomic_write_text(
                self.path,
                json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            )
        except OSError as exc:  # 状态镜像失败不影响下载主流程（重启后退回上一条状态）
            logger.warning("默认形象状态写入失败（忽略）：{!r}", exc)


# ---------------------------------------------------------------- 服务


class DefaultAvatarService:
    """默认形象下载服务（WebAdapter/装配根持有一个实例）。"""

    def __init__(
        self,
        *,
        avatar_store: AvatarStore,
        data_root=None,
        configs_dir=None,
        sleep=None,
        random_uniform=None,
        now=None,
        retry_base_seconds: float = 30.0,
        retry_max_seconds: float = 86400.0,
        max_attempts: int = 6,
        http_timeout: float = 30.0,
        on_active_changed=None,
    ) -> None:
        self._store = avatar_store
        self._root = Path(avatar_store.root)
        self._data_root = (
            Path(data_root) if data_root is not None else self._root.parent
        )
        self._configs_dir = configs_dir
        self._sleep = sleep or asyncio.sleep
        self._uniform = random_uniform or random.uniform
        self._clock = now or (lambda: datetime.now(timezone.utc))
        self._retry_base = float(retry_base_seconds)
        self._retry_max = float(retry_max_seconds)
        self._max_attempts = int(max_attempts)
        self._http_timeout = float(http_timeout)
        self._on_active_changed = on_active_changed
        self._state_store = _StateStore(self._data_root)
        self._lock = asyncio.Lock()
        self._worker: asyncio.Task | None = None
        self._config: DefaultAvatarConfig | None = None
        self._config_error: str | None = None
        self._state = self._state_store.load(DEFAULT_AVATAR_ID)
        self._cleanup_staging()
        self.reload_config()
        self._recover()

    # ---------------------------------------------------------- 只读面

    @property
    def store(self) -> AvatarStore:
        return self._store

    @property
    def config(self) -> DefaultAvatarConfig | None:
        return self._config

    def set_on_active_changed(self, callback) -> None:
        """装配根注入：自动激活后重载 companion 配置（/companion/config 立即可见）。"""
        self._on_active_changed = callback

    def snapshot(self) -> dict:
        """客户端状态模型（GET status 与 ensure/skip/retry 共用）。"""
        config = self._config
        state = self._state
        total = int(state.get("total_bytes") or 0)
        if config is not None and config.size_bytes > 0:
            total = total or config.size_bytes
        downloaded = int(state.get("downloaded_bytes") or 0)
        percent = 0.0
        if total > 0:
            percent = round(min(downloaded, total) * 100.0 / total, 1)

        reason = state.get("reason")
        if state["status"] not in (STATUS_SKIPPED, STATUS_READY):
            if config is None:
                reason = reason or (
                    "config_invalid" if self._config_error else "not_configured"
                )
            elif not config.enabled:
                reason = reason or "disabled"
            elif config.problem:
                reason = reason or config.problem

        configured = config is not None and config.problem is None
        return {
            "status": state["status"],
            "avatar_id": (config.avatar_id if config is not None
                          else state.get("avatar_id") or DEFAULT_AVATAR_ID),
            "display_name": config.display_name if config is not None else "",
            "configured": configured,
            "enabled": bool(config.enabled) if config is not None else False,
            "source_version": config.version if config is not None else "",
            "progress": {
                "downloaded_bytes": downloaded,
                "total_bytes": total,
                "percent": percent,
            },
            "attempts": int(state.get("attempts") or 0),
            "max_attempts": self._max_attempts,
            "next_retry_at": state.get("next_retry_at"),
            "retry_exhausted": (
                state["status"] == STATUS_FAILED
                and int(state.get("attempts") or 0) >= self._max_attempts
            ),
            "error": state.get("error"),
            "reason": reason,
            "skipped": bool(state.get("skipped")),
            "auto_activated": bool(state.get("auto_activated")),
            "removed_by_user": bool(state.get("removed_by_user")),
            "manual_restore": bool(state.get("manual_restore")),
            "updated_at": state.get("updated_at"),
            "started_at": state.get("started_at"),
            "completed_at": state.get("completed_at"),
            "last_attempt_at": state.get("last_attempt_at"),
            "last_error_at": state.get("last_error_at"),
            "configuration_error": (
                config.problem if config is not None else self._config_error
            ),
        }

    # ---------------------------------------------------------- 配置

    def reload_config(self) -> DefaultAvatarConfig | None:
        """重新读取 companion 配置（写面人工改地址/开关后下一次 ensure 生效）。"""
        try:
            config = load_default_avatar(self._configs_dir)
            self._config_error = None
        except DefaultAvatarConfigError as exc:
            config = None
            self._config_error = str(exc)
            logger.warning("默认形象配置非法（按未配置处理）：{}", exc)
        self._config = config
        if config is not None and self._state.get("avatar_id") != config.avatar_id:
            # 默认形象 id 变化 = 换了一个初始形象；旧 id 的进度/跳过标记不沿用。
            self._state = empty_state(config.avatar_id)
            self._save()
        return config

    def _config_ready(self) -> bool:
        return bool(self._config is not None and self._config.ready)

    # ---------------------------------------------------------- 状态迁移

    def _save(self) -> None:
        self._state["updated_at"] = _iso(self._clock())
        self._state_store.save(self._state)

    def _notify_active_changed(self) -> None:
        """自动激活后通知装配根重载 companion 配置（否则 descriptor 缓存仍旧）。"""
        callback = self._on_active_changed
        if not callable(callback):
            return
        try:
            callback()
        except Exception as exc:  # noqa: BLE001 — 通知失败不影响已发布的形象
            logger.warning("默认形象激活后通知 companion 重载失败：{!r}", exc)

    def _recover(self) -> None:
        """重启恢复：downloading 残留按 interrupted 失败；ready 但目录没了回 idle。"""
        state = self._state
        if state["status"] == STATUS_DOWNLOADING:
            state.update(
                status=STATUS_FAILED,
                error={
                    "code": "interrupted",
                    "message": "服务重启，上次下载未完成",
                },
                next_retry_at=None,
            )
            self._save()
        elif state["status"] == STATUS_READY and not self._target_exists():
            self._state = empty_state(state.get("avatar_id") or DEFAULT_AVATAR_ID)
            self._save()

    def _cleanup_staging(self) -> None:
        """清理上次进程崩溃留下的隐藏临时目录（扫描天然忽略，仍主动收敛）。"""
        if not self._root.is_dir():
            return
        try:
            for path in self._root.glob(f"{_STAGING_PREFIX}*"):
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path, ignore_errors=True)
        except OSError as exc:
            logger.debug("默认形象临时目录清理失败（忽略）：{!r}", exc)

    def _target_exists(self) -> bool:
        avatar_id = (self._config.avatar_id if self._config is not None
                     else self._state.get("avatar_id") or DEFAULT_AVATAR_ID)
        return os.path.lexists(Path(self._root) / str(avatar_id))

    def _has_avatar_dirs(self) -> bool:
        if not self._root.is_dir():
            return False
        try:
            return any(
                path.is_dir() and not path.name.startswith(".")
                for path in self._root.iterdir()
            )
        except OSError as exc:
            logger.warning("默认形象目录检查失败（按空目录处理）：{!r}", exc)
            return False

    def _mark_ready(self, reason: str) -> None:
        state = self._state
        total = (self._config.size_bytes if self._config is not None else 0)
        state.update(
            status=STATUS_READY,
            attempts=0,
            next_retry_at=None,
            error=None,
            reason=reason,
            skipped=False,
            removed_by_user=False,
            manual_restore=False,
            downloaded_bytes=total,
            total_bytes=total,
            completed_at=state.get("completed_at") or _iso(self._clock()),
            started_at=state.get("started_at"),
        )
        self._save()

    def _mark_skipped(self, reason: str) -> None:
        self._state.update(
            status=STATUS_SKIPPED,
            skipped=True,
            reason=reason,
            next_retry_at=None,
            error=None,
            downloaded_bytes=0,
        )
        self._save()

    def _mark_failed_interrupted(self) -> None:
        self._state.update(
            status=STATUS_FAILED,
            error={"code": "interrupted", "message": "上次下载未完成"},
            next_retry_at=None,
        )
        self._save()

    def _record_failure(self, exc: BaseException) -> None:
        code, message = self._classify_error(exc)
        attempts = int(self._state.get("attempts") or 0) + 1
        self._state.update(
            status=STATUS_FAILED,
            attempts=attempts,
            error={"code": code, "message": message},
            last_error_at=_iso(self._clock()),
        )
        logger.warning(
            "默认形象下载失败（第 {} 次）：{} - {}", attempts, code, message
        )

    @staticmethod
    def _classify_error(exc: BaseException) -> tuple[str, str]:
        if isinstance(exc, _DownloadError):
            return exc.code, exc.message
        if isinstance(exc, AvatarDuplicateError):
            return "avatar_present", "形象目录已存在（不覆盖）"
        if isinstance(exc, AvatarLimitError):
            return "invalid_avatar_archive", "形象包超过大小/条目限制"
        if isinstance(exc, AvatarError):
            return "invalid_avatar_archive", "形象包结构校验失败"
        if isinstance(exc, httpx.HTTPStatusError):
            return "http_status", f"下载源返回 HTTP {exc.response.status_code}"
        if isinstance(exc, httpx.HTTPError):
            return "network_error", f"网络失败（{exc.__class__.__name__}）"
        if isinstance(exc, OSError):
            return "storage_error", f"临时文件写入失败（{exc.__class__.__name__}）"
        return "download_failed", f"下载失败（{exc.__class__.__name__}）"

    # ---------------------------------------------------------- 退避

    def retry_delay(self, attempt: int) -> float:
        """第 attempt 次失败后的等待秒数（30s 起、24h 上限、±10% 抖动）。"""
        exponent = max(0, int(attempt) - 1)
        base = min(self._retry_base * (2 ** exponent), self._retry_max)
        jitter = 1.0 + 0.1 * float(self._uniform(-1.0, 1.0))
        return max(self._retry_base, min(self._retry_max, base * jitter))

    def _wait_seconds(self) -> float:
        due = _parse_time(self._state.get("next_retry_at"))
        if due is None:
            return 0.0
        return max(0.0, (due - self._clock()).total_seconds())

    # ---------------------------------------------------------- 公共操作

    async def ensure(self) -> dict:
        """确保开始（幂等）：已在下载/已就绪/已跳过/重试耗尽时不重复启动。"""
        async with self._lock:
            self.reload_config()
            if self._config is not None and self._target_exists():
                self._mark_ready("avatar_present")
                return self.snapshot()
            if not self._config_ready():
                return self.snapshot()

            state = self._state
            if state["status"] == STATUS_READY:
                # 目录已不在（前面已判存在）→ 回到 idle 允许重新准备。
                self._state = empty_state(self._config.avatar_id)
                self._save()
                state = self._state
            if state["status"] == STATUS_SKIPPED:
                return self.snapshot()
            if state["status"] == STATUS_DOWNLOADING:
                if self._worker is not None and not self._worker.done():
                    return self.snapshot()
                self._mark_failed_interrupted()
                state = self._state
            if (state["status"] == STATUS_FAILED
                    and int(state.get("attempts") or 0) >= self._max_attempts):
                return self.snapshot()

            # 用户已有形象/当前选择只影响自动激活，不再阻止下载与注册。
            self._start_worker()
            return self.snapshot()

    async def skip(self) -> dict:
        """用户跳过（持久）：取消在飞下载，之后 ensure 不再自动开始。"""
        async with self._lock:
            if self._state["status"] in (STATUS_READY, STATUS_SKIPPED):
                return self.snapshot()
            if self._target_exists():
                return self.snapshot()
            await self._cancel_worker_locked()
            self._mark_skipped("user_skipped")
            return self.snapshot()

    async def retry(self) -> dict:
        """手动重试/恢复默认形象：清空跳过与删除标记后立即开始。"""
        async with self._lock:
            self.reload_config()
            if not self._config_ready():
                raise DefaultAvatarUnconfigured(
                    self._config.problem if self._config is not None
                    else "default_avatar 未启用或未配置"
                )
            if self._target_exists():
                self._mark_ready("avatar_present")
                return self.snapshot()
            was_removed = bool(self._state.get("removed_by_user"))
            await self._cancel_worker_locked()
            self._state = empty_state(self._config.avatar_id)
            # 用户点「恢复默认形象」是显式动作：下载成功后不替用户切过去。
            self._state["manual_restore"] = was_removed
            self._save()
            self._start_worker()
            return self.snapshot()

    async def mark_deleted(self, avatar_id: str | None = None) -> dict:
        """记录用户主动删除内置形象（tombstone）：持久跳过，重启不复活。"""
        async with self._lock:
            config = self.reload_config()
            if config is None:
                return self.snapshot()
            if avatar_id is not None and avatar_id != config.avatar_id:
                return self.snapshot()
            await self._cancel_worker_locked()
            self._state.update(
                status=STATUS_SKIPPED,
                skipped=True,
                removed_by_user=True,
                manual_restore=False,
                reason="deleted_by_user",
                attempts=0,
                next_retry_at=None,
                error=None,
                downloaded_bytes=0,
                completed_at=None,
                auto_activated=False,
            )
            self._save()
            return self.snapshot()

    async def wait_idle(self, timeout: float = 10.0) -> dict:
        """等待后台任务结束（测试/诊断用；超时只返回当前快照，不取消下载）。"""
        worker = self._worker
        if worker is not None and not worker.done():
            try:
                await asyncio.wait_for(asyncio.shield(worker), timeout=timeout)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
        return self.snapshot()

    async def close(self) -> None:
        """停止后台任务（服务停机/测试清理；状态保留，重启可恢复）。"""
        async with self._lock:
            await self._cancel_worker_locked()

    # ---------------------------------------------------------- 后台任务

    def _start_worker(self) -> None:
        if self._worker is not None and not self._worker.done():
            return
        self._worker = asyncio.create_task(
            self._run(), name="default-avatar-download"
        )

    async def _cancel_worker_locked(self) -> None:
        worker = self._worker
        self._worker = None
        if worker is None or worker.done():
            return
        worker.cancel()
        try:
            await worker
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 — 取消失败不阻断状态迁移
            pass

    async def _run(self) -> None:
        try:
            while True:
                async with self._lock:
                    state = self._state
                    if state["status"] in (STATUS_READY, STATUS_SKIPPED):
                        return
                    if self._target_exists():
                        self._mark_ready("avatar_present")
                        return
                    if (state["status"] == STATUS_FAILED
                            and int(state.get("attempts") or 0) >= self._max_attempts):
                        return
                    delay = self._wait_seconds()
                if delay > 0:
                    await self._sleep(delay)
                    continue
                try:
                    await self._attempt_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 — 失败统一进状态机
                    async with self._lock:
                        self._record_failure(exc)
                        attempts = int(self._state.get("attempts") or 0)
                        if attempts >= self._max_attempts:
                            self._state["next_retry_at"] = None
                            self._state["reason"] = None
                            self._save()
                            return
                        wait = self.retry_delay(attempts)
                        self._state["next_retry_at"] = _iso(
                            self._clock() + timedelta(seconds=wait)
                        )
                        self._save()
                else:
                    return
        finally:
            if self._worker is asyncio.current_task():
                self._worker = None

    # ---------------------------------------------------------- 下载与发布

    async def _attempt_once(self) -> None:
        config = self._config
        if config is None or not config.ready:
            raise DefaultAvatarUnconfigured("默认形象下载配置未就绪")

        async with self._lock:
            manual_restore = bool(self._state.get("manual_restore"))
            fresh = self._is_fresh_install() and not manual_restore
            total = config.size_bytes
            self._state.update(
                status=STATUS_DOWNLOADING,
                attempts=int(self._state.get("attempts") or 0),
                next_retry_at=None,
                downloaded_bytes=0,
                total_bytes=total,
                error=None,
                reason=None,
                skipped=False,
                started_at=self._state.get("started_at") or _iso(self._clock()),
                last_attempt_at=_iso(self._clock()),
            )
            self._save()

        self._root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=_STAGING_PREFIX, dir=str(self._root)))
        archive = staging / "download.zip"
        try:
            await self._download(config, archive)
            data = await asyncio.to_thread(archive.read_bytes)
            preset = self._manifest_preset(config)
            try:
                await asyncio.to_thread(
                    import_avatar_zip, self._store, data, preset=preset
                )
            except AvatarDuplicateError:
                # 并发/人工导入抢先发布了同 id：视为已就绪，永不覆盖。
                async with self._lock:
                    self._mark_ready("avatar_present")
                return
            await asyncio.to_thread(self._write_license_metadata, config)
            reason = await asyncio.to_thread(
                self._maybe_activate, fresh, manual_restore
            )
            if reason == "downloaded_activated":
                self._notify_active_changed()
            async with self._lock:
                state = self._state
                state.update(
                    status=STATUS_READY,
                    attempts=0,
                    next_retry_at=None,
                    error=None,
                    reason=reason,
                    skipped=False,
                    removed_by_user=False,
                    manual_restore=False,
                    downloaded_bytes=total,
                    total_bytes=total,
                    completed_at=_iso(self._clock()),
                    auto_activated=(
                        bool(state.get("auto_activated"))
                        or reason == "downloaded_activated"
                    ),
                )
                self._save()
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    async def _download(self, config: DefaultAvatarConfig, target: Path) -> None:
        """流式下载 + 大小/SHA-256 校验（任何失败都不留可见半成品）。"""
        expected = config.size_bytes
        digest = hashlib.sha256()
        total = 0
        last_persist = 0.0
        loop = asyncio.get_running_loop()
        headers = {"User-Agent": "MyAIAssistant/default-avatar"}
        async with httpx.AsyncClient(
            timeout=self._http_timeout, follow_redirects=False
        ) as client:
            async with client.stream("GET", config.download_url, headers=headers) as response:
                if response.status_code != 200:
                    raise _DownloadError(
                        "http_status", f"下载源返回 HTTP {response.status_code}"
                    )
                declared = response.headers.get("content-length")
                if declared is not None:
                    try:
                        declared_bytes = int(declared)
                    except ValueError:
                        declared_bytes = None
                    if declared_bytes is not None and declared_bytes != expected:
                        raise _DownloadError(
                            "size_mismatch", "下载源声明的大小与配置不一致"
                        )
                with open(target, "xb") as sink:
                    async for chunk in response.aiter_bytes(_DOWNLOAD_CHUNK):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > expected:
                            raise _DownloadError(
                                "size_mismatch", "下载内容超过配置大小"
                            )
                        digest.update(chunk)
                        sink.write(chunk)
                        self._state["downloaded_bytes"] = total
                        now = loop.time()
                        if now - last_persist >= _PROGRESS_PERSIST_SECONDS:
                            last_persist = now
                            self._save()
        if total != expected:
            raise _DownloadError(
                "size_mismatch",
                f"下载大小 {total} 与配置 {expected} 不一致",
            )
        if digest.hexdigest() != config.sha256:
            raise _DownloadError("checksum_mismatch", "SHA-256 校验失败")

    # ---------------------------------------------------------- 发布后处理

    @staticmethod
    def _manifest_preset(config: DefaultAvatarConfig) -> AvatarManifestPreset | None:
        """官方样例多根包 → 预设（仅在配置显式给出 archive_root/model_entry 时）。"""
        if not config.archive_root or not config.model_entry:
            return None
        return AvatarManifestPreset(
            archive_root=config.archive_root,
            avatar_id=config.avatar_id,
            display_name=config.display_name,
            model_entry=config.model_entry,
            license=config.license,
            author=config.author,
            source_url=config.source_url,
            version=config.version,
        )

    def _is_fresh_install(self) -> bool:
        """全新安装：零形象目录、未选择过形象。"""
        return not self._has_avatar_dirs() and not self._store.active_id()

    def _write_license_metadata(self, config: DefaultAvatarConfig) -> None:
        """向已发布目录写 LICENSE/来源信息，并在 avatar.json 追加可选键。"""
        directory = Path(self._root) / config.avatar_id
        if not directory.is_dir():
            return
        lines = [
            f"形象：{config.display_name or config.avatar_id}",
            f"版本：{config.version or '（未标注）'}",
            f"作者：{config.author or '（未标注）'}",
            f"许可：{config.license or '（未标注）'}",
        ]
        if config.license_url:
            lines.append(f"许可链接：{config.license_url}")
        if config.source_url:
            lines.append(f"来源：{config.source_url}")
        lines.append("")
        lines.append(
            "This content uses sample data owned and copyrighted by Live2D Inc. "
            "The sample data are utilized in accordance with terms and conditions "
            "set by Live2D Inc. This content itself is created at the author's "
            "sole discretion."
        )
        lines.append("")
        lines.append(
            "本文件由服务端默认形象下载流程生成；模型文件本体不在代码仓库中，"
            "运行时从 Live2D 官方样例数据地址下载并按配置的 SHA-256 校验。"
        )
        try:
            _config_io.atomic_write_text(
                directory / _LICENSE_FILENAME, "\n".join(lines) + "\n"
            )
            _config_io.atomic_write_text(
                directory / _SOURCE_FILENAME,
                "\n".join(
                    [
                        f"来源页面：{config.source_url or '（未标注）'}",
                        f"作者：{config.author or '（未标注）'}",
                        f"下载版本：{config.version or '（未标注）'}",
                        f"校验值：sha256:{config.sha256}",
                    ]
                )
                + "\n",
            )
            self._append_manifest_metadata(directory, config)
        except OSError as exc:
            logger.warning("默认形象许可/来源信息写入失败（形象仍可用）：{!r}", exc)

    @staticmethod
    def _append_manifest_metadata(directory: Path, config: DefaultAvatarConfig) -> None:
        """avatar.json 只追加缺席键（用户自带值优先；未知键不影响现有校验）。"""
        path = directory / "avatar.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        changed = False
        for key, value in (
            ("license", config.license),
            ("author", config.author),
            ("source_url", config.source_url),
        ):
            if value and key not in raw:
                raw[key] = value
                changed = True
        if changed:
            _config_io.atomic_write_text(
                path,
                json.dumps(raw, ensure_ascii=False, indent=2) + "\n",
            )

    def _maybe_activate(self, fresh: bool, manual_restore: bool = False) -> str:
        """仅全新安装、零形象、未选择过、且从未自动激活时自动激活一次。

        已有形象/当前 active_skin 只阻止自动切换，不再阻止下载与注册；
        「恢复默认形象」也明确不替用户切过去。
        """
        target_id = self._config.avatar_id if self._config else DEFAULT_AVATAR_ID
        others: set[str] = set()
        try:
            others = {
                path.name
                for path in Path(self._root).iterdir()
                if path.is_dir() and not path.name.startswith(".")
            } - {target_id}
        except OSError:
            others = set()
        active_id = self._store.active_id()

        if manual_restore:
            return (
                "downloaded_active_exists" if active_id
                else "downloaded_not_activated_manual_restore"
            )
        if not fresh:
            if active_id:
                return "downloaded_active_exists"
            if others:
                return "downloaded_other_avatar_present"
            return "downloaded"
        if self._state.get("auto_activated"):
            return "downloaded_already_activated_once"
        if active_id:
            return "downloaded_active_exists"
        if others:
            return "downloaded_other_avatar_present"
        try:
            self._store.set_active(target_id)
            return "downloaded_activated"
        except Exception as exc:  # noqa: BLE001 — 激活失败不否定已下载的形象
            logger.warning("默认形象自动激活失败（保持未选中）：{!r}", exc)
            return "downloaded_activation_failed"
