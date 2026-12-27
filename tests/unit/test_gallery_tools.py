"""图库备注 AI 工具（gallery_list / gallery_update_note）、权限边界与看图守卫测试。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.knowledge.gallery.service import GalleryError, GalleryService
from src.tools import gallery_tools, imagelook
from src.tools.registry import ToolExecutor, ToolFailed, ToolRejected, REGISTRY


class _Access:
    def __init__(self, authorised=()) -> None:
        self.authorised = set(authorised)

    def is_authorised(self, library_id) -> bool:
        return str(library_id) in self.authorised

    def authorised_ids(self) -> set[str]:
        return set(self.authorised)


def _row(doc_id, library_id="gallery", note="", asset_id="ast_1", title="照片A"):
    return {
        "doc_id": doc_id, "library_id": library_id, "asset_id": asset_id,
        "title": title, "filename": f"{doc_id}.png", "note": note,
        "album_name": None, "tags": [],
        "created_at": datetime(2026, 12, 26, tzinfo=timezone.utc),
    }


class _AIStore:
    """供 GalleryService AI 支撑方法调用的最小内存存储。"""

    def __init__(self, rows) -> None:
        self.rows = list(rows)

    def item_by_doc(self, doc_id):
        for row in self.rows:
            if row["doc_id"] == doc_id:
                return dict(row)
        return None

    def items_by_asset(self, asset_id):
        return [dict(r) for r in self.rows if r.get("asset_id") == asset_id]

    def list_items_in_libraries(self, library_ids, *, album_id=None, tag=None,
                                query=None, has_note=None, limit=50, before=None):
        allowed = set(library_ids)
        out = []
        for row in self.rows:
            if row["library_id"] not in allowed:
                continue
            note = str(row.get("note") or "").strip()
            if has_note is True and not note:
                continue
            if has_note is False and note:
                continue
            out.append(dict(row))
        return out[:limit]

    def count_items_in_libraries(self, library_ids, *, album_id=None, tag=None,
                                 query=None, has_note=None):
        return len(self.list_items_in_libraries(
            library_ids, album_id=album_id, tag=tag, query=query, has_note=has_note))


class _Libraries:
    def require_library(self, library_id):
        return {"library_id": library_id, "type": "image"}


class _ToolService:
    """工具层边界测试用的假 GalleryService（记录收到的方法与参数）。"""

    def __init__(self) -> None:
        self.list_result = {
            "items": [_row("kdoc_1", note=""), _row("kdoc_2", note="旧备注")],
            "next_cursor": None, "count": 2, "total": 2,
        }
        self.target = _row("kdoc_1", note="旧备注")
        self.set_result = (_row("kdoc_1", note="新备注"), True)
        self.set_calls = []
        self.resolve_calls = []

    def list_for_ai(self, **kwargs):
        if kwargs.get("library_id") == "unauth_lib":
            raise GalleryError("forbidden", 403, "知识库 unauth_lib 未开启 AI 访问")
        self.last_list_kwargs = kwargs
        return self.list_result

    def resolve_note_target_for_ai(self, **kwargs):
        self.resolve_calls.append(kwargs)
        doc_id = kwargs.get("doc_id") or "kdoc_1"
        if doc_id == "missing":
            raise GalleryError("item_not_found", 404, "这张图不在已开启 AI 访问的图库中")
        return self.target

    def set_note(self, library_id, doc_id, note, *, mode="replace", only_if_empty=False):
        self.set_calls.append((library_id, doc_id, note, mode, only_if_empty))
        if note == "字" * 50001:
            raise GalleryError("invalid_note", 400, "备注最多 50000 个字符")
        return self.set_result


@pytest.fixture(autouse=True)
def _bind_tools():
    service = _ToolService()
    access = _Access({"gallery"})
    gallery_tools.bind(service=service, access=access)
    yield service
    gallery_tools.bind(service=None, access=None)


def test_gallery_tools_registered_and_bound_in_main_dialogue_only(tmp_path):
    assert "gallery_list" in REGISTRY and "gallery_update_note" in REGISTRY
    from src.kernel.dialogue_tools import (
        DIRECT_TOOL_NAMES, READ_ONLY_DIRECT_TOOL_NAMES)
    from src.kernel.task_runner import AUTONOMOUS_TOOL_WHITELIST
    from src.main import _dialogue_tool_whitelist

    assert gallery_tools.GALLERY_TOOL_NAMES <= DIRECT_TOOL_NAMES
    assert gallery_tools.GALLERY_TOOL_NAMES <= _dialogue_tool_whitelist()
    assert gallery_tools.GALLERY_READ_TOOL_NAMES <= READ_ONLY_DIRECT_TOOL_NAMES
    assert "gallery_update_note" not in READ_ONLY_DIRECT_TOOL_NAMES
    # 后台/无人值守任务体既不暴露也不执行图库工具
    assert gallery_tools.GALLERY_TOOL_NAMES.isdisjoint(AUTONOMOUS_TOOL_WHITELIST)

    class _Storage:
        def __init__(self, root):
            self.root = root
            self.events = []

        async def append(self, event):
            self.events.append(event)

    storage = _Storage(tmp_path)
    executor = ToolExecutor(
        storage, whitelist=gallery_tools.GALLERY_TOOL_NAMES,
        blocked=gallery_tools.GALLERY_TOOL_NAMES)
    result = asyncio.run(executor.execute(
        "call_1", "gallery_update_note",
        {"doc_id": "kdoc_1", "note": "后台偷写"}, "timeline"))
    assert result.payload.get("ok") is False
    assert "不可用" in str(result.payload.get("result"))


def test_gallery_list_renders_items_and_handles_unauthorised():
    empty_access = _Access(set())
    gallery_tools.bind(service=_ToolService(), access=empty_access)
    # 没有任何授权库时给出明确指引，且不泄露图库条目
    out = asyncio.run(gallery_tools.gallery_list())
    assert "AI 访问" in out and "doc_id=" not in out

    gallery_tools.bind(service=_ToolService(), access=_Access({"gallery"}))
    text = asyncio.run(gallery_tools.gallery_list(has_note=False))
    assert "doc_id=kdoc_1" in text and "asset_id=ast_1" in text


def test_gallery_list_unauthorised_library_error_maps_to_tool_rejected():
    service = _ToolService()
    gallery_tools.bind(service=service, access=_Access({"gallery"}))
    # service.list_for_ai 抛 forbidden → ToolRejected 透传给模型（不是崩溃）
    with pytest.raises(ToolRejected) as exc:
        asyncio.run(gallery_tools.gallery_list(library_id="unauth_lib"))
    assert "未开启 AI 访问" in str(exc.value)


def test_gallery_update_note_modes_and_error_mapping():
    service = _ToolService()
    gallery_tools.bind(service=service, access=_Access({"gallery"}))

    ok = asyncio.run(gallery_tools.gallery_update_note(
        doc_id="kdoc_1", note="追加内容", mode="append"))
    assert "已成功" in ok and "kdoc_1" in ok
    assert service.set_calls[-1] == ("gallery", "kdoc_1", "追加内容", "append", False)

    with pytest.raises(ToolRejected):
        asyncio.run(gallery_tools.gallery_update_note(doc_id="missing", note="x"))

    with pytest.raises(ToolRejected) as exc:
        asyncio.run(gallery_tools.gallery_update_note(doc_id="kdoc_1", note="字" * 50001))
    assert "50000" in str(exc.value)

    gallery_tools.bind(service=None, access=None)
    with pytest.raises(ToolFailed):
        asyncio.run(gallery_tools.gallery_update_note(doc_id="kdoc_1", note="x"))


def test_service_ai_scope_enforces_library_authorisation():
    store = _AIStore([
        _row("d1", "gallery", note=""),  # 默认图库（未授权时不可见）
        _row("d2", "family", note="已有"),  # 自建图库 family（可授权）
        _row("d3", "private", note="秘密"),  # 未授权库
    ])
    service = GalleryService(store, _Libraries(), writes=SimpleNamespace())
    # 只有 family 授权：未指定库时绝不返回 private 或 gallery 的内容
    page = service.list_for_ai(authorised_ids={"family"})
    assert {i["doc_id"] for i in page["items"]} == {"d2"}
    with pytest.raises(GalleryError) as exc:
        service.list_for_ai(authorised_ids={"family"}, library_id="private")
    assert exc.value.code == "forbidden"

    # 写备注定位：doc_id 指向未授权库 → 403；asset_id 不在授权图库 → 404，且绝不新建
    with pytest.raises(GalleryError) as e1:
        service.resolve_note_target_for_ai(authorised_ids={"family"}, doc_id="d3")
    assert e1.value.code == "forbidden"
    with pytest.raises(GalleryError) as e2:
        service.resolve_note_target_for_ai(
            authorised_ids={"family"}, asset_id="ast_chat_not_saved")
    assert e2.value.code == "item_not_found"

    # 同一 asset_id 在两个已授权库都有条目时要求明确指定 doc_id（409 conflict）
    store.rows.append(_row("d4", "gallery", asset_id="ast_2"))
    store.rows.append(_row("d5", "family", asset_id="ast_2"))
    with pytest.raises(GalleryError) as e3:
        service.resolve_note_target_for_ai(
            authorised_ids={"gallery", "family"}, asset_id="ast_2")
    assert e3.value.code == "conflict"


class _FakeAssetStore:
    def __init__(self, blobs) -> None:
        self.blobs = blobs
        self.loads = 0

    def load(self, asset_id):
        self.loads += 1
        return self.blobs.get(asset_id)


class _FakeVision:
    def __init__(self) -> None:
        self.seen = []

    def transcribe(self, image, *, mime, prompt):
        self.seen.append((len(image), mime, prompt))
        return "看到了：一个小女孩"


def test_look_image_allows_authorised_gallery_asset_and_denies_others(monkeypatch):
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"synthetic-image"
    assets = _FakeAssetStore({"ast_gal": (png_bytes, "png"), "ast_secret": (png_bytes, "png")})
    store = _AIStore([
        {**_row("g1", "gallery", asset_id="ast_gal")},
        {**_row("s1", "secret_gallery", asset_id="ast_secret")},
    ])
    access = _Access({"gallery"})  # secret_gallery 未授权

    checker = imagelook.gallery_asset_ref_checker(store, access)
    assert checker("ast_gal") is True
    assert checker("ast_secret") is False

    vision = _FakeVision()
    monkeypatch.setitem(imagelook._SLOT, "client", vision)
    monkeypatch.setitem(imagelook._SLOT, "resolve_ref", lambda sid, aid: False)
    imagelook.bind_gallery_ref_checker(checker)
    try:
        from src.tools import builtin as builtin_tools

        monkeypatch.setitem(builtin_tools._RUNTIME, "asset_store", assets)
        out = asyncio.run(imagelook.look_image("ast_gal", "图里有什么"))
        assert "小女孩" in out and len(vision.seen) == 1

        # 未授权图库的图片：拒绝且零读盘
        before_loads = assets.loads
        with pytest.raises(ToolRejected):
            asyncio.run(imagelook.look_image("ast_secret", "偷看"))
        assert assets.loads == before_loads
    finally:
        imagelook.bind_gallery_ref_checker(None)


def test_translate_appends_asset_id_line_for_current_image_without_mutating_event():
    from src.llm.translate import translate

    payload = {
        "role": "user", "content": "（图像转写，原图见资产）一个女孩",
        "asset_kind": "image", "assets": ["ast_abc123"],
    }
    event = SimpleNamespace(payload=payload, type="message")
    ctx = SimpleNamespace(
        system="sys", history=[], injected=[], current=event, current_parts=[],
        current_vision_guard_flag=False,
    )
    messages = translate(ctx)
    last = messages[-1]
    assert "ast_abc123" in str(last["content"])
    assert payload["content"] == "（图像转写，原图见资产）一个女孩"  # 事件正文未被改动

    from src.kernel.context import SYSTEM_DIRECTIVES
    assert "gallery_list" in SYSTEM_DIRECTIVES
    assert "gallery_update_note" in SYSTEM_DIRECTIVES
