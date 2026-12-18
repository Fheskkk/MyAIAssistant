"""companion/emotion.py ——规则词典六族粗分类。

我是：情绪信号源的分类器——纯 stdlib 词典子串匹配，零 NLP/ML 依赖、零网络、
零 LLM 调用（全离线可测）。我不是：词典的事实源——词表在
companion.yaml 的 lexicon 段配置（词表配置化可扩），本模块每次调用按装载
优先级约定现读配置（无缓存——配置改写下一轮即生效，扩词差分的机械前提）。

口径（字面）：
- classify(text) -> label ∈ 六族 {joy, tender, calm, surprise, sad, neutral}
  （白名单单一真值源 = events.COMPANION_EMOTION_LABELS，本模块同源引用）；
- 无命中 / 空串 / 纯空白 → neutral（fallback 不参与多族命中序）；
- 多族命中按契约优先级序 joy > tender > calm > surprise > sad 取序前族；
- 配置装载失败（坏档/缺席）→ 空词典 → neutral（形象是增强面，分类永不抛）。
"""

from __future__ import annotations

from src.events import COMPANION_EMOTION_LABELS

# 多族命中优先级序（字面：joy>tender>calm>surprise>sad；
# neutral 是 fallback 不在词典序内）。六族值域校验 = 白名单真值源对账面。
_PRIORITY_FAMILIES = ("joy", "tender", "calm", "surprise", "sad")

_NEUTRAL = "neutral"


def _load_lexicon() -> dict[str, list[str]]:
    """词典现读（词表配置化）：companion.yaml lexicon 段（装载优先级同
    skins.load_companion）。装载失败 → 空词典（分类降级 neutral，不抛——增强面哲学）。"""
    try:
        from src.companion.skins import load_companion  # 同单元内聚导入

        lexicon = load_companion().get("lexicon")
        return lexicon if isinstance(lexicon, dict) else {}
    except Exception:  # noqa: BLE001 — 配置坏/缺席 = 分类降级（增强面不连坐）
        return {}


def classify(text: str) -> str:
    """回复文本 → 情绪 label（冻结签名）。

    词典子串匹配（语义占位词与真实语料同构——词命中即归族）；词典来自
    companion.yaml 配置（每次调用现读，扩词即生效）；无命中/空串/纯空白 →
    neutral；多族命中按契约优先级序取序前族。返回值恒 ∈ 六族白名单。
    """
    text = str(text or "")
    if not text.strip():
        return _NEUTRAL
    lexicon = _load_lexicon()
    for family in _PRIORITY_FAMILIES:
        for word in lexicon.get(family) or ():
            if word and str(word) in text:
                return family
    return _NEUTRAL


__all__ = ["classify", "COMPANION_EMOTION_LABELS"]
