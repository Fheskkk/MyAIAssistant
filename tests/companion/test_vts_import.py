"""原始 VTube Studio 模型 ZIP 的发现、规范化与能力清单。"""

from __future__ import annotations

import io
import json
import textwrap
import zipfile

import pytest

from src.companion.avatar_import import export_avatar_zip, import_avatar_zip
from src.companion.avatar_store import AvatarManifestError, AvatarStore


def _model_doc() -> dict:
    return {
        "Version": 3,
        "FileReferences": {
            "Moc": "model.moc3",
            "Textures": ["textures/texture_00.png"],
            "DisplayInfo": "model.cdi3.json",
        },
        "Groups": [{"Target": "Parameter", "Name": "EyeBlink", "Ids": ["ParamEyeLOpen"]}],
    }


def _vts_doc(*, blend: str = "Add") -> dict:
    return {
        "Version": 1,
        "Name": "测试模型",
        "ModelID": "model-1",
        "FileReferences": {
            "Model": "model.model3.json",
            "IdleAnimation": "IDLE.motion3.json",
        },
        "ParameterSettings": [
            {"Input": "MouthOpen", "OutputLive2D": "ParamMouthOpenY"},
            {"Input": "FaceAngleX", "OutputLive2D": "ParamAngleX"},
        ],
        "Hotkeys": [
            {"HotkeyID": "hotkey-tooth", "Name": "兔牙", "Action": "ToggleExpression",
             "File": "tooth.exp3.json"},
            {"HotkeyID": "hotkey-glasses", "Name": "眼镜", "Action": "ToggleExpression",
             "File": "glasses.exp3.json"},
            {"HotkeyID": "hotkey-action", "Name": "挥手", "Action": "TriggerAnimation",
             "File": "wave.motion3.json"},
            {"HotkeyID": "hotkey-clear", "Name": "清除全部表情", "Action": "RemoveAllExpressions",
             "File": ""},
            {"HotkeyID": "hotkey-unknown", "Name": "道具", "Action": "LoadItem",
             "File": "item.png"},
        ],
        "SavedActiveExpressions": ["tooth.exp3.json"],
        "_blend": blend,
    }


def _entries(*, blend: str = "Add") -> dict[str, bytes]:
    vts = _vts_doc(blend=blend)
    blend_value = vts.pop("_blend")
    return {
        "model.model3.json": json.dumps(_model_doc(), ensure_ascii=False).encode(),
        "model.vtube.json": json.dumps(vts, ensure_ascii=False).encode(),
        "model.moc3": b"moc",
        "textures/texture_00.png": b"texture",
        "model.cdi3.json": json.dumps({"Parts": []}).encode(),
        "Exp3/tooth.exp3.json": json.dumps({
            "Type": "Live2D Expression",
            "Parameters": [{"Id": "ParamTooth", "Value": 1, "Blend": blend_value}],
        }).encode(),
        "Exp3/glasses.exp3.json": json.dumps({
            "Type": "Live2D Expression",
            "Parameters": [{"Id": "ParamGlasses", "Value": 1, "Blend": "Add"}],
        }).encode(),
        "Animation/wave.motion3.json": json.dumps({"Version": 3, "Curves": []}).encode(),
        "Animation/IDLE.motion3.json": json.dumps({"Version": 3, "Curves": []}).encode(),
    }


def _zip(entries: dict[str, bytes], *, prefix: str = "") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries.items():
            archive.writestr(f"{prefix}{name}", payload)
    return buffer.getvalue()


def _store(tmp_path) -> AvatarStore:
    configs = tmp_path / "configs"
    configs.mkdir(parents=True)
    (configs / "companion.yaml").write_text(
        textwrap.dedent(
            """\
            config_version: 1
            enabled: true
            active_skin: ""
            """
        ),
        encoding="utf-8",
    )
    root = tmp_path / "avatars"
    root.mkdir()
    return AvatarStore(root, configs_dir=configs)


def test_raw_vts_zip_generates_manifest_and_runtime_model(tmp_path):
    store = _store(tmp_path)

    entry = import_avatar_zip(store, _zip(_entries(), prefix="TestModel/"))

    assert entry.id == "vts-model-1"
    assert entry.profile.display_name == "测试模型"
    assert entry.profile.model_entry == "runtime/model3.json"
    assert entry.profile.params["mouth_open"] == "ParamMouthOpenY"
    assert entry.profile.params["mouth_params"] == ["ParamMouthOpenY"]
    assert entry.profile.states["idle"] == {"group": "VTSIdle", "index": 0}

    capabilities = {item["name"]: item for item in entry.profile.capabilities}
    assert set(capabilities) == {"兔牙", "眼镜", "挥手", "清除全部表情", "待机"}
    assert capabilities["兔牙"]["kind"] == "expression_toggle"
    assert capabilities["兔牙"]["id"] == "vts:hotkey-tooth"
    assert capabilities["兔牙"]["file"] == "Exp3/tooth.exp3.json"
    assert capabilities["兔牙"]["default_active"] is True
    assert capabilities["眼镜"]["default_active"] is False
    assert capabilities["挥手"] == {
        "id": "vts:hotkey-action",
        "kind": "action",
        "name": "挥手",
        "source": "vts",
        "tags": [],
        "file": "Animation/wave.motion3.json",
        "group": "VTSActions",
        "index": 0,
        "supported": True,
        "default_active": False,
    }
    assert capabilities["清除全部表情"]["kind"] == "clear_expressions"
    assert capabilities["待机"]["kind"] == "idle"
    assert entry.profile.source["type"] == "vts"
    assert entry.profile.source["config"] == "model.vtube.json"
    assert entry.profile.source["warnings"] == [
        {"action": "LoadItem", "name": "道具", "reason": "unsupported_action"}
    ]

    runtime_doc = json.loads((store.root / entry.id / "runtime/model3.json").read_text("utf-8"))
    refs = runtime_doc["FileReferences"]
    assert refs["Moc"] == "../model.moc3"
    assert refs["Textures"] == ["../textures/texture_00.png"]
    assert refs["DisplayInfo"] == "../model.cdi3.json"
    assert refs["Expressions"] == [
        {"Name": "vts:hotkey-tooth", "File": "../Exp3/tooth.exp3.json"},
        {"Name": "vts:hotkey-glasses", "File": "../Exp3/glasses.exp3.json"},
    ]
    assert refs["Motions"]["VTSActions"] == [{"File": "../Animation/wave.motion3.json"}]
    assert refs["Motions"]["VTSIdle"] == [{"File": "../Animation/IDLE.motion3.json"}]


def test_normal_idle_is_preferred_over_tracking_lost_idle(tmp_path):
    store = _store(tmp_path)
    entries = _entries()
    vts = json.loads(entries["model.vtube.json"])
    vts["FileReferences"]["IdleAnimationWhenTrackingLost"] = "NoTracking.motion3.json"
    entries["model.vtube.json"] = json.dumps(vts, ensure_ascii=False).encode()
    entries["Animation/NoTracking.motion3.json"] = json.dumps({
        "Version": 3,
        "Meta": {"Loop": True},
        "Curves": [{"Target": "Parameter", "Id": "ParamFace", "Segments": [0, 1]}],
    }).encode()

    entry = import_avatar_zip(store, _zip(entries))

    # 普通待机驱动大量表情依赖参数（如流冷汗），优先于无面捕待机。
    assert entry.profile.states["idle"] == {"group": "VTSIdle", "index": 0}
    capabilities = {item["id"]: item for item in entry.profile.capabilities}
    assert capabilities["vts:idle"]["file"] == "Animation/IDLE.motion3.json"
    assert capabilities["vts:idle"]["default_active"] is True
    assert capabilities["vts:idle-when-tracking-lost"] == {
        "id": "vts:idle-when-tracking-lost",
        "kind": "idle",
        "name": "无面捕待机",
        "source": "vts",
        "tags": [],
        "file": "Animation/NoTracking.motion3.json",
        "group": "VTSIdleWhenTrackingLost",
        "index": 0,
        "supported": True,
        "default_active": False,
        "loop": True,
    }
    runtime_doc = json.loads((store.root / entry.id / "runtime/model3.json").read_text("utf-8"))
    assert runtime_doc["FileReferences"]["Motions"]["VTSIdle"] == [
        {"File": "../Animation/IDLE.motion3.json"}
    ]
    assert runtime_doc["FileReferences"]["Motions"]["VTSIdleWhenTrackingLost"] == [
        {"File": "../Animation/NoTracking.motion3.json"}
    ]


def test_tracking_lost_idle_is_fallback_without_normal_idle(tmp_path):
    store = _store(tmp_path)
    entries = _entries()
    vts = json.loads(entries["model.vtube.json"])
    del vts["FileReferences"]["IdleAnimation"]
    vts["FileReferences"]["IdleAnimationWhenTrackingLost"] = "NoTracking.motion3.json"
    entries["model.vtube.json"] = json.dumps(vts, ensure_ascii=False).encode()
    entries["Animation/NoTracking.motion3.json"] = json.dumps({
        "Version": 3,
        "Meta": {"Loop": True},
        "Curves": [{"Target": "Parameter", "Id": "ParamFace", "Segments": [0, 1]}],
    }).encode()

    entry = import_avatar_zip(store, _zip(entries))

    assert entry.profile.states["idle"] == {"group": "VTSIdleWhenTrackingLost", "index": 0}
    capabilities = {item["id"]: item for item in entry.profile.capabilities}
    assert "vts:idle" not in capabilities
    assert capabilities["vts:idle-when-tracking-lost"]["default_active"] is True


def test_original_vts_and_assets_are_not_rewritten(tmp_path):
    store = _store(tmp_path)
    entries = _entries()
    original = {name: payload for name, payload in entries.items()}

    entry = import_avatar_zip(store, _zip(entries))

    directory = store.root / entry.id
    for name, payload in original.items():
        assert (directory / name).read_bytes() == payload
    assert (directory / "avatar.json").is_file()  # 生成清单与原始文件并存
    assert json.loads((directory / "avatar.json").read_text("utf-8"))["source"]["type"] == "vts"


def test_generation_is_deterministic_across_clean_imports(tmp_path):
    first = _store(tmp_path / "first")
    second = _store(tmp_path / "second")

    one = import_avatar_zip(first, _zip(_entries()))
    two = import_avatar_zip(second, _zip(_entries()))

    assert one.id == two.id
    for relative in ("avatar.json", "runtime/model3.json"):
        assert (first.root / one.id / relative).read_bytes() == (
            second.root / two.id / relative
        ).read_bytes()


def test_generated_vts_avatar_export_reimports_without_regenerating(tmp_path):
    store = _store(tmp_path)
    entry = import_avatar_zip(store, _zip(_entries()))
    _filename, payload = export_avatar_zip(store, entry.id)
    exported_manifest = (store.root / entry.id / "avatar.json").read_bytes()
    exported_runtime = (store.root / entry.id / "runtime/model3.json").read_bytes()

    other = _store(tmp_path / "other")
    reimported = import_avatar_zip(other, payload)

    assert reimported.id == entry.id
    assert (other.root / entry.id / "avatar.json").read_bytes() == exported_manifest
    assert (other.root / entry.id / "runtime/model3.json").read_bytes() == exported_runtime
    assert len(reimported.profile.capabilities) == len(entry.profile.capabilities)


def test_capabilities_append_metadata_without_changing_ids(tmp_path):
    """VTS 能力只追加新键：source / duration_s / loop / params；老 id 不变。"""
    store = _store(tmp_path)
    entries = _entries()
    entries["Animation/wave.motion3.json"] = json.dumps({
        "Version": 3, "Meta": {"Duration": 2.4, "Loop": False}, "Curves": [],
    }).encode()

    entry = import_avatar_zip(store, _zip(entries))

    capabilities = {item["id"]: item for item in entry.profile.capabilities}
    assert capabilities["vts:hotkey-tooth"]["id"] == "vts:hotkey-tooth"
    assert capabilities["vts:hotkey-tooth"]["source"] == "vts"
    assert capabilities["vts:hotkey-tooth"]["params"] == [
        {"id": "ParamTooth", "value": 1, "blend": "Add"},
    ]
    assert capabilities["vts:hotkey-action"]["duration_s"] == 2.4
    assert capabilities["vts:hotkey-action"]["loop"] is False


def test_duplicate_hotkey_names_are_made_unique(tmp_path):
    store = _store(tmp_path)
    entries = _entries()
    vts = json.loads(entries["model.vtube.json"])
    vts["Hotkeys"][1]["Name"] = "兔牙"
    entries["model.vtube.json"] = json.dumps(vts, ensure_ascii=False).encode()

    entry = import_avatar_zip(store, _zip(entries))

    names = [
        item["name"] for item in entry.profile.capabilities
        if item["kind"] == "expression_toggle"
    ]
    assert names == ["兔牙", "兔牙（2）"]


def test_multiply_and_overwrite_expression_blends_are_supported(tmp_path):
    for blend in ("Multiply", "Overwrite"):
        store = _store(tmp_path / blend)

        entry = import_avatar_zip(store, _zip(_entries(blend=blend)))

        tooth = next(item for item in entry.profile.capabilities if item["name"] == "兔牙")
        assert tooth["supported"] is True
        assert not any(
            warning.get("id") == tooth["id"]
            for warning in entry.profile.source["warnings"]
        )


def test_unsupported_expression_blend_is_exposed_not_claim_supported(tmp_path):
    store = _store(tmp_path)

    entry = import_avatar_zip(store, _zip(_entries(blend="Subtract")))

    tooth = next(item for item in entry.profile.capabilities if item["name"] == "兔牙")
    assert tooth["supported"] is False
    assert any(
        warning.get("id") == tooth["id"] and warning["reason"] == "unsupported_blend:Subtract"
        for warning in entry.profile.source["warnings"]
    )


def test_missing_hotkey_expression_fails_import_without_partial_directory(tmp_path):
    store = _store(tmp_path)
    entries = _entries()
    entries.pop("Exp3/tooth.exp3.json")

    with pytest.raises(AvatarManifestError, match="tooth.exp3.json"):
        import_avatar_zip(store, _zip(entries))

    assert list(store.root.iterdir()) == []


def test_explicit_subdirectory_reference_is_not_guessed_by_basename(tmp_path):
    store = _store(tmp_path)
    entries = _entries()
    vts = json.loads(entries["model.vtube.json"])
    vts["Hotkeys"][0]["File"] = "Missing/tooth.exp3.json"
    entries["model.vtube.json"] = json.dumps(vts, ensure_ascii=False).encode()

    with pytest.raises(AvatarManifestError, match="Missing/tooth.exp3.json"):
        import_avatar_zip(store, _zip(entries))

    assert list(store.root.iterdir()) == []


def test_ambiguous_basename_fails_import(tmp_path):
    store = _store(tmp_path)
    entries = _entries()
    entries["Other/tooth.exp3.json"] = entries["Exp3/tooth.exp3.json"]

    with pytest.raises(AvatarManifestError, match="多个匹配"):
        import_avatar_zip(store, _zip(entries))

    assert list(store.root.iterdir()) == []
