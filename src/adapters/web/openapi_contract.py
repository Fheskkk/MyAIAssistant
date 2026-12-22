"""adapters/web/openapi_contract.py ——OpenAPI 元信息与静态接口说明书的唯一装配点。

我是：机器契约的装饰层。FastAPI 运行时默认关闭文档面（``docs_url`` 等为
None），但 ``app.openapi()`` 仍可离线生成；本模块把它补成可用的契约：

- 标题 / 版本 / 说明（鉴权、错误信封、分组约定）；
- 按路径首段分组的 ``tags``（中文域标签）；
- ``components.securitySchemes.bearerAuth``（HTTP Bearer），并给除
  ``/healthz`` 外的每个 operation 挂 ``security``；
- 每个 operation 统一声明 ``401`` / ``500``（有请求体补 ``422``，有路径参数
  补 ``404``），响应 schema 统一引用 ``ErrorResponse``（``error`` 的 enum 即
  ``errors.ERROR_CODES``）。

我不是：路由实现或运行时文档服务。静态说明书由 ``scripts/generate_openapi.py``
生成到 ``docs/api/``，CI 用 ``--check`` 校验文档与代码一致
（.agent/docs/notes/design/api-contract-audit.md P1-2）。
"""

from __future__ import annotations

from src.adapters.web.errors import ERROR_CODES, ERROR_SPECS
from src.version import SERVER_VERSION

API_TITLE = "MyAIAssistant 服务端 API"
API_DESCRIPTION = """\
自部署个人 AI 助手的服务端 HTTP 接口契约。

## 鉴权
除 `GET /healthz`（仅回环可达）外，所有接口都需要 `Authorization: Bearer <ASSISTANT_API_TOKEN>`。
未配置令牌时，非回环请求返回 503 `token_not_configured`；令牌缺失或错误返回 401 `unauthorized`。

## 错误信封
所有错误（参数校验、鉴权失败、业务错误、未捕获异常）统一为同一 JSON 结构：

```json
{"error": "<稳定错误码>", "detail": "<给用户看的中文提示>"}
```

`error` 恒为稳定码（ASCII，`ErrorResponse.error` 的 enum 即全部取值），
`detail` 恒为一句中文提示；个别端点另带附加字段（如 `field`、`reason`、
`current_revision`），客户端可从错误体直接读取。

## 请求编号

每个接口响应都带 `X-Request-ID`（CORS 预检由中间件短路，不带业务编号）；
错误体同时带同值的 `request_id`，服务端日志也用同一编号。客户端可传合法
`X-Request-ID`（8–64 字符，仅字母、数字、`.`、`_`、`-`）便于跨系统关联；
非法值由服务端替换为 `req_<32 位十六进制>`。401 响应带
`WWW-Authenticate: Bearer`。

## 分组
接口按域标签分组；`/knowledge/*` 是知识域唯一入口（资料上传/列表/详情/删除进
最近删除、统一最近删除与整库回收都在 `/knowledge/*`）。旧 `/files*`、旧按库资料
入口与旧恢复别名已移除，不在 OpenAPI 中，访问按未知路径返回 404 `not_found`。
状态码约定：语法/类型错误 422，语义/业务规则错误 400，业务冲突 409，组件未装配
503。
"""

BEARER_SCHEME = "bearerAuth"

# 域标签（名称, 说明）。顺序即静态说明书中的分组顺序。
TAG_DEFINITIONS: tuple[tuple[str, str], ...] = (
    ("对话", "发消息、停止与后台任务"),
    ("历史", "全局时间线与消息查找"),
    ("知识库", "知识库实体、资料、图库与索引"),
    ("记忆与检索", "原文索引、召回状态、向量空间与敏感内容治理"),
    ("日记", "内置日记知识库"),
    ("账本", "记账分类、流水、统计与导入导出"),
    ("配置与模型", "模型绑定、渠道管理、语音渠道、品牌与精排"),
    ("虚拟形象", "形象配置、目录管理、资源清单与初始形象下载"),
    ("MCP", "MCP 服务管理"),
    ("监测", "存储、事件流、任务与遥测只读观测"),
    ("笔记", "AI 自有文档区（只读）"),
    ("媒体", "资产读取、语音与图片入站"),
    ("系统", "版本、身份与存活探针"),
    ("其他", "未归入以上域的接口"),
    ("安排", "待办、日程与目标的只读视图"),
    ("备份", "服务端数据备份设置、立即备份、历史、校验与确认恢复"),
)

# 路径首段 → 标签（按顺序匹配，长前缀先匹配）。
_TAG_PREFIXES: tuple[tuple[str, str], ...] = (
    ("/knowledge", "知识库"),
    ("/history", "历史"),
    ("/chat", "对话"),
    ("/tasks", "对话"),
    ("/diary", "日记"),
    ("/accounting", "账本"),
    ("/config", "配置与模型"),
    ("/companion", "虚拟形象"),
    ("/mcp", "MCP"),
    ("/monitor", "监测"),
    ("/notes", "笔记"),
    ("/recall", "记忆与检索"),
    ("/memory", "记忆与检索"),
    ("/soul", "记忆与检索"),
    ("/assets", "媒体"),
    ("/audio", "媒体"),
    ("/images", "媒体"),
    ("/version", "系统"),
    ("/identity", "系统"),
    ("/healthz", "系统"),
    ("/intentions", "安排"),
    ("/backup", "备份"),
)


def tag_for_path(path: str) -> str:
    """路径 → 域标签（未命中归「其他」）。"""
    value = str(path or "")
    for prefix, tag in _TAG_PREFIXES:
        if value == prefix or value.startswith(prefix + "/"):
            return tag
    return "其他"


def _error_response(description: str) -> dict:
    return {
        "description": description,
        "content": {
            "application/json": {
                "schema": {"$ref": "#/components/schemas/ErrorResponse"}
            }
        },
    }


def _decorate(spec: dict) -> dict:
    info = spec.setdefault("info", {})
    info["title"] = API_TITLE
    info["version"] = SERVER_VERSION
    info["description"] = API_DESCRIPTION
    spec["tags"] = [
        {"name": name, "description": description}
        for name, description in TAG_DEFINITIONS
    ]

    components = spec.setdefault("components", {})
    components.setdefault("securitySchemes", {})
    components["securitySchemes"][BEARER_SCHEME] = {
        "type": "http",
        "scheme": "bearer",
        "description": "服务器访问令牌（ASSISTANT_API_TOKEN），以 Bearer 形式放在 Authorization 头。",
    }
    schemas = components.setdefault("schemas", {})
    # FastAPI 默认校验错误体（422 列表）已被统一 handler 取代，避免 schema
    # 继续指向 HTTPValidationError 造成「文档承诺与实现不一致」。
    for stale in ("HTTPValidationError", "ValidationError"):
        schemas.pop(stale, None)
    schemas["ErrorResponse"] = {
        "type": "object",
        "description": (
            "统一错误信封：error 是稳定码，detail 是给用户看的中文提示，"
            "request_id 与响应头 X-Request-ID 同值。"),
        "required": ["error", "detail"],
        "properties": {
            "error": {
                "type": "string",
                "description": "稳定错误码（可枚举，只追加）",
                "enum": list(ERROR_CODES),
            },
            "detail": {
                "type": "string",
                "description": "一句给用户看的中文提示",
            },
            "request_id": {
                "type": "string",
                "description": (
                    "请求编号，与响应头 X-Request-ID 同值，用于关联服务端日志"),
            },
        },
        "additionalProperties": True,
    }

    for path, item in (spec.get("paths") or {}).items():
        tag = tag_for_path(path)
        for method, operation in item.items():
            if not isinstance(operation, dict):
                continue
            operation["tags"] = [tag]
            if path != "/healthz":
                operation["security"] = [{BEARER_SCHEME: []}]
            responses = operation.setdefault("responses", {})
            responses.setdefault(
                "401", _error_response("未通过鉴权（缺少或错误的访问令牌）"))
            responses.setdefault("500", _error_response("服务器内部错误"))
            if operation.get("requestBody") or operation.get("parameters"):
                # 覆盖 FastAPI 自动声明的 HTTPValidationError 体：运行时已统一
                # 为 ErrorResponse（422 validation_error）。
                responses["422"] = _error_response("请求参数校验失败（如有误）")
            parameters = operation.get("parameters") or []
            if any(param.get("in") == "path" for param in parameters):
                responses.setdefault("404", _error_response("资源不存在"))
    return spec


def install_openapi_contract(app) -> None:
    """把 ``app.openapi`` 包成「生成后统一装饰」的版本（惰性、只算一次）。"""
    original = app.openapi

    def _openapi() -> dict:
        if app.openapi_schema:
            return app.openapi_schema
        app.openapi_schema = _decorate(original())
        return app.openapi_schema

    app.openapi = _openapi


def error_code_rows() -> list[tuple[str, int, str]]:
    """稳定码清单（码, HTTP 状态, 中文提示）——静态说明书的错误码表。"""
    return [(code, ERROR_SPECS[code].status, ERROR_SPECS[code].detail)
            for code in ERROR_CODES]


__all__ = [
    "API_DESCRIPTION",
    "API_TITLE",
    "TAG_DEFINITIONS",
    "error_code_rows",
    "install_openapi_contract",
    "tag_for_path",
]
