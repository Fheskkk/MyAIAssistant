"""adapters/web/routers/knowledge_libraries.py ——知识库实体、图库与统一最近删除路由。

我是：协议转换层——解析请求、调用注入的 `LibraryService` / `GalleryService` /
统一回收站 `TrashService`，把结果映射成 HTTP 形状。我不是：业务实现（保护位、
最近删除、回收目录搬运、索引重建都在知识域服务里；caption 与图片魔数嗅探在
适配器的图片支路）。

契约要点：
- 资料入口统一为 `/knowledge/files*`，不提供旧 `/files` 族或按库资料
  `/knowledge/libraries/{id}/files*`；
- 删自建库 = 整库移入最近删除（可恢复，保留 N 天），恢复走
  `POST /knowledge/libraries/{library_id}/trash/restore`；
- 统一最近删除：`GET /knowledge/trash`、`POST /knowledge/trash/{doc_id}/restore`、
  `DELETE /knowledge/trash?confirm=1`（可按 `library_id` 过滤）；图库旧最近删除端点
  保留并接入同一套机制，清空 = 永久删除并释放空间。

服务缺席（未注入）= 端点族声明式 503，不注册假实现；路由集合恒定，
`tests/unit/test_web_route_snapshot.py` 逐条守护。
"""

from __future__ import annotations

import asyncio

from loguru import logger

from fastapi import BackgroundTasks, FastAPI, File, Form, UploadFile
from fastapi.responses import JSONResponse, Response

from src.adapters.web import _MAX_IMAGE_BYTES, valid_library_id
from src.adapters.web.errors import error_response
from src.common.media import UNSUPPORTED_MEDIA_MESSAGE, is_media_upload
from src.knowledge.catalog import LibraryError, LibraryService
from src.knowledge.gallery import GalleryError, GalleryService
from src.knowledge.trash import TrashError

_IMAGE_TYPES = ("image", "mixed")


def _error(exc) -> JSONResponse:
    """域错误 → 统一错误信封（``error`` 是稳定码，``detail`` 可改）。"""
    return error_response(
        exc.code, exc.detail, status=exc.status,
        extra=getattr(exc, "extra", {}) or None)


def _libraries(web) -> LibraryService | None:
    return getattr(web, "_library_service", None)


def _gallery(web) -> GalleryService | None:
    return getattr(web, "_gallery_service", None)


def _trash(web):
    return getattr(web, "_trash_service", None)


def _absent(what: str) -> JSONResponse:
    return error_response("unavailable", f"{what}未装配（装配根未接线）")


async def _call(fn, *args, **kwargs):
    """域服务在读面/写面上都是同步的：统一进线程池，事件环不被 PG 阻塞。"""
    return await asyncio.to_thread(fn, *args, **kwargs)


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册 /knowledge/libraries/* 与图库端点（A9a）。"""

    # ---------------------------------------------------------------- 库 CRUD

    @app.post("/knowledge/libraries")
    async def library_create(payload: dict | None = None) -> JSONResponse:
        """POST /knowledge/libraries：建自建库（文本/图片/混合；可选 embedding_space_id 绑定向量空间）。"""
        service = _libraries(web)
        if service is None:
            return _absent("知识库实体面")
        try:
            view = await _call(service.create_library, payload or {})
        except LibraryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001 — 未预期故障不伪装成功
            logger.warning("建库失败：{!r}", exc)
            return error_response("catalog_unavailable", "建库失败")
        return JSONResponse(view, status_code=201)

    @app.get("/knowledge/libraries/{library_id}")
    async def library_detail(library_id: str) -> JSONResponse:
        """GET /knowledge/libraries/{id}：库详情（含有效向量空间 embedding 块与逐库索引状态）。"""
        service = _libraries(web)
        if service is None:
            return _absent("知识库实体面")
        try:
            return JSONResponse(await _call(service.get_library, library_id))
        except LibraryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("库详情读取失败（{}）：{!r}", library_id, exc)
            return error_response("catalog_unavailable", "库详情读取失败")

    @app.patch("/knowledge/libraries/{library_id}")
    async def library_update(library_id: str, payload: dict | None = None) -> JSONResponse:
        """PATCH：改名/说明/类型（需空库）/AI 访问（委托授权面）/向量模型绑定（embedding_space_id，null=回继承默认空间）。"""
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
            return error_response("catalog_unavailable", "库更新失败")

    @app.delete("/knowledge/libraries/{library_id}")
    async def library_delete(library_id: str, confirm: str | None = None) -> JSONResponse:
        """DELETE：把自建库整体移入最近删除（可恢复，保留 N 天；需 confirm=<id>）。"""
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
            return error_response("catalog_unavailable", "库删除失败")

    @app.post("/knowledge/libraries/{library_id}/trash/restore")
    async def library_trash_restore_library(library_id: str) -> JSONResponse:
        """POST .../trash/restore：把已删除的自建库从最近删除整库恢复。

        恢复库名、说明、类型、AI 授权、全部资料与原件，并触发逐库补索引；
        与在用库重名返回 409 `library_name_conflict`（数据留在最近删除里不丢）。
        """
        service = _libraries(web)
        if service is None:
            return _absent("知识库实体面")
        try:
            return JSONResponse(
                await _call(service.restore_library, library_id))
        except LibraryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("知识库恢复失败（{}）：{!r}", library_id, exc)
            return error_response("catalog_unavailable", "知识库恢复失败")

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
            return error_response("catalog_unavailable", "索引状态读取失败")
        return JSONResponse({"library_id": library_id, **status})

    @app.post("/knowledge/libraries/{library_id}/index/rebuild")
    async def library_index_rebuild(library_id: str, background: BackgroundTasks,
                                    payload: dict | None = None) -> JSONResponse:
        """POST rebuild：只重建该库到它的有效向量空间（202 + 作业）。

        可选 ``space_id`` 只用于校验（与有效空间不一致 → 409
        embedding_space_incompatible）；作业由后台线程执行，轮询作业端点取进度。
        """
        service = _libraries(web)
        if service is None:
            return _absent("知识库实体面")
        body = payload or {}
        job = None
        try:
            job = await _call(
                service.rebuild, library_id,
                str(body.get("mode") or "missing"), space_id=body.get("space_id"))
        except LibraryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("索引重建登记失败（{}）：{!r}", library_id, exc)
            return error_response("catalog_unavailable", "索引重建登记失败")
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
            return error_response("catalog_unavailable", "重建作业读取失败")

    # ---------------------------------------------------------------- 图库条目

    @app.get("/knowledge/libraries/{library_id}/items")
    async def library_items_list(library_id: str, album_id: str | None = None,
                                 unfiled: bool = False, tag: str | None = None,
                                 q: str | None = None, limit: int = 50,
                                 cursor: str | None = None) -> JSONResponse:
        """GET items：条目列表（unfiled=true 只看无相册；与 album_id 互斥）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            page = await _call(
                gallery.list_items, library_id, album_id=album_id,
                unfiled=unfiled, tag=tag, query=q, limit=limit, cursor=cursor)
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库条目列表读取失败（{}）：{!r}", library_id, exc)
            return error_response("pg_failed", "图库条目读取失败")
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
            return error_response("pg_failed", "批量操作失败")

    @app.post("/knowledge/libraries/{library_id}/items")
    async def library_item_reference(library_id: str,
                                     payload: dict | None = None) -> JSONResponse:
        """POST items：引用已有资产入图库（对话「收藏」，不复制字节）。

        状态码与重传恢复口径同 `POST .../images`：新建 201；重传恢复最近删除条目 200
        （`duplicate: true`）；当前已在图库 409 `item_exists`。
        """
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        body = payload or {}
        asset_id = str(body.get("asset_id") or "").strip()
        if not asset_id:
            return error_response("invalid_asset", "asset_id 必填")
        store = getattr(web, "_asset_store", None)
        if store is None:
            return error_response("asset_store_missing", "资产存储未装配")
        loaded = await _call(store.load, asset_id)
        if loaded is None:
            return error_response("asset_not_found", f"资产不存在：{asset_id}")
        data, ext = loaded
        denied = _media_response(f"{asset_id}.{ext}", data)
        if denied is not None:
            return denied
        from src.storage.assets import sniff_image_ext

        sniffed = sniff_image_ext(data)
        if sniffed is None:
            _caption, failure = await web.caption_for_gallery(data, sniffed)
            if failure is not None:
                return failure
        restored = await _restore_or_error_response(gallery, library_id, data)
        if isinstance(restored, JSONResponse):
            return restored
        if restored is not None:
            return JSONResponse({**restored, "duplicate": True}, status_code=200)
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
            return error_response("pg_failed", "图库收藏失败")
        return JSONResponse(item, status_code=200 if item.get("duplicate") else 201)

    @app.post("/knowledge/libraries/{library_id}/images")
    async def library_image_upload(library_id: str,
                                   file: UploadFile | None = File(default=None),
                                   title: str = Form(default=""),
                                   note: str = Form(default=""),
                                   album_id: str = Form(default=""),
                                   tags: str = Form(default="")) -> JSONResponse:
        """POST images：上传图片入图库（caption 当正文 → 切块 → 可检索）。

        409 ``item_exists`` 只在条目当前已在图库时返回；同库同内容在最近删除里时
        先自动恢复并返回 200（``duplicate: true``），保留原相册/标签/标题/备注。
        """
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        if file is None:
            return error_response("missing_file", "multipart 缺 file 字段")
        content = await file.read(_MAX_IMAGE_BYTES + 1)
        if len(content) > _MAX_IMAGE_BYTES:
            return error_response("file_too_large", "图片超过上传上限 10MB")
        filename = str(file.filename or "")
        denied = _media_response(filename, content)
        if denied is not None:
            return denied
        from src.storage.assets import sniff_image_ext

        sniffed = sniff_image_ext(content)
        if sniffed is None:
            _caption, failure = await web.caption_for_gallery(content, sniffed)
            if failure is not None:
                return failure
        restored = await _restore_or_error_response(gallery, library_id, content)
        if isinstance(restored, JSONResponse):
            return restored
        if restored is not None:
            return JSONResponse({**restored, "duplicate": True}, status_code=200)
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
            return error_response("pg_failed", "图片入库失败")
        return JSONResponse(item, status_code=200 if item.get("duplicate") else 201)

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
            return error_response("pg_failed", "图库条目读取失败")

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
            return error_response("pg_failed", "图库条目更新失败")

    @app.post("/knowledge/libraries/{library_id}/items/{doc_id}/caption")
    async def library_item_generate_caption(library_id: str,
                                            doc_id: str) -> JSONResponse:
        """POST caption：用户手动为图库条目补生成画面描述（重读原件转写 → 更新正文并补嵌）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        store = getattr(web, "_asset_store", None)
        if store is None:
            return error_response("asset_store_missing", "资产存储未装配")
        try:
            item = await _call(gallery.get_item, library_id, doc_id)
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库条目读取失败（{}）：{!r}", doc_id, exc)
            return error_response("pg_failed", "图库条目读取失败")
        asset_id = str(item.get("asset_id") or "").strip()
        if not asset_id:
            return error_response("asset_not_found", "图库条目缺少原件资产")
        loaded = await _call(store.load, asset_id)
        if loaded is None:
            return error_response("asset_not_found", f"原件资产不存在：{asset_id}")
        data, _ext = loaded
        from src.storage.assets import sniff_image_ext

        sniffed = sniff_image_ext(data)
        caption, failure = await web.regenerate_gallery_caption(data, sniffed)
        if failure is not None:
            return failure
        try:
            updated = await _call(gallery.set_caption, library_id, doc_id, caption)
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库画面描述写入失败（{}）：{!r}", doc_id, exc)
            return error_response("pg_failed", "画面描述写入失败")
        return JSONResponse(updated)

    @app.delete("/knowledge/libraries/{library_id}/items/{doc_id}")
    async def library_item_delete(library_id: str, doc_id: str) -> JSONResponse:
        """DELETE 条目：进「最近删除」（保留 N 天，`knowledge.trash.retention_days` 默认 30，可恢复）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(gallery.delete_item, library_id, doc_id))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库条目删除失败（{}）：{!r}", doc_id, exc)
            return error_response("pg_failed", "图库条目删除失败")

    @app.get("/knowledge/libraries/{library_id}/items/{doc_id}/thumbnail")
    async def library_item_thumbnail(library_id: str, doc_id: str) -> Response:
        """缩略图：服务端切图并缓存（最长边 480px，不放大）；超大像素/损坏/不支持格式回退原图。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            data, media_type = await _call(
                gallery.thumbnail_image, library_id, doc_id)
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库缩略图生成失败（{}）：{!r}", doc_id, exc)
            return error_response("pg_failed", "缩略图读取失败")
        return Response(
            content=data,
            media_type=media_type,
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/knowledge/libraries/{library_id}/search")
    async def library_search(library_id: str, q: str | None = None,
                             limit: int = 20, cursor: str | None = None,
                             album_id: str | None = None, tag: str | None = None,
                             unfiled: bool = False) -> JSONResponse:
        """GET search：图库文本检索（相关度排序、游标分页；不做以图搜图）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(
                gallery.search, library_id, q or "", limit=limit,
                cursor=cursor, album_id=album_id, tag=tag, unfiled=unfiled))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("图库检索失败（{}）：{!r}", library_id, exc)
            return error_response("pg_failed", "检索失败")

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
            return error_response("pg_failed", "占用统计失败")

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
            return error_response("pg_failed", "相册列表读取失败")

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
            return error_response("pg_failed", "相册创建失败")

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
            return error_response("pg_failed", "相册更新失败")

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
            return error_response("pg_failed", "相册删除失败")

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
            return error_response("pg_failed", "标签列表读取失败")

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
            return error_response("pg_failed", "标签创建失败")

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
            return error_response("pg_failed", "标签更新失败")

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
            return error_response("pg_failed", "标签删除失败")

    # ---------------------------------------------------------------- 最近删除（图库兼容面 + 统一入口）

    @app.get("/knowledge/libraries/{library_id}/trash")
    async def library_trash_list(library_id: str, limit: int = 50,
                                 cursor: str | None = None) -> JSONResponse:
        """GET trash：图库最近删除（统一回收站；保留 N 天；进入时惰性清理到期条目）。"""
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
            return error_response("pg_failed", "最近删除读取失败")

    @app.post("/knowledge/libraries/{library_id}/trash/{doc_id}/restore")
    async def library_trash_restore(library_id: str, doc_id: str) -> JSONResponse:
        """POST trash/{doc_id}/restore：恢复图库最近删除里的条目（补索引）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            return JSONResponse(await _call(gallery.restore, library_id, doc_id))
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("最近删除恢复失败（{}）：{!r}", doc_id, exc)
            return error_response("pg_failed", "恢复失败")

    @app.delete("/knowledge/libraries/{library_id}/trash")
    async def library_trash_purge(library_id: str, confirm: str | None = None
                                  ) -> JSONResponse:
        """DELETE trash：清空图库最近删除（永久删除文档/切片/向量与原件，释放空间）。"""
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
            return error_response("pg_failed", "清空失败")

    @app.get("/knowledge/libraries/{library_id}/trash/{doc_id}/thumbnail")
    async def library_trash_item_thumbnail(library_id: str, doc_id: str):
        """GET trash/{doc_id}/thumbnail：最近删除条目预览（鉴权后从回收目录取原件字节）。"""
        gallery = _gallery(web)
        if gallery is None:
            return _absent("图库面")
        try:
            result = await _call(gallery.trash_thumbnail, library_id, doc_id)
        except GalleryError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("最近删除缩略图读取失败（{}）：{!r}", doc_id, exc)
            return error_response("pg_failed", "缩略图读取失败")
        data, media_type = result
        return Response(content=data, media_type=media_type)

    @app.get("/knowledge/trash")
    async def knowledge_trash_list(library_id: str | None = None, limit: int = 50,
                                   cursor: str | None = None) -> JSONResponse:
        """GET /knowledge/trash：统一最近删除（资料 / 图库 / 自建库）。

        可按 `library_id` 过滤；游标分页（`limit` 缺省 50、上限 200）；进入时惰性
        清理到期条目。响应含 `items`（所属库、文件名、大小、删除/到期时间、剩余
        天数、条目类型 `document`/`gallery`/`library`）、`next_cursor`、
        `retention_days`、`purged_expired`。
        """
        trash = _trash(web)
        if trash is None:
            return _absent("知识回收站面")
        if library_id is not None and not valid_library_id(library_id):
            return error_response("invalid_library", f"知识库标识非法：{library_id}")
        try:
            return JSONResponse(await _call(
                trash.list_items, library_id=library_id or None,
                limit=limit, cursor=cursor))
        except TrashError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("最近删除读取失败：{!r}", exc)
            return error_response("pg_failed", "最近删除读取失败")

    @app.post("/knowledge/trash/{doc_id}/restore")
    async def knowledge_trash_restore(doc_id: str) -> JSONResponse:
        """POST /knowledge/trash/{doc_id}/restore：恢复最近删除里的资料或图库条目。"""
        trash = _trash(web)
        if trash is None:
            return _absent("知识回收站面")
        try:
            return JSONResponse(await _call(trash.restore_document, doc_id))
        except TrashError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("最近删除恢复失败（{}）：{!r}", doc_id, exc)
            return error_response("pg_failed", "资料恢复失败")

    @app.delete("/knowledge/trash")
    async def knowledge_trash_purge(confirm: str | None = None,
                                    library_id: str | None = None
                                    ) -> JSONResponse:
        """DELETE /knowledge/trash：清空最近删除（永久删除原件并释放空间）。

        需要 `?confirm=1`（或 confirm=<library_id>）；可带 `library_id` 只清空该库。
        返回 `{purged, documents_removed, libraries_removed, assets_purged,
        files_removed, bytes_freed}`。
        """
        trash = _trash(web)
        if trash is None:
            return _absent("知识回收站面")
        if library_id is not None and not valid_library_id(library_id):
            return error_response("invalid_library", f"知识库标识非法：{library_id}")
        try:
            return JSONResponse(await _call(
                trash.purge_trash, confirm=confirm, library_id=library_id or None))
        except TrashError as exc:
            return _error(exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("最近删除清空失败：{!r}", exc)
            return error_response("pg_failed", "清空最近删除失败")


def _media_response(filename: str, content: bytes) -> JSONResponse | None:
    """音视频闸：415 `unsupported_media`，文案明确（不是静默失败）。"""
    if not is_media_upload(filename, content):
        return None
    return error_response("unsupported_media", UNSUPPORTED_MEDIA_MESSAGE)


async def _restore_or_error_response(gallery, library_id: str,
                                    data: bytes) -> dict | JSONResponse | None:
    """重传恢复：命中已恢复条目返回 dict；未命中 None；失败返回对应错误响应（不误报 409）。"""
    hook = getattr(gallery, "restore_trashed_image", None)
    if not callable(hook):
        return None
    try:
        return await _call(hook, library_id, data)
    except GalleryError as exc:
        return _error(exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("图库重传恢复最近删除条目异常（{}）：{!r}", library_id, exc)
        return error_response("pg_failed", "图片恢复失败，请稍后重试")
