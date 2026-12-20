"""OpenAPI 元信息与静态接口说明书（P1-2）。

守住三件事：
1. ``app.openapi()`` 有完整元信息（标题/版本/说明/标签/Bearer）与统一错误
   响应引用，运行时文档面仍默认关闭；
2. 每个 operation 都有域标签与鉴权声明（``/healthz`` 除外）；
3. 仓库里的 ``docs/api/openapi.json`` / ``docs/api/server-api.md`` 与代码一致
   （CI 用 ``scripts/generate_openapi.py --check`` 校验）。
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter
from src.adapters.web.errors import ERROR_CODES
from src.adapters.web.openapi_contract import (
    API_TITLE,
    TAG_DEFINITIONS,
    tag_for_path,
)
from src.version import SERVER_VERSION

REPO_ROOT = Path(__file__).resolve().parents[2]
HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")


class _Knowledge:
    def list_documents(self, library_id=None):
        return []


def _adapter(tmp_path) -> WebAdapter:
    return WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(),
        assets_root=tmp_path, knowledge_store=_Knowledge(),
    )


def _operations(spec: dict):
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            if method in HTTP_METHODS:
                yield path, method, operation


# ---------------------------------------------------------------- 元信息


def test_openapi_has_title_version_description_tags_and_bearer(tmp_path):
    spec = _adapter(tmp_path).app.openapi()

    assert spec["info"]["title"] == API_TITLE
    assert spec["info"]["version"] == SERVER_VERSION
    assert "统一" in spec["info"]["description"] or "错误" in spec["info"]["description"]
    assert [tag["name"] for tag in spec["tags"]] == [
        name for name, _ in TAG_DEFINITIONS]
    scheme = spec["components"]["securitySchemes"]["bearerAuth"]
    assert scheme["type"] == "http" and scheme["scheme"] == "bearer"


def test_every_operation_has_domain_tag_and_bearer(tmp_path):
    spec = _adapter(tmp_path).app.openapi()
    tag_names = {name for name, _ in TAG_DEFINITIONS}

    for path, method, operation in _operations(spec):
        assert operation["tags"] == [tag_for_path(path)], (method, path)
        assert operation["tags"][0] in tag_names
        if path == "/healthz":
            assert "security" not in operation
        else:
            assert operation["security"] == [{"bearerAuth": []}], (method, path)


def test_error_responses_reference_the_shared_error_schema(tmp_path):
    spec = _adapter(tmp_path).app.openapi()
    schema = spec["components"]["schemas"]["ErrorResponse"]

    assert set(schema["required"]) == {"error", "detail"}
    assert schema["properties"]["error"]["enum"] == list(ERROR_CODES)

    for path, method, operation in _operations(spec):
        responses = operation["responses"]
        for status in ("401", "500"):
            content = responses[status]["content"]["application/json"]["schema"]
            assert content["$ref"] == "#/components/schemas/ErrorResponse", (
                method, path, status)
        if operation.get("requestBody") or operation.get("parameters"):
            content = responses["422"]["content"]["application/json"]["schema"]
            assert content["$ref"] == "#/components/schemas/ErrorResponse", (
                method, path, 422)
        if any(param.get("in") == "path"
               for param in operation.get("parameters") or []):
            assert "404" in responses, (method, path)

    assert "HTTPValidationError" not in spec["components"]["schemas"]
    assert "ValidationError" not in spec["components"]["schemas"]


def test_runtime_docs_stay_closed_by_default(tmp_path):
    adapter = _adapter(tmp_path)

    assert adapter.app.openapi_url is None
    assert adapter.app.docs_url is None
    client = TestClient(adapter.app)
    for path in ("/openapi.json", "/docs", "/redoc"):
        assert client.get(path).status_code == 404, path


# ---------------------------------------------------------------- 静态产物


def test_committed_api_docs_match_the_code():
    """CI 同款校验：仓库内产物必须与当前代码生成的完全一致。"""
    result = subprocess.run(
        [sys.executable, "scripts/generate_openapi.py", "--check"],
        cwd=REPO_ROOT, capture_output=True, text=True, timeout=180,
    )

    assert result.returncode == 0, (result.stdout + result.stderr)


def test_committed_spec_keeps_binary_upload_annotation():
    """上传文件参数必须带 ``format: binary``（与 FastAPI 版本无关，生成期补齐）。"""
    import json

    spec = json.loads((REPO_ROOT / "docs" / "api" / "openapi.json").read_text(
        encoding="utf-8"))
    body = spec["components"]["schemas"][
        "Body_knowledge_files_upload_knowledge_files_post"]

    assert body["properties"]["file"]["anyOf"][0]["format"] == "binary"


def test_committed_reference_mentions_the_error_code_table():
    text = (REPO_ROOT / "docs" / "api" / "server-api.md").read_text(encoding="utf-8")

    assert "## 错误码表" in text
    for code in ("unauthorized", "invalid_parameter", "validation_error",
                 "internal_error", "library_readonly"):
        assert f"`{code}`" in text, code
