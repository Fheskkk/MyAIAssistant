"""统一错误契约（P1-1 / P1-5）：所有 HTTP 错误同一信封 + 稳定可枚举错误码。

契约见 .agent/docs/notes/design/api-contract-audit.md：
``{"error": "<稳定错误码>", "detail": "<给用户看的中文提示>"}``，
不再出现 FastAPI 默认 ``{"detail": [...]}`` / ``{"detail": "Not Found"}`` /
text/plain 500。本测试同时扫描源码，守住「全仓只有一处装配错误体」。
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.adapters.web.errors import ERROR_CODES, ERROR_SPECS

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_ROOT = REPO_ROOT / "src" / "adapters" / "web"
REMOTE_CLIENT = ("203.0.113.9", 54321)


class _Knowledge:
    """最小知识存储鸭子面（只用于让条件注册族出现）。"""

    def list_documents(self, library_id=None):
        return []

    def ingest(self, filename, *_args, **_kwargs):
        return {
            "status": "failed", "error_kind": "unsupported_media",
            "error": "暂不支持音视频", "doc_id": "", "library_id": "default",
        }


def _client(tmp_path, **kwargs) -> TestClient:
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        knowledge_store=_Knowledge(), **kwargs,
    )
    return TestClient(adapter.app)


def _assert_error(response, status: int, code: str) -> dict:
    """统一信封断言：状态 + JSON + 稳定码 + 非空中文提示 + 请求编号一致。"""
    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/json"), (
        response.headers.get("content-type"))
    body = response.json()
    assert isinstance(body, dict), body
    assert body.get("error") == code, body
    assert isinstance(body.get("detail"), str) and body["detail"].strip(), body
    assert not isinstance(body.get("detail"), list), body
    trace_id = body.get("request_id")
    assert isinstance(trace_id, str), body
    assert re.fullmatch(r"[A-Za-z0-9._-]{8,64}", trace_id), body
    assert response.headers.get("x-request-id") == trace_id, response.headers
    return body


# ---------------------------------------------------------------- 鉴权


def test_missing_or_wrong_token_is_401_with_the_same_shape(tmp_path):
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        knowledge_store=_Knowledge())
    adapter.api_token = "s3cret"
    client = TestClient(adapter.app, client=REMOTE_CLIENT)

    missing = client.get("/version")
    wrong = client.get("/version", headers={"Authorization": "Bearer nope"})

    _assert_error(missing, 401, "unauthorized")
    _assert_error(wrong, 401, "unauthorized")
    # 同形同码防 oracle：除每次不同的请求编号外，两条响应体逐字节一致
    assert ({k: v for k, v in missing.json().items() if k != "request_id"}
            == {k: v for k, v in wrong.json().items() if k != "request_id"})
    assert missing.headers["www-authenticate"] == "Bearer"
    assert wrong.headers["www-authenticate"] == "Bearer"


def test_token_not_configured_is_503_for_remote_clients(tmp_path):
    client = TestClient(_client(tmp_path).app, client=REMOTE_CLIENT)

    _assert_error(client.get("/version"), 503, "token_not_configured")


def test_healthz_for_remote_clients_is_unified_404(tmp_path):
    client = TestClient(_client(tmp_path).app, client=REMOTE_CLIENT)

    _assert_error(client.get("/healthz"), 404, "not_found")


# ---------------------------------------------------------------- 参数校验 / 路由


def test_request_validation_error_uses_the_envelope_not_fastapi_detail_list(tmp_path):
    client = _client(tmp_path)

    response = client.post("/chat", json=["not", "an", "object"])

    body = _assert_error(response, 422, "validation_error")
    assert "请求体" in body["detail"]


def test_unknown_route_is_json_404(tmp_path):
    client = _client(tmp_path)

    _assert_error(client.get("/definitely-not-a-route"), 404, "not_found")


def test_method_not_allowed_is_unified(tmp_path):
    client = _client(tmp_path)

    _assert_error(client.put("/version"), 405, "method_not_allowed")


# ---------------------------------------------------------------- 业务错误


def test_chat_and_task_errors_use_stable_codes(tmp_path):
    client = _client(tmp_path)

    _assert_error(
        client.post("/chat", json={"text": "  "}),
        400, "invalid_parameter")
    _assert_error(
        client.post(
            "/chat",
            json={"text": "hi", "library_id": "../x"}),
        400, "invalid_library")
    _assert_error(client.post("/tasks", json={"instruction": "x"}), 503, "unavailable")
    _assert_error(
        client.post("/chat", json={"session_id": "ses_x", "text": "hi"}),
        400, "deprecated_parameter")
    _assert_error(client.get("/history", params={"session_id": "ses_x"}),
                  400, "deprecated_parameter")


def test_task_not_found_and_no_active_run(tmp_path):
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        knowledge_store=_Knowledge())
    adapter.task_service = SimpleNamespace(
        get=lambda task_id: None, list=lambda *args: [])
    adapter._kernel_ref = SimpleNamespace(cancel=lambda turn_ref=None: None)
    client = TestClient(adapter.app)

    _assert_error(client.get("/tasks/task_missing"), 404, "task_not_found")
    _assert_error(
        client.post("/chat/stop", json={"turn_ref": "evt_turn_1"}),
        409, "no_active_run")


def test_knowledge_and_upload_errors_use_stable_codes(tmp_path):
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        knowledge_store=_Knowledge())
    client = TestClient(adapter.app)

    _assert_error(
        client.get("/knowledge/files", params={"library_id": "../x"}),
        400, "invalid_library")
    _assert_error(
        client.post(
            "/knowledge/files",
            files={"file": ("note.txt", b"hello", "text/plain")}),
        400, "invalid_library")
    _assert_error(
        client.post(
            "/knowledge/files",
            data={"library_id": "lib_a"},
            files={"file": ("clip.mp4", b"\x00" * 16, "video/mp4")}),
        415, "unsupported_media")


def test_upload_size_limit_is_413(tmp_path):
    client = _client(tmp_path)

    response = client.post(
        "/diary/import",
        files={"file": ("big.md", b"x" * (20 * 1024 * 1024 + 1), "text/markdown")})

    _assert_error(response, 413, "file_too_large")


def test_unhandled_exception_is_json_500(tmp_path):
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        knowledge_store=_Knowledge())

    async def boom() -> None:
        raise RuntimeError("sensitive internals must not leak")

    adapter.app.get("/__boom")(boom)
    client = TestClient(adapter.app, raise_server_exceptions=False)

    body = _assert_error(client.get("/__boom"), 500, "internal_error")
    assert "sensitive internals" not in str(body)
    assert "Traceback" not in str(body)


# ---------------------------------------------------------------- 注册表 / 残留扫描


def test_every_error_response_code_is_registered():
    """源码里所有字面量码（error_response / resolve_code fallback）都已登记。"""
    literal = re.compile(r"error_response\(\s*[\"']([a-z0-9_]+)[\"']")
    fallback = re.compile(r"fallback=[\"']([a-z0-9_]+)[\"']")
    unknown: list[str] = []
    for path in WEB_ROOT.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for pattern in (literal, fallback):
            for code in pattern.findall(text):
                if code not in ERROR_SPECS:
                    unknown.append(f"{path.relative_to(REPO_ROOT)}:{code}")
    assert not unknown, f"未登记的错误码：{unknown}"


def test_domain_error_codes_are_registered():
    """知识域异常码（LibraryError/GalleryError）也必须可枚举。"""
    pattern = re.compile(r"(?:Library|Gallery)Error\(\s*[\"']([a-z0-9_]+)[\"']")
    unknown: list[str] = []
    for path in (REPO_ROOT / "src" / "knowledge").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for code in pattern.findall(text):
            if code not in ERROR_SPECS:
                unknown.append(f"{path.relative_to(REPO_ROOT)}:{code}")
    assert not unknown, f"未登记的知识域错误码：{unknown}"


def test_no_legacy_error_bodies_remain_in_the_web_adapter():
    """旧形状只允许存在于 errors.py 的说明文字里：不允许再手工拼 error 体。"""
    legacy = re.compile(r"JSONResponse\(\s*\{\s*[\"'](?:error|detail)[\"']")
    offenders: list[str] = []
    for path in WEB_ROOT.rglob("*.py"):
        if path.name == "errors.py":
            continue
        for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1):
            if legacy.search(line):
                offenders.append(f"{path.relative_to(REPO_ROOT)}:{lineno}")
    assert not offenders, f"仍存在旧错误体构造：{offenders}"


def test_error_codes_are_stable_ascii_identifiers():
    for code in ERROR_CODES:
        assert re.fullmatch(r"[a-z][a-z0-9_]*", code), code
        assert ERROR_SPECS[code].detail.strip(), code
        assert 400 <= ERROR_SPECS[code].status <= 599, code


@pytest.mark.parametrize("code", ["unauthorized", "model_not_configured", "library_readonly"])
def test_registry_lookup_keeps_status_and_chinese_default(code):
    from src.adapters.web.errors import error_response

    response = error_response(code)

    assert response.status_code == ERROR_SPECS[code].status
    assert response.body.decode("utf-8").count(code) >= 1
