"""storage/deletion_control.py —— 敏感删除控制记录（屏障/代际）。

独立于普通 T0 与备份的耐久控制记录：删除代际 + 请求账本 + 屏障状态。用于
(a) 受管理生产者在最终落盘/发送临界区复核代际；(b) 受管理备份恢复必须取得
**不随备份回退**的控制记录并校验代际（缺失/旧/不可证 → 恢复根不可服务）。

线性化点：``submit`` 在排他提交锁内持久化请求范围并递增代际；对外状态只有
此时才可从 ``received`` 变为 ``barrier_active``（检查与副作用之间不留可绕过
窗口由生产者的临界区复核 + 本代际单调递增共同保证）。

本模块只管控制面，不做物理擦除；损坏 = fail-closed（``StateUnreadable``）。
"""
from __future__ import annotations

from pathlib import Path

from src.storage import governance as durable

STATE_NAME = "deletion_control"
_LOCK_NAME = "deletion_control"


def _default_state() -> dict:
    return {"generation": 0, "requests": {}, "barrier": {"active": False, "request_id": None}}


def load(root) -> dict:
    state = durable.read_state(Path(root), STATE_NAME)
    if not state.get("requests"):
        state.setdefault("requests", {})
    if not isinstance(state.get("generation"), int):
        state["generation"] = 0
    if not isinstance(state.get("barrier"), dict):
        state["barrier"] = {"active": False, "request_id": None}
    return state


def current_generation(root) -> int:
    """当前删除代际（只读；账本缺席 = 0）。生产者最终临界区复核用。"""
    try:
        return int(load(root).get("generation") or 0)
    except durable.StateUnreadable:
        # 控制记录损坏：宁保守（返回 -1 使调用方阻断）也不当作 0。
        return -1


def read_request(root, request_id: str) -> dict | None:
    return load(root).get("requests", {}).get(str(request_id or ""))


def record_barrier(root, request: dict) -> dict:
    """线性化提交：排他锁内持久化请求范围 + 递增代际 + 置屏障生效。

    返回落定后的请求记录。锁被占用 = BlockingIOError（调用方 503 重试）。
    """
    request_id = str(request.get("request_id") or "")
    if not request_id:
        raise ValueError("invalid_request_id")
    with durable.domain_lock(Path(root), _LOCK_NAME):
        state = load(root)
        existing = state.get("requests", {}).get(request_id)
        if existing is not None:
            return dict(existing)  # 幂等：同请求不重复递增代际
        generation = int(state.get("generation") or 0) + 1
        record = {
            **{key: request[key] for key in
               ("request_id", "actor", "trigger", "mode", "reason", "scope", "created_ts")
               if key in request},
            "status": "barrier_active",
            "generation": generation,
            "assets": request.get("assets") or [],
        }
        state["generation"] = generation
        state["barrier"] = {"active": True, "request_id": request_id}
        state.setdefault("requests", {})[request_id] = record
        durable.write_state(Path(root), STATE_NAME, state)
        return dict(record)


def update_request(root, request_id: str, *, live_only: bool = False, **fields) -> dict:
    """更新请求记录的字段。``live_only=True`` 时已撤销的请求不写入并抛 ``ValueError("request_revoked")``：
    检查与写入在同一把锁内，并发的撤销不会被一次迟到的重新评估覆盖回「未撤销」。"""
    with durable.domain_lock(Path(root), _LOCK_NAME):
        state = load(root)
        record = state.get("requests", {}).get(str(request_id or ""))
        if record is None:
            raise KeyError(request_id)
        if live_only and record.get("status") == "revoked":
            raise ValueError("request_revoked")
        record.update(fields)
        durable.write_state(Path(root), STATE_NAME, state)
        return dict(record)


def clear_barrier(root, request_id: str) -> dict:
    """撤销请求并释放它持有的屏障：代际继续单调（不回退）。

    屏障是全局单槽，记录最近登记的请求。被撤销的请求持有屏障时，屏障交给仍未撤销的
    最近一个请求（代际最大者），没有则置为不生效；撤销一个并不持有屏障的旧请求不动现有屏障。
    """
    key = str(request_id or "")
    with durable.domain_lock(Path(root), _LOCK_NAME):
        state = load(root)
        requests = state.get("requests", {})
        record = requests.get(key)
        if record is None:
            raise KeyError(request_id)
        record["status"] = "revoked"
        if (state.get("barrier") or {}).get("request_id") == key:
            live = [item for item in requests.values()
                    if isinstance(item, dict) and item.get("status") != "revoked"]
            owner = max(live, key=lambda item: int(item.get("generation") or 0), default=None)
            state["barrier"] = ({"active": True, "request_id": owner.get("request_id")}
                                if owner else {"active": False, "request_id": None})
        durable.write_state(Path(root), STATE_NAME, state)
        return dict(record)
