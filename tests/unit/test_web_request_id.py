"""请求编号（P1-5）与 401 标准头（P1-6）契约。

守住五件事：
1. 每个 HTTP 响应都有 ``X-Request-ID``；500 等错误体还带同值 ``request_id``
   且是 JSON（不再是 text/plain）；
2. 客户端传入合法编号被沿用，非法编号被替换（长度/字符集受限）；
3. 401 带 ``WWW-Authenticate: Bearer``，错误体仍是统一信封；
4. 请求日志绑定同一个编号，非法输入不进入日志（防日志注入）；
5. 并发请求各自持有自己的编号，不串号。

契约见 ``.agent/docs/notes/design/api-contract-audit.md`` P1-5 / P1-6 与
``src/adapters/web/request_id.py``。
"""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from loguru import logger

from src.adapters.web import WebAdapter
from src.adapters.web.request_id import REQUEST_ID_HEADER, normalize_request_id

GENERATED_ID = re.compile(r"^req_[0-9a-f]{32}$")
REMOTE_CLIENT = ("203.0.113.9", 54321)


class _Knowledge:
    """最小知识存储鸭子面（与错误契约测试同构）。"""

    def list_documents(self, library_id=None):
        return []


def _adapter(tmp_path) -> WebAdapter:
    return WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        knowledge_store=_Knowledge())


@pytest.fixture
def log_records():
    """收集本测试期间的 loguru 记录（含 extra 字段）。"""
    records: list[dict] = []

    def sink(message) -> None:
        records.append(message.record)

    handler = logger.add(sink, level="DEBUG")
    try:
        yield records
    finally:
        logger.remove(handler)


def test_server_generates_an_id_for_success_and_error_responses(tmp_path):
    client = TestClient(_adapter(tmp_path).app)

    ok = client.get("/version")
    assert GENERATED_ID.fullmatch(ok.headers["x-request-id"]), ok.headers

    missing = client.get("/definitely-not-a-route")
    body = missing.json()
    assert missing.headers["x-request-id"] == body["request_id"]
    assert GENERATED_ID.fullmatch(body["request_id"]), body


def test_client_supplied_valid_id_is_reused_in_header_and_error_body(tmp_path):
    client = TestClient(_adapter(tmp_path).app)
    supplied = "desktop-c0ffee1234"

    ok = client.get("/version", headers={REQUEST_ID_HEADER: supplied})
    assert ok.headers["x-request-id"] == supplied

    missing = client.get(
        "/definitely-not-a-route", headers={REQUEST_ID_HEADER: supplied})
    assert missing.headers["x-request-id"] == supplied
    assert missing.json()["request_id"] == supplied


@pytest.mark.parametrize("raw", [
    "short",                 # 少于 8 字符
    "a" * 65,                # 超过 64 字符
    "bad id with space",     # 含空格
    "abc;drop table",        # 含非法字符
    "req/../etc/passwd",     # 路径样字符串
])
def test_invalid_client_id_is_replaced(tmp_path, raw):
    client = TestClient(_adapter(tmp_path).app)

    response = client.get(
        "/definitely-not-a-route", headers={REQUEST_ID_HEADER: raw})

    generated = response.headers["x-request-id"]
    assert GENERATED_ID.fullmatch(generated), generated
    assert generated != raw
    assert response.json()["request_id"] == generated


def test_401_has_www_authenticate_and_unified_envelope(tmp_path):
    adapter = _adapter(tmp_path)
    adapter.api_token = "s3cret"
    client = TestClient(adapter.app, client=REMOTE_CLIENT)
    supplied = "mobile-401-check"

    response = client.get("/version", headers={REQUEST_ID_HEADER: supplied})

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    body = response.json()
    assert body["error"] == "unauthorized"
    assert body["request_id"] == supplied
    assert response.headers["x-request-id"] == supplied


def test_500_is_json_with_matching_id_in_header_body_and_log(tmp_path, log_records):
    adapter = _adapter(tmp_path)

    async def boom() -> None:
        raise RuntimeError("sensitive internals must not leak")

    adapter.app.get("/__request_id_boom")(boom)
    client = TestClient(adapter.app, raise_server_exceptions=False)
    supplied = "desktop-500-check"

    response = client.get(
        "/__request_id_boom", headers={REQUEST_ID_HEADER: supplied})

    assert response.status_code == 500
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["error"] == "internal_error"
    assert body["request_id"] == supplied
    assert response.headers["x-request-id"] == supplied
    assert "sensitive internals" not in response.text
    assert any(
        record["extra"].get("request_id") == supplied
        and record["level"].name == "ERROR"
        for record in log_records
    ), "未捕获异常日志必须绑定请求编号"


def test_request_logs_carry_the_same_id(tmp_path, log_records):
    adapter = _adapter(tmp_path)

    @adapter.app.get("/__request_id_log_probe")
    async def probe() -> dict:
        logger.info("request id probe")
        return {"ok": True}

    client = TestClient(adapter.app)
    supplied = "desktop-log-check"

    client.get("/__request_id_log_probe", headers={REQUEST_ID_HEADER: supplied})

    assert any(
        record["extra"].get("request_id") == supplied
        for record in log_records
    )
    assert any("request id probe" in str(record["message"])
               for record in log_records)


def test_invalid_client_id_never_reaches_logs(tmp_path, log_records):
    adapter = _adapter(tmp_path)

    @adapter.app.get("/__request_id_log_probe")
    async def probe() -> dict:
        logger.info("request id probe")
        return {"ok": True}

    client = TestClient(adapter.app)
    injected = "abc; injected=1"

    response = client.get(
        "/__request_id_log_probe", headers={REQUEST_ID_HEADER: injected})

    assert all(injected not in str(record["message"])
               for record in log_records)
    assert any(
        record["extra"].get("request_id") == response.headers["x-request-id"]
        for record in log_records
    )


def test_concurrent_requests_do_not_mix_request_ids(tmp_path):
    app = _adapter(tmp_path).app
    supplied = [f"client-concurrent-{index:04d}" for index in range(24)]

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
                transport=transport, base_url="http://test") as client:
            return await asyncio.gather(*[
                client.get("/version", headers={REQUEST_ID_HEADER: request_id})
                for request_id in supplied
            ])

    responses = asyncio.run(run())

    assert [response.headers["x-request-id"] for response in responses] == supplied
    assert len({response.headers["x-request-id"] for response in responses}) == len(supplied)


def test_generated_ids_are_unique_across_concurrent_requests(tmp_path):
    app = _adapter(tmp_path).app

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
                transport=transport, base_url="http://test") as client:
            return await asyncio.gather(*[
                client.get("/version") for _ in range(24)
            ])

    responses = asyncio.run(run())
    ids = [response.headers["x-request-id"] for response in responses]

    assert all(GENERATED_ID.fullmatch(request_id) for request_id in ids)
    assert len(set(ids)) == len(ids)


def test_normalize_request_id_bounds():
    assert normalize_request_id("a" * 8) == "a" * 8
    assert normalize_request_id("a" * 64) == "a" * 64
    assert normalize_request_id("a" * 7) is None
    assert normalize_request_id("a" * 65) is None
    assert normalize_request_id("") is None
    assert normalize_request_id(None) is None
    assert normalize_request_id("ok.id_with-dash") == "ok.id_with-dash"
    assert normalize_request_id("bad\nvalue") is None
