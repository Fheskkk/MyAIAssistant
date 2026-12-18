"""proactive/config.py ——proactive 配置家族装载（I/O 隔离面，decisions 不碰文件）。

文件定位经 common/config_sources.proactive（体检同源）：tracked ⊕ 覆盖层的
proactive: 段逐键继承；非法值逐键回落出厂默认并落日志（只报键名不回显值）；
未来 config_version 拒绝装载（启动预检同口径）。
"""

from __future__ import annotations

from pathlib import Path

import yaml
from loguru import logger

from src.common import config_sources, config_version
from src.proactive.contracts import POLICY_CHECKS, ProactivePolicy


def _read_yaml(path: Path | None) -> dict:
    if path is None or not Path(path).is_file():
        return {}
    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(doc, dict):
        return {}
    config_version.ensure_supported(doc, path)
    return doc


def load_proactive_policy(environ=None, *, tracked_path: Path | None = None,
                          local_path: Path | None = None) -> ProactivePolicy:
    """proactive 家族装载 → ProactivePolicy（路径参数为测试缝）。"""
    if tracked_path is None or local_path is None:
        src = config_sources.proactive(environ)
        tracked_path = tracked_path if tracked_path is not None else src.tracked
        local_path = local_path if local_path is not None else src.local
    section: dict = {}
    for doc in (_read_yaml(tracked_path), _read_yaml(local_path)):
        part = doc.get("proactive")
        if isinstance(part, dict):
            section.update(part)
    values: dict = {}
    for key, ok in POLICY_CHECKS.items():
        if key not in section:
            continue
        if ok(section[key]):
            values[key] = section[key]
        else:
            logger.warning("主动性配置 proactive.{} 非法，回落出厂默认", key)
    for key in sorted(set(section) - set(POLICY_CHECKS)):
        logger.warning("主动性配置含未知键 proactive.{}，忽略", key)
    return ProactivePolicy(**values)
