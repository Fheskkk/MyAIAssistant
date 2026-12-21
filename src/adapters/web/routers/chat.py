"""adapters/web/routers/chat.py ——web 感官的对话、后台任务、会话分配与 WS 流路由注册面。

我是：协议转换层——handler 解析请求、调用注入的域服务或适配器方法、把结果
映射成 HTTP/WS 形状。我不是：业务实现（服务在各自单元；web 只持有鸭子面
注入的依赖）。

POST /chat 先落盘后入队（202 即返回）；任务族与会话分配是对话的伴随面；两条 WS（下行广播 /stream、上行采集
/stream/audio）只做帧协议转换。

本模块由 WebAdapter._register_routes() 按固定顺序调用：路径、方法、handler
函数名、注册顺序与拆分前逐条一致（路由快照测试守护；handler 名同时是
OpenAPI operationId 的来源）。A4 起 main 是唯一装配根，本层不再自装依赖。
"""

from __future__ import annotations

from loguru import logger

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from src.adapters.web import _CLIENT_MESSAGE_ID_RE, _uplink, new_session_id
from src.adapters.web import ws_contract
from src.adapters.web.errors import error_response


def register(app: FastAPI, web: "WebAdapter") -> None:
    """注册对话轮、后台任务、会话分配与两条 WS 流。"""
    @app.post("/chat")
    async def chat(payload: dict) -> JSONResponse:
        """POST /chat {session_id?, text} → 先落盘 → 后入队 → 202（"收到"
        即返回，处理是异步的）。缺省 session 新生成（ses_ 前缀）。
        降级态：主日志写失败 → 事件已 spool 保全，响应体带
        degraded=true（渠道可区分"已入主日志"与"已降级保全"），
        状态码仍 202——降级保全非失败；正常路径响应体无 degraded 键。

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
        text = str(body_in.get("text") or "").strip()
        session_id = body_in.get("session_id")
        action = body_in.get("interactive_action")
        library_id = body_in.get("library_id")
        # 移动端断线重试幂等键：同会话同键 = 同一条用户消息事实，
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
        if not session_id:
            # 缺省新生成：会话由本渠道
            # 创建 → 路由层预生成 sid 并先落 session_started（落盘不入箱，
            # 恒先于该会话首条消息落盘）；显式透传 ses_ 不重复声明
            # （跨渠道共享既有能力事件化后不变）。
            session_id = new_session_id()
            await web._declare_session_started(str(session_id))
        elif web._claim_pending_session(str(session_id)):
            #  /session 分配的 id 同属本渠道创建 → 首条
            # 消息前声明，之后同 id 不再重复
            await web._declare_session_started(str(session_id))
        if isinstance(action, dict) and action:
            _, consumed, confirm = await web._ingest_interactive_action(
                str(session_id), action)
            body: dict = {
                "session_id": str(session_id),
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
        if text.startswith("/") and await web._run_slash_command(
                str(session_id), text):
            return JSONResponse(
                {"session_id": str(session_id), "status": "accepted"},
                status_code=202,
            )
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
            session_id, text, library_id=library_id,
            client_message_id=client_message_id,
        )
        body: dict = {
            "session_id": event.session_id,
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
        """POST /chat/stop {session_id, turn_ref?} → 接受停止（信号已置位）。

        返回 accepted 仅代表停止请求已被内核接受；真正终态经 WS
        {"type":"run_state","state":"cancelled"} 在 turn_execution 落账后下发。
        """
        body_in = payload or {}
        session_id = str(body_in.get("session_id") or "").strip()
        if not session_id:
            return error_response("invalid_parameter", "session_id 必填")
        turn_ref = body_in.get("turn_ref")
        cancel = getattr(web._kernel_ref, "cancel", None)
        if not callable(cancel):
            return error_response("unavailable", "运行停止面缺席")
        accepted = cancel(session_id, str(turn_ref) if turn_ref else None)
        if accepted is None:
            return error_response("no_active_run", "无活动运行")
        return JSONResponse(accepted, status_code=202)

    # ----------------------------------------------------- 后台任务
    @app.post("/tasks")
    async def create_task(payload: dict) -> JSONResponse:
        """POST /tasks → 接受后台任务（202，任务 id 立即可查询）。

        接受事实在 service.create 内先落 background_task 事件，提交成功
        后才返回 202；执行由 TaskSupervisor 异步接管，不阻塞本响应。
        """
        service = web.task_service
        if service is None:
            return error_response("unavailable", "后台任务面缺席")
        body_in = payload or {}
        instruction = str(body_in.get("instruction") or "").strip()
        if not instruction:
            return error_response("invalid_parameter", "instruction 必填")
        session_id = body_in.get("session_id")
        session_id = str(session_id) if session_id else None
        try:
            record = await service.create(
                session_id=session_id,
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
                "session_id": record.session_id,
                "state": "accepted",
            },
            status_code=202,
        )

    @app.get("/tasks")
    async def list_tasks(session_id: str | None = None) -> JSONResponse:
        service = web.task_service
        if service is None:
            return error_response("unavailable", "后台任务面缺席")
        records = service.list(session_id) if session_id else service.list()
        return JSONResponse(
            {"tasks": [record.to_public_dict() for record in records]}
        )

    @app.get("/tasks/{task_id}")
    async def get_task(task_id: str) -> JSONResponse:
        service = web.task_service
        if service is None:
            return error_response("unavailable", "后台任务面缺席")
        record = service.get(task_id)
        if record is None:
            return error_response("task_not_found", "任务不存在")
        return JSONResponse(record.to_public_dict())

    @app.post("/tasks/{task_id}/cancel")
    async def cancel_task(task_id: str) -> JSONResponse:
        """取消被接受才返回 202；终态任务 409，未知任务 404。"""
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

    @app.post("/session")
    async def session_alloc() -> JSONResponse:
        """POST /session：只分配 session_id——零事件零入队；重复调用各自新 id。前端无会话首发：先拿 id → 建 WS → 再 POST
        /chat|/audio。分配的 id 记入有界「已分配未声明」集合，
        首条 /chat|/audio|/images 携该 id 时先落 session_started 再落 message
        （创建点）；分配未用 = 零事件。"""
        sid = new_session_id()
        web._remember_pending_session(sid)
        return JSONResponse({"session_id": sid}, status_code=201)

    @app.websocket("/stream/{session_id}")
    async def stream(ws: WebSocket, session_id: str) -> None:
        """WS /stream/{sid}：accept 即注册（连接注册不推迟到首客户端帧），
        逐 delta 帧推送；断连即注销（曾连接后不缓冲不重放）。：注册与首连前
        缓冲回放在帧锁内一步完成（回放帧严格先于此后的实时帧）。

        上行帧契约（.agent/docs/notes/design/ws-protocol.md）：只认 JSON 文本帧
        interrupt / capture_result / capture_error；未知 type、非 JSON 文本
        一律忽略且保持连接（前向兼容）；二进制帧不接受 → 1003 关闭。"""
        if not await web._check_ws_token(ws):
            return   #  认证拒绝：4401 已发（deny-before-accept），零注册零 accept
        await ws.accept()
        async with web._frame_lock():
            web.hub.register(session_id, ws)
            await web._replay_buffer(session_id, ws)
        logger.bind(session_id=session_id).info("web WS 连接建立")
        try:
            while True:
                message = await ws.receive()
                if message.get("type") == "websocket.disconnect":
                    break
                text = message.get("text")
                if text is None:
                    # 下行只承载 JSON 文本帧：二进制/畸形消息 = 协议违规
                    logger.bind(session_id=session_id).warning(
                        "web WS 下行收到非文本帧，按 1003 关闭")
                    await ws.close(code=ws_contract.WS_CLOSE_UNSUPPORTED,
                                   reason="下行只接受 JSON 文本帧")
                    break
                # 下行 interrupt（UI 打断入口）与上行同语义；其余客户端帧
                # 仍只承载 capture_result/capture_error 回帧
                if not await web._handle_downlink_text(session_id, text):
                    web._capture.handle_text(session_id, text)
        except WebSocketDisconnect:
            pass
        finally:
            web.hub.unregister(session_id, ws)
            logger.bind(session_id=session_id).info("web WS 连接断开（注销）")

    @app.websocket("/stream/{session_id}/audio")
    async def stream_audio(ws: WebSocket, session_id: str) -> None:
        """WS /stream/{sid}/audio（上行）：accept 后逐帧校验累积；ASR / 资产存储
        未装配 → 1013；同会话已有上行 → 1008（单路采集，先到者不受影响）。"""
        if not await web._check_ws_token(ws):
            return   #  认证拒绝：4401 已发（deny-before-accept），零采集面
        await ws.accept()
        if web._asr_client is None or web._asset_store is None:
            await web._uplink_close(ws, _uplink.CLOSE_UNAVAILABLE, session_id,
                                     "语音转写/资产存储未装配")
            return
        if session_id in web._uplinks:
            await web._uplink_close(ws, _uplink.CLOSE_POLICY, session_id,
                                     "同会话并发上行，拒绝后者")
            return
        web._uplinks.add(session_id)
        discarded = False
        try:
            discarded = bool(await web._run_uplink(ws, session_id))
        finally:
            # 先释放单路采集名额，再发丢弃通知——overlay 收到即可立即重开上行
            web._uplinks.discard(session_id)
        if discarded:
            await web._emit_asr_discarded(session_id)
