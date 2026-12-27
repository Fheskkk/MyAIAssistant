"""tools/gallery_tools.py ——图库备注 AI 工具（``gallery_list`` / ``gallery_update_note``）。

我是：主对话直调的两个图库备注工具面——列出已授权图库里的照片（含还没写备注的）、
给图库**已有**的照片写/追加/清空备注。我不是：入库或权限真值（备注写入、切块与
旧向量清理都在 ``GalleryService``；库级 AI 访问授权在 ``LibraryAccess``）。

纪律：
- 只在目标库 ``ai_access`` 已开启时读写；授权集合为空或未开启时明确说明，绝不退化成全库查/写；
- 只给图库里已有的照片写备注，绝不把图片新增进图库，也不改标题/相册/标签；
- 仅供主对话直调：不放进任务体白名单（``task_runner``），并在装配根任务执行器 ``blocked`` 拦截；
- 磁盘/数据库同步调用经 ``asyncio.to_thread`` 不卡对话轮；备注正文不整段写进日志。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from loguru import logger

from src.knowledge.gallery.service import GalleryError
from src.tools import registry as registry_unit

GALLERY_READ_TOOL_NAMES = frozenset({"gallery_list"})
GALLERY_WRITE_TOOL_NAMES = frozenset({"gallery_update_note"})
GALLERY_TOOL_NAMES = GALLERY_READ_TOOL_NAMES | GALLERY_WRITE_TOOL_NAMES

_NOTE_PREVIEW_CHARS = 2000
_MAX_LIMIT = 50

_STATE: dict = {"service": None, "access": None}

_NOT_BOUND_TEXT = "图库备注功能暂不可用（图库服务未接入）。"
_REJECT_CODES = frozenset({
    "forbidden", "item_not_found", "invalid_note", "invalid_parameter",
    "conflict", "library_mismatch", "library_readonly", "library_type_mismatch",
})


def bind(service=None, access=None) -> None:
    """装配根注入图库服务与授权面（幂等；None = 解绑，工具拒绝执行）。"""
    _STATE["service"] = service
    _STATE["access"] = access


def _context() -> tuple:
    service = _STATE.get("service")
    access = _STATE.get("access")
    if service is None or access is None:
        raise registry_unit.ToolFailed(_NOT_BOUND_TEXT)
    return service, access


def _authorised_ids(access) -> set[str]:
    try:
        return set(access.authorised_ids() or ())
    except Exception as exc:  # noqa: BLE001 — 授权读取失败 = 失败关闭
        logger.warning("图库工具读取授权集合失败（按无授权处理）：{!r}", exc.__class__.__name__)
        return set()


def _rejected(exc: GalleryError) -> Exception:
    detail = str(getattr(exc, "detail", "") or str(exc) or exc.code)
    if exc.code in _REJECT_CODES or 400 <= int(getattr(exc, "status", 500)) < 500:
        return registry_unit.ToolRejected(detail)
    return registry_unit.ToolFailed("图库操作暂时失败，请稍后重试")


def _fmt_time(value) -> str:
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return str(value or "")


def _fmt_item(entry: dict) -> str:
    note = str(entry.get("note") or "")
    tags = [
        str(t.get("name") if isinstance(t, dict) else t)
        for t in (entry.get("tags") or [])
        if (t.get("name") if isinstance(t, dict) else t)
    ]
    shown = note[:_NOTE_PREVIEW_CHARS]
    note_block = shown or "（暂无备注）"
    if len(note) > _NOTE_PREVIEW_CHARS:
        note_block += (
            f"\n[备注共 {len(note)} 字，以上仅显示前 {_NOTE_PREVIEW_CHARS} 字；"
            "若只想补充新内容请用 mode=append，不要在未读全时用 replace 覆盖]"
        )
    lines = [
        f"- doc_id={entry.get('doc_id')} | asset_id={entry.get('asset_id') or '无'} | "
        f"库={entry.get('library_id')} | 标题={entry.get('title') or ''} | "
        f"文件名={entry.get('filename') or ''}",
        f"  相册={entry.get('album_name') or '未整理'} | 标签={('、'.join(tags) or '无')} | "
        f"入库时间={_fmt_time(entry.get('created_at'))} | 备注字数={len(note)}",
        f"  备注：{note_block}",
    ]
    return "\n".join(lines)


@registry_unit.tool(
    "gallery_list",
    "列出已开启 AI 访问的图库中的照片，返回每张的 doc_id、asset_id、标题、文件名、相册、标签、"
    "入库时间和当前备注；只读，只能看到已开启「AI 访问」的图库。参数：library_id（可选，限定某个图库编号；"
    "不填 = 在全部已授权图库中找）；query（可选关键词，匹配标题/标签/备注/文件名）；album_id（可选相册编号）；"
    "tag（可选标签名）；has_note（可选布尔：false 只列还没写备注的照片，true 只列已有备注的，不填不限）；"
    "limit（可选，1–50，默认 20）；cursor（可选，上一页返回的翻页游标）。给照片写备注前先调本工具拿 doc_id；"
    "想找没写备注的照片用 has_note=false。要看某张照片的画面内容时，拿它的 asset_id 调 look_image。",
    {
        "type": "object",
        "properties": {
            "library_id": {"type": "string"},
            "query": {"type": "string"},
            "album_id": {"type": "string"},
            "tag": {"type": "string"},
            "has_note": {"type": "boolean"},
            "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_LIMIT},
            "cursor": {"type": "string"},
        },
        "required": [],
    },
)
async def gallery_list(library_id: str | None = None, query: str | None = None,
                       album_id: str | None = None, tag: str | None = None,
                       has_note: bool | None = None, limit: int = 20,
                       cursor: str | None = None) -> str:
    service, access = _context()
    authorised = _authorised_ids(access)
    chosen_lib = str(library_id or "").strip() or None
    if not authorised and chosen_lib is None:
        return ("当前没有任何已开启「AI 访问」的知识库/图库，因此不能列出图库照片。"
                "如需让我查看或写图库备注，请告诉用户在电脑端「记忆 → 知识库」开启图库的 AI 访问。")
    try:
        page = await asyncio.to_thread(
            service.list_for_ai,
            authorised_ids=authorised,
            library_id=chosen_lib,
            album_id=str(album_id or "").strip() or None,
            tag=str(tag or "").strip() or None,
            query=str(query or "").strip() or None,
            has_note=has_note if isinstance(has_note, bool) else None,
            limit=limit,
            cursor=str(cursor or "").strip() or None,
        )
    except GalleryError as exc:
        raise _rejected(exc) from exc
    except Exception as exc:  # noqa: BLE001
        logger.warning("gallery_list 查询失败：{!r}", exc.__class__.__name__)
        raise registry_unit.ToolFailed("图库列表读取失败，请稍后重试") from exc

    items = page.get("items") or []
    total = int(page.get("total") or 0)
    scope_text = f"图库 {chosen_lib}" if chosen_lib else f"{len(authorised)} 个已授权库"
    if not items:
        return f"{scope_text}内没有符合当前筛选条件的在架照片（命中总数 0）。"
    header = (
        f"在{scope_text}找到 {total} 张符合条件的照片，本次列出 {len(items)} 张"
        f"（按入库时间从新到旧）。要看某张的画面可调用 look_image(asset_id=...)。"
    )
    body = "\n".join(_fmt_item(item) for item in items)
    footer = ""
    if page.get("next_cursor"):
        footer = (
            f"\n还有更多未显示；用 cursor=\"{page['next_cursor']}\" 再次调用本工具查看下一页。"
        )
    return f"{header}\n{body}{footer}"


@registry_unit.tool(
    "gallery_update_note",
    "给图库里已有的照片写备注、追加备注或清空备注（备注文字会作为这张照片的检索正文参与搜索）。"
    "只在用户明确要求写备注或修改备注时调用；只写图库已有的照片，不会把聊天图片自动加入图库，也不改标题、"
    "相册、标签。参数：doc_id（图库条目编号，优先用 gallery_list 返回的 doc_id）或 asset_id（图片资产编号，"
    "图已在图库且唯一时可据此定位），至少传一个；note（必填，要写入的备注文本；mode=replace 时空串表示清空备注）；"
    "mode（replace=整体替换原备注，默认；append=在原备注末尾追加新内容）；only_if_empty（可选布尔，默认 false；"
    "为 true 时若该图已有非空备注就跳过不覆盖，适合只给没写备注的照片补备注）；library_id（可选，配合 asset_id "
    "在多个库都有这张图时限定某个库）。目标图库必须已开启「AI 访问」。备注中的人物身份等事实只能来自用户明确告知"
    "或用户确认的内容，不要编造；工具返回成功前不得声称备注已保存。",
    {
        "type": "object",
        "properties": {
            "doc_id": {"type": "string"},
            "asset_id": {"type": "string"},
            "library_id": {"type": "string"},
            "note": {"type": "string"},
            "mode": {"type": "string", "enum": ["replace", "append"]},
            "only_if_empty": {"type": "boolean"},
        },
        "required": ["note"],
    },
)
async def gallery_update_note(doc_id: str | None = None, asset_id: str | None = None,
                              library_id: str | None = None, note: str = "",
                              mode: str = "replace", only_if_empty: bool = False) -> str:
    service, access = _context()
    authorised = _authorised_ids(access)
    chosen_mode = str(mode or "replace").strip()
    try:
        target = await asyncio.to_thread(
            service.resolve_note_target_for_ai,
            authorised_ids=authorised,
            doc_id=doc_id,
            asset_id=asset_id,
            library_id=library_id,
        )
        item, wrote = await asyncio.to_thread(
            service.set_note,
            str(target["library_id"]), str(target["doc_id"]), note,
            mode=chosen_mode,
            only_if_empty=bool(only_if_empty),
        )
    except GalleryError as exc:
        raise _rejected(exc) from exc
    except Exception as exc:  # noqa: BLE001
        logger.warning("gallery_update_note 执行失败（{}）：{!r}",
                       doc_id or asset_id, exc.__class__.__name__)
        raise registry_unit.ToolFailed("图库备注写入失败，请稍后重试") from exc

    current_note = str(item.get("note") or "")
    if wrote:
        action_text = "追加备注" if chosen_mode == "append" else "写入/更新备注"
        logger.info("gallery_update_note 已更新条目 {}（库 {}，备注 {} 字）",
                    item.get("doc_id"), item.get("library_id"), len(current_note))
        return (
            f"已成功{action_text}：doc_id={item.get('doc_id')}，"
            f"当前备注共 {len(current_note)} 字（已提交并更新检索文本，向量在后台补算；"
            "用户仍可在图库详情里查看和修改）。"
        )
    if only_if_empty and current_note.strip():
        return (
            f"未修改：doc_id={item.get('doc_id')} 已经有备注（共 {len(current_note)} 字），"
            "按 only_if_empty=true 规则已跳过、未覆盖原备注。"
        )
    return f"未修改：doc_id={item.get('doc_id')} 的备注与目标内容相同（或追加内容为空）。"


__all__ = [
    "GALLERY_READ_TOOL_NAMES",
    "GALLERY_WRITE_TOOL_NAMES",
    "GALLERY_TOOL_NAMES",
    "bind",
    "gallery_list",
    "gallery_update_note",
]
