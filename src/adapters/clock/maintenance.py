"""adapters/clock/maintenance.py ——夜间整理时刻的配置面与设置页管理桥。

配置键：``configs/maintenance.yaml`` 的 ``maintenance.nightly_time``（``HH:MM``，
北京时间——时钟的 now 源固定 Asia/Shanghai；出厂 ``03:33``）。本机差异只进覆盖层
``maintenance.local.yaml``（同段逐键继承 tracked）。

- 装载：tracked ⊕ local 逐键继承；文件缺席 / 键缺席 / 值非法一律回落出厂默认
  （非法值记告警，只报键名不回显值）。
- 写入（设置页「运行监控 → 提炼进度」）：只改覆盖层的 ``maintenance.nightly_time``，
  保留覆盖层其余键与 ``config_version``；原子落盘；成功后经 apply 钩子热载到
  ``NightlyDriver`` 与 ``refine_status`` 展示值，无需重启。
- 当日已跑过夜间整理后再改时刻：当日不重跑（驱动的当日标记语义不变），次日按新
  时刻触发。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from loguru import logger
import yaml

from src.common import config_io, config_sources, config_version, paths

DEFAULT_NIGHTLY_TIME = "03:33"
_NIGHTLY_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")


def valid_nightly_time(value) -> bool:
    """``HH:MM``（24 小时制，两位数字；00:00–23:59）；非字符串一律 False。"""
    return isinstance(value, str) and bool(_NIGHTLY_RE.match(value))


@dataclass(frozen=True)
class MaintenanceConfig:
    """夜间整理配置（maintenance.yaml ``maintenance:`` 段；全部键带出厂默认）。"""

    nightly_time: str = DEFAULT_NIGHTLY_TIME


def _read_yaml(path: Path | None) -> dict:
    if path is None or not path.is_file():
        return {}
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:  # 读失败 = 该层缺席（不回显路径值）
        logger.warning("夜间整理配置读取失败（{}），该层按缺席处理", exc.__class__.__name__)
        return {}
    return doc if isinstance(doc, dict) else {}


def _resolve_paths(environ, tracked_path: Path | None, local_path: Path | None
                   ) -> tuple[Path | None, Path | None]:
    """tracked/local 路径解析（路径解析失败 = 配置不可定位 → 出厂默认，不崩）。"""
    if tracked_path is not None and local_path is not None:
        return Path(tracked_path), Path(local_path)
    try:
        src = config_sources.maintenance(environ)
    except paths.RuntimePathError as exc:
        logger.warning("夜间整理配置路径解析失败，按出厂默认（{}）", exc.__class__.__name__)
        return None, None
    return src.tracked, src.local


def load_maintenance_config(environ=None, *, tracked_path: Path | None = None,
                            local_path: Path | None = None) -> MaintenanceConfig:
    """maintenance 家族装载：tracked ⊕ local 的 maintenance: 段逐键继承。

    非法值回落出厂默认并落日志（只报键名不回显值）；测试缝 = 显式两路径。"""
    tracked_path, local_path = _resolve_paths(environ, tracked_path, local_path)
    if tracked_path is None or local_path is None:
        return MaintenanceConfig()
    value = None
    for doc in (_read_yaml(tracked_path), _read_yaml(local_path)):
        part = doc.get("maintenance")
        if isinstance(part, dict) and "nightly_time" in part:
            value = part["nightly_time"]
    if value is None:
        return MaintenanceConfig()
    if valid_nightly_time(value):
        return MaintenanceConfig(nightly_time=value)
    logger.warning("夜间整理配置 maintenance.nightly_time 非法，回落出厂默认")
    return MaintenanceConfig()


def write_nightly_time(local_path: Path, nightly_time: str) -> None:
    """只改覆盖层的 ``maintenance.nightly_time``：保留其余键与 ``config_version``
    （缺席补当前版本；高于程序支持 → ConfigVersionError，拒绝改写）；原子落盘。"""
    if not valid_nightly_time(nightly_time):
        raise ValueError("夜间整理时间必须是 HH:MM（24 小时制）")
    doc = _read_yaml(local_path) if local_path.is_file() else {}
    config_version.ensure_supported(doc, local_path.name)
    if "config_version" not in doc:
        doc["config_version"] = config_version.CURRENT_CONFIG_VERSION
    section = doc.get("maintenance")
    section = dict(section) if isinstance(section, dict) else {}
    section["nightly_time"] = nightly_time
    kept = {key: item for key, item in doc.items()
            if key not in ("config_version", "maintenance")}
    config_io.write_yaml_doc(
        local_path, {"config_version": doc["config_version"], **kept, "maintenance": section})


class MaintenanceAdminBridge:
    """设置页 ↔ 夜间整理时刻：读当前值 / 校验并写覆盖层 / 热载（鸭子面，web 层零 import）。

    ``apply_hook(value)`` 在落盘成功后调用（装配根把值写进 NightlyDriver 与
    refine_status 展示）；抛异常不回滚文件（下一次启动按文件装载自洽）。
    """

    def __init__(self, *, tracked_path: Path, local_path: Path, environ=None,
                 apply_hook=None) -> None:
        self._tracked_path = Path(tracked_path)
        self._local_path = Path(local_path)
        self._environ = environ
        self._apply_hook = apply_hook

    def view(self) -> dict:
        """当前生效值（tracked ⊕ local 装载结果）。"""
        cfg = load_maintenance_config(
            self._environ, tracked_path=self._tracked_path, local_path=self._local_path)
        return {"nightly_time": cfg.nightly_time}

    def set_nightly_time(self, value) -> tuple[int, dict]:
        """改时刻：400 非法值（零落盘）/ 200 已落盘并热载；落盘异常原样上抛
        （路由层收口为 storage_failed）。"""
        if not valid_nightly_time(value):
            return 400, {"error": "夜间整理时间必须是 HH:MM（24 小时制，如 04:00）"}
        write_nightly_time(self._local_path, value)
        if self._apply_hook is not None:
            self._apply_hook(value)
        return 200, {"nightly_time": value, "status": "ok"}
