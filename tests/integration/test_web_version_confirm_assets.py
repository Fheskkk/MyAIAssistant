"""GET /version 的客户端最低版本门槛与自述头记录、确认请求帧、interactive_action
确认/拒绝回传、/assets 查询参数认证、旧接口废弃标记。

只用 tmp_path 合成数据；不需要 PostgreSQL/网络。
"""

from __future__ import annotations

import asyncio
import json

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.kernel.guardrails import ConfirmFlow
from src.storage.assets import AssetStore
from src.version import SERVER_VERSION
from tests._memory_event_store import MemoryEventStore


class FakeWS:
    """最小 WS 鸭子面：只记录下行文本帧。"""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(text)


def _adapter(tmp_path, *, confirm_flow=None, asset_store=None) -> WebAdapter:
    root = tmp_path / "data"
    root.mkdir(exist_ok=True)
    return WebAdapter(
        MemoryEventStore(root),
        asyncio.Queue(),
        confirm_flow=confirm_flow,
        asset_store=asset_store,
    )


def _confirm_flow(executed: list) -> ConfirmFlow:
    def executor(proposal):
        executed.append(proposal)
        return "ok"

    return ConfirmFlow(
        executors={"dangerous_op": executor},
        timeout=0.5,
    )


# ------------------------------------------------------------ GET /version


def test_version_reports_empty_min_client_versions_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("ASSISTANT_MIN_PC_VERSION", raising=False)
    monkeypatch.delenv("ASSISTANT_MIN_ANDROID_VERSION", raising=False)
    client = TestClient(_adapter(tmp_path).app)

    body = client.get("/version").json()

    assert body == {
        "version": SERVER_VERSION,
        "min_pc_version": "",
        "min_android_version": "",
    }


def test_version_min_client_versions_come_from_env_and_ignore_bad_values(
        tmp_path, monkeypatch):
    client = TestClient(_adapter(tmp_path).app)
    monkeypatch.setenv("ASSISTANT_MIN_PC_VERSION", "0.11.0")
    monkeypatch.setenv("ASSISTANT_MIN_ANDROID_VERSION", "bad value with spaces")

    body = client.get("/version").json()

    assert body["version"] == SERVER_VERSION
    assert body["min_pc_version"] == "0.11.0"
    assert body["min_android_version"] == ""   # 非法形态按「不限制」处理


def test_client_version_headers_are_recorded_without_changing_behavior(
        tmp_path, monkeypatch):
    monkeypatch.delenv("ASSISTANT_API_TOKEN", raising=False)
    adapter = _adapter(tmp_path)
    client = TestClient(adapter.app)

    response = client.get("/version", headers={
        "X-Client-Version": "0.10.0",
        "X-Client-Platform": "pc",
    })

    assert response.status_code == 200
    assert adapter._client_versions == {"pc": "0.10.0"}
    # 异常形态的头被忽略，不进记录、不影响请求
    client.get("/version", headers={"X-Client-Version": "a" * 200,
                                    "X-Client-Platform": "android"})
    assert adapter._client_versions == {"pc": "0.10.0", "android": ""}


# ------------------------------------------------------- 确认请求帧与回传


def test_propose_pushes_confirm_request_and_result_frames(tmp_path):
    executed: list = []
    flow = _confirm_flow(executed)
    adapter = _adapter(tmp_path, confirm_flow=flow)
    ws = FakeWS()
    adapter.hub.register(ws)

    async def scenario():
        pid = await flow.propose(
            "dangerous_op",
            {"session_id": "ses_c1", "kind": "intention_created",
             "payload": {"title": "笔记.md"}},
        )
        confirmed = await flow.confirm(pid, True)
        return pid, confirmed

    pid, confirmed = asyncio.run(scenario())

    assert confirmed is True
    assert len(executed) == 1
    request_frame = json.loads(ws.sent[0])
    assert request_frame["type"] == "confirm_request"
    assert request_frame["session_id"] == "ses_c1"
    assert request_frame["id"] == pid == request_frame["proposal_id"]
    assert request_frame["options"] == ["确认", "取消"]
    assert "笔记.md" in request_frame["question"]
    result_frame = json.loads(ws.sent[1])
    assert result_frame["type"] == "confirm_result"
    assert result_frame["status"] == "executed"


def test_proposal_without_session_is_still_broadcast_to_all_connections(tmp_path):
    """单时间线：确认帧广播给全部下行连接（无会话锚点的提案也广播，session_id 为 null）。"""
    executed: list = []
    flow = _confirm_flow(executed)
    adapter = _adapter(tmp_path, confirm_flow=flow)
    ws = FakeWS()
    adapter.hub.register(ws)

    async def scenario():
        return await flow.propose("dangerous_op", {"kind": "intention_created"})

    pid = asyncio.run(scenario())

    assert pid.startswith("prop_")
    request_frame = json.loads(ws.sent[0])
    assert request_frame["type"] == "confirm_request"
    assert request_frame["session_id"] is None
    assert request_frame["id"] == pid


def test_post_chat_interactive_action_confirms_and_skips_chat_loop(tmp_path):
    executed: list = []
    flow = _confirm_flow(executed)
    adapter = _adapter(tmp_path, confirm_flow=flow)
    client = TestClient(adapter.app)

    async def propose():
        return await flow.propose("dangerous_op", {
            "session_id": "ses_c2", "kind": "intention_cancelled"})

    pid = asyncio.run(propose())
    response = client.post("/chat", json={
        "interactive_action": {
            "payload": {"value": {"proposal_id": pid, "accepted": True}},
        },
    })

    assert response.status_code == 202, response.text
    assert response.json()["consumed"] is True
    assert len(executed) == 1
    assert flow.proposals[pid]["status"] == "executed"
    assert adapter._queue.qsize() == 0   # 已消费：不折用户消息进对话环


def test_post_chat_interactive_action_rejects_without_execution(tmp_path):
    executed: list = []
    flow = _confirm_flow(executed)
    adapter = _adapter(tmp_path, confirm_flow=flow)
    client = TestClient(adapter.app)

    async def propose():
        return await flow.propose("dangerous_op", {"session_id": "ses_c3"})

    pid = asyncio.run(propose())
    response = client.post("/chat", json={
        "interactive_action": {"payload": {"value": {"proposal_id": pid,
                                                     "accepted": False}}},
    })

    assert response.status_code == 202, response.text
    assert response.json()["consumed"] is True
    assert executed == []
    assert flow.proposals[pid]["status"] == "rejected"
    # 重复确认：幂等无效，不产生第二次执行
    again = client.post("/chat", json={
        "interactive_action": {"payload": {"value": {"proposal_id": pid,
                                                     "accepted": True}}},
    })
    assert again.json()["consumed"] is True
    assert executed == []


def test_post_chat_interactive_action_with_unknown_proposal_reports_expired(tmp_path):
    """配对不上的显式提案 id：已被确认流消费（不进对话环），回执 status=unknown。"""
    executed: list = []
    adapter = _adapter(tmp_path, confirm_flow=_confirm_flow(executed))
    client = TestClient(adapter.app)

    response = client.post("/chat", json={
        "interactive_action": {"payload": {"value": {"proposal_id": "prop_nope",
                                                     "accepted": True}}},
    })

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["consumed"] is True
    assert body["confirm"]["proposal_id"] == "prop_nope"
    assert body["confirm"]["status"] == "unknown"
    assert "未执行" in body["confirm"]["message"]
    assert executed == []
    assert adapter._queue.qsize() == 0   # 失效确认不折成用户发言进对话环


# ------------------------------------------------------- 安排变更通知卡片帧


def test_publish_intention_notice_broadcasts_created_card_to_all_connections(tmp_path):
    """添加安排的通知卡片：广播给全部下行连接，字段按契约（含可选 due_at/recur）。"""
    adapter = _adapter(tmp_path)
    ws1 = FakeWS()
    ws2 = FakeWS()
    adapter.hub.register(ws1)
    adapter.hub.register(ws2)

    delivered = asyncio.run(adapter.publish_intention_notice({
        "action": "created", "intention_id": "int_1", "title": "买牛奶",
        "horizon": "today", "due_at": "2026-12-28T18:00:00+08:00", "recur": "daily",
        "event_id": "evt_1", "ts": "2026-12-28T10:00:00+08:00",
    }))

    assert delivered is True
    assert ws1.sent == ws2.sent
    frame = json.loads(ws1.sent[0])
    assert frame == {
        "type": "intention_notice",
        "session_id": "timeline",
        "action": "created",
        "intention_id": "int_1",
        "title": "买牛奶",
        "horizon": "today",
        "due_at": "2026-12-28T18:00:00+08:00",
        "recur": "daily",
        "event_id": "evt_1",
        "ts": "2026-12-28T10:00:00+08:00",
    }


def test_publish_intention_notice_cancelled_card_carries_reason(tmp_path):
    adapter = _adapter(tmp_path)
    ws = FakeWS()
    adapter.hub.register(ws)

    delivered = asyncio.run(adapter.publish_intention_notice({
        "action": "cancelled", "intention_id": "int_1", "title": "医保方案",
        "horizon": "today", "reason": "不需要了",
    }))

    assert delivered is True
    frame = json.loads(ws.sent[0])
    assert frame["action"] == "cancelled"
    assert frame["reason"] == "不需要了"
    assert "due_at" not in frame and "recur" not in frame


def test_publish_intention_notice_skips_invalid_notice_and_no_connections(tmp_path):
    adapter = _adapter(tmp_path)
    ws = FakeWS()
    adapter.hub.register(ws)

    # 非法 action：不推任何帧
    assert asyncio.run(adapter.publish_intention_notice({
        "action": "updated", "intention_id": "int_1", "title": "买牛奶",
        "horizon": "today",
    })) is False
    assert ws.sent == []

    # 零连接：零送达、零异常（通知只是展示面，不阻塞落账）
    adapter.hub.unregister(ws)
    assert asyncio.run(adapter.publish_intention_notice({
        "action": "created", "intention_id": "int_1", "title": "买牛奶",
        "horizon": "today",
    })) is False


# ------------------------------------------------------------ /assets 认证


def test_assets_accept_bearer_header_and_query_token(tmp_path):
    store = AssetStore(tmp_path / "assets")
    ast_id = store.save(b"\x89PNG\r\n\x1a\nfake", "png")
    adapter = _adapter(tmp_path, asset_store=store)
    adapter.api_token = "secret-token"
    client = TestClient(adapter.app)

    assert client.get(f"/assets/{ast_id}").status_code == 401
    assert client.get(f"/assets/{ast_id}?token=wrong").status_code == 401

    by_header = client.get(f"/assets/{ast_id}",
                           headers={"Authorization": "Bearer secret-token"})
    assert by_header.status_code == 200
    assert by_header.content == b"\x89PNG\r\n\x1a\nfake"

    by_query = client.get(f"/assets/{ast_id}?token=secret-token")
    assert by_query.status_code == 200
    # 查询参数通道只对资产读面开口：其他端点仍只认 Authorization 头
    assert client.get("/config?token=secret-token").status_code == 401


# ------------------------------------------------------------ 旧接口标记


def test_legacy_files_routes_are_removed_and_absent_from_openapi(tmp_path):
    client = TestClient(_adapter(tmp_path).app)

    # 文档面出厂不注册（ASSISTANT_WEB_DOCS 默认关）：直接读 app 的 schema
    paths = client.app.openapi()["paths"]

    assert "/files" not in paths
    assert "/files/{kb_id}" not in paths
    assert "/files/{kb_id}/promote" not in paths
    assert "/knowledge/files/{doc_id}/promote" not in paths
    # 旧入口已整体删除：访问按未知路径 404，不再有 410 兼容声明或第二套实现
    legacy = client.post("/files", headers={"Authorization": "Bearer secret-token"})
    assert legacy.status_code == 404
    assert legacy.json()["error"] == "not_found"
    # 现行客户端主路（全局时间线）不受旧资料面下线影响
    assert not paths["/history"]["get"].get("deprecated")
