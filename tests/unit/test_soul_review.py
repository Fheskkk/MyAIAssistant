"""灵魂高影响修改复核单元测试（纯逻辑：分类/输入组装/裁决解析）。"""

from __future__ import annotations

from src.soul.review import (
    build_review_input,
    classify_impact,
    parse_review_verdict,
)


def _rw(file="relationship.md", text="新的关系摘要", action="replace", added_refs=None):
    # added_refs 非空代表这条改写自己有新的用户原话依据（按改写逐条
    # 判断，不再是整个方案池化成一个 new_evidence bool）。
    return {"file": file, "action": action, "new_text": text, "reason": "测试",
           "added_refs": added_refs if added_refs is not None else []}


def test_core_identity_is_high():
    high, reasons = classify_impact([_rw("identity.md", "新的自我认识")], {}, {})
    assert high is True and "core_identity_values" in reasons


def test_values_is_high():
    high, reasons = classify_impact([_rw("values.md", "新的相处原则")], {}, {})
    assert high and "core_identity_values" in reasons


def test_deletion_is_high():
    high, reasons = classify_impact([_rw("values.md", "", action="remove")], {}, {})
    assert high and "deletion" in reasons


def test_large_scope_is_high():
    big = "很长的新段落" * 300
    high, reasons = classify_impact([_rw("relationship.md", big)], {"relationship.md": "短" * 10}, {})
    assert high and "large_scope" in reasons


def test_relationship_with_new_evidence_is_not_high():
    # relationship.md 的日常补充/更新有新用户原话依据
    # 时直接提交，不再把所有 relationship.md 改写都当作高影响。
    high, reasons = classify_impact(
        [_rw("relationship.md", "补充一个近期喜好", added_refs=["d1"])],
        {"relationship.md": "x" * 500}, {})
    assert high is False
    assert reasons == []


def test_relationship_without_new_evidence_is_high():
    # 只靠继承、没有新用户原话依据的 relationship.md 改写仍然高影响。
    high, reasons = classify_impact(
        [_rw("relationship.md", "沿用旧段落的说法")], {"relationship.md": "x" * 500}, {})
    assert high and reasons == ["relationship_without_new_evidence"]


def test_remove_is_high_even_with_new_evidence():
    high, reasons = classify_impact(
        [_rw("relationship.md", "", action="remove", added_refs=["d1"])],
        {"relationship.md": "x" * 500}, {})
    assert high and "deletion" in reasons


def test_one_rewrite_without_evidence_makes_the_whole_plan_high_even_if_a_sibling_has_evidence():
    # 方案里一条改写有新证据不能替同一方案里另一条没有证据的
    # relationship.md 改写背书——哪怕两条都在同一个 rewrites 列表里。
    rewrites = [
        _rw("relationship.md", "周末喜欢徒步", added_refs=["d1"]),
        _rw("relationship.md", "其实是职业赛车手", added_refs=[]),
    ]
    high, reasons = classify_impact(rewrites, {"relationship.md": "x" * 500}, {})
    assert high and reasons == ["relationship_without_new_evidence"]


def test_build_review_input_shows_per_rewrite_evidence_and_marks_missing_evidence():
    text = build_review_input(
        rewrite_evidence=[
            {"reason": "理由一", "has_new_evidence": True, "cited_text": "用户说过的原话"},
            {"reason": "理由二", "has_new_evidence": False, "cited_text": None},
        ],
        before={"identity.md": "旧文"}, after={"identity.md": "新文"},
        diffs=[{"file": "identity.md", "diff": "-旧\n+新"}],
        impact_reasons=["core_identity_values"])
    assert "逐条改写的证据" in text and "修改前完整文本" in text
    assert "修改后完整文本" in text and "具体修改差异" in text
    assert "用户说过的原话" in text
    assert "没有新的原文依据，只继承已有依据" in text


def test_parse_accept_reject_shrink():
    assert parse_review_verdict('{"decision":"accept","reason":"ok"}')["decision"] == "accept"
    assert parse_review_verdict('{"decision":"reject","reason":"no"}')["decision"] == "reject"
    shrink = parse_review_verdict('{"decision":"shrink","reason":"partial","keep_indices":[0,2]}')
    assert shrink["decision"] == "shrink" and shrink["keep_indices"] == [0, 2]


def test_parse_failure_is_invalid_not_a_silent_reject():
    # 不可解析的复核回复记为 'invalid'（调用方映射为 review_failed，计入失败
    # 重试），不再默认当作已处理的 reject（那样会悄悄消费掉这次证据）。
    for raw in ("not json", "```json\n{bad}\n```", '{"decision":"maybe"}', ""):
        assert parse_review_verdict(raw)["decision"] == "invalid"