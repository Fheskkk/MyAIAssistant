"""AI 文档区只读接口：认证、参数/越界、只读（405）、响应形状与 OpenAPI 契约。

只读是产品前提：``/notes`` 下只注册两个 ``GET``，任何写方法都是 405。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.adapters.web.errors import ERROR_CODES
from src.adapters.web.openapi_contract import tag_for_path
from src.notes import NotesStore

REMOTE_CLIENT = ("203.0.113.9", 443)
TOKEN = "s3cret"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class _Knowledge:
    def list_documents(self, library_id=None):
        return []


def _make(tmp_path):
    store = NotesStore(tmp_path)
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        assets_root=tmp_path, knowledge_store=_Knowledge(),
        notes_service=store,
    )
    adapter.api_token = TOKEN
    return TestClient(adapter.app, client=REMOTE_CLIENT), store, adapter


def _assert_error(response, status: int, code: str) -> dict:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["error"] == code, body
    assert isinstance(body.get("detail"), str) and body["detail"].strip()
    assert response.headers.get("x-request-id") == body.get("request_id")
    return body


# ---------------------------------------------------------------- 认证 / 只读


@pytest.mark.parametrize("path", ["/notes/tree", "/notes/file?path=a.md"])
def test_missing_token_is_401(tmp_path, path):
    client, _, _ = _make(tmp_path)
    _assert_error(client.get(path), 401, "unauthorized")


@pytest.mark.parametrize(
    ("method", "path"),
    [("post", "/notes/file"), ("put", "/notes/file"),
     ("patch", "/notes/file"), ("delete", "/notes/tree")],
)
def test_no_client_write_endpoints(tmp_path, method, path):
    client, _, _ = _make(tmp_path)
    response = getattr(client, method)(path, headers=AUTH)
    _assert_error(response, 405, "method_not_allowed")


# ---------------------------------------------------------------- 正常形状


def test_empty_tree_is_200_not_404(tmp_path):
    client, _, _ = _make(tmp_path)
    response = client.get("/notes/tree", headers=AUTH)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["root"] == "notes"
    assert body["counts"] == {"files": 0, "dirs": 0, "bytes": 0}
    assert body["truncated"] is False
    assert body["children"] == []


def test_tree_and_file_roundtrip_with_chinese_and_spaces(tmp_path):
    client, store, _ = _make(tmp_path)
    store.write("周报/第 51 周 复盘.md", "# 第 51 周\n\n正文")

    tree = client.get("/notes/tree", headers=AUTH).json()
    dir_node = tree["children"][0]
    assert dir_node["type"] == "dir" and dir_node["path"] == "周报"
    file_node = dir_node["children"][0]
    assert file_node["path"] == "周报/第 51 周 复盘.md"
    assert file_node["mtime"].endswith("+08:00")
    assert not file_node["path"].startswith("/")

    response = client.get(
        "/notes/file", headers=AUTH,
        params={"path": "周报/第 51 周 复盘.md"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["path"] == "周报/第 51 周 复盘.md"
    assert body["name"] == "第 51 周 复盘.md"
    assert body["content"] == "# 第 51 周\n\n正文"
    assert body["encoding"] == "utf-8"
    assert len(body["sha256"]) == 64
    assert body["truncated"] is False


# ---------------------------------------------------------------- 错误码


def test_missing_file_is_404(tmp_path):
    client, _, _ = _make(tmp_path)
    _assert_error(
        client.get("/notes/file", headers=AUTH, params={"path": "无.md"}),
        404, "notes_not_found")


@pytest.mark.parametrize("bad", ["../x.md", "/etc/passwd", "a/../../b.md", ""])
def test_bad_path_is_400(tmp_path, bad):
    client, _, _ = _make(tmp_path)
    _assert_error(
        client.get("/notes/file", headers=AUTH, params={"path": bad}),
        400, "notes_invalid_path")


def test_non_markdown_is_415(tmp_path):
    client, store, _ = _make(tmp_path)
    store.write("ok.md", "x")
    (store.notes_root / "x.txt").write_text("plain", encoding="utf-8")
    _assert_error(
        client.get("/notes/file", headers=AUTH, params={"path": "x.txt"}),
        415, "notes_unsupported_type")


def test_notes_error_codes_are_registered():
    for code in ("notes_unavailable", "notes_not_found", "notes_invalid_path",
                 "notes_unsupported_type", "notes_too_large"):
        assert code in ERROR_CODES


def test_missing_path_parameter_is_400(tmp_path):
    client, _, _ = _make(tmp_path)
    _assert_error(client.get("/notes/file", headers=AUTH), 400, "notes_invalid_path")


# ---------------------------------------------------------------- 未注入 = 不注册


def test_endpoints_are_absent_without_notes_service(tmp_path):
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        assets_root=tmp_path, knowledge_store=_Knowledge())
    adapter.api_token = TOKEN
    client = TestClient(adapter.app, client=REMOTE_CLIENT)
    _assert_error(client.get("/notes/tree", headers=AUTH), 404, "not_found")


# ---------------------------------------------------------------- OpenAPI


def test_openapi_exposes_notes_tag_and_only_gets(tmp_path):
    _, _, adapter = _make(tmp_path)
    spec = adapter.app.openapi()

    assert tag_for_path("/notes/tree") == "笔记"
    assert any(tag["name"] == "笔记" for tag in spec["tags"])
    item = spec["paths"]["/notes/file"]
    assert list(item) == ["get"]
    assert item["get"]["tags"] == ["笔记"]
    assert "/notes/tree" in spec["paths"]
    assert list(spec["paths"]["/notes/tree"]) == ["get"]
