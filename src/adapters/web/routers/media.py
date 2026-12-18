"""adapters/web/routers/media.py ——web 感官的资产与语音/图片入站路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

GET /assets/{id} 是资产字节的唯一 HTTP 投递口；/audio、/images 先保全原件再转写再落账（转写失败不等于摄取失败）。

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
    _MAX_IMAGE_BYTES,
    _client_label,
    _wav_duration_seconds,
    asset_content_type,
    log_speech_call,
    new_session_id,
)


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
            return JSONResponse({"error": "资产存储未装配"}, status_code=404)
        loaded = await asyncio.to_thread(store.load, ast_id)
        if loaded is None:
            # /assets 撞名面（API 优先的承接支）：资产 miss 且
            # 静态面已挂载时，dist/assets/ 下的前端产物由静态面投递——API
            # 先判（资产命中 = API 胜出），静态仅接管 miss。
            static_hit = web._static_file_response(f"assets/{ast_id}")
            if static_hit is not None:
                return static_hit
            return JSONResponse({"error": f"资产不存在：{ast_id}"}, status_code=404)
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
        session_id: str = Form(default=""),
    ) -> JSONResponse:
        """POST /audio（接口契约）：multipart 上传音频原件 → 服务端
        ASR 转写 → 落账普通 user message（携 assets=[ast_id]）→ 入队进对话
        主环。200 → {session_id, event_id, content, asset_id, transcribed}；
        400 缺 file / 格式白名单外 / multipart 损坏；413 超 10MB 或（wav）超
        60s；503 ASR 客户端未装配（roles.asr 缺席/配置坏——声明式缺席）。

        处理序（与 _ingest_chat 同构的摄取纪律）：①原件经 asset_store 落盘
        （保全先于一切，落盘失败 OSError 上抛——数据神圣，响应面归 ASGI 层）
        ②转写（失败/超时/空结果 → content="(语音)" 占位 + transcribed=false，
        转写失败 ≠ 摄取失败，详情只进 app 日志）③先落盘（含 spool 降级保全，
        降级应答带 degraded=true）后入队。音频字节与转写失败详情
        永不进事件流。拒绝分支（400/413/503）零落账零入队零 asset 残留。"""
        asr = web._asr_client
        if asr is None:
            return JSONResponse(
                {"error": "语音转写未装配（/audio 功能缺席）"}, status_code=503
            )
        if web._asset_store is None:
            return JSONResponse(
                {"error": "资产存储未装配（/audio 功能缺席）"}, status_code=503
            )
        if file is None:
            return JSONResponse(
                {"error": "multipart 缺 file 字段（音频上传必填）"}, status_code=400
            )
        ext = str(file.filename or "").rsplit(".", 1)[-1].lower() \
            if "." in str(file.filename or "") else ""
        if ext not in _AUDIO_UPLOAD_EXTS:
            return JSONResponse(
                {"error": "音频格式不支持（白名单：wav/mp3/m4a）"}, status_code=400
            )
        content = await file.read()
        if len(content) > _MAX_AUDIO_BYTES:
            return JSONResponse(
                {"error": "音频超过上传上限 10MB"}, status_code=413
            )
        duration = _wav_duration_seconds(content)
        if duration is not None and duration > _MAX_AUDIO_DURATION_S:
            return JSONResponse(
                {"error": "音频时长超过 60s 上限"}, status_code=413
            )
        logger.bind(session_id=session_id or None).info(
            "web 语音上传：{}（{} bytes）", file.filename, len(content),
        )
        # ① 原件保全先于一切（本地目录；失败文本降级，不伪造资产）
        ast_id, persist_ok, persist_ms = await web._save_audio_asset(content, ext)
        # ② 转写（失败/超时/空结果 → 占位降级；详情只进 app 日志）
        asr_stat: dict = {}
        t_asr = time.monotonic()
        text, transcribed = await web._transcribe_or_placeholder(
            asr, content, ext, stat=asr_stat)
        asr_ms = round((time.monotonic() - t_asr) * 1000.0, 1)
        # ③ 落账入队（先落盘含 spool 降级保全，后入队）
        sid = str(session_id or "").strip()
        if not sid:
            # 缺省新生成（chat 缺省分支同义，ID 规范）：会话由本渠道
            # 创建 → 先落 session_started（落盘不入箱）；显式透传 ses_ 不
            # 重复声明
            sid = new_session_id()
            await web._declare_session_started(sid)
        elif web._claim_pending_session(sid):
            await web._declare_session_started(sid)  #：/session 分配 id 首条声明
        #  遥测：每次 ASR 一行（零转写正文——只记字数/字节/计时/成败）
        log_speech_call(session_id=sid, speech_id=None, seq=None, kind="asr",
                        provider=_client_label(asr, "provider"),
                        model=_client_label(asr, "model"), mode="whole",
                        submit_ms=0.0, first_chunk_ms=asr_ms, done_ms=asr_ms,
                        chars=len(text) if transcribed else 0, bytes=len(content),
                        ok=bool(transcribed), reason=asr_stat.get("reason"),
                        persist_ok=persist_ok, persist_ms=persist_ms)
        event, degraded = await web._ingest_audio(sid, text, ast_id)
        body: dict = {
            "session_id": event.session_id,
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
        session_id: str = Form(default=""),
    ) -> JSONResponse:
        """POST /images（audio 骨架逐行对表）：multipart 上传
        图片原件 → vision 角色 VL 转写 → 落账 user message（assets=[ast_id] +
        asset_kind="image"）→ 入队进对话主环。200 → {session_id, event_id,
        content, asset_id, transcribed}；400 缺 file / 扩展名白名单外 / multipart
        损坏；415 字节非已知图片形态（魔数嗅探）；413 超 10MB；503 vision 角色
        缺席 ∧ chat 绑定非视觉（双缺——图片完全无法被理解）或资产存储未装配。

        处理序（摄取纪律）：①原件经 asset_store 落盘（ext 取嗅探值）②转写
        （vision 缺席的半面直接占位；失败/超时/空 → 「（图片）」+ transcribed=
        false，详情只进 app 日志）③先落盘（含 spool 降级保全）后入队。
        拒绝分支（400/413/415/503）零落账零入队零 asset 残留。"""
        vision = web._vision_client
        if vision is None and not web._chat_sees_images():
            return JSONResponse(
                {"error": "图片理解未装配：vision 角色未绑定且对话模型无视觉能力"
                          "（请在设置页绑定 vision 角色，/images 功能缺席）"},
                status_code=503,
            )
        if web._asset_store is None:
            return JSONResponse(
                {"error": "资产存储未装配（/images 功能缺席）"}, status_code=503
            )
        if file is None:
            return JSONResponse(
                {"error": "multipart 缺 file 字段（图片上传必填）"}, status_code=400
            )
        stem, dot, ext = str(file.filename or "").rpartition(".")
        ext = ext.lower() if dot else ""
        if ext not in _IMAGE_UPLOAD_EXTS or not stem.strip():  # 无主名（".png"）同拒
            return JSONResponse(
                {"error": "图片格式不支持（白名单：png/jpg/jpeg/webp/gif）"}, status_code=400
            )
        content = await file.read(_MAX_IMAGE_BYTES + 1)
        if len(content) > _MAX_IMAGE_BYTES:
            return JSONResponse({"error": "图片超过上传上限 10MB"}, status_code=413)
        from src.storage.assets import sniff_image_ext

        real_ext = sniff_image_ext(content)
        if real_ext is None:
            return JSONResponse(
                {"error": "文件内容不是可识别的图片（png/jpeg/webp/gif）"}, status_code=415
            )
        logger.bind(session_id=session_id or None).info(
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
        sid = str(session_id or "").strip()
        if not sid:
            sid = new_session_id()
            await web._declare_session_started(sid)
        elif web._claim_pending_session(sid):
            await web._declare_session_started(sid)  #：/session 分配 id 首条声明
        event, degraded = await web._ingest_asset_message(
            sid, text, ast_id, asset_kind="image", transcribed=transcribed)
        body: dict = {
            "session_id": event.session_id,
            "event_id": event.event_id,
            "content": text,
            "asset_id": ast_id,
            "transcribed": transcribed,
        }
        if degraded:
            body["degraded"] = True
        return JSONResponse(body, status_code=200)
