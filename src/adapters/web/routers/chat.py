"""adapters/web/routers/chat.py ——web 感官的对话、后台任务与 WS 流路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

单时间线：一个服务端只有一条全局时间线、一段上下文、一路广播——客户端不生成、
不保存、不提交会话身份（session_id）。POST /chat 先落盘后入队（202 即返回）；
后台任务族是对话的伴随面；两条 WS（下行广播 /stream、上行采集 /stream/audio）
只做帧协议转换，全部连接同属一个桶。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

from loguru import logger

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from src.adapters.web import _CLIENT_MESSAGE_ID_RE, _capture, _uplink
from src.adapters.web import ws_contract
from src.adapters.web.errors import error_response
from src.common.timeline import TIMELINE_SESSION_ID


def _has_deprecated_session_field(body: dict) -> bool:
    """请求体是否携带已下线的 session_id 字段（客户端不再持有会话身份）。"""
    return "session_id" in body


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册对话轮、后台任务与两条 WS 流。"""
    @app.post("/chat")
    async def chat(payload: dict) -> JSONResponse:
        """POST /chat {text} → 先落盘 → 后入队 → 202（"收到"即返回，处理是
        异步的）。单时间线：事件来源标记恒为服务端常量，请求不再接受
        session_id（携带 → 400 deprecated_parameter）。降级态：主日志写失败 →
        事件已 spool 保全，响应体带 degraded=true（渠道可区分"已入主日志"与
        "已降级保全"），状态码仍 202——降级保全非失败；正常路径响应体无
        degraded 键。响应 = {status, turn_ref}（+ duplicate / degraded）。

        同端点扩展（不新增 HTTP 端点族）：
        - {interactive_action: {...}} → 落 interactive_action T0 事件并
          进入真实 ConfirmFlow（配对确认；普通文本「是/否」不确认）。
          确认请求由服务端经 WS confirm_request 帧下发（id=proposal_id /
          question / options，桌面端确认卡既有解析面），客户端回传
          {"payload": {"value": {"proposal_id": "prop_…",
          "accepted": true|false}}}；响应体带 consumed（是否命中已知
          提案）。确认后执行、拒绝/超时零执行，重复确认幂等无效；
        - text 以 `/` 开头的已知指令（当前仅 `/ingest-status`）→ 落
          command 事件（不落 message、不触发摄取/索引/提炼），结果经既有
          WS 下发 command 帧；未知斜杠前缀按普通消息处理。"""
        body_in = payload or {}
        if _has_deprecated_session_field(body_in):
            return error_response(
                "deprecated_parameter",
                "session_id 已下线（服务端只有一条全局时间线，客户端不提交会话身份）",
            )
        text = str(body_in.get("text") or "").strip()
        action = body_in.get("interactive_action")
        library_id = body_in.get("library_id")
        # 断线重试幂等键：同键 = 同一条用户消息事实（全局，跨设备一致），
        # 重发不产生第二条事件/第二轮运行；缺席 = 不做幂等去重。
        client_message_id = body_in.get("client_message_id")
        if client_message_id is not None:
            client_message_id = str(client_message_id).strip()
            if not _CLIENT_MESSAGE_ID_RE.fullmatch(client_message_id):
                return error_response(
                    "invalid_parameter",
                    "client_message_id 非法（1-128 位字母/数字/_/-）",
                )
        if library_id is not None:
            from src.common.library import valid_library_id

            library_id = str(library_id).strip() or None
            if library_id and not valid_library_id(library_id):
                return error_response(
                    "invalid_library",
                    "library_id 非法（不得为空/含路径分隔符/..）",
                )
        if isinstance(action, dict) and action:
            _, consumed, confirm = await web._ingest_interactive_action(action)
            body: dict = {
                "status": "accepted",
                # 是否命中已知提案（False = 未配对的普通交互，已按既有
                # 语义入信箱；True = 确认流已消费，不进对话环）
                "consumed": consumed,
            }
            if confirm is not None:
                # 确认终态回执（与 WS confirm_result 帧同源）：
                # executed/rejected/expired/failed/unknown。客户端以本键兜底
                # 更新确认卡，不依赖 WS 是否恰好在线的时序。
                body["confirm"] = confirm
            return JSONResponse(body, status_code=202)
        if text.startswith("/") and await web._run_slash_command(text):
            return JSONResponse({"status": "accepted"}, status_code=202)
        if not text:
            return error_response("invalid_parameter", "text 必填")
        # 首次安装缺对话模型：入站前明确拒绝（不落用户消息、不吐堆栈），
        # 客户端据 setup-status 显示醒目提示；补好配置后同一请求即可通过。
        blocked = web._chat_model_block_reason()
        if blocked is not None:
            return error_response(
                "model_not_configured",
                detail=f"对话模型不可用：{blocked}",
                extra={
                    "reason": blocked,
                    "setup_status": "/config/setup-status",
                    # 一周期兼容别名：旧客户端仍读 code 判断缺模型
                    "code": "model_not_configured",
                },
            )
        event, duplicate = await web._ingest_chat(
            text, library_id=library_id,
            client_message_id=client_message_id,
        )
        body: dict = {
            "status": "accepted",
            # 本轮 turn_ref（stop 控制与 run_state 帧的配对键）
            "turn_ref": event.event_id,
        }
        if duplicate:
            # 幂等命中标记（同 client_message_id 已落盘，未重复入队）
            body["duplicate"] = True
        if web._last_degraded:
            body["status"] = "degraded"
            body["degraded"] = True
        return JSONResponse(body, status_code=202)

    @app.post("/chat/stop")
    async def chat_stop(payload: dict) -> JSONResponse:
        """POST /chat/stop {turn_ref} → 接受停止（信号已置位）。

        turn_ref 必填（来自 POST /chat 响应或 run_state 帧）；任一连接都可以
        停止当前在飞轮。返回 accepted 仅代表停止请求已被内核接受；真正终态经
        WS {"type":"run_state","state":"cancelled"} 在 turn_execution 落账后下发。
        """
        body_in = payload or {}
        turn_ref = body_in.get("turn_ref")
        turn_ref = str(turn_ref).strip() if isinstance(turn_ref, str) else ""
        if not turn_ref:
            return error_response("invalid_parameter", "turn_ref 必填")
        cancel = getattr(web._kernel_ref, "cancel", None)
        if not callable(cancel):
            return error_response("unavailable", "运行停止面缺席")
        accepted = cancel(turn_ref)
        if accepted is None:
            return error_response("no_active_run", "无活动运行")
        return JSONResponse(accepted, status_code=202)

    # ----------------------------------------------------- 后台任务
    @app.post("/tasks")
    async def create_task(request: Request, payload: dict) -> JSONResponse:
        """POST /tasks → 接受后台任务（202，任务 id 立即可查询）。

        接受事实在 service.create 内先落 background_task 事件，提交成功
        后才返回 202；执行由 TaskSupervisor 异步接管，不阻塞本响应。
        单时间线：任务来源标记为服务端常量，不再接受客户端 session_id。
        """
        body_in = payload or {}
        if "session_id" in body_in or "session_id" in request.query_params:
            return error_response(
                "deprecated_parameter",
                "session_id 已下线（服务端只有一条全局时间线）",
            )
        service = web.task_service
        if service is None:
            return error_response("unavailable", "后台任务面缺席")
        instruction = str(body_in.get("instruction") or "").strip()
        if not instruction:
            return error_response("invalid_parameter", "instruction 必填")
        try:
            record = await service.create(
                session_id=TIMELINE_SESSION_ID,
                instruction=instruction,
                title=str(body_in.get("title") or "") or None,
                idempotency_key=(
                    str(body_in.get("idempotency_key"))
                    if body_in.get("idempotency_key") else None
                ),
                scope=body_in.get("scope"),
                output_format=body_in.get("output_format"),
                acceptance=body_in.get("acceptance"),
                user_original=body_in.get("user_original"),
            )
        except ValueError as exc:
            return error_response("invalid_parameter", str(exc))
        supervisor = web.task_supervisor
        if supervisor is not None:
            await supervisor.submit(record.task_id)
        return JSONResponse(
            {
                "task_id": record.task_id,
                "state": "accepted",
            },
            status_code=202,
        )

    @app.get("/tasks")
    async def list_tasks(request: Request) -> JSONResponse:
        if "session_id" in request.query_params:
            return error_response(
                "deprecated_parameter",
                "session_id 已下线（服务端只有一条全局时间线）",
            )
        service = web.task_service
        if service is None:
            return error_response("unavailable", "后台任务面缺席")
        records = service.list()
        return JSONResponse(
            {"tasks": [record.to_public_dict() for record in records]}
        )

    @app.get("/tasks/{task_id}")
    async def get_task(request: Request, task_id: str) -> JSONResponse:
        if "session_id" in request.query_params:
            return error_response(
                "deprecated_parameter",
                "session_id 已下线（服务端只有一条全局时间线）",
            )
        service = web.task_service
        if service is None:
            return error_response("unavailable", "后台任务面缺席")
        record = service.get(task_id)
        if record is None:
            return error_response("task_not_found", "任务不存在")
        return JSONResponse(record.to_public_dict())

    @app.post("/tasks/{task_id}/cancel")
    async def cancel_task(request: Request, task_id: str) -> JSONResponse:
        """取消被接受才返回 202；终态任务 409，未知任务 404。"""
        if "session_id" in request.query_params:
            return error_response(
                "deprecated_parameter",
                "session_id 已下线（服务端只有一条全局时间线）",
            )
        service = web.task_service
        if service is None:
            return error_response("unavailable", "后台任务面缺席")
        record = service.get(task_id)
        if record is None:
            return error_response("task_not_found", "任务不存在")
        supervisor = web.task_supervisor
        if supervisor is not None:
            accepted = await supervisor.cancel(task_id)
        else:
            accepted = (await service.cancel(task_id)) is not None
        if not accepted:
            return error_response("task_finished", "任务已结束")
        return JSONResponse(
            {"task_id": task_id, "state": "accepted"}, status_code=202
        )

    # ----------------------------------------------------- WS 下行 / 上行
    @app.websocket("/stream")
    async def stream(ws: WebSocket) -> None:
        """WS /stream：accept 即注册（单时间线唯一桶，广播全部帧），逐 delta
        帧推送；断连即注销（曾连接后不缓冲不重放）。注册与首连前缓冲回放在
        帧锁内一步完成（回放帧严格先于此后的实时帧）。

        上行帧契约：只认 JSON 文本帧 interrupt / capture_result / capture_error；
        未知 type、非 JSON 文本一律忽略且保持连接（前向兼容）；二进制帧不接受
        → 1003 关闭。"""
        if not await web._check_ws_token(ws):
            return   #  认证拒绝：4401 已发（deny-before-accept），零注册零 accept
        capture, client_kind = _capture.capture_declaration(ws)
        await ws.accept()
        async with web._frame_lock():
            web.hub.register(ws, capture=capture, client_kind=client_kind)
            await web._replay_buffer(TIMELINE_SESSION_ID, ws)
        logger.bind(session_id=TIMELINE_SESSION_ID).info("web WS 连接建立")
        try:
            while True:
                message = await ws.receive()
                if message.get("type") == "websocket.disconnect":
                    break
                text = message.get("text")
                if text is None:
                    # 下行只承载 JSON 文本帧：二进制/畸形消息 = 协议违规
                    logger.bind(session_id=TIMELINE_SESSION_ID).warning(
                        "web WS 下行收到非文本帧，按 1003 关闭")
                    await ws.close(code=ws_contract.WS_CLOSE_UNSUPPORTED,
                                   reason="下行只接受 JSON 文本帧")
                    break
                # 下行 interrupt（UI 打断入口）与上行同语义；其余客户端帧
                # 仍只承载 capture_result/capture_error 回帧
                if not await web._handle_downlink_text(TIMELINE_SESSION_ID, text):
                    web._capture.handle_text(TIMELINE_SESSION_ID, text)
        except WebSocketDisconnect:
            pass
        finally:
            web.hub.unregister(ws)
            logger.bind(session_id=TIMELINE_SESSION_ID).info("web WS 连接断开（注销）")

    @app.websocket("/stream/audio")
    async def stream_audio(ws: WebSocket) -> None:
        """WS /stream/audio（上行）：accept 后逐帧校验累积；ASR / 资产存储
        未装配 → 1013（reason 带 asr_not_configured / asr_key_missing /
        asr_config_invalid / asset_store_missing）；全局已有上行 → 1008
        （reason=uplink_busy，单路采集，先到者不受影响）。可选查询参数
        on_asr_failure=discard：识别失败/空结果直接丢弃（零落盘零落账零入队），
        在本连接发 speech_notice 后以 1000 + reason=结果短码关闭。"""
        if not await web._check_ws_token(ws):
            return   #  认证拒绝：4401 已发（deny-before-accept），零采集面
        discard_asr_failure = (
            str(ws.query_params.get(ws_contract.ASR_FAILURE_PARAM) or "").strip()
            == ws_contract.ASR_FAILURE_DISCARD
        )
        await ws.accept()
        if web._asr_client is None or web._asset_store is None:
            reason_code, why = web.asr_unavailable_notice()
            await web._uplink_close(ws, _uplink.CLOSE_UNAVAILABLE,
                                     TIMELINE_SESSION_ID, why,
                                     reason_code=reason_code)
            return
        if web._uplink_active:
            await web._uplink_close(ws, _uplink.CLOSE_POLICY,
                                     TIMELINE_SESSION_ID,
                                     "已有语音上行连接（全局单路），拒绝后者",
                                     reason_code=ws_contract.CLOSE_REASON_UPLINK_BUSY)
            return
        web._uplink_active = True
        discarded = False
        try:
            discarded = bool(await web._run_uplink(
                ws, TIMELINE_SESSION_ID, discard_asr_failure=discard_asr_failure))
        finally:
            # 先释放全局单路采集名额，再发丢弃通知——overlay 收到即可立即重开上行
            web._uplink_active = False
        if discarded:
            await web._emit_asr_discarded(TIMELINE_SESSION_ID)