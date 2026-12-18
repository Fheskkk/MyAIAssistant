"""knowledge/reading_status.py ——知识库阅读进度只读投影（Spec 6.1 / 8.1）。

AI 与观测面可见每篇文档的阅读状态：unread/read/pending_reread/failed。
日记的「已读」= 灵魂演化已读过当前版本（diary_versions 账本的 soul 消费者）；
进度从 DiaryService.list_all（账本派生）聚合；本模块纯计算，不写任何状态。
阅读状态用于系统调度与 AI 了解进度，不要求用户管理任务。
"""

from __future__ import annotations

_STATUS_KEYS = ("unread", "read", "pending_reread", "failed")


def build_diary_status(service) -> dict:
    """日记库阅读进度（service 需提供 list_all() -> [{date, ai_status}]）。"""
    items = list(service.list_all())
    counts = {key: 0 for key in _STATUS_KEYS}
    buckets = {key: [] for key in _STATUS_KEYS}
    for item in items:
        status = str(item.get("ai_status") or "unread")
        if status not in counts:
            status = "unread"
        counts[status] += 1
        buckets[status].append(item["date"])
    return {
        "library_id": "diary",
        "name": "日记",
        "total": len(items),
        "counts": counts,
        "unread_dates": sorted(buckets["unread"]),
        "pending_reread_dates": sorted(buckets["pending_reread"]),
        "failed_dates": sorted(buckets["failed"]),
        "fully_read": len(items) > 0 and counts["unread"] == 0
        and counts["pending_reread"] == 0 and counts["failed"] == 0,
    }


def render_status(status: dict) -> str:
    """进度 → AI 可读文本（计数 + 未读/待重读/失败日期清单）。"""
    counts = status.get("counts", {})
    lines = [
        f"知识库「{status.get('name', '日记')}」阅读进度（以灵魂演化是否已读过为准）："
        f"共 {status.get('total', 0)} 篇，"
        f"已读 {counts.get('read', 0)}，未读 {counts.get('unread', 0)}，"
        f"待重读 {counts.get('pending_reread', 0)}，处理失败 {counts.get('failed', 0)}。"
    ]
    if status.get("unread_dates"):
        lines.append("未读日期：" + "、".join(status["unread_dates"]))
    if status.get("pending_reread_dates"):
        lines.append("待重读日期：" + "、".join(status["pending_reread_dates"]))
    if status.get("failed_dates"):
        lines.append("处理失败日期（将自动重试）：" + "、".join(status["failed_dates"]))
    if status.get("fully_read"):
        lines.append("全部文档已读完。")
    return "\n".join(lines)