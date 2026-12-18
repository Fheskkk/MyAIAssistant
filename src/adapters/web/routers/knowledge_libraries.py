"""adapters/web/routers/knowledge_libraries.py ——知识库实体与图库路由（A9a）。

我是：协议转换层——解析请求、调用注入的 `LibraryService` / `GalleryService` /
知识文档面，把结果映射成 HTTP 形状。我不是：业务实现（保护位、软删除、最近
删除、索引重建都在知识域服务里；caption 与图片魔数嗅探在适配器的图片支路）。

契约见 docs/design/knowledge-gallery.md。既有 `/knowledge/files`、`/knowledge/libraries`
（列表）、`/files` 族仍注册在 routers/knowledge.py，**一个都不删**；本模块只追加
库级与图库端点。

服务缺席（未注入）= 端点族声明式 503，不注册假实现；路由集合恒定，
`tests/unit/test_web_route_snapshot.py` 逐条守护。
"""

from __future__ import annotations

import asyncio

from loguru import logger

from fastapi import BackgroundTasks, FastAPI, File, Form, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse

from src.adapters.web import _MAX_IMAGE_BYTES, _MAX_UPLOAD_BYTES
from src.common.library import DIARY_LIBRARY_ID
from src.common.media import UNSUPPORTED_MEDIA_MESSAGE, is_media_upload
from src.knowledge.catalog import LibraryError, LibraryService
from src.knowledge.documents import ReadOnlyLibraryError
from src.knowledge.gallery import GalleryError, GalleryService

_IMAGE_TYPES = ("image", "mixed")


def _error(exc) -> JSONResponse:
    """域错误 → HTTP 错误体（``error`` 是稳定码，``detail`` 可改）。"""
    body = {"error": exc.code, "detail": exc.detail}
    body.update(getattr(exc, "extra", {}) or {})
    return JSONResponse(body, status_code=exc.status)


def _libraries(web) -> LibraryService | None:
    return getattr(web, "_library_service", None)


def _gallery(web) -> GalleryService | None:
    return getattr(web, "_gallery_service", None)


def _absent(what: str) -> JSONResponse:
    return JSONResponse(
        {"error": "unavailable", "detail": f"{what}未装配（装配根未接线）"},
        status_code=503,
    )


async def _call(fn, *args, **kwargs):
    """域服务在读面/写面上都是同步的：统一进线程池，事件环不被 PG 阻塞。"""
    return await asyncio.to_thread(fn, *args, **kwargs)


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册 /knowledge/libraries/* 与图库端点（A9a）。"""

    # ---------------------------------------------------------------- 库 CRUD

    @app.post("/knowledge/libraries")
    async def library_create(payload: dict | None = None) -> JSONResponse:
        """POST /knowledge/libraries：建自建库（文本/图片/混合）。"""
        service = _libraries(web)
        if service is None:
            return _absent("知识库实体面")
        try:
            view = await _call(service.create_library, payload or {})
        except LibraryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001 — 未预期故障不伪装成功
            logger.warning("建库失败：{!r}", exc)
            return JSONResponse(
                {"error": "catalog_unavailable", "detail": "建库失败"}, status_code=503)
        return JSONResponse(view, status_code=201)

    @app.get("/knowledge/libraries/{library_id}")
    async def library_detail(library_id: str) -> JSONResponse:
        """GET /knowledge/libraries/{id}：库详情（含 embedding 与 index）。"""
        service = _libraries(web)
        if service is None:
            return _absent("知识库实体面")
        try:
            return JSONResponse(await _call(service.get_library, library_id))
        except LibraryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("库详情读取失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "catalog_unavailable", "detail": "库详情读取失败"},
                status_code=503)

    @app.patch("/knowledge/libraries/{library_id}")
    async def library_update(library_id: str, payload: dict | None = None) -> JSONResponse:
        """PATCH：改名/说明/类型（需空库）/AI 访问（委托授权面）。"""
        service = _libraries(web)
        if service is None:
            return _absent("知识库实体面")
        try:
            return JSONResponse(
                await _call(service.update_library, library_id, payload or {}))
        except LibraryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("库更新失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "catalog_unavailable", "detail": "库更新失败"}, status_code=503)

    @app.delete("/knowledge/libraries/{library_id}")
    async def library_delete(library_id: str, confirm: str | None = None) -> JSONResponse:
        """DELETE：软删除（`status='archived'`，文档与原件保留，可恢复）。"""
        service = _libraries(web)
        if service is None:
            return _absent("知识库实体面")
        try:
            return JSONResponse(
                await _call(service.delete_library, library_id, confirm=confirm))
        except LibraryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("库删除失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "catalog_unavailable", "detail": "库删除失败"}, status_code=503)

    @app.post("/knowledge/libraries/{library_id}/restore")
    async def library_restore(library_id: str) -> JSONResponse:
        """POST restore：把软删除的库恢复为 active（不自动恢复 AI 访问）。"""
        service = _libraries(web)
        if service is None:
            return _absent("知识库实体面")
        try:
            return JSONResponse(await _call(service.restore_library, library_id))
        except LibraryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("库恢复失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "catalog_unavailable", "detail": "库恢复失败"}, status_code=503)

    # ---------------------------------------------------------------- 索引

    @app.get("/knowledge/libraries/{library_id}/index")
    async def library_index_status(library_id: str) -> JSONResponse:
        service = _libraries(web)
        if service is None:
            return _absent("知识库实体面")
        try:
            row = await _call(service.require_library, library_id)
            status = await _call(service.index_status, str(row["library_id"]))
        except LibraryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("索引状态读取失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "catalog_unavailable", "detail": "索引状态读取失败"},
                status_code=503)
        return JSONResponse({"library_id": library_id, **status})

    @app.post("/knowledge/libraries/{library_id}/index/rebuild")
    async def library_index_rebuild(library_id: str, background: BackgroundTasks,
                                    payload: dict | None = None) -> JSONResponse:
        """POST rebuild：只重建该库（202 + 作业；后台线程执行，轮询作业端点）。"""
        service = _libraries(web)
        if service is None:
            return _absent("知识库实体面")
        job = None
        try:
            job = await _call(
                service.rebuild, library_id, str((payload or {}).get("mode") or "missing"))
        except LibraryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("索引重建登记失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "catalog_unavailable", "detail": "索引重建登记失败"},
                status_code=503)
        background.add_task(service.run_job, job)
        return JSONResponse({
            "job_id": job["job_id"],
            "state": "queued",
            "library_id": job["library_id"],
            "mode": job["mode"],
            "space_id": job["space_id"],
        }, status_code=202)

    @app.get("/knowledge/libraries/{library_id}/index/jobs/{job_id}")
    async def library_index_job(library_id: str, job_id: str) -> JSONResponse:
        service = _libraries(web)
        if service is None:
            return _absent("知识库实体面")
        try:
            return JSONResponse(await _call(service.job, library_id, job_id))
        except LibraryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("重建作业读取失败（{}）：{!r}", job_id, exc)
            return JSONResponse(
                {"error": "catalog_unavailable", "detail": "重建作业读取失败"},
                status_code=503)

    # ---------------------------------------------------------------- 按库文件

    @app.get("/knowledge/libraries/{library_id}/files")
    async def library_files_list(library_id: str, limit: int = 50,
                                 cursor: str | None = None, status: str | None = None,
                                 q: str | None = None) -> JSONResponse:
        """GET 按库资料分页（``?limit&cursor&status&q``）。"""
        service = _libraries(web)
        knowledge = web._knowledge_store
        if service is None or knowledge is None:
            return _absent("知识库实体面" if service is None else "知识资料面")
        try:
            row = await _call(service.require_library, library_id)
            key = str(row["library_id"])
            if key == DIARY_LIBRARY_ID:
                raise LibraryError(
                    "library_readonly", 403, "内置日记库的资料只在日记页查看")
            page = await _call(
                knowledge.page_documents, key, status=status, query=q,
                limit=limit, cursor=cursor)
        except LibraryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("按库资料列表读取失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "资料列表读取失败"}, status_code=503)
        return JSONResponse(page)

    @app.post("/knowledge/libraries/{library_id}/files")
    async def library_files_upload(library_id: str,
                                   file: UploadFile | None = File(default=None)
                                   ) -> JSONResponse:
        """POST 向某个文本/混合库上传资料（图库请走 /images 或 /items）。"""
        service = _libraries(web)
        knowledge = web._knowledge_store
        if service is None or knowledge is None:
            return _absent("知识库实体面" if service is None else "知识资料面")
        if file is None:
            return JSONResponse(
                {"error": "missing_file", "detail": "multipart 缺 file 字段"},
                status_code=400)
        content = await file.read(_MAX_UPLOAD_BYTES + 1)
        if len(content) > _MAX_UPLOAD_BYTES:
            return JSONResponse(
                {"error": "file_too_large", "detail": "文件超过上传上限 20MB"},
                status_code=413)
        filename = str(file.filename or "")
        try:
            row = await _call(service.require_library, library_id)
        except LibraryError as exc:
            return _error(exc)
        key = str(row["library_id"])
        denied = _media_response(filename, content)
        if denied is not None:
            return denied
        if str(row.get("type") or "text") not in ("text", "mixed"):
            return JSONResponse(
                {"error": "library_type_mismatch",
                 "detail": f"知识库 {key} 只接受图片条目（请用图库接口）"},
                status_code=400)
        try:
            result = await _call(
                knowledge.ingest, filename, content, file.content_type,
                library_id=key)
        except Exception as exc:  # noqa: BLE001 — 入库异常不伪造成功
            logger.warning("按库资料入库失败（{}）：{!r}", filename, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "资料入库失败"}, status_code=503)
        if result.get("status") != "ready":
            return JSONResponse(result, status_code=_ingest_status(result))
        return JSONResponse(result, status_code=200 if result.get("duplicate") else 201)

    @app.get("/knowledge/libraries/{library_id}/files/{doc_id}")
    async def library_file_detail(library_id: str, doc_id: str) -> JSONResponse:
        knowledge = web._knowledge_store
        service = _libraries(web)
        if knowledge is None or service is None:
            return _absent("知识资料面")
        try:
            detail = await _call(knowledge.get, doc_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("资料详情读取失败（{}）：{!r}", doc_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "资料详情读取失败"}, status_code=503)
        if detail is None:
            return JSONResponse(
                {"error": "document_not_found", "detail": f"资料不存在：{doc_id}"},
                status_code=404)
        if str(detail.get("library_id") or "") != str(library_id):
            return JSONResponse(
                {"error": "library_mismatch",
                 "detail": f"资料 {doc_id} 不属于知识库 {library_id}"},
                status_code=400)
        return JSONResponse(detail)

    @app.delete("/knowledge/libraries/{library_id}/files/{doc_id}")
    async def library_file_delete(library_id: str, doc_id: str) -> JSONResponse:
        knowledge = web._knowledge_store
        service = _libraries(web)
        if knowledge is None or service is None:
            return _absent("知识资料面")
        try:
            detail = await _call(knowledge.get, doc_id)
            if detail is None or str(detail.get("library_id") or "") != str(library_id):
                return JSONResponse(
                    {"error": "document_not_found", "detail": f"资料不存在：{doc_id}"},
                    status_code=404)
            running = await _call(service.index_status, library_id)
            if (running.get("job") or {}).get("state") in ("queued", "running"):
                return JSONResponse(
                    {"error": "document_indexing",
                     "detail": "该库正在重建索引，稍后再删"},
                    status_code=409)
            deleted = await _call(knowledge.delete, doc_id)
        except ReadOnlyLibraryError as exc:
            return JSONResponse(
                {"error": "library_readonly", "detail": str(exc)}, status_code=403)
        except Exception as exc:  # noqa: BLE001
            logger.warning("按库资料删除失败（{}）：{!r}", doc_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "资料删除失败"}, status_code=503)
        if not deleted:
            return JSONResponse(
                {"error": "document_not_found", "detail": f"资料不存在：{doc_id}"},
                status_code=404)
        return JSONResponse({"deleted": doc_id, "status": "ok"})

    # ---------------------------------------------------------------- 图库条目

    @app.get("/knowledge/libraries/{library_id}/items")
    async def library_items_list(library_id: str, album_id: str | None = None,
                                 tag: str | None = None, q: str | None = None,
                                 limit: int = 50, cursor: str | None = None
                                 ) -> JSONResponse:
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            page = await _call(
                gallery.list_items, library_id, album_id=album_id, tag=tag,
                query=q, limit=limit, cursor=cursor)
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库条目列表读取失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "图库条目读取失败"}, status_code=503)
        return JSONResponse(page)

    @app.post("/knowledge/libraries/{library_id}/items/batch")
    async def library_items_batch(library_id: str,
                                  payload: dict | None = None) -> JSONResponse:
        """POST batch：批量删除/恢复/加标签/去标签/改相册（逐条报告失败）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(gallery.batch, library_id, payload or {}))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库批量操作失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "批量操作失败"}, status_code=503)

    @app.post("/knowledge/libraries/{library_id}/items")
    async def library_item_reference(library_id: str,
                                     payload: dict | None = None) -> JSONResponse:
        """POST items：引用已有资产入图库（对话「收藏」，不复制字节）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        body = payload or {}
        asset_id = str(body.get("asset_id") or "").strip()
        if not asset_id:
            return JSONResponse(
                {"error": "invalid_asset", "detail": "asset_id 必填"}, status_code=400)
        store = getattr(web, "_asset_store", None)
        if store is None:
            return JSONResponse(
                {"error": "asset_store_missing", "detail": "资产存储未装配"},
                status_code=503)
        loaded = await _call(store.load, asset_id)
        if loaded is None:
            return JSONResponse(
                {"error": "asset_not_found", "detail": f"资产不存在：{asset_id}"},
                status_code=404)
        data, ext = loaded
        denied = _media_response(f"{asset_id}.{ext}", data)
        if denied is not None:
            return denied
        from src.storage.assets import sniff_image_ext

        sniffed = sniff_image_ext(data)
        caption, failure = await web.caption_for_gallery(data, sniffed)
        if failure is not None:
            return failure
        from src.adapters.web import _image_dimensions

        dims = _image_dimensions(data, sniffed)
        try:
            item = await _call(
                gallery.reference_asset, library_id, asset_id, data, ext, caption,
                title=body.get("title"), note=str(body.get("note") or ""),
                album_id=body.get("album_id"), tags=body.get("tags"),
                width=dims[0] if dims else None, height=dims[1] if dims else None)
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库收藏失败（{}）：{!r}", asset_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "图库收藏失败"}, status_code=503)
        return JSONResponse(item, status_code=201)

    @app.post("/knowledge/libraries/{library_id}/images")
    async def library_image_upload(library_id: str,
                                   file: UploadFile | None = File(default=None),
                                   title: str = Form(default=""),
                                   note: str = Form(default=""),
                                   album_id: str = Form(default=""),
                                   tags: str = Form(default="")) -> JSONResponse:
        """POST images：上传图片入图库（caption 当正文 → 切块 → 可检索）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        if file is None:
            return JSONResponse(
                {"error": "missing_file", "detail": "multipart 缺 file 字段"},
                status_code=400)
        content = await file.read(_MAX_IMAGE_BYTES + 1)
        if len(content) > _MAX_IMAGE_BYTES:
            return JSONResponse(
                {"error": "file_too_large", "detail": "图片超过上传上限 10MB"},
                status_code=413)
        filename = str(file.filename or "")
        denied = _media_response(filename, content)
        if denied is not None:
            return denied
        from src.storage.assets import sniff_image_ext

        sniffed = sniff_image_ext(content)
        caption, failure = await web.caption_for_gallery(content, sniffed)
        if failure is not None:
            return failure
        from src.adapters.web import _image_dimensions

        dims = _image_dimensions(content, sniffed)
        try:
            item = await _call(
                gallery.ingest_image, library_id, filename, content, sniffed or "png",
                caption, title=title or None, note=note,
                album_id=album_id or None, tags=tags,
                width=dims[0] if dims else None, height=dims[1] if dims else None)
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库图片入库失败（{}）：{!r}", filename, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "图片入库失败"}, status_code=503)
        return JSONResponse(item, status_code=201)

    @app.get("/knowledge/libraries/{library_id}/items/{doc_id}")
    async def library_item_detail(library_id: str, doc_id: str) -> JSONResponse:
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(gallery.get_item, library_id, doc_id))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库条目读取失败（{}）：{!r}", doc_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "图库条目读取失败"}, status_code=503)

    @app.patch("/knowledge/libraries/{library_id}/items/{doc_id}")
    async def library_item_update(library_id: str, doc_id: str,
                                  payload: dict | None = None) -> JSONResponse:
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(
                gallery.update_item, library_id, doc_id, payload or {}))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库条目更新失败（{}）：{!r}", doc_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "图库条目更新失败"}, status_code=503)

    @app.delete("/knowledge/libraries/{library_id}/items/{doc_id}")
    async def library_item_delete(library_id: str, doc_id: str) -> JSONResponse:
        """DELETE 条目：进「最近删除」（30 天，可恢复）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(gallery.delete_item, library_id, doc_id))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库条目删除失败（{}）：{!r}", doc_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "图库条目删除失败"}, status_code=503)

    @app.get("/knowledge/libraries/{library_id}/items/{doc_id}/thumbnail")
    async def library_item_thumbnail(library_id: str, doc_id: str):
        """缩略图：302 到 `/assets/{ast_id}`（A9a 不做服务端缩放）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            asset_id = await _call(gallery.thumbnail, library_id, doc_id)
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库缩略图解析失败（{}）：{!r}", doc_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "缩略图解析失败"}, status_code=503)
        if not asset_id:
            return JSONResponse(
                {"error": "item_not_found", "detail": "条目没有关联原件"}, status_code=404)
        return RedirectResponse(f"/assets/{asset_id}", status_code=302)

    @app.get("/knowledge/libraries/{library_id}/search")
    async def library_search(library_id: str, q: str | None = None,
                             limit: int = 20, album_id: str | None = None,
                             tag: str | None = None) -> JSONResponse:
        """GET search：图库文本检索（备注/标签/画面描述/标题，不做以图搜图）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(
                gallery.search, library_id, q or "", limit=limit,
                album_id=album_id, tag=tag))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库检索失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "检索失败"}, status_code=503)

    @app.get("/knowledge/libraries/{library_id}/storage")
    async def library_storage(library_id: str) -> JSONResponse:
        """GET storage：存储占用（在架/最近删除/按相册/未整理）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(gallery.storage, library_id))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库占用统计失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "占用统计失败"}, status_code=503)

    # ---------------------------------------------------------------- 相册

    @app.get("/knowledge/libraries/{library_id}/albums")
    async def library_albums_list(library_id: str) -> JSONResponse:
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(gallery.list_albums, library_id))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("相册列表读取失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "相册列表读取失败"}, status_code=503)

    @app.post("/knowledge/libraries/{library_id}/albums")
    async def library_album_create(library_id: str,
                                   payload: dict | None = None) -> JSONResponse:
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(
                await _call(gallery.create_album, library_id, payload or {}),
                status_code=201)
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("相册创建失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "相册创建失败"}, status_code=503)

    @app.patch("/knowledge/libraries/{library_id}/albums/{album_id}")
    async def library_album_update(library_id: str, album_id: str,
                                   payload: dict | None = None) -> JSONResponse:
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(
                gallery.update_album, library_id, album_id, payload or {}))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("相册更新失败（{}）：{!r}", album_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "相册更新失败"}, status_code=503)

    @app.delete("/knowledge/libraries/{library_id}/albums/{album_id}")
    async def library_album_delete(library_id: str, album_id: str) -> JSONResponse:
        """DELETE 相册：图回到「未整理」，不删图。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(gallery.delete_album, library_id, album_id))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("相册删除失败（{}）：{!r}", album_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "相册删除失败"}, status_code=503)

    # ---------------------------------------------------------------- 标签

    @app.get("/knowledge/libraries/{library_id}/tags")
    async def library_tags_list(library_id: str) -> JSONResponse:
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(gallery.list_tags, library_id))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("标签列表读取失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "标签列表读取失败"}, status_code=503)

    @app.post("/knowledge/libraries/{library_id}/tags")
    async def library_tag_create(library_id: str,
                                 payload: dict | None = None) -> JSONResponse:
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(
                await _call(gallery.create_tag, library_id, payload or {}),
                status_code=201)
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("标签创建失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "标签创建失败"}, status_code=503)

    @app.patch("/knowledge/libraries/{library_id}/tags/{tag_id}")
    async def library_tag_update(library_id: str, tag_id: str,
                                 payload: dict | None = None) -> JSONResponse:
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(
                gallery.update_tag, library_id, tag_id, payload or {}))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("标签更新失败（{}）：{!r}", tag_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "标签更新失败"}, status_code=503)

    @app.delete("/knowledge/libraries/{library_id}/tags/{tag_id}")
    async def library_tag_delete(library_id: str, tag_id: str) -> JSONResponse:
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(gallery.delete_tag, library_id, tag_id))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("标签删除失败（{}）：{!r}", tag_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "标签删除失败"}, status_code=503)

    # ---------------------------------------------------------------- 最近删除

    @app.get("/knowledge/libraries/{library_id}/trash")
    async def library_trash_list(library_id: str, limit: int = 50,
                                 cursor: str | None = None) -> JSONResponse:
        """GET trash：最近删除（30 天；进入时惰性清理到期条目）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(
                await _call(gallery.trash, library_id, limit=limit, cursor=cursor))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("最近删除读取失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "最近删除读取失败"}, status_code=503)

    @app.post("/knowledge/libraries/{library_id}/trash/{doc_id}/restore")
    async def library_trash_restore(library_id: str, doc_id: str) -> JSONResponse:
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(gallery.restore, library_id, doc_id))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("最近删除恢复失败（{}）：{!r}", doc_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "恢复失败"}, status_code=503)

    @app.delete("/knowledge/libraries/{library_id}/trash")
    async def library_trash_purge(library_id: str, confirm: str | None = None
                                  ) -> JSONResponse:
        """DELETE trash：清空最近删除（真删文档/切片/向量，原件进资产 trash）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(
                await _call(gallery.purge_trash, library_id, confirm=confirm))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("最近删除清空失败（{}）：{!r}", library_id, exc)
            return JSONResponse(
                {"error": "pg_failed", "detail": "清空失败"}, status_code=503)


def _media_response(filename: str, content: bytes) -> JSONResponse | None:
    """音视频闸：415 `unsupported_media`，文案明确（不是静默失败）。"""
    if not is_media_upload(filename, content):
        return None
    return JSONResponse(
        {"error": "unsupported_media", "detail": UNSUPPORTED_MEDIA_MESSAGE},
        status_code=415)


def _ingest_status(result: dict) -> int:
    """资料入库失败 → 状态码（与既有 /knowledge/files 映射同口径）。"""
    return {
        "unsupported_media": 415,
        "unsupported": 415,
        "library_readonly": 403,
        "library_type_mismatch": 400,
        "invalid_library": 400,
        "empty_text": 422,
        "parse_failed": 422,
        "asset_store_missing": 503,
        "storage_failed": 503,
        "pg_failed": 503,
    }.get(str(result.get("error_kind") or ""), 400)
