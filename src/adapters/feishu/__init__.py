"""adapters/feishu/ ——飞书感官：webhook 验签 → 消息转译 → 先落盘后入队；
kernel 渲染回调 → 卡片缓冲（生成完成后一次发出）→ delivery 留痕；交互回调与
/continue 摘要衔接。

 我是：感官（生产者 + 渲染消费者）——
把飞书单聊消息的事实写进档案并投进信箱，把认知环路由到本渠道的输出折成卡片
发回飞书。我不是：认知（kernel）、不做群聊（红线：单聊 webhook，chat_type=group
直接忽略）、不读投影（arch ：feishu 依赖 events + kernel，**无 projections**
——/continue 摘要必经 kernel 取得）。

先落盘后入队（与 terminal 同序）：webhook 验签通过后
append 进 T0 的那一刻起就是事实——崩在两步之间事件已躺在档案里，重启捞得回
来；验签失败 403 且不 append 任何事件。

卡片一次发出：飞书无流式 API，语义降级为"生成完成后一次发出"——
render 只把 delta 缓进会话缓冲，流终结（delta=None chunk / final=True 附着 /
kernel 流收尾 flush 缝）才整卡发送；红线：卡片不携带历史消息全文（只发本轮
产出文本 / 折叠态摘要）。

delivery 留痕（ 口径统一）：每次发送成功 append 一条 delivery
——message_id = 本轮 assistant 事件 event_id（事件锚点主口径，经
kernel_ref 的 round_assistant_event_id 查询缝取得）+ platform_message_id = 飞书
平台消息 id（发送响应返回）+ channel/card_id——双键分离（事件锚点 ≠ 平台 id）。
发送失败重试 2 次后日志放弃（共 3 次尝试），不阻塞
kernel、不留 delivery（未送达不是事实）。锚点时序：mock 流尾终结 chunk 触发的
冲刷先于 assistant 落账（认知环 async-for 体内）——锚点未就绪时回执挂起
（_pending_receipts），待 kernel 流收尾冲刷缝（handle_message 落账后的 ChannelSink.flush_via）
补落；真实 provider 流尾无终结 chunk，发送与回执同缝一次完成。

事件面：interactive_action（卡片按钮 → 事件 → 入队，与消息同一条舞，
kernel 按消息处理）；command（/new 轮换随身默认会话、/continue 衔接——斜杠
命令不进对话流）；随身默认会话（错误与边界：飞书消息进默认会话，可 /new 开新
会话）。session 生命周期声明：随身默认会话建立与 /new
轮换即落一条 session_started（channel="feishu"），落盘不入箱。验签算法
= 飞书开放平台口径 sha256(timestamp + nonce + encrypt_key + body)（hex），key
注入缝 = 构造 kw encrypt_key > feishu_api.encrypt_key 属性 >
api.verify_signature 委托（的三层注入面）。

主动推送收件人（注入缝）：webhook 入站学习会话 → 对端 open_id 绑定
（_peer_open_id / _last_peer_open_id）；主动推送（无入站锚点）按 会话绑定 >
默认会话绑定 > 最近对端 > 构造 kw default_receive_id（装配根
ASSISTANT_FEISHU_OPEN_ID env）链解析 receive_id 随发送调用传递；全落空 = 薄客户端
显式 raise（重试放弃路径可诊断）——Mock 面与真机面共用同一
发送代码路径。

外部 API 走薄客户端（FeishuAPI，httpx 形态， 契约第 4 参整体可 mock）
——不引入重 SDK。
"""

from __future__ import annotations

import hashlib
import hmac
import inspect
import json
from collections.abc import Mapping
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from loguru import logger

from src.events import new_event, new_session_id
from src.storage.spool import spool_append
from src.version import SERVER_VERSION

# 发送重试口径（错误与边界：失败重试 2 次后日志放弃 → 共 3 次尝试）
_SEND_ATTEMPTS = 3
# 卡片标题缺省（render 缓冲未携带 title 附着时）
_DEFAULT_CARD_TITLE = "AI助手"


# ----------------------------------------------------------------- 卡片构造


def build_card(
    text: str,
    *,
    title: str = _DEFAULT_CARD_TITLE,
    note: str | None = None,
    buttons: list[dict] | None = None,
) -> dict:
    """lark 交互卡片（schema 1.0 形态，开放平台 im 卡片消息体）。正文只承载
    传入文本——历史全文不进卡片（红线：摘要 + 会话跳转）。"""
    elements: list[dict] = [{"tag": "markdown", "content": text}]
    if note:
        elements.append(
            {"tag": "note", "elements": [{"tag": "plain_text", "content": note}]}
        )
    if buttons:
        elements.append({"tag": "action", "actions": list(buttons)})
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": title}, "template": "blue"},
        "elements": elements,
    }


def card_button(label: str, action_id: str, session_id: str | None = None) -> dict:
    """卡片按钮（会话跳转的承载形态：value 携 action_id + session_id——回点按钮
    即回原会话， 的"跳转"面）。"""
    value: dict = {"action_id": action_id}
    if session_id:
        value["session_id"] = session_id
    return {
        "tag": "button",
        "text": {"tag": "plain_text", "content": label},
        "type": "primary",
        "value": value,
    }


def _resp_field(resp: object, name: str) -> str:
    """发送响应字段归一（鸭子面）：attr → 顶层 dict 键 → data 子键，取到即止。"""
    value = getattr(resp, name, None)
    if not value and isinstance(resp, Mapping):
        value = resp.get(name)
    if not value and isinstance(resp, Mapping):
        data = resp.get("data")
        if isinstance(data, Mapping):
            value = data.get(name)
    return str(value) if value else ""


# ----------------------------------------------------------------- 薄客户端


class FeishuAPI:
    """飞书开放平台薄客户端（httpx 形态； 契约 feishu_api 参的真实形态，
    测试以整体 mock 替换——适配面就是本类的方法集）。

    验签 = sha256(timestamp + nonce + encrypt_key + body) hex（开放平台事件
    订阅口径）；send_card：message_id 在场 = 回执该消息（reply），缺席 = 主动
    推送（receive_id 必需）。token 懒取随实例缓存。
    """

    def __init__(
        self,
        app_id: str = "",
        app_secret: str = "",
        encrypt_key: str = "",
        base_url: str = "https://open.feishu.cn",
        timeout: float = 10.0,
    ) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self.encrypt_key = encrypt_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._token: str | None = None

    def verify_signature(self, signature: str, timestamp: str, nonce: str,
                         body: str) -> bool:
        if not self.encrypt_key:
            return False  # 无 key 无法验签 → 保守拒绝（宁失消息不收伪造）
        expected = hashlib.sha256(
            f"{timestamp}{nonce}{self.encrypt_key}{body}".encode("utf-8")
        ).hexdigest()
        return hmac.compare_digest(expected, str(signature or ""))

    async def _tenant_access_token(self) -> str:
        if self._token:
            return self._token
        async with httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout) as client:
            response = await client.post(
                "/open-apis/auth/v3/tenant_access_token/internal",
                json={"app_id": self.app_id, "app_secret": self.app_secret},
            )
            response.raise_for_status()
            data = response.json()
        self._token = str(data.get("tenant_access_token") or "")
        if not self._token:
            raise RuntimeError(f"飞书 tenant_access_token 获取失败：{data.get('msg')!r}")
        return self._token

    async def send_card(self, card: dict, message_id: str | None = None,
                        receive_id: str | None = None,
                        receive_id_type: str = "open_id") -> dict:
        """发卡片：message_id 在场 = 回执（reply 端点）；否则主动推送
        （receive_id 必需——缺失显式 raise，重试放弃路径可诊断；校验先行于
        取 token，零网络面）。"""
        if not message_id and not receive_id:
            raise ValueError(
                "飞书主动推送缺 receive_id：无入站锚点且会话绑定/默认收件人"
                "（ASSISTANT_FEISHU_OPEN_ID）均未命中，无法定位目标会话"
            )
        token = await self._tenant_access_token()
        content = json.dumps(card, ensure_ascii=False)
        if message_id:
            path = f"/open-apis/im/v1/messages/{message_id}/reply"
            body: dict = {"msg_type": "interactive", "content": content}
        else:
            path = f"/open-apis/im/v1/messages?receive_id_type={receive_id_type}"
            body = {"receive_id": receive_id, "msg_type": "interactive",
                    "content": content}
        async with httpx.AsyncClient(base_url=self._base_url, timeout=self._timeout) as client:
            response = await client.post(
                path, json=body, headers={"Authorization": f"Bearer {token}"}
            )
            response.raise_for_status()
            return response.json()


# ----------------------------------------------------------------- 请求体转译


def translate_text_message(body: dict) -> dict | None:
    """webhook 文本消息 → 归一视图（三形态，报告 -1）：

    - lark event v2 规范形态（schema 2.0）：event.message.content 内嵌 JSON 文本；
    - v1 形态：顶层 message.content；
    - 简化形态：顶层 {type: "text", text}。
    非文本/无法转译 → None（调用方零事件响应）。
    """
    event = body.get("event") if isinstance(body.get("event"), dict) else {}
    message = (
        body.get("message")
        if isinstance(body.get("message"), dict)
        else event.get("message")
    )
    if isinstance(message, dict):
        content = message.get("content")
        text = ""
        if isinstance(content, str) and content.strip():
            try:
                parsed = json.loads(content)
            except ValueError:
                text = content
            else:
                text = str(parsed.get("text") or "") if isinstance(parsed, dict) else ""
        elif isinstance(content, dict):
            text = str(content.get("text") or "")
        elif isinstance(message.get("text"), str):
            text = message["text"]
        if not text and body.get("type") == "text" and isinstance(body.get("text"), str):
            text = body["text"]
        return {
            "message_id": str(message.get("message_id") or body.get("message_id") or ""),
            "text": text,
            "chat_type": str(message.get("chat_type") or body.get("chat_type") or "p2p"),
            "open_id": str(
                (event.get("sender") or {}).get("sender_id", {}).get("open_id", "")
                if isinstance(event.get("sender"), dict)
                else ""
            ),
        }
    if body.get("type") == "text" and isinstance(body.get("text"), str):
        return {
            "message_id": str(body.get("message_id") or ""),
            "text": body["text"],
            "chat_type": str(body.get("chat_type") or "p2p"),
            "open_id": "",
        }
    return None


def translate_card_action(body: dict) -> dict | None:
    """卡片交互回调 → 归一视图（两候选，报告 -1）：

    - lark card.action.trigger（schema 2.0）：event.action.value 携按钮 value；
    - 简化形态：顶层 {type: "card_action_trigger", action: {value}}。
    value 内 action_id 是必行事由（interactive_action.action_id），value
    整体即 payload；value.session_id / context.open_message_id 服务会话定位。
    非交互回调 → None。
    """
    event = body.get("event") if isinstance(body.get("event"), dict) else {}
    action = event.get("action") if isinstance(event.get("action"), dict) else None
    action = action if isinstance(action, dict) else (
        body.get("action") if isinstance(body.get("action"), dict) else None
    )
    if action is None and str(body.get("type") or "") not in ("card_action_trigger",):
        return None
    if action is None:
        return None
    value = action.get("value")
    payload = value if isinstance(value, dict) else {"value": value}
    action_id = str(payload.get("action_id") or action.get("name") or "")
    if not action_id:
        return None
    context = event.get("context") if isinstance(event.get("context"), dict) else {}
    return {
        "action_id": action_id,
        "payload": payload,
        "session_id": payload.get("session_id"),
        "open_message_id": str(context.get("open_message_id") or ""),
    }


def _lower_headers(headers: Mapping) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in headers.items()}


# ----------------------------------------------------------------- 感官主体


class FeishuAdapter:
    """飞书感官（接口契约冻结 4 参：FeishuAdapter(storage, queue,
    kernel_ref, feishu_api)）。

    storage：T0 唯一写入口；queue：信箱；kernel_ref：认知内核引用（/continue
    摘要经 kernel 取得，arch 无 projections）；feishu_api：薄客户端（整体
    可 mock）；encrypt_key/verification_key/verification_token：验签 key 注入
    缝（任一形态即可绿，——缺省回落 feishu_api.encrypt_key 属性）；
    default_receive_id：主动推送默认收件人注入缝（装配根
    经 ASSISTANT_FEISHU_OPEN_ID env 注入，无会话绑定时兜底）。
    """

    def __init__(self, storage, queue, kernel_ref=None, feishu_api=None, api=None,
                 encrypt_key=None, verification_key=None,
                 verification_token=None, default_receive_id=None) -> None:
        self._storage = storage
        self._queue = queue
        self._kernel_ref = kernel_ref
        self._api = feishu_api if feishu_api is not None else api
        if self._api is None:
            self._api = FeishuAPI()
        self._encrypt_key = (
            encrypt_key or verification_key or ""
        ) or str(getattr(self._api, "encrypt_key", "") or "")
        self._verification_token = str(verification_token or "")
        self._app = FastAPI(title="assistant feishu", version=SERVER_VERSION)
        # 随身默认会话（错误与边界：飞书消息进默认会话，/new 轮换）
        self._default_session: str | None = None
        # 本进程新建、尚待落 session_started 的会话：
        # _default_session_id 是同步面（惰性生成），append 的 await 面在 ingest
        # 路径补写——pending 指向"本适配器亲手建"的会话，显式 sid（按钮跳转
        # 等他建会话）不声明（写者只声明自己建的会话，不重复声明既有会话）。
        self._pending_started_sid: str | None = None
        # 卡片缓冲（会话 → delta 片段）与卡片元数据（title/buttons 附着）
        self._buffers: dict[str | None, list[str]] = {}
        self._card_meta: dict[str | None, dict] = {}
        # 会话 → 最近入站消息 id（卡片回执 reply 的绑定面）
        self._last_inbound: dict[str | None, str] = {}
        # 已发送待锚定的回执挂起面：sid → {platform_message_id, card_id}
        # ——终结 chunk 冲刷先于 assistant 落账（认知环 async-for 体内）时锚点
        # 未就绪，回执挂起待 kernel 流收尾冲刷缝补落；新发送覆盖同会话旧挂起
        # （流产轮的挂起随新卡作废——无锚点回执不跨轮存活）。
        self._pending_receipts: dict[str | None, dict] = {}
        # 会话 → 对端 open_id 绑定（webhook 入站学习；主动推送收件人解析源）
        self._peer_open_id: dict[str, str] = {}
        # 最近入站对端 open_id（单用户随身：/new 轮换后默认会话尚无绑定时兜底）
        self._last_peer_open_id: str | None = None
        # 主动推送默认收件人注入缝（装配根 ASSISTANT_FEISHU_OPEN_ID env → 构造 kw）
        self._default_receive_id = str(default_receive_id or "")
        # 最近一次入站的降级态（degraded ack：_ingest_text 置位，webhook
        # 应答读取——webhook 语义下单请求串行，调用与读取无并发窗口）
        self._last_degraded = False
        self._register_routes()

    # ------------------------------------------------------------- 装配缝

    @property
    def app(self) -> FastAPI:
        """ASGI app（webhook 面的发现形态）。"""
        return self._app

    async def serve(self, host: str = "127.0.0.1", port: int = 8801) -> None:
        """装配根常驻任务：uvicorn 承载 webhook（测试经 ASGI 直驱，不经此）。"""
        import uvicorn  # 惰性导入（同 web 感官口径）

        config = uvicorn.Config(self._app, host=host, port=port, log_level="warning")
        await uvicorn.Server(config).serve()

    def _register_routes(self) -> None:
        app = self._app

        @app.post("/feishu/webhook")
        async def webhook(request: Request) -> JSONResponse:
            """webhook 接收（接口契约）：验签 → 转译 → append → 入队。

            顺序：url_challenge 订阅握手直通（无事件语义）→ 验签（失败 403 且
            零 append）→ 卡片交互回调（interactive_action 事件）→
            文本消息（斜杠命令走 command，其余 message，均先落盘后入队）。
            """
            raw = (await request.body()).decode("utf-8", "replace")
            try:
                body = json.loads(raw)
            except ValueError:
                body = {}
            if not isinstance(body, dict):
                return JSONResponse({"code": 400, "msg": "请求体不是 JSON 对象"},
                                    status_code=400)
            if body.get("type") == "url_challenge":
                # 开放平台订阅握手：原样回 challenge（无事件语义，不验签不落账）
                return JSONResponse({"challenge": str(body.get("challenge") or "")})
            if not self._verify_signature(request.headers, raw):
                logger.warning("飞书 webhook 验签失败（403，零事件）")
                return JSONResponse({"code": 403, "msg": "signature verification failed"},
                                    status_code=403)
            action = translate_card_action(body)
            if action is not None:
                await self._ingest_action(action)
                return JSONResponse({"code": 0})
            info = translate_text_message(body)
            if info is None:
                return JSONResponse({"code": 0, "msg": "unsupported event"})
            if info["chat_type"] not in ("", "p2p"):
                # 红线：不做飞书群聊（单聊 webhook）——非单聊忽略不落账
                logger.bind(chat_type=info["chat_type"]).info(
                    "飞书 webhook 非单聊消息，忽略（不做群聊）"
                )
                return JSONResponse({"code": 0, "msg": "group chat ignored"})
            text = info["text"].strip()
            if not text:
                return JSONResponse({"code": 0, "msg": "empty text"})
            self._last_degraded = False  # 每请求重置（降级态只属于本条入站）
            if text.startswith("/"):
                await self._ingest_command(text, info["message_id"], info["open_id"])
            else:
                await self._ingest_text(text, info["message_id"], info["open_id"])
            if self._last_degraded:
                # 降级 ack（防线②）：主日志写失败，事件已 spool
                # 保全——响应体带降级标记（渠道可区分"已入主日志"与"已降级保全"），
                # 状态码仍 200（降级保全非失败）。
                return JSONResponse({"code": 0, "degraded": True})
            return JSONResponse({"code": 0})

    # ------------------------------------------------------------- 验签

    def _verify_signature(self, headers: Mapping, body: str) -> bool:
        """签名校验：无签名头 → False；有 key → sha256(ts+nonce+
        key+body) 恒等比较；无 key 注入 → 委托 feishu_api 验签族方法（B2 注入
        缝第三层）。key 来源：构造 kw > feishu_api.encrypt_key 属性。"""
        normalized = _lower_headers(headers)
        signature = normalized.get("x-lark-signature", "")
        if not signature:
            return False
        timestamp = normalized.get("x-lark-request-timestamp", "")
        nonce = normalized.get("x-lark-request-nonce", "")
        if self._encrypt_key:
            expected = hashlib.sha256(
                f"{timestamp}{nonce}{self._encrypt_key}{body}".encode("utf-8")
            ).hexdigest()
            return hmac.compare_digest(expected, signature)
        verifier = getattr(self._api, "verify_signature", None)
        if callable(verifier):
            try:
                return bool(verifier(signature, timestamp, nonce, body))
            except Exception as exc:  # noqa: BLE001 — 验签失败面 = 拒绝（保守）
                logger.warning("飞书验签委托调用失败（按拒绝处理）：{}", exc)
                return False
        return False

    # ------------------------------------------------------- 信箱生产

    def _default_session_id(self) -> str:
        """随身默认会话（惰性生成，ses_ 前缀）——飞书消息的归属地。
        本进程新建时置 pending（session_started 由 ingest 路径的 await
        面补写——本方法保持同步，调用方拿到 sid 后随即 declare）。"""
        if self._default_session is None:
            self._default_session = new_session_id()
            self._pending_started_sid = self._default_session
            logger.bind(session_id=self._default_session).info("随身默认会话已建立")
        return self._default_session

    async def _declare_session_started(self, sid: str) -> None:
        """session_started 落账：随身默认
        会话建立与 /new 轮换即声明（channel="feishu"），session_id 与后续消息
        同源。只声明 pending 命中的会话（本适配器亲手建）——每会话恰一条；
        落盘不入箱（声明不是认知输入）；主日志写失败走 spool 降级
        （防线②同款，spool 也失败原样上抛——数据神圣）。"""
        if sid != self._pending_started_sid:
            return
        self._pending_started_sid = None
        event = new_event("session_started", sid, channel="feishu")
        try:
            await self._storage.append(event)
        except OSError:
            root = getattr(self._storage, "root", None)
            if root is None:
                raise
            await spool_append(Path(root), event)
        logger.bind(session_id=sid, event_id=event.event_id).info(
            "飞书会话 session_started 已落账（建会话时点声明）"
        )

    def _bind_peer(self, sid: str, open_id: str) -> None:
        """会话 → 对端 open_id 绑定（webhook 入站学习）——
        主动推送收件人的会话绑定状态；最近对端随身兜底同帧更新。"""
        self._peer_open_id[sid] = str(open_id)
        self._last_peer_open_id = str(open_id)

    async def _ingest_text(self, text: str, message_id: str, open_id: str = ""):
        """飞书消息 → T0 事实：①append 先落盘 → ②queue.put 后入队（顺序不可反，
          的飞书半）；channel=feishu 固定（渠道区分来源）。
        message_id/open_id 分别进回执绑定面与主动推送收件人绑定面。
        降级分支（防线②）：主日志 append 抛 OSError → spool 落盘（仍先于
        入队， 扩展口径"先落盘（含 spool）后入队"）+ 置降级态（webhook
        应答带 degraded 标记）+ 事件照常入队（降级非停机）；spool 也失败 →
        OSError 原样上抛（数据神圣，响应面归 ASGI 层）。"""
        sid = self._default_session_id()
        await self._declare_session_started(sid) # 建会话即声明（先于消息落盘）
        if message_id:
            self._last_inbound[sid] = message_id  # 卡片回执绑定面
        if open_id:
            self._bind_peer(sid, open_id)  # 主动推送收件人绑定面
        event = new_event(
            "message",
            sid,
            role="user",
            content=text,
            channel="feishu",
            message_id=message_id,
        )
        try:
            await self._storage.append(event)  # ① 先落盘（此后该输入已是事实）
        except OSError:
            # 降级落盘（防线②）：存储面没有 root 时无法降级，原样上抛不静默。
            root = getattr(self._storage, "root", None)
            if root is None:
                raise
            await spool_append(Path(root), event)  # ①' 降级落盘（先于入队）
            self._last_degraded = True
            await self._queue.put(event)           # ② 降级仍入队（awaited put）
            logger.bind(session_id=sid, event_id=event.event_id).warning(
                "飞书消息主日志写失败，已降级保全至 spool（degraded ack）"
            )
            return event
        self._queue.put_nowait(event)      # ② 后入队（认知环消费；无界信箱即刻入列）
        logger.bind(session_id=sid, event_id=event.event_id).info("飞书消息已落盘入队")
        return event

    async def _ingest_command(self, text: str, message_id: str, open_id: str = ""):
        """斜杠命令 → command 事件（不进对话流）。/new 语义 =
        轮换随身默认会话（其后消息落新会话，错误与边界），在命令入队后生效。"""
        tokens = text[1:].split()
        name = tokens[0] if tokens else ""
        sid = self._default_session_id()
        await self._declare_session_started(sid) # 建会话即声明
        if message_id:
            self._last_inbound[sid] = message_id
        if open_id:
            self._bind_peer(sid, open_id)  # 主动推送收件人绑定面（同消息口径）
        event = new_event(
            "command",
            sid,
            name=name,
            args={"raw": " ".join(tokens[1:])},
            result_summary=f"飞书斜杠命令 /{name}",
            channel="feishu",
            message_id=message_id,
        )
        await self._storage.append(event)  # ① 先落盘
        self._queue.put_nowait(event)      # ② 后入队（kernel 命令面消费）
        if name == "new":
            self._default_session = new_session_id()
            self._pending_started_sid = self._default_session # 轮换即新会话建立
            logger.bind(session_id=self._default_session).info(
                "/new 命令：随身默认会话已轮换"
            )
            await self._declare_session_started(self._default_session)
        return event

    async def _ingest_action(self, action: dict):
        """卡片按钮 → interactive_action 事件（事件 → 入队，与消息
        同一条舞；按钮点击本身不产生 message）。会话定位：按钮 value.session_id
        （会话跳转承载，B5）> 随身默认会话。"""
        sid = action.get("session_id")
        sid = str(sid) if isinstance(sid, str) and sid else self._default_session_id()
        await self._declare_session_started(sid) # 缺省回退路径新建会话即声明
        if action.get("open_message_id"):
            self._last_inbound[sid] = action["open_message_id"]
        event = new_event(
            "interactive_action",
            sid,
            action_id=action["action_id"],
            payload=action["payload"],
            channel="feishu",
        )
        await self._storage.append(event)  # ① 先落盘
        self._queue.put_nowait(event)      # ② 后入队（kernel 按消息处理）
        logger.bind(session_id=sid, event_id=event.event_id).info(
            "卡片交互已落盘入队（action_id={}）", action["action_id"]
        )
        return event

    # ------------------------------------------------------------- 渲染消费

    async def render(self, chunk, session_id: str | None = None,
                     channel: str | None = None) -> None:
        """注册表消费入口（kernel 侧回调）：delta 缓进会话缓冲——飞书无流式
        API，语义降级为生成完成后一次发出。终结信号：delta=None
        chunk（mock 流尾占位）或 chunk.final=True（kernel 单 chunk 完整消息：
        proactive/摘要）。chunk.title/buttons 附着进卡片元数据（summary 卡）。"""
        sid = session_id or getattr(chunk, "session_id", None)
        delta = getattr(chunk, "delta", None)
        if isinstance(delta, str) and delta:
            self._buffers.setdefault(sid, []).append(delta)
        title = getattr(chunk, "title", None)
        buttons = getattr(chunk, "buttons", None)
        if title or buttons:
            meta = self._card_meta.setdefault(sid, {})
            if title:
                meta["title"] = str(title)
            if buttons:
                meta["buttons"] = list(buttons)
        if delta is None or getattr(chunk, "final", False):
            await self.flush(sid)

    async def flush(self, session_id: str | None = None) -> None:
        """生成完成冲刷缝（kernel 流收尾 / 测试探针形态容忍）：session_id 给定
        冲该会话；None = 全部缓冲 + 全部待锚定回执（探针 fn()/fn(None) 语义）。
        空缓冲且无挂起回执 noop——终结 chunk 与 kernel 冲刷缝双触发只发一卡、
        只落一条回执。"""
        if session_id is None:
            targets = list(dict.fromkeys([*self._buffers, *self._pending_receipts]))
            for sid in targets:
                await self._flush_one(sid)
            return
        await self._flush_one(session_id)

    def _resolve_receive_id(self, sid: str | None) -> str:
        """主动推送收件人解析链（注入缝）：会话绑定 > 默认会话绑定 >
        最近对端（单用户随身，/new 轮换不丢机主）> 构造注入默认收件人
        （ASSISTANT_FEISHU_OPEN_ID）；全落空 = 空串（薄客户端显式 raise——重试
        放弃路径可诊断，Mock 面与真机面共用同一发送代码路径）。"""
        for candidate in (
            self._peer_open_id.get(sid) if sid else None,
            self._peer_open_id.get(self._default_session),
            self._last_peer_open_id,
            self._default_receive_id,
        ):
            if candidate:
                return str(candidate)
        return ""

    async def _flush_one(self, sid: str | None) -> None:
        """整卡发送 → delivery 留痕（双键口径）：一次发出；
        发送成功 → delivery 双键齐——message_id = 本轮 assistant 事件 event_id
        （事件锚点主口径）+ platform_message_id = 飞书平台消息 id
        （发送响应返回）+ channel/card_id；重试 2 次后放弃 = 不留 delivery
        （卡片未送达不是事实）。

        锚点时序（终结 chunk 冲刷与 kernel 冲刷缝双触发的落账面）：终结 chunk
        触发的冲刷先于 assistant 落账（认知环 async-for 体内）——锚点未就绪时
        回执挂起（_pending_receipts），待 kernel 流收尾冲刷缝补落；真实 provider
        流尾无终结 chunk，发送与回执同缝一次完成。无新卡时仅在有挂起回执时
        续办（kernel 冲刷缝的第二半——空缓冲 noop 语义不变）。"""
        pieces = self._buffers.pop(sid, None)
        meta = self._card_meta.pop(sid, None) or {}
        if not pieces:
            await self._emit_receipt(sid)  # 无新卡：仅当有挂起回执待锚定
            return
        text = "".join(pieces)
        card = build_card(
            text,
            title=str(meta.get("title") or _DEFAULT_CARD_TITLE),
            buttons=meta.get("buttons"),
        )
        inbound = self._last_inbound.get(sid) or None
        resp = await self._send_card_with_retry(
            card, inbound,
            receive_id=None if inbound else self._resolve_receive_id(sid),
        )
        if resp is None:
            return  # 放弃路径（已日志）：无 delivery、不阻塞认知环
        # 双键：platform_message_id = 发送响应返回的平台消息 id
        #（卡片自身的平台事实；回执 reply 形态响应缺 message_id 时兜底入站锚点）
        self._pending_receipts[sid] = {  # 新发送覆盖旧挂起（流产轮作废面）
            "platform_message_id": _resp_field(resp, "message_id") or inbound or "",
            "card_id": _resp_field(resp, "card_id"),
        }
        await self._emit_receipt(sid)

    async def _emit_receipt(self, sid: str | None) -> None:
        """delivery 落账：锚点就绪才落（无锚点即无回执——流中断轮/
        命令面无 assistant 事件，未锚定的事实不虚构）；锚点未就绪保持挂起，
        待 kernel 流收尾冲刷缝补落。双键：message_id = 事件锚点（主口径）+
        platform_message_id = 平台消息 id；落盘不入信箱（自产事件只落盘）；
        主日志写失败走 spool 降级（防线②同款，spool 也失败原样上抛）。"""
        pending = self._pending_receipts.get(sid)
        if not pending:
            return
        anchor = await self._resolve_anchor(sid)
        if not anchor:
            return  # 锚点未就绪（assistant 尚未落账）——挂起待 kernel 冲刷缝
        self._pending_receipts.pop(sid, None)
        delivery = new_event(
            "delivery",
            sid,
            message_id=anchor,
            channel="feishu",
            card_id=str(pending.get("card_id") or ""),
            platform_message_id=str(pending.get("platform_message_id") or ""),
        )
        try:
            await self._storage.append(delivery)
        except OSError:
            root = getattr(self._storage, "root", None)
            if root is None:
                raise
            await spool_append(Path(root), delivery)  # 降级保全（回执仍不入信箱）
        logger.bind(session_id=sid, event_id=delivery.event_id).info(
            "飞书卡片已发送并留痕（message_id=事件锚点，platform_message_id={}）",
            pending.get("platform_message_id"),
        )

    async def _resolve_anchor(self, sid: str | None) -> str:
        """本轮 assistant 事件锚点查询（kernel_ref 缝， 主口径取数面）：
        同步/协程返回形态皆容忍（真 kernel 为同步只读；惰性替身返回协程）。
        查询缺席/失败 = 空串（无锚点即无回执——不阻塞、不虚构、发送路径零影响）。"""
        getter = getattr(self._kernel_ref, "round_assistant_event_id", None)
        if not callable(getter):
            return ""
        try:
            value = getter(sid)
            if inspect.isawaitable(value):
                value = await value
        except Exception as exc:  # noqa: BLE001 — 锚点查询失败 = 无回执
            logger.bind(session_id=sid).debug("回执锚点查询失败（不落回执）：{}", exc)
            return ""
        return str(value) if isinstance(value, str) and value else ""

    async def _send_card_with_retry(self, card: dict, inbound: str | None,
                                    receive_id: str | None = None):
        """发送 + 重试边界（错误与边界）：失败重试 2 次后日志放弃
        （共 3 次尝试）；api 面同步/异步皆容忍（mock 同步、薄客户端异步）。
        回执路径（inbound 在场）锚定入站消息；主动推送路径携带解析所得
        receive_id（注入缝——缺失时薄客户端显式 raise，放弃可诊断）。"""
        last_exc: BaseException | None = None
        for attempt in range(1, _SEND_ATTEMPTS + 1):
            try:
                if inbound:
                    result = self._api.send_card(card, message_id=inbound)
                else:
                    result = self._api.send_card(card, receive_id=receive_id)
                if hasattr(result, "__await__"):
                    result = await result
                return result
            except Exception as exc:  # noqa: BLE001 — 失败面：重试后放弃
                last_exc = exc
                logger.bind(attempt=attempt).warning(
                    "飞书卡片发送失败（第 {}/{} 次）：{}", attempt, _SEND_ATTEMPTS, exc
                )
        logger.error("飞书卡片发送放弃（重试 2 次后，不阻塞认知环）：{!r}", last_exc)
        return None
