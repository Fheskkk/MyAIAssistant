"""tools/notes_tools.py ——AI 文档区的 10 个 ``notes_*`` 工具（描述与实现同文件）。

我是：模型可见的笔记工具面（列/读/搜/写/建目录/移动/删除/恢复，以及查看/清空
回收站），把参数转给 ``NotesStore`` 并把域错误归一为 ``ToolRejected``（越界）/
``ToolFailed``（授权区内的预期失败）。我不是：路径算法、配额、原子写、回收站
（都在 src/notes/store.py），也不是权限矩阵（白名单/blocked 在
src/tools/families.py + 装配根 main）。

纪律：
- 工具只做 Markdown 文件，不派生子进程、不 import 被写内容、不作为模板渲染；
- 磁盘 I/O 走 ``asyncio.to_thread``，长写/等锁不卡对话轮；
- 失败文案固定、不含绝对路径与 OS 异常类型；
- ``bind(store)`` 由装配根 main 调一次；未绑定时工具返回 ok=false（不隐式按 cwd 自建目录）。
"""

from __future__ import annotations

import asyncio

from loguru import logger

from src.notes import config as notes_config
from src.notes.errors import (
    Busy,
    Conflict,
    InvalidPath,
    NotFound,
    QuotaExceeded,
    Unavailable,
    UnsupportedType,
)
from src.notes.store import NotesStore
from src.tools import registry as registry_unit
from src.tools.families import NOTES_READ_TOOL_NAMES, NOTES_TOOL_NAMES

_STORE: NotesStore | None = None


def bind(store: NotesStore | None = None) -> None:
    """装配根注入笔记存储（幂等；None = 解绑，工具降级为 ok=false）。"""
    global _STORE
    _STORE = store


def _current_store() -> NotesStore:
    if _STORE is None:
        raise registry_unit.ToolFailed("笔记区未接入")
    return _STORE


async def _invoke(method: str, *args, **kwargs) -> str:
    """在线程池执行 store 方法，并把域错误映射成工具层的两种失败。"""
    store = _current_store()
    fn = getattr(store, method)
    try:
        return await asyncio.to_thread(fn, *args, **kwargs)
    except UnsupportedType as exc:  # 必须是 InvalidPath 之前（子类）
        raise registry_unit.ToolFailed(str(exc)) from exc
    except InvalidPath as exc:
        logger.bind(call_id=registry_unit.current_call_id()).warning(
            "笔记路径被拒绝（不泄漏目标内容）：{}", exc)
        raise registry_unit.ToolRejected(str(exc)) from exc
    except (Busy, NotFound, QuotaExceeded, Conflict, Unavailable) as exc:
        raise registry_unit.ToolFailed(str(exc)) from exc
    except OSError as exc:  # 域内未映射的 IO 失败：不把异常类型透给模型
        logger.bind(call_id=registry_unit.current_call_id()).error(
            "笔记工具 IO 失败（对外固定文案）：{!r}", exc)
        raise registry_unit.ToolFailed("笔记区暂时不可用，请稍后重试") from exc
    except Exception as exc:  # noqa: BLE001 — 非预期异常也不把类型/细节透给模型
        logger.bind(call_id=registry_unit.current_call_id()).error(
            "笔记工具执行异常（对外固定文案）：{!r}", exc)
        raise registry_unit.ToolFailed("笔记区暂时不可用，请稍后重试") from exc


@registry_unit.tool(
    "notes_list",
    "列出你的笔记某一层目录（目录在前）。参数：path（相对笔记区的目录路径，"
    "缺省空串 = 根目录）。你的笔记用户只能只读查看，只有你能写；只允许 .md 文件。",
    {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "相对笔记区的目录路径（缺省 = 根目录）",
            },
        },
    },
)
async def notes_list(path: str = "") -> str:
    return await _invoke("list_text", path)


@registry_unit.tool(
    "notes_read",
    "读取你的笔记的一段正文（按行分页，单次最多 200 行）。参数：path（必填，"
    "相对笔记区的 .md 路径）、start_line（从第几行开始，缺省 1）、max_lines"
    "（本次最多读几行，缺省 200）。",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "相对笔记区的 .md 路径"},
            "start_line": {"type": "integer", "description": "起始行号（缺省 1）"},
            "max_lines": {"type": "integer", "description": "本次最多读几行（缺省 200）"},
        },
        "required": ["path"],
    },
)
async def notes_read(path: str, start_line: int = 1, max_lines: int = 200) -> str:
    return await _invoke("read_text", path, start_line, max_lines)


@registry_unit.tool(
    "notes_search",
    "在你的笔记里按关键词搜索（文件名与正文，不区分大小写子串匹配；只扫描合规的 .md "
    "文件，跳过符号链接与不合规条目）。参数：query（必填，非空关键词）、path（可选，"
    "只在该目录下搜索，缺省整棵笔记树）、max_results（可选，最多返回条数，缺省 50，"
    "最大 200）。返回纯文本：首行给出匹配总数，之后每行 `路径:行号: 内容片段`（文件名"
    "匹配行号为 0），按路径与行号排序，结果过多时截断并提示总数。",
    {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "搜索关键词（非空）"},
            "path": {"type": "string", "description": "限定搜索的相对目录路径（缺省整棵笔记树）"},
            "max_results": {
                "type": "integer",
                "description": "最多返回多少条（缺省 50，最大 200）",
            },
        },
        "required": ["query"],
    },
)
async def notes_search(
    query: str,
    path: str = "",
    max_results: int = notes_config.SEARCH_MAX_RESULTS_DEFAULT,
) -> str:
    return await _invoke("search_text", query, path, max_results)


@registry_unit.tool(
    "notes_write",
    "写入你的笔记（只允许 .md）。参数：path（必填）、content（必填，Markdown 正文）、"
    "mode（create = 目标必须不存在；replace = 存在则整体替换、不存在则新建；"
    "append = 追加到末尾，目标必须存在；缺省 replace）。单次写入上限 32 KiB。"
    "覆盖较大的旧文件会先把旧内容快照进回收站。",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "相对笔记区的 .md 路径"},
            "content": {"type": "string", "description": "Markdown 正文"},
            "mode": {
                "type": "string",
                "enum": ["create", "replace", "append"],
                "description": "写入模式（缺省 replace）",
            },
        },
        "required": ["path", "content"],
    },
)
async def notes_write(path: str, content: str, mode: str = "replace") -> str:
    return await _invoke("write", path, content, mode)


@registry_unit.tool(
    "notes_mkdir",
    "在你的笔记里建目录（自动建父级）。参数：path（必填，相对笔记区的目录路径，"
    "不能以 .md 结尾）。已存在不报错。",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "相对笔记区的目录路径"},
        },
        "required": ["path"],
    },
)
async def notes_mkdir(path: str) -> str:
    return await _invoke("mkdir", path)


@registry_unit.tool(
    "notes_move",
    "移动或重命名你的笔记（不做覆盖）：只允许文件与文件互移（合规 .md）、"
    "目录与目录互移（目录名不能以 .md 结尾）；源目录里含不合规条目、符号链接或"
    "特殊文件时拒绝；目标位置的层级或路径长度超限时拒绝。参数：from_path、to_path"
    "（都必填，相对笔记区；目标父目录必须已存在，目标不能已存在）。",
    {
        "type": "object",
        "properties": {
            "from_path": {"type": "string", "description": "源路径"},
            "to_path": {"type": "string", "description": "目标路径"},
        },
        "required": ["from_path", "to_path"],
    },
)
async def notes_move(from_path: str, to_path: str) -> str:
    return await _invoke("move", from_path, to_path)


@registry_unit.tool(
    "notes_delete",
    "删除你的笔记到回收站（30 天内可用 notes_restore 恢复）。参数：path（必填）、"
    "recursive（删目录时必须为 true；单次目录子树最多 50 项）。",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "相对笔记区路径"},
            "recursive": {
                "type": "boolean",
                "description": "删除目录时置 true（缺省 false）",
            },
        },
        "required": ["path"],
    },
)
async def notes_delete(path: str, recursive: bool = False) -> str:
    return await _invoke("delete", path, recursive)


@registry_unit.tool(
    "notes_restore",
    "把回收站里该路径最新的一份笔记恢复回来。参数：path（必填，原相对路径）。"
    "目标已存在时会拒绝（先移动或删除它）。",
    {
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "原相对路径"},
        },
        "required": ["path"],
    },
)
async def notes_restore(path: str) -> str:
    return await _invoke("restore", path)


@registry_unit.tool(
    "notes_trash_list",
    "查看笔记回收站（只读）：列出所有删除记录与覆盖快照的原路径、类型"
    "（delete = 删除记录，prewrite = 覆盖前快照）、删除时间、剩余保留天数/到期时间"
    "与大小，按删除时间从新到旧排列；记录较多时只显示前一部分并提示总数。"
    "回收站里的笔记可用 notes_restore 按原路径恢复，保留 30 天。",
    {"type": "object", "properties": {}},
)
async def notes_trash_list() -> str:
    return await _invoke("trash_list_text")


@registry_unit.tool(
    "notes_trash_empty",
    "永久清空你的笔记回收站（不可恢复），并顺带清理笔记临时区的过期残留。"
    "参数：confirm（必须是布尔值 true 才会执行；缺省、false 或其他值都不会删除"
    "任何内容）。清空会真正删除回收站里的所有记录与覆盖快照，之后 notes_restore "
    "无法找回。",
    {
        "type": "object",
        "properties": {
            "confirm": {
                "type": "boolean",
                "description": "必须为布尔 true 才会清空（缺省 false，不删除任何内容）",
            },
        },
    },
)
async def notes_trash_empty(confirm: bool = False) -> str:
    return await _invoke("trash_empty", confirm)


__all__ = ["NOTES_TOOL_NAMES", "NOTES_READ_TOOL_NAMES", "bind"]
