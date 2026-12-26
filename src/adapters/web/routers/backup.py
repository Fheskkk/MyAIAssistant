"""adapters/web/routers/backup.py ——服务端备份设置、运行、历史、校验与恢复路由。

全部端点走统一 Bearer 鉴权；服务未注入时声明式返回 503 backup_unavailable。
阻塞操作在线程池执行；手动备份与恢复接口返回 202，结果以轮询状态为准。
"""

from __future__ import annotations

import asyncio

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from loguru import logger

from src.adapters.web.errors import ERROR_SPECS, error_response


def _admin(web):
    return getattr(web, "backup_admin", None)


def _failure(exc: Exception) -> JSONResponse:
    code = getattr(exc, "code", None)
    if code not in ERROR_SPECS:
        logger.warning("备份接口未登记错误（按 backup_failed）：{!r}", exc)
        code = "backup_failed"
    detail = getattr(exc, "detail", None) or ""
    stderr = getattr(exc, "stderr", "")
    if stderr:
        logger.warning("备份 Git 错误详情 [{}]：{}", code, stderr)
    extra = getattr(exc, "extra", None) or None
    return error_response(code, detail or None, extra=extra)


def _limit(value: str | None, default: int = 30, maximum: int = 100) -> int | None:
    if value is None:
        return default
    if not isinstance(value, str) or not value.isdigit():
        return None
    return min(int(value), maximum)


def register(app: FastAPI, web: "WebAdapter") -> None:
    @app.get("/backup")
    async def backup_view() -> JSONResponse:
        """GET /backup：备份设置、类别、能力、仓库/调度/运行/恢复状态。"""
        admin = _admin(web)
        if admin is None:
            return error_response("backup_unavailable")
        try:
            return JSONResponse(await asyncio.to_thread(admin.get_view))
        except Exception as exc:  # noqa: BLE001
            return _failure(exc)

    @app.get("/backup/status")
    async def backup_status() -> JSONResponse:
        """GET /backup/status：轻量状态（运行阶段、上次结果、下次运行、恢复状态）。"""
        admin = _admin(web)
        if admin is None:
            return error_response("backup_unavailable")
        try:
            return JSONResponse(await asyncio.to_thread(admin.get_status))
        except Exception as exc:  # noqa: BLE001
            return _failure(exc)

    @app.post("/backup/check")
    async def backup_check(payload: dict) -> JSONResponse:
        """POST /backup/check：检查备份目录路径与读写权限（短暂试写临时文件并立即删除）。"""
        admin = _admin(web)
        if admin is None:
            return error_response("backup_unavailable")
        if not isinstance(payload, dict) or "repository_dir" not in payload:
            return error_response("invalid_parameter", "需要 repository_dir",
                                  extra={"field": "repository_dir"})
        try:
            result = await asyncio.to_thread(admin.preview_path, payload.get("repository_dir"))
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001
            return _failure(exc)

    @app.put("/backup/settings")
    async def backup_settings(payload: dict) -> JSONResponse:
        """PUT /backup/settings：保存设置并按需初始化备份仓库。"""
        admin = _admin(web)
        if admin is None:
            return error_response("backup_unavailable")
        try:
            result = await asyncio.to_thread(admin.save_settings, payload)
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001
            return _failure(exc)

    @app.post("/backup/run")
    async def backup_run() -> JSONResponse:
        """POST /backup/run：手动立即备份（202；结果轮询 /backup/status）。"""
        admin = _admin(web)
        if admin is None:
            return error_response("backup_unavailable")
        try:
            result = await asyncio.to_thread(admin.start_backup, "manual")
            return JSONResponse(result, status_code=202)
        except Exception as exc:  # noqa: BLE001
            return _failure(exc)

    @app.post("/backup/verify")
    async def backup_verify() -> JSONResponse:
        """POST /backup/verify：校验仓库完整性与最新备份包。"""
        admin = _admin(web)
        if admin is None:
            return error_response("backup_unavailable")
        try:
            result = await asyncio.to_thread(admin.verify_latest)
            return JSONResponse(result)
        except Exception as exc:  # noqa: BLE001
            return _failure(exc)

    @app.get("/backup/history")
    async def backup_history(limit: str | None = None) -> JSONResponse:
        """GET /backup/history?limit=N：运行记录与快照列表（缺省 30，上限 100）。"""
        admin = _admin(web)
        if admin is None:
            return error_response("backup_unavailable")
        n = _limit(limit)
        if n is None:
            return error_response("invalid_parameter", "limit 必须为非负整数",
                                  extra={"field": "limit"})
        try:
            return JSONResponse(await asyncio.to_thread(admin.history, n))
        except Exception as exc:  # noqa: BLE001
            return _failure(exc)

    @app.post("/backup/restore")
    async def backup_restore(payload: dict) -> JSONResponse:
        """POST /backup/restore：请求恢复到指定快照（需 confirm=true；202）。"""
        admin = _admin(web)
        if admin is None:
            return error_response("backup_unavailable")
        if not isinstance(payload, dict):
            return error_response("invalid_parameter", "请求体必须是 JSON 对象")
        snapshot = payload.get("snapshot")
        if not isinstance(snapshot, str) or not snapshot.strip():
            return error_response("invalid_parameter", "需要 snapshot",
                                  extra={"field": "snapshot"})
        confirm = payload.get("confirm") is True
        if not confirm:
            return error_response("backup_confirm_required", "恢复会替换现有数据，需要显式确认")
        try:
            result = await asyncio.to_thread(admin.start_restore, snapshot.strip(), True)
            return JSONResponse(result, status_code=202)
        except Exception as exc:  # noqa: BLE001
            return _failure(exc)

    @app.get("/backup/restore/status")
    async def backup_restore_status() -> JSONResponse:
        """GET /backup/restore/status：当前或最近一次恢复状态（重启后仍可查）。"""
        admin = _admin(web)
        if admin is None:
            return error_response("backup_unavailable")
        try:
            return JSONResponse(await asyncio.to_thread(admin.restore_status))
        except Exception as exc:  # noqa: BLE001
            return _failure(exc)