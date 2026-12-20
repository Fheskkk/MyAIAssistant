"""adapters/web/routers/companion.py ——web 感官的形象与头像路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

形象配置、资源清单与头像管理；注册表/配置由 main 装配注入，配置缺席 = 503 声明式缺席。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

import asyncio
import mimetypes
from pathlib import Path

from loguru import logger

from fastapi import FastAPI, File, UploadFile
from fastapi.responses import JSONResponse, Response


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册形象配置、资源清单与头像管理。"""
    # ------------------------------------- /companion/config 形象配置

    @app.get("/companion/config")
    async def companion_config() -> JSONResponse:
        """GET /companion/config：形象配置 descriptor 下发。

        enabled 且 active_skin 指向有效的目录形象 → 200，body = SkinProfile
        descriptor JSON（全键 + model_url=/companion/avatars/<id>/files/
        受控文件路由）；否则（companion 关闭/未选形象/形象目录不存在或无效/
        装配缺席）→ 503 {"error":"companion_disabled"} 声明式缺席（/audio
        503 同型——404 静默缺席不合口径）。装配期装载注入，出厂关闭 =
        零接线零开销。

         扩键（端点装配层键位——皮 descriptor 之外
        的系统级可选键）：ai_name = _resolve_ai_name 查询期命中才出现（不伪造
        空串；缺席 = 前端回退链下一级——皮 display_name / brand / 中性名）。
        查询期直读零缓存（名称记录 state/identity_names.json 改写后下一次 GET
        即反映）；503 缺席面零 ai_name。
        """
        descriptor = web._companion_descriptor()
        if descriptor is None:
            return JSONResponse(
                {"error": "companion_disabled"}, status_code=503
            )
        ai_name = web._resolve_ai_name()
        if ai_name:
            descriptor["ai_name"] = ai_name  # 命中才落键（扩不删、零伪造）
        return JSONResponse(descriptor)

    # ------------------------------- 通用资源清单（客户端持久缓存）

    @app.get("/companion/resources/manifest")
    async def companion_resource_manifest() -> JSONResponse:
        """当前后端全部形象/公共静态资源的内容寻址清单（Token 保护）。"""
        from src.companion.resource_manifest import build_resource_manifest
        from src.storage.server_identity import get_or_create_server_id

        root = web._events_root()
        if root is None:
            return JSONResponse({"error": "identity_unavailable"}, status_code=503)
        try:
            server_id = await asyncio.to_thread(get_or_create_server_id, root)
            if web._brand_store is not None:
                # 先确保 brand.json/初始头像在场，清单才能把它们纳入缓存。
                await asyncio.to_thread(
                    web._brand_store.ensure, web._brand_defaults(),
                )
            static_root = Path(web._static_dir).resolve() if web._static_dir else None
            payload = await asyncio.to_thread(
                build_resource_manifest,
                avatar_store=web._avatar_store,
                static_root=static_root,
                brand_store=web._brand_store,
                server_id=server_id,
            )
        except Exception as exc:  # noqa: BLE001 — 清单失败由客户端回退原加载链
            logger.warning("资源清单生成失败：{!r}", exc)
            return JSONResponse({"error": "resource_manifest_unavailable"}, status_code=503)
        return JSONResponse(payload)

    # ------------------------------- /companion/default-avatar 初始形象下载

    def _default_avatar_service():
        return getattr(web, "default_avatar_service", None)

    def _default_avatar_unavailable() -> JSONResponse:
        return JSONResponse(
            {"error": "default_avatar_unavailable"}, status_code=503
        )

    @app.get("/companion/default-avatar/status")
    async def companion_default_avatar_status() -> JSONResponse:
        """GET /companion/default-avatar/status：初始形象下载状态。

        body = {status: idle|downloading|ready|failed|skipped, avatar_id,
        display_name, configured, enabled, progress{downloaded_bytes,
        total_bytes, percent}, attempts, max_attempts, next_retry_at,
        retry_exhausted, error{code,message}, reason, skipped,
        auto_activated, ...}。服务未装配 → 503 声明式缺席；只读，不触下载。
        """
        service = _default_avatar_service()
        if service is None:
            return _default_avatar_unavailable()
        try:
            return JSONResponse(service.snapshot())
        except Exception as exc:  # noqa: BLE001 — 只读面故障声明式缺席
            logger.warning("默认形象状态读取失败：{!r}", exc)
            return _default_avatar_unavailable()

    @app.post("/companion/default-avatar/ensure")
    async def companion_default_avatar_ensure() -> JSONResponse:
        """POST /companion/default-avatar/ensure：确保开始（幂等）。

        重复调用不重复下载；已在下载/已就绪/已跳过/重试耗尽均返回当前状态。
        配置关闭或字段不完整 → 200 当前状态（configured=false + reason）；
        服务未装配 → 503。客户端不能传下载地址。
        """
        service = _default_avatar_service()
        if service is None:
            return _default_avatar_unavailable()
        try:
            return JSONResponse(await service.ensure())
        except Exception as exc:  # noqa: BLE001 — 开始失败只进状态机/日志
            logger.warning("默认形象 ensure 失败：{!r}", exc)
            return JSONResponse(
                {"error": "default_avatar_unavailable"}, status_code=503
            )

    @app.post("/companion/default-avatar/skip")
    async def companion_default_avatar_skip() -> JSONResponse:
        """POST /companion/default-avatar/skip：跳过并持久生效（幂等）。

        取消在飞下载；之后 ensure 不再自动开始。已就绪 → 原样返回 ready。
        """
        service = _default_avatar_service()
        if service is None:
            return _default_avatar_unavailable()
        try:
            return JSONResponse(await service.skip())
        except Exception as exc:  # noqa: BLE001 — 状态写盘失败仍返回当前内存态
            logger.warning("默认形象 skip 失败：{!r}", exc)
            return JSONResponse(
                {"error": "default_avatar_unavailable"}, status_code=503
            )

    @app.post("/companion/default-avatar/retry")
    async def companion_default_avatar_retry() -> JSONResponse:
        """POST /companion/default-avatar/retry：手动重试/清除跳过。

        仅在下载源配置完整时可用（否则 409 default_avatar_unconfigured）；
        会清空尝试计数与跳过标记后立即开始。已就绪/下载中 → 幂等返回。
        """
        from src.companion.default_avatar import DefaultAvatarUnconfigured

        service = _default_avatar_service()
        if service is None:
            return _default_avatar_unavailable()
        try:
            return JSONResponse(await service.retry())
        except DefaultAvatarUnconfigured as exc:
            return JSONResponse(
                {"error": "default_avatar_unconfigured", "detail": str(exc)},
                status_code=409,
            )
        except Exception as exc:  # noqa: BLE001 — 下载启动失败只进状态机/日志
            logger.warning("默认形象 retry 失败：{!r}", exc)
            return JSONResponse(
                {"error": "default_avatar_unavailable"}, status_code=503
            )

    # ------------------------------- /companion/avatars 目录形象管理

    def _avatar_error(exc: Exception) -> JSONResponse:
        """AvatarStore/AvatarImport 异常 → HTTP 状态（400 坏 manifest / 坏 ZIP /
        限额；404 未知；409 重复/当前形象删除/切换失败；503 其余）。"""
        from src.companion.avatar_import import (
            AvatarArchiveError,
            AvatarDuplicateError,
            AvatarImportError,
            AvatarInUseError,
            AvatarLimitError,
        )
        from src.companion.avatar_store import (
            AvatarManifestError,
            AvatarNotFoundError,
            AvatarSwitchError,
        )

        if isinstance(exc, AvatarDuplicateError):
            return JSONResponse(
                {"error": "avatar_exists"}, status_code=409
            )
        if isinstance(exc, AvatarInUseError):
            return JSONResponse(
                {"error": "avatar_in_use", "detail": str(exc)},
                status_code=409,
            )
        if isinstance(exc, AvatarArchiveError):
            return JSONResponse(
                {"error": "invalid_avatar_archive", "detail": str(exc)},
                status_code=400,
            )
        if isinstance(exc, AvatarLimitError):
            return JSONResponse(
                {"error": "invalid_avatar_archive", "detail": str(exc)},
                status_code=400,
            )
        if isinstance(exc, AvatarManifestError):
            return JSONResponse(
                {"error": "invalid_avatar_manifest", "detail": str(exc)},
                status_code=400,
            )
        if isinstance(exc, AvatarNotFoundError):
            return JSONResponse(
                {"error": "avatar_not_found"}, status_code=404
            )
        if isinstance(exc, AvatarSwitchError):
            logger.warning("形象切换失败（旧形象保持）：{!r}", exc)
            return JSONResponse(
                {"error": "avatar_switch_failed"}, status_code=409
            )
        if isinstance(exc, AvatarImportError):
            return JSONResponse(
                {"error": "invalid_avatar_archive", "detail": str(exc)},
                status_code=400,
            )
        logger.warning("形象管理面异常：{!r}", exc)
        return JSONResponse(
            {"error": "avatar_unavailable"}, status_code=503
        )

    def _avatar_summary(entry, active_id: str) -> dict:
        return {
            "id": entry.id,
            "display_name": entry.profile.display_name,
            "model_entry": entry.profile.model_entry,
            "model_url": web._avatar_store.model_url(entry),
            "active": entry.id == active_id,
        }

    @app.get("/companion/avatars")
    async def companion_avatars() -> JSONResponse:
        """GET /companion/avatars：当前后端目录注册表列表（只读）。

        body = {active_avatar_id, avatars:[{id, display_name,
        model_entry, model_url, active}]}；坏目录忽略只记日志。
        """
        store = web._avatar_store
        if store is None:
            return JSONResponse(
                {"error": "companion_avatars_disabled"}, status_code=503
            )
        try:
            entries = await asyncio.to_thread(store.scan)
            active_id = await asyncio.to_thread(store.active_id)
        except Exception as exc:  # noqa: BLE001 — 只读面故障声明式缺席
            logger.warning("avatar 列表扫描失败：{!r}", exc)
            return JSONResponse(
                {"error": "avatar_unavailable"}, status_code=503
            )
        service = _default_avatar_service()
        default_id = ""
        if service is not None and service.config is not None:
            default_id = service.config.avatar_id
        return JSONResponse(
            {
                "active_avatar_id": active_id,
                "default_avatar_id": default_id,
                "avatars": [_avatar_summary(entry, active_id) for entry in entries],
            }
        )

    @app.get("/companion/avatars/{avatar_id}")
    async def companion_avatar_descriptor(avatar_id: str) -> JSONResponse:
        """GET /companion/avatars/{id}：预览 descriptor（与 /companion/config
        同形的全键 + 受控 model_url）。坏 manifest → 400；未知 → 404。"""
        store = web._avatar_store
        if store is None:
            return JSONResponse(
                {"error": "companion_avatars_disabled"}, status_code=503
            )
        try:
            descriptor = await asyncio.to_thread(store.descriptor, avatar_id)
        except Exception as exc:  # noqa: BLE001 — 具名映射见 _avatar_error
            return _avatar_error(exc)
        return JSONResponse(descriptor)

    @app.post("/companion/avatars/{avatar_id}/activate")
    async def companion_avatar_activate(avatar_id: str) -> JSONResponse:
        """POST /companion/avatars/{id}/activate：校验完整目录后原子写
        active_skin；失败不改变旧配置/旧形象。成功同步返回新 descriptor，
        前端无需重启即可重载运行时。"""
        store = web._avatar_store
        if store is None:
            return JSONResponse(
                {"error": "companion_avatars_disabled"}, status_code=503
            )
        try:
            await asyncio.to_thread(store.set_active, avatar_id)
            descriptor = await asyncio.to_thread(store.descriptor, avatar_id)
        except Exception as exc:  # noqa: BLE001 — 具名映射见 _avatar_error
            return _avatar_error(exc)
        # 当前进程即时生效：更新注入配置（缺席则按本机覆盖层重载一次）
        if isinstance(web._companion_cfg, dict):
            web._companion_cfg["active_skin"] = avatar_id
        else:
            web._apply_companion(web._load_companion_config())
        return JSONResponse(
            {"active_avatar_id": avatar_id, "descriptor": descriptor}
        )

    @app.post("/companion/avatars/import")
    async def companion_avatar_import(
        file: UploadFile | None = File(default=None),
    ) -> JSONResponse:
        """POST /companion/avatars/import：multipart ZIP → 安全发布新形象。

        校验 ZIP 结构/路径/限额 → 临时目录 → AvatarStore manifest 规则 →
        原子发布 ``avatars/<id>``；失败/中断不留扫描可见半成品。
        导入不切换当前形象（active_avatar_id 原样返回）。
        """
        store = web._avatar_store
        if store is None:
            return JSONResponse(
                {"error": "companion_avatars_disabled"}, status_code=503
            )
        if file is None:
            return JSONResponse(
                {"error": "multipart 缺 file 字段（ZIP 形象包必填）"},
                status_code=400,
            )
        filename = str(file.filename or "")
        if filename and not filename.lower().endswith(".zip"):
            return JSONResponse(
                {"error": "只接受 .zip 形象包"}, status_code=400
            )
        content = await file.read()
        from src.companion import avatar_import as _avatar_import

        try:
            entry = await asyncio.to_thread(
                _avatar_import.import_avatar_zip, store, content
            )
            active_id = await asyncio.to_thread(store.active_id)
        except Exception as exc:  # noqa: BLE001 — 具名映射见 _avatar_error
            return _avatar_error(exc)
        return JSONResponse(
            {
                "avatar": _avatar_summary(entry, active_id),
                "active_avatar_id": active_id,
            },
            status_code=201,
        )

    @app.get("/companion/avatars/{avatar_id}/export")
    async def companion_avatar_export(avatar_id: str) -> Response:
        """GET /companion/avatars/{id}/export：完整形象目录 → ZIP 附件。

        确定性顺序、跳过隐藏文件/符号链接；导出 ZIP 经导入端可原样复用
        （跨后端只走显式导出→导入，无自动上传/合并）。
        """
        store = web._avatar_store
        if store is None:
            return JSONResponse(
                {"error": "companion_avatars_disabled"}, status_code=503
            )
        from src.companion import avatar_import as _avatar_import

        try:
            filename, data = await asyncio.to_thread(
                _avatar_import.export_avatar_zip, store, avatar_id
            )
        except Exception as exc:  # noqa: BLE001 — 具名映射见 _avatar_error
            return _avatar_error(exc)
        return Response(
            content=data,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"'
            },
        )

    @app.delete("/companion/avatars/{avatar_id}")
    async def companion_avatar_delete(avatar_id: str) -> JSONResponse:
        """DELETE /companion/avatars/{id}：删除非活动形象目录。

        当前活动形象 → 409 avatar_in_use（不自动切换、不改状态、不删文件）；
        未知 → 404；删除先原子改名到隐藏暂存名再清理。
        内置默认形象删除成功后写 removed_by_user tombstone，重启不自动重下。
        """
        store = web._avatar_store
        if store is None:
            return JSONResponse(
                {"error": "companion_avatars_disabled"}, status_code=503
            )
        from src.companion import avatar_import as _avatar_import

        service = _default_avatar_service()
        default_id = (
            service.config.avatar_id
            if service is not None and service.config is not None
            else ""
        )
        is_default = bool(default_id) and avatar_id == default_id
        try:
            await asyncio.to_thread(_avatar_import.delete_avatar, store, avatar_id)
            active_id = await asyncio.to_thread(store.active_id)
        except Exception as exc:  # noqa: BLE001 — 具名映射见 _avatar_error
            return _avatar_error(exc)
        if is_default and service is not None:
            try:
                await service.mark_deleted(avatar_id)
            except Exception as exc:  # noqa: BLE001 — 删除已成功，墓碑失败只记日志
                logger.warning("默认形象删除墓碑写入失败：{!r}", exc)
        return JSONResponse(
            {
                "deleted": avatar_id,
                "active_avatar_id": active_id,
                "removed_by_user": is_default,
            }
        )

    @app.post("/companion/avatars/deactivate")
    async def companion_avatar_deactivate() -> JSONResponse:
        """POST /companion/avatars/deactivate：关闭虚拟形象（清空 active_skin）。

        只改 active_skin，不删目录；聊天/语音不受影响。关闭后原活动形象可删除。
        """
        store = web._avatar_store
        if store is None:
            return JSONResponse(
                {"error": "companion_avatars_disabled"}, status_code=503
            )
        try:
            await asyncio.to_thread(store.clear_active)
        except Exception as exc:  # noqa: BLE001 — 具名映射见 _avatar_error
            return _avatar_error(exc)
        if isinstance(web._companion_cfg, dict):
            web._companion_cfg["active_skin"] = ""
        else:
            web._apply_companion(web._load_companion_config())
        return JSONResponse({"active_avatar_id": ""})

    @app.get("/companion/avatars/{avatar_id}/files/{file_path:path}")
    async def companion_avatar_file(avatar_id: str, file_path: str) -> Response:
        """GET /companion/avatars/{id}/files/{path}：受控静态文件面。

        只投递形象目录内真实存在的文件（../、绝对路径、协议 URL 一律
        404）；不读取任意路径。
        """
        store = web._avatar_store
        if store is None:
            return JSONResponse(
                {"error": "companion_avatars_disabled"}, status_code=503
            )
        try:
            target = await asyncio.to_thread(
                store.resolve_file, avatar_id, file_path
            )
            data = await asyncio.to_thread(target.read_bytes)
        except Exception:  # noqa: BLE001 — 未知/穿越/缺失统一 404 不泄露路径
            return JSONResponse({"error": "avatar_file_not_found"}, status_code=404)
        media_type = (
            mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        )
        return Response(
            content=data,
            media_type=media_type,
            headers={"Cache-Control": "private, max-age=3600"},
        )
