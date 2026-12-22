"""备份调度计算（纯函数，可注入 now 测试）。

规则：
- 每天 / 每周（ISO 星期：1=周一…7=周日）+ 北京时间 ``HH:MM``；
- 同一次计划窗口只处理一次；手动成功时间 ≥ 该窗口也视为已满足；
- 失败按 5/15/30 分钟退避，最多 3 次尝试，之后等下一个窗口；
- 设置保存时记录 anchor，早于 anchor 的窗口不补跑；重启后最近一个错过的窗口
  最多补跑一次（由调用方决定启动稳定延迟）。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from src.common.timeutil import SHANGHAI

MAX_ATTEMPTS = 3
RETRY_DELAYS_S = (300, 900, 1800)


def _aware(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=SHANGHAI)
    return value.astimezone(SHANGHAI)


def _hm(time_text: str) -> tuple[int, int]:
    hour, minute = time_text.split(":", 1)
    return int(hour), int(minute)


def _at(day, time_text: str) -> datetime:
    hour, minute = _hm(time_text)
    return datetime(day.year, day.month, day.day, hour, minute,
                    tzinfo=SHANGHAI)


def latest_occurrence(now: datetime, frequency: str, time_text: str,
                      weekday: int) -> datetime:
    local = _aware(now)
    today = local.date()
    if frequency == "weekly":
        back = (today.isoweekday() - int(weekday)) % 7
        day = today - timedelta(days=back)
        candidate = _at(day, time_text)
        if candidate > local:
            candidate = _at(day - timedelta(days=7), time_text)
        return candidate
    candidate = _at(today, time_text)
    if candidate > local:
        candidate = _at(today - timedelta(days=1), time_text)
    return candidate


def next_occurrence(now: datetime, frequency: str, time_text: str,
                    weekday: int) -> datetime:
    local = _aware(now)
    today = local.date()
    if frequency == "weekly":
        ahead = (int(weekday) - today.isoweekday()) % 7
        day = today + timedelta(days=ahead)
        candidate = _at(day, time_text)
        if candidate <= local:
            candidate = _at(day + timedelta(days=7), time_text)
        return candidate
    candidate = _at(today, time_text)
    if candidate <= local:
        candidate = _at(today + timedelta(days=1), time_text)
    return candidate


def occurrence_key(frequency: str, time_text: str, weekday: int,
                   occurrence: datetime) -> str:
    local = _aware(occurrence)
    if frequency == "weekly":
        iso = local.isocalendar()
        return f"weekly:{iso.year}-W{iso.week:02d}:{int(weekday)}:{time_text}"
    return f"daily:{local.date().isoformat()}:{time_text}"


def current_failure(failures: dict | None, key: str) -> dict | None:
    if not isinstance(failures, dict):
        return None
    value = failures.get(key)
    return value if isinstance(value, dict) else None


def is_due(now: datetime, *, frequency: str, time_text: str, weekday: int,
           anchor_at: datetime | str | None = None,
           last_success_at: datetime | str | None = None,
           failures: dict | None = None) -> tuple[bool, str, datetime]:
    """→ (是否到期, 窗口 key, 窗口时刻)。"""
    local = _aware(now)
    occurrence = latest_occurrence(local, frequency, time_text, weekday)
    key = occurrence_key(frequency, time_text, weekday, occurrence)
    anchor = _aware(anchor_at)
    if anchor is not None and occurrence <= anchor:
        return False, key, occurrence
    last_success = _aware(last_success_at)
    if last_success is not None and last_success >= occurrence:
        return False, key, occurrence
    failure = current_failure(failures, key)
    if failure is not None:
        attempts = int(failure.get("attempts") or 0)
        if attempts >= MAX_ATTEMPTS:
            return False, key, occurrence
        next_retry = _aware(failure.get("next_retry_at"))
        if next_retry is not None and local < next_retry:
            return False, key, occurrence
    return True, key, occurrence


def record_failure(failures: dict | None, key: str, now: datetime,
                   *, error: str = "") -> dict:
    """返回更新后的 failures 字典（只保留当前窗口的少量记录）。"""
    local = _aware(now)
    result = {k: dict(v) for k, v in (failures or {}).items()
              if isinstance(v, dict)}
    current = result.get(key) or {}
    attempts = int(current.get("attempts") or 0) + 1
    delay = RETRY_DELAYS_S[min(attempts - 1, len(RETRY_DELAYS_S) - 1)]
    result[key] = {
        "attempts": attempts,
        "last_attempt_at": local.isoformat(timespec="seconds"),
        "next_retry_at": (local + timedelta(seconds=delay)).isoformat(timespec="seconds"),
        "error": str(error or "")[:200],
    }
    # 只保留最近几个窗口，避免状态文件无限增长
    if len(result) > 8:
        ordered = sorted(result.items(), key=lambda item: str(item[1].get("last_attempt_at") or ""))
        result = dict(ordered[-8:])
    return result


def next_run_at(now: datetime, *, enabled: bool, configured: bool,
                frequency: str, time_text: str, weekday: int,
                anchor_at: datetime | str | None = None,
                last_success_at: datetime | str | None = None,
                failures: dict | None = None) -> datetime | None:
    if not enabled or not configured:
        return None
    local = _aware(now)
    occurrence = latest_occurrence(local, frequency, time_text, weekday)
    key = occurrence_key(frequency, time_text, weekday, occurrence)
    failure = current_failure(failures, key)
    if failure is not None:
        attempts = int(failure.get("attempts") or 0)
        retry = _aware(failure.get("next_retry_at"))
        if attempts < MAX_ATTEMPTS and retry is not None and retry > local:
            anchor = _aware(anchor_at)
            if anchor is None or occurrence > anchor:
                return retry
    candidate = next_occurrence(local, frequency, time_text, weekday)
    anchor = _aware(anchor_at)
    if anchor is not None and candidate <= anchor:
        candidate = next_occurrence(anchor + timedelta(seconds=1),
                                    frequency, time_text, weekday)
    return candidate


def retry_pending(now: datetime, *, frequency: str, time_text: str, weekday: int,
                  anchor_at: datetime | str | None = None,
                  last_success_at: datetime | str | None = None,
                  failures: dict | None = None) -> tuple[bool, str, datetime]:
    """是否存在失败后的退避重试窗口到期。"""
    local = _aware(now)
    occurrence = latest_occurrence(local, frequency, time_text, weekday)
    key = occurrence_key(frequency, time_text, weekday, occurrence)
    anchor = _aware(anchor_at)
    if anchor is not None and occurrence <= anchor:
        return False, key, occurrence
    last_success = _aware(last_success_at)
    if last_success is not None and last_success >= occurrence:
        return False, key, occurrence
    failure = current_failure(failures, key)
    if failure is None:
        return False, key, occurrence
    attempts = int(failure.get("attempts") or 0)
    if attempts >= MAX_ATTEMPTS:
        return False, key, occurrence
    retry = _aware(failure.get("next_retry_at"))
    if retry is not None and local >= retry:
        return True, key, occurrence
    return False, key, occurrence