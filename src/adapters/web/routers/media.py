"""adapters/web/routers/media.py ——web 感官的资产与语音/图片入站路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

GET /assets/{id} 是资产字节的唯一 HTTP 投递口；/images 与 /audio 默认模式先保全原件再转写再落账（转写失败不等于摄取失败）；/audio 显式 on_asr_failure=discard 模式失败时不保存录音、直接返回具体 asr_* 错误码。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

import asyncio
import time

from loguru import logger

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import JSONResponse, Response

from src.adapters.web import (
    _AUDIO_UPLOAD_EXTS,
    _IMAGE_CONTENT_TYPES,
    _IMAGE_PLACEHOLDER,
    _IMAGE_UPLOAD_EXTS,
    _MAX_AUDIO_BYTES,
    _MAX_AUDIO_DURATION_S,
    _client_label,
    _wav_duration_seconds,
    asset_content_type,
    image_max_bytes,
    log_speech_call,
    upload_limit_label,
)
from src.adapters.web import ws_contract
from src.adapters.web.errors import error_response
from src.common.timeline import TIMELINE_SESSION_ID


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册资产读面与语音/图片入站。"""
    # ------------------------------------------------- /assets 资产读面

    @app.get("/assets/{ast_id}")
    async def get_asset(ast_id: str) -> Response:
        """GET /assets/{ast_id}（接口契约）：资产字节流 + content-type
        （按扩展名映射）——TTS 音频等渲染产物的 HTTP 投递口。读面只经
        storage/assets（assets 唯一写读面；本包零 open() 约定不变）。
        未知/畸形 id（正则闸拦截路径穿越形态）→ 404；v1 整读直返（TTS 音频
        一句一个资产，体量有界——流式 Range 为后续优化位）。"""
        store = web._asset_store
        if store is None:
            return error_response("asset_store_missing", "资产存储未装配", status=404)
        loaded = await asyncio.to_thread(store.load, ast_id)
        if loaded is None:
            return error_response("asset_not_found", f"资产不存在：{ast_id}")
        data, ext = loaded
        content_type = asset_content_type(data, ext)
        return Response(
            content=data,
            media_type=content_type,
            headers={"Cache-Control": "private, max-age=3600"},
        )

    # ------------------------------------------------- /audio 语音入站

    @app.post("/audio")
    async def audio_ingest(
        file: UploadFile | None = File(default=None),
        on_asr_failure: str | None = Form(default=None),
    ) -> JSONResponse:
        """POST /audio（接口契约）：multipart 上传音频原件 → 服务端
        ASR 转写 → 落账普通 user message（携 assets=[ast_id]，来源标记 timeline）→
        入队进对话主环。200 → {event_id, content, asset_id, transcribed}；
        400 缺 file / 格式白名单外 / multipart 损坏；413 超 10MB 或（wav）超
        60s；503 ASR 客户端未装配（roles.asr 缺席/配置坏——声明式缺席）。

        可选表单字段 on_asr_failure=discard（新版客户端显式声明）：ASR 未装配时按
        具体原因返回 503（asr_not_configured / asr_key_missing / asr_config_invalid）；
        识别失败/超时/上游拒绝 → 502 asr_* 分类码，识别结果为空 → 422 asr_empty；
        失败与空结果均不保存录音文件、不落 "(语音)" 事件、不入队触发 AI（仅记日志
        与遥测）。不带该参数的旧客户端逐字保持既有行为。

        单时间线：不再接受/需要 session_id 表单字段，不再创建或声明会话。
        处理序（默认摄取纪律）：①原件经 asset_store 落盘（保全先于一切，落盘失败
        OSError 上抛——数据神圣，响应面归 ASGI 层）②转写（失败/超时/空结果 →
        content="(语音)" 占位 + transcribed=false，转写失败 ≠ 摄取失败，详情只进
        app 日志）③先落盘（含 spool 降级保全，降级应答带 degraded=true）后入队。
        音频字节与转写失败详情永不进事件流。拒绝分支零落账零入队零 asset 残留。"""
        discard = str(on_asr_failure or "").strip() == ws_contract.ASR_FAILURE_DISCARD
        asr = web._asr_client
        if asr is None:
            if discard:
                code, detail = web.asr_unavailable_notice()
                return error_response(code, detail)
            return error_response("unavailable", "语音转写未装配（/audio 功能缺席）")
        if web._asset_store is None:
            return error_response(
                "asset_store_missing", "资产存储未装配（/audio 功能缺席）")
        if file is None:
            return error_response("missing_file", "multipart 缺 file 字段（音频上传必填）")
        ext = str(file.filename or "").rsplit(".", 1)[-1].lower() \
            if "." in str(file.filename or "") else ""
        if ext not in _AUDIO_UPLOAD_EXTS:
            return error_response(
                "unsupported_media", "音频格式不支持（白名单：wav/mp3/m4a）", status=400)
        content = await file.read()
        if len(content) > _MAX_AUDIO_BYTES:
            return error_response("file_too_large", "音频超过上传上限 10MB")
        duration = _wav_duration_seconds(content)
        if duration is not None and duration > _MAX_AUDIO_DURATION_S:
            return error_response("file_too_large", "音频时长超过 60s 上限")
        logger.bind(session_id=TIMELINE_SESSION_ID).info(
            "web 语音上传：{}（{} bytes）", file.filename, len(content),
        )
        if discard:
            t_asr = time.monotonic()
            stat: dict = {}
            text, transcribed = await web._transcribe_or_placeholder(
                asr, content, ext, stat=stat, discard_mode=True)
            asr_ms = round((time.monotonic() - t_asr) * 1000.0, 1)
            if not transcribed:
                code = str(stat.get("code") or "asr_failed")
                detail = str(stat.get("message") or "")
                logger.bind(session_id=TIMELINE_SESSION_ID).warning(
                    "web /audio 识别未成功，按 discard 策略丢弃录音（未落盘、未落事件、未入队；"
                    "code={}, reason={}）", code, stat.get("reason"))
                log_speech_call(session_id=TIMELINE_SESSION_ID, speech_id=None, seq=None,
                                kind="asr", provider=_client_label(asr, "provider"),
                                model=_client_label(asr, "model"), mode="whole",
                                submit_ms=0.0, first_chunk_ms=asr_ms, done_ms=asr_ms,
                                chars=0, bytes=len(content), ok=False,
                                reason=stat.get("reason"), persist_ok=None, persist_ms=None)
                return error_response(code, detail)
            ast_id, persist_ok, persist_ms = await web._save_audio_asset(content, ext)
            log_speech_call(session_id=TIMELINE_SESSION_ID, speech_id=None, seq=None,
                            kind="asr", provider=_client_label(asr, "provider"),
                            model=_client_label(asr, "model"), mode="whole",
                            submit_ms=0.0, first_chunk_ms=asr_ms, done_ms=asr_ms,
                            chars=len(text), bytes=len(content), ok=True, reason=None,
                            persist_ok=persist_ok, persist_ms=persist_ms)
            event, degraded = await web._ingest_audio(text, ast_id)
            body: dict = {"event_id": event.event_id, "content": text, "transcribed": True}
            if ast_id is not None:
                body["asset_id"] = ast_id
            if degraded:
                body["degraded"] = True
            return JSONResponse(body, status_code=200)
        # ① 原件保全先于一切（本地目录；失败文本降级，不伪造资产）
        ast_id, persist_ok, persist_ms = await web._save_audio_asset(content, ext)
        # ② 转写（失败/超时/空结果 → 占位降级；详情只进 app 日志）
        asr_stat: dict = {}
        t_asr = time.monotonic()
        text, transcribed = await web._transcribe_or_placeholder(
            asr, content, ext, stat=asr_stat)
        asr_ms = round((time.monotonic() - t_asr) * 1000.0, 1)
        # ③ 落账入队（先落盘含 spool 降级保全，后入队）
        #  遥测：每次 ASR 一行（零转写正文——只记字数/字节/计时/成败）
        log_speech_call(session_id=TIMELINE_SESSION_ID, speech_id=None, seq=None,
                        kind="asr",
                        provider=_client_label(asr, "provider"),
                        model=_client_label(asr, "model"), mode="whole",
                        submit_ms=0.0, first_chunk_ms=asr_ms, done_ms=asr_ms,
                        chars=len(text) if transcribed else 0, bytes=len(content),
                        ok=bool(transcribed), reason=asr_stat.get("reason"),
                        persist_ok=persist_ok, persist_ms=persist_ms)
        event, degraded = await web._ingest_audio(text, ast_id)
        body: dict = {
            "event_id": event.event_id,
            "content": text,
            "transcribed": transcribed,
        }
        if ast_id is not None:
            body["asset_id"] = ast_id
        if degraded:
            body["degraded"] = True
        return JSONResponse(body, status_code=200)

    # ------------------------------------------------- /images 图片入站

    @app.post("/images")
    async def image_ingest(
        file: UploadFile | None = File(default=None),
    ) -> JSONResponse:
        """POST /images（audio 骨架逐行对表）：multipart 上传
        图片原件 → vision 角色 VL 转写 → 落账 user message（assets=[ast_id] +
        asset_kind="image"，来源标记 timeline）→ 入队进对话主环。200 →
        {event_id, content, asset_id, transcribed}；400 缺 file / 扩展名白名单外 /
        multipart 损坏；415 字节非已知图片形态（魔数嗅探）；413 超 knowledge.image_max_bytes（默认 20MB）；503
        vision 角色缺席 ∧ chat 绑定非视觉（双缺——图片完全无法被理解）或资产
        存储未装配。单时间线：不再接受/需要 session_id，不再创建或声明会话。

        处理序（摄取纪律）：①原件经 asset_store 落盘（ext 取嗅探值）②转写
        （vision 缺席的半面直接占位；失败/超时/空 → 「（图片）」+ transcribed=
        false，详情只进 app 日志）③先落盘（含 spool 降级保全）后入队。
        拒绝分支（400/413/415/503）零落账零入队零 asset 残留。"""
        vision = web._vision_client
        if vision is None and not web._chat_sees_images():
            return error_response(
                "vision_unavailable",
                "图片理解未装配：vision 角色未绑定且对话模型无视觉能力"
                "（请在设置页绑定 vision 角色，/images 功能缺席）")
        if web._asset_store is None:
            return error_response(
                "asset_store_missing", "资产存储未装配（/images 功能缺席）")
        if file is None:
            return error_response("missing_file", "multipart 缺 file 字段（图片上传必填）")
        stem, dot, ext = str(file.filename or "").rpartition(".")
        ext = ext.lower() if dot else ""
        if ext not in _IMAGE_UPLOAD_EXTS or not stem.strip():  # 无主名（".png"）同拒
            return error_response(
                "unsupported_media",
                "图片格式不支持（白名单：png/jpg/jpeg/webp/gif）", status=400)
        limit = image_max_bytes(web)
        content = await file.read(limit + 1)
        if len(content) > limit:
            return error_response(
                "file_too_large", f"图片超过上传上限 {upload_limit_label(limit)}")
        from src.storage.assets import sniff_image_ext

        real_ext = sniff_image_ext(content)
        if real_ext is None:
            return error_response(
                "unsupported_media", "文件内容不是可识别的图片（png/jpeg/webp/gif）")
        logger.bind(session_id=TIMELINE_SESSION_ID).info(
            "web 图片上传：{} bytes（{}）", len(content), real_ext,
        )
        # ① 原件保全先于一切（本地资产目录；失败原样上抛）
        ast_id = await asyncio.to_thread(
            web._asset_store.save, content, real_ext, source="upload")
        # ② 转写（半面 / 失败 / 超时 / 空 → 占位降级；详情只进 app 日志）
        if vision is None:
            logger.info("vision 角色缺席、对话模型原生视觉在场——图片占位落账（原生当轮通道归 ）")
            text, transcribed = _IMAGE_PLACEHOLDER, False
        else:
            text, transcribed = await web._describe_or_placeholder(
                vision, content, _IMAGE_CONTENT_TYPES[real_ext])
        # ③ 落账入队（先落盘含 spool 降级保全，后入队）
        event, degraded = await web._ingest_asset_message(
            text, ast_id, asset_kind="image", transcribed=transcribed)
        body: dict = {
            "event_id": event.event_id,
            "content": text,
            "asset_id": ast_id,
            "transcribed": transcribed,
        }
        if degraded:
            body["degraded"] = True
        return JSONResponse(body, status_code=200)
