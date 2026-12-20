"""adapters/web/routers/diary.py ——web 感官的日记路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

日记是内置知识库，条目由日记页管理，资料面只读。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

import asyncio

from loguru import logger

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import JSONResponse

from src.adapters.web import _MAX_UPLOAD_BYTES
from src.adapters.web.errors import error_response


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册内置日记知识库。"""
    # ------------------------------------------------- /diary 内置日记知识库

    diary = web._diary_service
    if diary is not None:
        from src.diary.service import DiaryError

        def _diary_error(exc: Exception) -> JSONResponse:
            """日记异常 → 统一错误信封（400 业务参数 / 503 其余）。"""
            if isinstance(exc, DiaryError):
                return error_response("invalid_parameter", str(exc))
            return error_response("unavailable", str(exc).strip() or None)

        @app.get("/diary")
        async def diary_list() -> JSONResponse:
            try:
                items = await asyncio.to_thread(diary.list_all)
            except Exception as exc:  # noqa: BLE001
                logger.warning("日记列表读取失败：{}", exc.__class__.__name__)
                return error_response(
                    "unavailable", f"日记读取失败：{exc.__class__.__name__}")
            return JSONResponse({"entries": items, "count": len(items)})

        @app.get("/diary/calendar")
        async def diary_calendar(start: str, end: str) -> JSONResponse:
            try:
                result = await asyncio.to_thread(diary.calendar, start, end)
            except Exception as exc:  # noqa: BLE001
                return _diary_error(exc)
            return JSONResponse(result)

        @app.get("/diary/{day}")
        async def diary_read(day: str) -> JSONResponse:
            try:
                result = await asyncio.to_thread(diary.read, day)
            except Exception as exc:  # noqa: BLE001
                return _diary_error(exc)
            return JSONResponse(result)

        @app.put("/diary/{day}")
        async def diary_save(day: str, payload: dict) -> JSONResponse:
            markdown = (payload or {}).get("markdown")
            if not isinstance(markdown, str):
                return error_response(
                    "invalid_parameter", "缺 markdown 字段（字符串正文）")
            try:
                result = await asyncio.to_thread(diary.save, day, markdown)
            except Exception as exc:  # noqa: BLE001
                return _diary_error(exc)
            return JSONResponse(result)

        @app.post("/diary/import")
        async def diary_import(
            file: UploadFile | None = File(default=None),
            date: str | None = Form(default=None),
        ) -> JSONResponse:
            if file is None:
                return error_response("missing_file", "multipart 缺 file 字段")
            content = await file.read(_MAX_UPLOAD_BYTES + 1)
            if len(content) > _MAX_UPLOAD_BYTES:
                return error_response(
                    "file_too_large", "文件超过上传上限 20MB")
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                return error_response(
                    "invalid_parameter", "导入文件必须是 UTF-8 文本（Markdown）")
            try:
                result = await asyncio.to_thread(
                    diary.import_entry, str(file.filename or ""), text, day=date or None)
            except Exception as exc:  # noqa: BLE001
                return _diary_error(exc)
            return JSONResponse(result, status_code=201)
