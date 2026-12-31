"""common/refine_status.py —— 灵魂演化管道运行状态（进程内 + 持久镜像）。

灵魂演化在开始、处理进度与结束/失败时把状态写入
`<data_root>/state/refine_runtime.json`；客户端经 `/monitor/refine/status`
低频轮询这个轻量文件，不扫描事件流、不影响演化主流程。

状态机：
- idle：空闲（保留最近一次运行结果）
- running：正在处理；processed/total 可给出确定进度，total 缺席 = 不确定进度
- waiting：因渠道冷却/断网等外部原因暂停，等待自动续跑
- attention：失败或需要关注（error 给出稳定短码/异常名）

该文件是派生状态：损坏/缺失按 idle 处理；写入失败只记 debug 日志，不阻断演化。
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime
from pathlib import Path

from loguru import logger

PIPELINES = ("soul",)
NIGHTLY_AT = "03:33"  # 夜间整理时刻的出厂默认（maintenance.nightly_time 缺席/非法时展示）
_nightly_at = NIGHTLY_AT  # 进程内展示值（装配根启动与设置页热改时经 set_nightly_at 更新）
_FILENAME = "refine_runtime.json"
_LOCK = threading.Lock()


def _path(root) -> Path:
    return Path(root) / "state" / _FILENAME


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _empty() -> dict:
    return {
        "state": "idle", "processed": 0, "total": None, "pending": None,
        "started_at": None, "finished_at": None, "message": None, "error": None,
    }


def _load(root) -> dict:
    try:
        data = json.loads(_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    pipelines = data.get("pipelines") if isinstance(data.get("pipelines"), dict) else {}
    merged = {}
    for name, entry in pipelines.items():
        # 只认 PIPELINES 里登记的管道名，其他条目忽略。
        if name in PIPELINES and isinstance(entry, dict):
            merged[name] = {**_empty(), **entry}
    for name in PIPELINES:
        merged.setdefault(name, _empty())
    updated = data.get("updated_at") if isinstance(data.get("updated_at"), str) else None
    return {"updated_at": updated, "pipelines": merged}


def _write(root, data: dict) -> None:
    path = _path(root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                        encoding="utf-8")
        os.replace(temp, path)
    except OSError as exc:  # 状态镜像失败不影响提炼本身
        logger.debug("提炼运行状态写入失败（忽略）：{!r}", exc)


def _update(root, pipeline: str, **fields) -> None:
    with _LOCK:
        data = _load(root)
        entry = data["pipelines"].setdefault(pipeline, _empty())
        entry.update(fields)
        data["updated_at"] = _now()
        _write(root, data)


def start(root, pipeline: str, *, total: int | None = None, message: str | None = None) -> None:
    """开始一轮提炼（processed 归零；pending = total）。"""
    _update(root, pipeline, state="running", processed=0, total=total,
            pending=total, started_at=_now(), finished_at=None,
            message=message, error=None)


def progress(root, pipeline: str, *, processed: int, total: int | None = None,
             pending: int | None = None, message: str | None = None) -> None:
    """更新进度；total 缺席 = 不确定进度条。"""
    fields = {"state": "running", "processed": processed}
    if total is not None:
        fields["total"] = total
    if pending is not None:
        fields["pending"] = pending
    if message is not None:
        fields["message"] = message
    _update(root, pipeline, **fields)


def finish(root, pipeline: str, *, state: str = "idle",
           message: str | None = None, error: str | None = None,
           pending: int | None = None) -> None:
    """结束一轮提炼；processed 保留为最后一轮进度。"""
    _update(root, pipeline, state=state, finished_at=_now(),
            message=message, error=error, pending=pending)


def clear_stale(root) -> None:
    """服务启动时把残留的 running 标为 attention（进程已重启，上一轮未完成）。"""
    with _LOCK:
        data = _load(root)
        changed = False
        for entry in data["pipelines"].values():
            if entry.get("state") == "running":
                entry.update(state="attention", finished_at=_now(),
                             message="服务重启，上次提炼未完成")
                changed = True
        if changed:
            data["updated_at"] = _now()
            _write(root, data)


def nightly_at() -> str:
    """当前生效的夜间整理时刻（展示值；与 NightlyDriver.nightly_time 同源）。"""
    return _nightly_at

def set_nightly_at(value: str) -> None:
    """装配根 / 设置页热改时更新展示值（空或非字符串忽略，保留旧值）。"""
    global _nightly_at
    if isinstance(value, str) and value.strip():
        _nightly_at = value.strip()


def snapshot(root) -> dict:
    """客户端读面：最近状态 + 夜间计划时刻；不修改文件。"""
    data = _load(root)
    return {
        "updated_at": data["updated_at"],
        "nightly_at": nightly_at(),
        "pipelines": data["pipelines"],
    }
