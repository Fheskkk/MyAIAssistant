"""资产读写缝：主模型图片注入、看图/生图/截屏工具、图片上传与资产下载都经注入的资产存储。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.events import new_event
from src.kernel.context import ContextBuilder
from src.storage.assets import AssetStore


class FakeStore:
    def __init__(self, data: bytes, ext: str = "png") -> None:
        self.data = data
        self.ext = ext
        self.saved: list[tuple[bytes, str, str]] = []
        self.loads: list[str] = []

    def save(self, data, ext, *, source="upload"):
        self.saved.append((data, ext, source))
        return "ast_" + "a" * 32

    def load(self, ast_id):
        self.loads.append(ast_id)
        return self.data, self.ext


class FakeStorage:
    """只记录落账事件的事件存储替身。"""

    def __init__(self, root) -> None:
        self.root = root
        self.events: list = []

    async def append(self, event) -> None:
        self.events.append(event)


def _image_event():
    return new_event(
        "message", "ses_asset", role="user", content="看图", channel="web",
        asset_kind="image", assets=["ast_" + "b" * 32],
    )


def _session():
    return SimpleNamespace(
        history_budget=lambda budget: [], today=None, pending_materials=[])


def test_asset_purge_removes_active_and_trash_copies(tmp_path):
    store = AssetStore(tmp_path)
    ast_id = store.save(b"\x89PNG\r\n\x1a\nimage", "png")
    assert store.find(ast_id) is not None

    assert store.delete(ast_id) is True
    assert store.find(ast_id) is None and store.in_trash(ast_id) is True

    assert store.purge(ast_id) is True
    assert store.find(ast_id) is None
    assert store.in_trash(ast_id) is False


def test_context_native_image_uses_asset_store():
    png = b"\x89PNG\r\n\x1a\nimage"
    store = FakeStore(png)
    builder = ContextBuilder(
        "soul", asset_store=store, native_image_probe=lambda: True,
    )

    context = builder.build(_session(), _image_event())

    assert context.current_parts == [{
        "kind": "image", "data_b64": __import__("base64").b64encode(png).decode("ascii"),
        "media_type": "image/png",
    }]


def test_context_without_asset_store_keeps_image_message_as_text_only():
    builder = ContextBuilder("soul", native_image_probe=lambda: True)

    context = builder.build(_session(), _image_event())

    assert context.current_parts == []


def test_look_image_uses_runtime_asset_store(monkeypatch):
    from src.tools import builtin, imagelook

    png = b"\x89PNG\r\n\x1a\nlook"
    store = FakeStore(png)
    monkeypatch.setattr(builtin, "_RUNTIME", {"asset_store": store})
    monkeypatch.setattr(imagelook, "_SLOT", {
        "client": SimpleNamespace(transcribe=lambda *_a, **_kw: "看到了"),
        "resolve_ref": lambda *_args: True,
    })
    monkeypatch.setattr(imagelook._registry, "current_session_id", lambda: "ses_asset")

    result = asyncio.run(imagelook.look_image("ast_" + "d" * 32, "内容？"))
    assert result == "看到了"
    assert store.loads == ["ast_" + "d" * 32]


def test_look_image_scans_whole_timeline_including_legacy_sessions_and_tool_results(monkeypatch, tmp_path):
    from src.tools import builtin, imagelook
    from src.tools.registry import ToolRejected

    png = b"\x89PNG\r\n\x1a\nlook"
    store = FakeStore(png)
    old_image = new_event(
        "message", "ses_legacy", role="user", content="旧会话发图", channel="web",
        asset_kind="image", assets=["ast_" + "1" * 32],
    )
    generated = new_event(
        "tool_result", "ses_other", call_id="call_1", ok=True, result="画好了",
        assets=["ast_" + "2" * 32],
    )
    monkeypatch.setattr(builtin, "_RUNTIME", {"asset_store": store, "root": tmp_path})
    monkeypatch.setattr(imagelook, "iter_events", lambda _root: iter([old_image, generated]))
    monkeypatch.setattr(imagelook._registry, "current_session_id", lambda: "timeline")
    monkeypatch.setattr(imagelook, "_SLOT", {
        "client": SimpleNamespace(transcribe=lambda *_a, **_kw: "看到了"),
        "resolve_ref": None,
    })

    assert asyncio.run(imagelook.look_image("ast_" + "1" * 32, "内容？")) == "看到了"
    assert asyncio.run(imagelook.look_image("ast_" + "2" * 32, "内容？")) == "看到了"
    with pytest.raises(ToolRejected):
        asyncio.run(imagelook.look_image("ast_" + "3" * 32, "内容？"))
    assert store.loads == ["ast_" + "1" * 32, "ast_" + "2" * 32]


def test_image_gen_uses_runtime_asset_store(monkeypatch):
    from src.tools import builtin, imagegen

    store = FakeStore(b"generated")
    monkeypatch.setattr(builtin, "_RUNTIME", {"asset_store": store})
    monkeypatch.setattr(imagegen, "_SLOT", {
        "client": SimpleNamespace(
            sizes=(), timeout_s=1,
            generate=lambda *_a, **_kw: (b"generated", "png", None),
        ),
    })

    result = asyncio.run(imagegen.image_gen("画一只猫"))
    assert result["assets"] == ["ast_" + "a" * 32]
    assert store.saved and store.saved[0][2] == "image_gen"


def test_image_gen_without_asset_store_does_not_call_the_paid_client(monkeypatch):
    from src.tools import builtin, imagegen

    calls: list[str] = []
    monkeypatch.setattr(builtin, "_RUNTIME", {})
    monkeypatch.setattr(imagegen, "_SLOT", {
        "client": SimpleNamespace(
            sizes=(), timeout_s=1,
            generate=lambda *_a, **_kw: calls.append("generate") or (b"x", "png", None),
        ),
    })

    with pytest.raises(RuntimeError, match="资产存储未绑定"):
        asyncio.run(imagegen.image_gen("画一只猫"))
    assert calls == []


def _png(width: int) -> bytes:
    """真实的 8-bit RGB PNG（宽 × 1 像素）：截屏工具的缩放逻辑能解码它。"""
    from src.tools import screencap

    return screencap.png_encode_rgb8([bytes(width * 3)], width, 1)


def _run_look_at_screen(monkeypatch, tmp_path, *, store, image):
    """经真实的工具执行边界调用 look_at_screen，截屏下发面用替身（不真的截屏）。"""
    from src.tools import builtin, screencap
    from src.tools.registry import REGISTRY, ToolExecutor

    monkeypatch.setattr(builtin, "_RUNTIME", {} if store is None else {"asset_store": store})
    monkeypatch.setattr(screencap, "_SLOT", {})
    # 先占位：monkeypatch 才会在用例结束时撤回 activate 写入的注册项
    monkeypatch.setitem(REGISTRY, screencap.TOOL_NAME, None)
    screencap.activate_look_at_screen(
        lambda session_id=None: SimpleNamespace(
            ok=True, status="ok", image=image, metadata={"display_id": 1}),
        SimpleNamespace(),
        vision_probe=lambda: True,
    )
    executor = ToolExecutor(FakeStorage(tmp_path))
    return asyncio.run(
        executor.execute("call_screen", screencap.TOOL_NAME, {}, "ses_screen"))


def test_look_at_screen_stores_the_original_and_the_scaled_copy_in_the_asset_store(
        monkeypatch, tmp_path):
    from src.tools import screencap

    store = AssetStore(tmp_path)
    original = _png(3000)  # 长边超过送模型的上限，会另存一份缩小件

    event = _run_look_at_screen(monkeypatch, tmp_path, store=store, image=original)

    assert event.payload["ok"] is True, event.payload["result"]
    [original_id] = event.payload["assets"]
    assert store.load(original_id) == (original, "png"), "截屏原图必须逐字节存进资产存储"
    scaled_id = event.payload["asset_meta"]["scaled_asset"]
    scaled, scaled_ext = store.load(scaled_id)
    assert scaled_ext == "png"
    assert screencap.png_dimensions(scaled)[0] < 3000, "缩小件的宽度应小于原图"


def test_look_at_screen_without_asset_store_returns_an_error_and_writes_nothing(
        monkeypatch, tmp_path):
    event = _run_look_at_screen(monkeypatch, tmp_path, store=None, image=_png(8))

    assert event.payload["ok"] is False
    assert "资产存储未绑定" in event.payload["result"], event.payload["result"]
    assert "assets" not in event.payload
    assert list(AssetStore(tmp_path).iter_files()) == [], "资产存储缺席时不应绕过它直接写盘"


def test_main_dialogue_exposes_and_allows_look_image_and_look_at_screen(
        monkeypatch, tmp_path):
    """主对话模型能看到并调用看图、看屏工具（此前不在主对话工具清单里，模型看不见）。"""
    from src.main import _dialogue_tool_whitelist
    from src.tools import builtin, imagelook, screencap
    from src.tools.registry import REGISTRY, ToolExecutor

    store = AssetStore(tmp_path)
    image_id = store.save(_png(8), "png", source="upload")
    monkeypatch.setattr(builtin, "_RUNTIME", {"asset_store": store, "root": tmp_path})
    monkeypatch.setitem(REGISTRY, imagelook.TOOL_NAME, None)
    monkeypatch.setitem(REGISTRY, screencap.TOOL_NAME, None)
    monkeypatch.setattr(imagelook, "_SLOT", {})
    monkeypatch.setattr(screencap, "_SLOT", {})
    imagelook.activate_look_image(
        SimpleNamespace(transcribe=lambda *_a, **_kw: "看到了"),
        resolve_ref=lambda *_args: True,
    )
    screencap.activate_look_at_screen(
        lambda session_id=None: SimpleNamespace(
            ok=True, status="ok", image=_png(8), metadata={"display_id": 1}),
        SimpleNamespace(),
        vision_probe=lambda: True,
    )
    executor = ToolExecutor(FakeStorage(tmp_path), whitelist=_dialogue_tool_whitelist())

    names = {schema.name for schema in executor.render_schemas()}
    assert {imagelook.TOOL_NAME, screencap.TOOL_NAME} <= names

    looked = asyncio.run(executor.execute(
        "call_look", imagelook.TOOL_NAME, {"asset_id": image_id, "question": "是什么"},
        "timeline"))
    assert looked.payload["ok"] is True, looked.payload["result"]
    assert looked.payload["result"] == "看到了"

    captured = asyncio.run(executor.execute(
        "call_screen", screencap.TOOL_NAME, {}, "timeline"))
    assert captured.payload["ok"] is True, captured.payload["result"]
    assert captured.payload["assets"]


def test_main_dialogue_exposes_image_gen_but_hides_it_for_native_image_chat(
        monkeypatch, tmp_path):
    """普通对话模型可调用生图工具；主模型自带生图时工具不可见也调不了。"""
    from src.main import _dialogue_tool_whitelist, _hidden_dialogue_tools
    from src.tools import builtin, imagegen
    from src.tools.registry import REGISTRY, ToolExecutor

    calls: list[str] = []

    class FakeImageClient:
        sizes = ("1024x1024",)
        timeout_s = 5.0

        def generate(self, prompt, *, size=None):
            calls.append(prompt)
            return _png(8), "png", None

    store = AssetStore(tmp_path)
    monkeypatch.setattr(builtin, "_RUNTIME", {"asset_store": store, "root": tmp_path})
    monkeypatch.setitem(REGISTRY, imagegen.TOOL_NAME, None)
    monkeypatch.setattr(imagegen, "_SLOT", {})
    imagegen.activate_image_gen(FakeImageClient())
    storage = FakeStorage(tmp_path)

    executor = ToolExecutor(storage, whitelist=_dialogue_tool_whitelist())
    names = {schema.name for schema in executor.render_schemas()}
    assert imagegen.TOOL_NAME in names

    event = asyncio.run(executor.execute(
        "call_image", imagegen.TOOL_NAME, {"prompt": "画一只猫"}, "timeline"))
    assert event.payload["ok"] is True, event.payload["result"]
    assert event.payload["assets"] and calls == ["画一只猫"]

    hidden = ToolExecutor(
        storage,
        whitelist=_dialogue_tool_whitelist(),
        hidden_provider=lambda: frozenset({imagegen.TOOL_NAME}),
    )
    assert imagegen.TOOL_NAME not in {schema.name for schema in hidden.render_schemas()}
    refused = asyncio.run(hidden.execute(
        "call_image_2", imagegen.TOOL_NAME, {"prompt": "再画一只"}, "timeline"))
    assert refused.payload["ok"] is False
    assert "当前上下文不可用" in refused.payload["result"]
    assert calls == ["画一只猫"], "隐藏时工具本体不得被触达（零计费外呼）"

    native_kernel = SimpleNamespace(_llm=SimpleNamespace(
        _config=SimpleNamespace(output_modalities=("文本", "图片"))))
    assert _hidden_dialogue_tools({"kernel": native_kernel})() == frozenset({"image_gen"})
    plain_kernel = SimpleNamespace(_llm=SimpleNamespace(
        _config=SimpleNamespace(output_modalities=("文本",))))
    assert _hidden_dialogue_tools({"kernel": plain_kernel})() == frozenset()
    assert _hidden_dialogue_tools({})() == frozenset()


def test_uploaded_image_is_saved_and_served_back_through_the_asset_store(tmp_path):
    png = b"\x89PNG\r\n\x1a\nuploaded-image"
    storage = FakeStorage(tmp_path)
    store = AssetStore(tmp_path)
    adapter = WebAdapter(
        storage, asyncio.Queue(), asset_store=store,
        vision_client=SimpleNamespace(transcribe=lambda *_a, **_kw: "一张图"),
    )
    client = TestClient(adapter.app)

    uploaded = client.post(
        "/images", files={"file": ("chat.png", png, "image/png")},
        data={"session_id": "ses_asset_http"},
    )

    assert uploaded.status_code == 200, uploaded.text
    asset_id = uploaded.json()["asset_id"]
    assert store.load(asset_id) == (png, "png")
    served = client.get(f"/assets/{asset_id}")
    assert served.status_code == 200
    assert served.content == png
    assert served.headers["content-type"] == "image/png"
    assert storage.events[-1].payload["assets"] == [asset_id]


def test_asset_endpoints_refuse_cleanly_when_the_asset_store_is_absent(tmp_path):
    storage = FakeStorage(tmp_path)
    adapter = WebAdapter(
        storage, asyncio.Queue(), asset_store=AssetStore(tmp_path),
        asr_client=SimpleNamespace(transcribe=lambda *_a, **_kw: "转写"),
        vision_client=SimpleNamespace(transcribe=lambda *_a, **_kw: "一张图"),
    )
    adapter._asset_store = None  # 资产存储装配失败后的缺席形态
    client = TestClient(adapter.app)

    missing = client.get("/assets/ast_" + "a" * 32)
    audio = client.post("/audio", files={"file": ("voice.wav", b"RIFF....WAVE", "audio/wav")})
    image = client.post(
        "/images", files={"file": ("chat.png", b"\x89PNG\r\n\x1a\nx", "image/png")})

    assert missing.status_code == 404
    assert audio.status_code == 503, audio.text
    assert image.status_code == 503, image.text
    assert storage.events == [], "资产存储缺席时的拒绝面不应落账"
