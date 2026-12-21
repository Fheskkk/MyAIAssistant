"""adapters/web/routers/notes.py ——AI 文档区（AI 的笔记）的只读接口注册面。

我是：两个只读 ``GET`` 的协议转换——``/notes/tree`` 与 ``/notes/file``；调用注入的
``NotesStore``（鸭子面：``tree()`` / ``read(path)``），把域错误映射成 ``notes_*``
稳定错误码与统一错误信封。我不是：笔记的写入面——**没有任何客户端写接口**，写只
发生在 AI 的 ``notes_*`` 工具调用里。

依赖注入：``WebAdapter(notes_service=...)``；缺席 = 两个端点不注册（老装配零影响）。
本模块由 ``WebAdapter._register_routes()`` 末尾追加调用（路由快照测试守护顺序）。
"""

from __future__ import annotations

import asyncio

from loguru import logger

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from src.adapters.web.errors import error_response
from src.notes.errors import (
    Conflict,
    InvalidPath,
    NotFound,
    NotesError,
    QuotaExceeded,
    UnsupportedType,
)


def _notes_error(exc: NotesError) -> JSONResponse:
    """笔记域错误 → 稳定错误码（只追加、不复用既有语义）。"""
    if isinstance(exc, UnsupportedType):  # 必须是 InvalidPath 之前（子类）
        return error_response("notes_unsupported_type", str(exc))
    if isinstance(exc, InvalidPath):
        return error_response("notes_invalid_path", str(exc))
    if isinstance(exc, NotFound):
        return error_response("notes_not_found", str(exc))
    if isinstance(exc, QuotaExceeded):
        return error_response("notes_too_large", str(exc))
    if isinstance(exc, Conflict):
        return error_response("conflict", str(exc))
    return error_response("notes_unavailable", str(exc) or None)


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册 AI 文档区只读端点（未注入 NotesStore = 不注册）。"""
    notes = getattr(web, "_notes_service", None)
    if notes is None:
        return

    @app.get("/notes/tree")
    async def notes_tree() -> JSONResponse:
        """AI 笔记的整棵目录树（只读，由 AI 维护）。"""
        try:
            body = await asyncio.to_thread(notes.tree)
        except NotesError as exc:
            return _notes_error(exc)
        except OSError as exc:  # noqa: BLE001 — 扫描意外失败不拖垮服务
            logger.warning("笔记树读取失败：{}", exc.__class__.__name__)
            return error_response("notes_unavailable")
        return JSONResponse(body)

    @app.get("/notes/file")
    async def notes_file(path: str = "") -> JSONResponse:
        """AI 笔记的单文件正文（只读；path 为相对笔记区的 .md 路径）。"""
        try:
            body = await asyncio.to_thread(notes.read, path)
        except NotesError as exc:
            return _notes_error(exc)
        except OSError as exc:  # noqa: BLE001
            logger.warning("笔记读取失败：{}", exc.__class__.__name__)
            return error_response("notes_unavailable")
        return JSONResponse(body)
