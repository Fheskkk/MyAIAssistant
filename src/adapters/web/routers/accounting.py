"""adapters/web/routers/accounting.py ——web 感官的账本路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

账本事实层是本地 SQLite（AccountingService 注入），本模块只做请求/响应映射与错误码翻译。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

import asyncio

from loguru import logger

from fastapi import FastAPI, File, UploadFile
from fastapi.responses import JSONResponse, Response

from src.adapters.web import _MAX_UPLOAD_BYTES
from src.adapters.web.errors import error_response


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册内置账本。"""
    # ------------------------------------------- /accounting 内置账本
    accounting = web._accounting_service
    if accounting is not None:
        from src.accounting import AccountingError, AccountingNotFound

        def _accounting_error(exc: Exception) -> JSONResponse:
            """账本异常 → 统一错误信封（404 不存在 / 400 参数 / 503 内部）。"""
            if isinstance(exc, AccountingNotFound):
                return error_response("not_found", str(exc))
            if isinstance(exc, AccountingError):
                return error_response("invalid_parameter", str(exc))
            logger.warning("账本服务内部错误：{}", exc.__class__.__name__)
            return error_response("unavailable", "账本服务暂时不可用")

        @app.get("/accounting/categories")
        async def accounting_categories(type: str | None = None,
                                         include_deleted: bool = False,
                                         include_counts: bool = False) -> JSONResponse:
            try:
                items = await asyncio.to_thread(
                    accounting.list_categories, rtype=type,
                    include_deleted=include_deleted,
                    include_counts=include_counts)
            except Exception as exc:  # noqa: BLE001
                return _accounting_error(exc)
            return JSONResponse({"items": items, "count": len(items)})

        @app.post("/accounting/categories")
        async def accounting_category_create(payload: dict) -> JSONResponse:
            try:
                item = await asyncio.to_thread(accounting.create_category, payload or {})
            except Exception as exc:  # noqa: BLE001
                return _accounting_error(exc)
            return JSONResponse(item, status_code=201)

        @app.put("/accounting/categories/{category_id}")
        async def accounting_category_update(category_id: str, payload: dict) -> JSONResponse:
            try:
                item = await asyncio.to_thread(
                    accounting.update_category, category_id, payload or {})
            except Exception as exc:  # noqa: BLE001
                return _accounting_error(exc)
            return JSONResponse(item)

        @app.delete("/accounting/categories/{category_id}")
        async def accounting_category_delete(category_id: str) -> JSONResponse:
            try:
                await asyncio.to_thread(accounting.delete_category, category_id)
            except Exception as exc:  # noqa: BLE001
                return _accounting_error(exc)
            return JSONResponse({"deleted": category_id, "status": "ok"})

        @app.post("/accounting/categories/{category_id}/move")
        async def accounting_category_move(category_id: str,
                                           payload: dict) -> JSONResponse:
            direction = (payload or {}).get("direction")
            try:
                item = await asyncio.to_thread(
                    accounting.move_category, category_id, direction)
            except Exception as exc:  # noqa: BLE001
                return _accounting_error(exc)
            return JSONResponse(item)

        @app.get("/accounting/meta")
        async def accounting_meta() -> JSONResponse:
            """账本元信息（分类、账户等）——安卓端账本页在用（保留为客户端接口）。"""
            try:
                result = await asyncio.to_thread(accounting.meta)
            except Exception as exc:  # noqa: BLE001
                return _accounting_error(exc)
            return JSONResponse(result)

        @app.get("/accounting/template")
        async def accounting_template(format: str = "csv") -> Response:
            fmt = str(format or "csv").lower()
            if fmt not in ("csv", "xlsx"):
                return error_response(
                    "invalid_parameter", "format 必须是 csv 或 xlsx")
            if fmt == "xlsx":
                from src.accounting.xlsx import write_xlsx_template
                content = await asyncio.to_thread(write_xlsx_template)
                return Response(
                    content=content,
                    media_type="application/vnd.openxmlformats-officedocument."
                               "spreadsheetml.sheet",
                    headers={"Content-Disposition":
                             'attachment; filename="accounting-template.xlsx"'},
                )
            text = ("﻿日期,类型,一级分类,二级分类,金额(元),备注\n"
                    "2026-12-05,支出,饮食,餐饮,25.80,午饭\n")
            return Response(
                content=text.encode("utf-8"), media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition":
                         'attachment; filename="accounting-template.csv"'},
            )

        @app.get("/accounting/transactions")
        async def accounting_transactions(
            start: str, end: str, type: str | None = None,
            keyword: str | None = None, category_ids: str | None = None,
            page: int = 1, page_size: int = 50,
        ) -> JSONResponse:
            try:
                ids = category_ids.split(",") if category_ids else None
                result = await asyncio.to_thread(
                    accounting.list_transactions, start, end, rtype=type,
                    keyword=keyword, category_ids=ids, page=page, page_size=page_size)
            except Exception as exc:  # noqa: BLE001
                return _accounting_error(exc)
            return JSONResponse(result)

        @app.post("/accounting/transactions")
        async def accounting_transaction_create(payload: dict) -> JSONResponse:
            try:
                item = await asyncio.to_thread(accounting.create_transaction, payload or {})
            except Exception as exc:  # noqa: BLE001
                return _accounting_error(exc)
            return JSONResponse(item, status_code=201)

        @app.get("/accounting/transactions/{txn_id}")
        async def accounting_transaction_read(txn_id: str) -> JSONResponse:
            try:
                item = await asyncio.to_thread(accounting.get_transaction, txn_id)
            except Exception as exc:  # noqa: BLE001
                return _accounting_error(exc)
            return JSONResponse(item)

        @app.put("/accounting/transactions/{txn_id}")
        async def accounting_transaction_update(txn_id: str, payload: dict) -> JSONResponse:
            try:
                item = await asyncio.to_thread(
                    accounting.update_transaction, txn_id, payload or {})
            except Exception as exc:  # noqa: BLE001
                return _accounting_error(exc)
            return JSONResponse(item)

        @app.delete("/accounting/transactions/{txn_id}")
        async def accounting_transaction_delete(txn_id: str) -> JSONResponse:
            try:
                deleted = await asyncio.to_thread(accounting.delete_transaction, txn_id)
            except Exception as exc:  # noqa: BLE001
                return _accounting_error(exc)
            if not deleted:
                return error_response("not_found", "账目不存在或已删除")
            return JSONResponse({"deleted": True, "id": txn_id, "status": "ok"})

        @app.get("/accounting/stats")
        async def accounting_stats(
            start: str, end: str, type: str | None = None,
            keyword: str | None = None, category_ids: str | None = None,
        ) -> JSONResponse:
            try:
                ids = category_ids.split(",") if category_ids else None
                result = await asyncio.to_thread(
                    accounting.stats, start, end, rtype=type,
                    keyword=keyword, category_ids=ids)
            except Exception as exc:  # noqa: BLE001
                return _accounting_error(exc)
            return JSONResponse(result)

        @app.post("/accounting/import")
        async def accounting_import(
            file: UploadFile | None = File(default=None),
        ) -> JSONResponse:
            if file is None:
                return error_response("missing_file", "multipart 缺 file 字段")
            content = await file.read(_MAX_UPLOAD_BYTES + 1)
            if len(content) > _MAX_UPLOAD_BYTES:
                return error_response(
                    "file_too_large", "文件超过上传上限 20MB")
            try:
                result = await asyncio.to_thread(
                    accounting.import_file, content, filename=str(file.filename or ""))
            except Exception as exc:  # noqa: BLE001
                return _accounting_error(exc)
            return JSONResponse(result, status_code=201)

        @app.get("/accounting/export")
        async def accounting_export(start: str, end: str) -> Response:
            try:
                text = await asyncio.to_thread(accounting.export_csv, start, end)
            except Exception as exc:  # noqa: BLE001
                return _accounting_error(exc)
            filename = f"accounting-{start}-{end}.csv"
            return Response(
                content=text.encode("utf-8"), media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )
