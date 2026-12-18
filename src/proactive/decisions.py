"""proactive/decisions.py ——主动性判定纯函数。

我是：decide(意图快照, 节流状态, 上下文, *, now) → Decision 的唯一判定面——零
IO、零真实时钟（now 注入，必须时区感知）、零副作用；同输入恒同输出。我不是：
编排（调 LLM/落账/投递归 ）、节流状态维护（state.ThrottleView）。

判定顺序（先命中先返回；决策表）：
  1. 手动勿扰 dnd 或 now 落在安静时段窗口（本地时区，左闭右开）→ quiet_hours
  2. 本地日放行次数 ≥ max_per_day                                → budget_exhausted
  3. 无候选，或候选新鲜度 0.5^(age/半衰期) 皆 < fresh_floor        → no_fresh_intent
  4. 逐候选（仅新鲜者）：
     a. 同源上次开口距今 < hard_skip_hours                        → cooldown_active（guard=hard_skip）
     b. 话题防重复：滚动窗口内已开口话题 topic_key 相同，或 BM25
        自归一相似度 ≥ topic_similarity                            → cooldown_active（guard=topic_repeat）
     c. 分数 = 新鲜度 ÷ (1 + 同源疲劳)；疲劳 = Σ 0.5^(距每次开口/半衰期)
        （源已遗忘则 0）；分数 < min_score                          → source_decayed
     d. 否则放行候选
  5. 有放行候选 → 取分数最高者（同分按 ref 字典序）approved；否则以「最新鲜
     候选」（同新鲜度按 ref）的拒绝码为整体结果。

遗忘（按源遗忘概率）：对同源最近一次开口做确定性抽签 forget_draw(source, at)
∈ [0, 1)，< forget_probability 即该源疲劳清零（只在硬跳过窗口之外生效——遗忘
永不越过硬跳过）。抽签由开口事实决定，同一 T0 重放结果不变。
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from src.proactive.contracts import (
    Candidate,
    Decision,
    DecisionContext,
    ProactivePolicy,
    ReasonCode,
    parse_quiet_window,
)
from src.proactive.state import Fire, ThrottleState
from src.retrieval.bm25 import tokenize

DEFAULT_POLICY = ProactivePolicy()


def decay_weight(elapsed: timedelta, half_life: timedelta) -> float:
    """半衰期衰减权值 0.5^(elapsed/half_life)：0 → 1、一个半衰期 → 0.5，连续单调。

    elapsed < 0（未来时刻）按 0 计。"""
    if half_life <= timedelta(0):
        raise ValueError("half_life 必须为正")
    ratio = max(elapsed, timedelta(0)) / half_life
    return 0.5 ** ratio


def in_quiet_hours(now: datetime, policy: ProactivePolicy) -> bool:
    """now 的本地时刻（policy.timezone）是否落在任一安静窗口（左闭右开，跨午夜支持）。"""
    local = now.astimezone(ZoneInfo(policy.timezone))
    minute = local.hour * 60 + local.minute
    for window in policy.quiet_hours:
        start, end = parse_quiet_window(window)
        if start < end:
            if start <= minute < end:
                return True
        elif minute >= start or minute < end:
            return True
    return False


def forget_draw(source: str, fired_at: datetime) -> float:
    """确定性遗忘抽签 ∈ [0, 1)：sha256(源 | 开口时刻 UTC ISO) 前 8 字节归一。"""
    key = f"{source}|{fired_at.astimezone(ZoneInfo('UTC')).isoformat()}"
    return int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:8], "big") / 2 ** 64


def source_fatigue(state: ThrottleState, source: str, now: datetime,
                   policy: ProactivePolicy) -> tuple[float, bool]:
    """同源疲劳 Σ 0.5^(距每次开口/半衰期) 与是否已遗忘（遗忘 → 疲劳 0）。"""
    half_life = timedelta(days=policy.half_life_days)
    fires = [f for f in state.fires_until(now) if f.source == source]
    if not fires:
        return 0.0, False
    last = fires[-1]
    outside_hard_skip = now - last.at >= timedelta(hours=policy.hard_skip_hours)
    if outside_hard_skip and forget_draw(source, last.at) < policy.forget_probability:
        return 0.0, True
    return sum(decay_weight(now - f.at, half_life) for f in fires), False


# BM25 词频饱和参数（与 retrieval/bm25 出厂默认同值）。单文档口径下 idf 恒定、
# 长度归一项为 1，打分化简为 Σ tf·(k1+1)/(tf+k1)——只复用切词函数（
# 跨单元只取函数，不取数据结构）。
_K1 = 1.5


def _term_weights(text: str) -> dict[str, float]:
    counts: dict[str, int] = {}
    for tok in tokenize(text):
        counts[tok] = counts.get(tok, 0) + 1
    return {tok: tf * (_K1 + 1.0) / (tf + _K1) for tok, tf in counts.items()}


def _coverage(query: str, doc: str) -> float:
    """doc 的 BM25 自得分里被 query 覆盖的比例 ∈ [0, 1]（单文档 BM25：查询词去重，
    覆盖 doc 全部词即 1.0）。"""
    weights = _term_weights(doc)
    full = sum(weights.values())
    if full <= 0:
        return 0.0
    hit = sum(weights[tok] for tok in set(tokenize(query)) if tok in weights)
    return min(1.0, hit / full)


def topic_similarity(text: str, recent_texts: list[str]) -> list[float]:
    """候选语料对滚动窗口内近期话题逐条的相似度 ∈ [0, 1]：

    sim(q, d) = max(覆盖(q → d), 覆盖(d → q))——双向取大，长短句互为改写
    （多出虚词/语序变化）不至被长度稀释；任一侧无可切词 → 0。"""
    return [max(_coverage(text, doc), _coverage(doc, text)) for doc in recent_texts]


def _evaluate(cand: Candidate, freshness: float, state: ThrottleState, now: datetime,
              policy: ProactivePolicy) -> Decision:
    base = {"freshness": freshness}
    last = state.last_fire(cand.source, now)
    hard_skip = timedelta(hours=policy.hard_skip_hours)
    if last is not None and now - last.at < hard_skip:
        return Decision(False, ReasonCode.COOLDOWN_ACTIVE, 0.0, cand.source, cand.topic_key, cand.ref,
                        cooldown_until=last.at + hard_skip,
                        details={**base, "guard": "hard_skip", "last_fire": last.at.isoformat()})
    window = timedelta(hours=policy.topic_window_hours)
    recent: list[Fire] = [f for f in state.fires_until(now) if now - f.at < window]
    if recent:
        sims = topic_similarity(cand.text or cand.topic_key, [f.topic_text for f in recent])
        best_i, best_sim = None, -1.0
        for i, (fire, sim) in enumerate(zip(recent, sims)):
            if fire.topic_key == cand.topic_key:
                sim = 1.0
            if sim > best_sim:
                best_i, best_sim = i, sim
        if best_i is not None and best_sim >= policy.topic_similarity:
            hit = recent[best_i]
            return Decision(False, ReasonCode.COOLDOWN_ACTIVE, 0.0, cand.source, cand.topic_key, cand.ref,
                            cooldown_until=hit.at + window,
                            details={**base, "guard": "topic_repeat", "similarity": best_sim,
                                     "matched_topic": hit.topic_key})
    fatigue, forgotten = source_fatigue(state, cand.source, now, policy)
    score = freshness / (1.0 + fatigue)
    details = {**base, "fatigue": fatigue, "forgotten": forgotten}
    if score < policy.min_score:
        return Decision(False, ReasonCode.SOURCE_DECAYED, score, cand.source, cand.topic_key, cand.ref,
                        details=details)
    return Decision(True, ReasonCode.APPROVED, score, cand.source, cand.topic_key, cand.ref,
                    details=details)


def decide(intents_snapshot: Iterable[Candidate], throttle_state: ThrottleState,
           context: DecisionContext | None = None, *, now: datetime,
           policy: ProactivePolicy = DEFAULT_POLICY) -> Decision:
    """主动开口判定（纯函数；顺序见模块 docstring）。"""
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError(f"now 必须是时区感知的 datetime：{now!r}")
    context = context or DecisionContext()
    candidates = list(intents_snapshot)
    if context.dnd:
        return Decision(False, ReasonCode.QUIET_HOURS, details={"guard": "dnd"})
    if in_quiet_hours(now, policy):
        return Decision(False, ReasonCode.QUIET_HOURS, details={"guard": "window"})
    tz = ZoneInfo(policy.timezone)
    today = throttle_state.approved_on(now.astimezone(tz).date(), tz, now)
    if today >= policy.max_per_day:
        return Decision(False, ReasonCode.BUDGET_EXHAUSTED,
                        details={"approved_today": today, "max_per_day": policy.max_per_day})
    half_life = timedelta(days=policy.half_life_days)
    fresh = [(c, decay_weight(now - c.at, half_life)) for c in candidates]
    fresh = [(c, w) for c, w in fresh if w >= policy.fresh_floor]
    if not fresh:
        return Decision(False, ReasonCode.NO_FRESH_INTENT, details={"candidates": len(candidates)})
    verdicts = [_evaluate(c, w, throttle_state, now, policy) for c, w in fresh]
    approved = [d for d in verdicts if d.approved]
    if approved:
        return min(approved, key=lambda d: (-d.score, d.candidate_ref))
    lead = min(zip(fresh, verdicts), key=lambda pair: (-pair[0][1], pair[0][0].ref))
    return lead[1]
