"""模型能力清单扫描（companion/capabilities.py）行为基线。

只用合成数据 + tmp_path；不读仓库 data/、不联网、不依赖 PostgreSQL。
冻结的契约：稳定 id、名字唯一化、Subtract 等混法 supported:false、路径安全、
限额截断、幂等、单文件 ≤2MB 才解析、不读 moc3/贴图。
"""

from __future__ import annotations

import json

from src.companion.capabilities import (
    GENERATOR,
    MAX_CAPABILITIES,
    MAX_PARSE_BYTES,
    read_expression,
    read_motion_meta,
    scan_live2d,
    scan_marker,
    unique_name,
)


def _write(path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False),
        encoding="utf-8",
    )


def _model(expressions=None, motions=None, groups=None, hit_areas=None) -> dict:
    refs: dict = {"Moc": "model.moc3", "Textures": ["textures/texture_00.png"]}
    if expressions is not None:
        refs["Expressions"] = expressions
    if motions is not None:
        refs["Motions"] = motions
    doc: dict = {"Version": 3, "FileReferences": refs}
    if groups is not None:
        doc["Groups"] = groups
    if hit_areas is not None:
        doc["HitAreas"] = hit_areas
    return doc


def _avatar(tmp_path, model_doc: dict, *, extra_files=()):
    root = tmp_path / "avatar"
    root.mkdir(parents=True)
    _write(root / "index.model3.json", model_doc)
    _write(root / "model.moc3", "moc")
    _write(root / "textures/texture_00.png", "png")
    for relative, payload in extra_files:
        _write(root / relative, payload)
    return root


def _exp3(*parameters) -> dict:
    return {
        "Type": "Live2D Expression",
        "Parameters": [
            {"Id": pid, "Value": value, "Blend": blend}
            for pid, value, blend in parameters
        ],
    }


def _motion(duration=None, loop=None) -> dict:
    meta: dict = {}
    if duration is not None:
        meta["Duration"] = duration
    if loop is not None:
        meta["Loop"] = loop
    return {"Version": 3, "Meta": meta, "Curves": []}


def test_scan_expressions_and_motions_fields(tmp_path):
    root = _avatar(
        tmp_path,
        _model(
            expressions=[
                {"Name": "微笑", "File": "expressions/smile.exp3.json"},
                {"Name": "F02", "File": "expressions/F02.exp3.json"},
            ],
            motions={
                "Idle": [
                    {"File": "motions/m1.motion3.json"},
                    {"File": "motions/m2.motion3.json"},
                ],
                "TapBody": [{"File": "motions/tap.motion3.json", "Sound": "tap.wav"}],
            },
            groups=[{"Target": "Parameter", "Name": "LipSync", "Ids": ["ParamMouthOpenY"]}],
            hit_areas=[{"Id": "HitArea", "Name": "Body"}],
        ),
        extra_files=[
            ("expressions/smile.exp3.json",
             _exp3(("ParamMouthForm", 0.8, "Add"), ("ParamEyeLOpen", 0.0, "Multiply"))),
            ("expressions/F02.exp3.json", _exp3(("ParamBrowLY", 1, "Overwrite"))),
            ("motions/m1.motion3.json", _motion(1.5, True)),
            ("motions/m2.motion3.json", _motion(4.7, True)),
            ("motions/tap.motion3.json", _motion(2.0)),
        ],
    )

    result = scan_live2d(root / "index.model3.json", root)

    assert result.model_entry_sha256
    assert [item["id"] for item in result.capabilities] == [
        "exp:微笑", "exp:F02",
        "motion:Idle:0", "motion:Idle:1", "motion:TapBody:0",
    ]
    smile = result.capabilities[0]
    assert smile["kind"] == "expression_toggle"
    assert smile["name"] == "微笑"
    assert smile["source"] == "model3"
    assert smile["file"] == "expressions/smile.exp3.json"
    assert smile["supported"] is True
    assert smile["params"] == [
        {"id": "ParamMouthForm", "value": 0.8, "blend": "Add"},
        {"id": "ParamEyeLOpen", "value": 0.0, "blend": "Multiply"},
    ]
    idle = result.capabilities[2]
    assert idle == {
        "id": "motion:Idle:0",
        "kind": "action",
        "name": "Idle 1",
        "source": "model3",
        "group": "Idle",
        "index": 0,
        "file": "motions/m1.motion3.json",
        "supported": True,
        "default_active": False,
        "duration_s": 1.5,
        "loop": True,
    }
    # 组内只有一条 → 直接用组名；带 Sound 的动作只记 warning、不写声音字段
    tap = result.capabilities[4]
    assert tap["name"] == "TapBody"
    assert "sound" not in tap and "Sound" not in tap
    assert {"reason": "motion_sound_ignored", "group": "TapBody", "index": 0} in result.warnings
    assert result.groups == {"LipSync": ["ParamMouthOpenY"]}
    assert result.hit_areas == ["Body"]
    assert [item["group"] for item in result.motions] == ["Idle", "Idle", "TapBody"]


def test_duplicate_and_empty_expression_names_use_stable_ids(tmp_path):
    root = _avatar(
        tmp_path,
        _model(expressions=[
            {"Name": "微笑", "File": "expressions/a.exp3.json"},
            {"Name": "微笑", "File": "expressions/b.exp3.json"},
            {"Name": "", "File": "expressions/c.exp3.json"},
        ]),
        extra_files=[
            ("expressions/a.exp3.json", _exp3(("ParamA", 1, "Add"))),
            ("expressions/b.exp3.json", _exp3(("ParamB", 1, "Add"))),
            ("expressions/c.exp3.json", _exp3(("ParamC", 1, "Add"))),
        ],
    )

    result = scan_live2d(root / "index.model3.json", root)

    assert [item["id"] for item in result.capabilities] == [
        "exp:微笑", "exp:b", "exp:c",
    ]
    # 名字唯一化：重名追加「（2）」，空名回落文件名
    assert [item["name"] for item in result.capabilities] == ["微笑", "微笑（2）", "c"]
    again = scan_live2d(root / "index.model3.json", root)
    assert again.capabilities == result.capabilities


def test_unsupported_blend_is_marked_and_warned(tmp_path):
    root = _avatar(
        tmp_path,
        _model(expressions=[{"Name": "冷汗", "File": "expressions/sweat.exp3.json"}]),
        extra_files=[("expressions/sweat.exp3.json", _exp3(("ParamA", 1, "Subtract")))],
    )

    result = scan_live2d(root / "index.model3.json", root)

    capability = result.capabilities[0]
    assert capability["supported"] is False
    assert any(
        warning.get("reason") == "unsupported_blend:Subtract"
        and warning.get("id") == capability["id"]
        for warning in result.warnings
    )
    # params 仍然保留（诊断/客户端现有面板可用）
    assert capability["params"] == [{"id": "ParamA", "value": 1, "blend": "Subtract"}]


def test_missing_and_escaping_references_are_skipped(tmp_path):
    root = _avatar(
        tmp_path,
        _model(
            expressions=[
                {"Name": "缺失", "File": "expressions/missing.exp3.json"},
                {"Name": "逃逸", "File": "../outside.exp3.json"},
                {"Name": "绝对", "File": "/etc/passwd"},
            ],
            motions={"Idle": [{"File": "../escape.motion3.json"}]},
        ),
    )

    result = scan_live2d(root / "index.model3.json", root)

    assert result.capabilities == []
    reasons = [warning["reason"] for warning in result.warnings]
    assert "missing_file" in reasons
    assert "unsafe_path" in reasons
    assert len(result.warnings) == 4


def test_model_without_expressions_still_lists_motions(tmp_path):
    """内置日和形态：没有 Expressions 字段，只有 Motions。"""
    root = _avatar(
        tmp_path,
        _model(motions={"Idle": [{"File": "motions/m1.motion3.json"}]}),
        extra_files=[("motions/m1.motion3.json", _motion(4.7, True))],
    )

    result = scan_live2d(root / "index.model3.json", root)

    assert result.expressions == []
    assert [item["kind"] for item in result.capabilities] == ["action"]
    assert result.capabilities[0]["name"] == "Idle"
    assert result.capabilities[0]["duration_s"] == 4.7


def test_capability_limit_truncates_with_warning(tmp_path):
    expressions = [
        {"Name": f"e{index}", "File": f"expressions/e{index}.exp3.json"}
        for index in range(MAX_CAPABILITIES + 10)
    ]
    root = _avatar(
        tmp_path,
        _model(expressions=expressions),
        extra_files=[
            (f"expressions/e{index}.exp3.json", _exp3(("ParamA", 1, "Add")))
            for index in range(MAX_CAPABILITIES + 10)
        ],
    )

    result = scan_live2d(root / "index.model3.json", root)

    assert len(result.capabilities) == MAX_CAPABILITIES
    assert {"reason": "capability_limit", "limit": MAX_CAPABILITIES, "dropped": 10} in (
        result.warnings
    )


def test_oversized_capabilities_json_is_truncated_with_warning(tmp_path):
    """参数 id 异常长 → 清单 JSON 超 256KB：从尾部截断并写 warning（不写超限文件）。"""
    long_id = "P" * 4000
    count = 10
    expressions = [
        {"Name": f"e{index}", "File": f"expressions/e{index}.exp3.json"}
        for index in range(count)
    ]
    root = _avatar(
        tmp_path,
        _model(expressions=expressions),
        extra_files=[
            (
                f"expressions/e{index}.exp3.json",
                _exp3(*[(long_id, 1, "Add")] * 16),
            )
            for index in range(count)
        ],
    )

    result = scan_live2d(root / "index.model3.json", root)

    assert 0 < len(result.capabilities) < count
    warnings = [item for item in result.warnings
                if item["reason"] == "capabilities_size_limit"]
    assert warnings and warnings[0]["dropped"] == count - len(result.capabilities)


def test_oversized_model_entry_is_not_parsed(tmp_path):
    root = tmp_path / "avatar"
    root.mkdir()
    (root / "index.model3.json").write_text(
        "{" + " " * (MAX_PARSE_BYTES + 16) + "}", encoding="utf-8"
    )

    result = scan_live2d(root / "index.model3.json", root)

    assert result.capabilities == []
    assert result.warnings[0]["reason"] == "file_too_large"


def test_oversized_motion_file_keeps_capability_without_metadata(tmp_path):
    root = _avatar(
        tmp_path,
        _model(motions={"Idle": [{"File": "motions/big.motion3.json"}]}),
    )
    (root / "motions").mkdir()
    (root / "motions/big.motion3.json").write_text(
        "{" + " " * (MAX_PARSE_BYTES + 16) + "}", encoding="utf-8"
    )

    result = scan_live2d(root / "index.model3.json", root)

    # 动作文件超限：动作仍可用（时长/循环未知），不读大文件
    assert result.capabilities[0]["id"] == "motion:Idle:0"
    assert "duration_s" not in result.capabilities[0]
    assert "loop" not in result.capabilities[0]


def test_scan_is_idempotent_and_marker_is_separate(tmp_path):
    root = _avatar(
        tmp_path,
        _model(expressions=[{"Name": "微笑", "File": "expressions/smile.exp3.json"}]),
        extra_files=[("expressions/smile.exp3.json", _exp3(("ParamA", 1, "Add")))],
    )

    first = scan_live2d(root / "index.model3.json", root)
    second = scan_live2d(root / "index.model3.json", root)

    assert json.dumps(first.capabilities, ensure_ascii=False) == json.dumps(
        second.capabilities, ensure_ascii=False
    )
    marker = scan_marker(first, scanned_at="2026-12-20T00:00:00+00:00")
    assert marker["generator"] == GENERATOR
    assert marker["model_entry_sha256"] == first.model_entry_sha256
    assert marker["scanned_at"] == "2026-12-20T00:00:00+00:00"


def test_model_entry_outside_avatar_root_is_refused(tmp_path):
    root = _avatar(tmp_path, _model())
    outside = tmp_path / "outside.model3.json"
    _write(outside, _model())

    result = scan_live2d(outside, root)

    assert result.capabilities == []
    assert result.warnings[0]["reason"] == "model_entry_outside_avatar"


def test_readers_tolerate_bad_payloads(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    assert read_motion_meta(bad) == {}
    params, blends, reason = read_expression(bad)
    assert params == [] and blends == set() and reason == "unparsable_json"
    assert read_motion_meta(tmp_path / "missing.json") == {}


def test_unique_name_trims_controls_and_dedupes():
    used: set[str] = set()
    assert unique_name(" 微\x00笑 ", used) == "微笑"
    assert unique_name("微笑", used) == "微笑（2）"
    long_name = unique_name("长" * 80, used)
    assert len(long_name) == 24
    assert unique_name("", used) == "未命名"
