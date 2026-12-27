"""adapters/web/errors.py ——web 感官的 HTTP 错误契约唯一注册表与响应装配点。

我是：协议转换层的错误面。所有 HTTP 错误响应（参数校验、鉴权失败、业务
错误、未捕获异常）都从本模块的 ``error_response`` 产出，body 恒为同一信封::

    {"error": "<稳定错误码>", "detail": "<给用户看的中文提示>", ...附加字段}

我不是：业务实现。域服务抛 ``LibraryError`` / ``GalleryError`` 等异常时仍由
各 router 调本模块翻译；本模块不 import knowledge/llm/speech，避免适配器
反向依赖域单元。

设计约束（.agent/docs/notes/design/api-contract-audit.md P1-1 / P1-5 / P1-6）：
- ``error`` 永远是稳定码（ASCII，可枚举，见 ``ERROR_SPECS``），中文只进
  ``detail``；``detail`` 恒非空（注册表给默认值），客户端可直接展示。
- 每个错误体带 ``request_id``，与响应头 ``X-Request-ID`` 同值；编号由
  ``request_id.py`` 生成/校验，日志用同一编号（P1-5）。
- 401 统一带 ``WWW-Authenticate: Bearer``（RFC 6750，P1-6）。
- 旧端点历史上把中文自由文本放在 ``error`` 里；本次统一后旧客户端读
  ``detail``（桌面）或需在下一轮改读 ``detail``（安卓），见变更说明。
- FastAPI 默认的 ``{"detail": [...]}``（422）、``{"detail": "Not Found"}``
  （404）与 text/plain 500 都由 ``install_error_handlers`` 覆盖，不再外泄。
- 不引入 RFC 9457 媒体类型：仍是 ``application/json``，只是形状统一。
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from loguru import logger
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.adapters.web.request_id import (
    REQUEST_ID_BODY_KEY,
    REQUEST_ID_HEADER,
    current_request_id,
    request_id_from,
)


@dataclass(frozen=True)
class ErrorSpec:
    """单个错误码的契约：HTTP 状态 + 默认中文提示。"""

    status: int
    detail: str


# ---------------------------------------------------------------- 错误码注册表
# 只追加、不复用语义；删除/改名等于破坏客户端契约。
ERROR_SPECS: dict[str, ErrorSpec] = {
    # ---- 通用 / 协议层
    "unauthorized": ErrorSpec(401, "访问令牌无效或未提供"),
    "token_not_configured": ErrorSpec(503, "服务端未配置访问令牌"),
    "forbidden": ErrorSpec(403, "该操作不被允许"),
    "not_found": ErrorSpec(404, "请求的资源不存在"),
    "gone": ErrorSpec(410, "资源已删除"),
    "endpoint_gone": ErrorSpec(410, "该接口已下线，请改用新入口"),
    "method_not_allowed": ErrorSpec(405, "不支持该请求方法"),
    "invalid_parameter": ErrorSpec(400, "请求参数不合法"),
    "deprecated_parameter": ErrorSpec(400, "请求参数已废弃，请升级客户端"),
    "invalid_content": ErrorSpec(400, "请求体不合法"),
    "validation_error": ErrorSpec(422, "请求参数校验失败"),
    "missing_file": ErrorSpec(400, "缺少上传文件"),
    "file_too_large": ErrorSpec(413, "文件超过上传上限"),
    "unsupported_media": ErrorSpec(415, "不支持该文件类型"),
    "conflict": ErrorSpec(409, "当前状态不允许该操作"),
    "unavailable": ErrorSpec(503, "该功能暂不可用"),
    "internal_error": ErrorSpec(500, "服务器内部错误"),
    "upstream_failed": ErrorSpec(502, "上游服务调用失败"),
    "bad_gateway": ErrorSpec(502, "上游服务不可达"),
    "http_error": ErrorSpec(400, "请求无法完成"),
    # ---- 对话 / 任务 / 会话
    "model_not_configured": ErrorSpec(503, "对话模型尚未配置"),
    # ---- 语音识别（自检 /audio 失败显式模式 / 实时上行提示共用稳定码）
    "asr_not_configured": ErrorSpec(503, "尚未配置语音识别模型，请在语音服务设置中绑定"),
    "asr_key_missing": ErrorSpec(503, "语音识别密钥未设置，请在语音服务设置中填写 API Key"),
    "asr_config_invalid": ErrorSpec(503, "语音识别配置无效（渠道地址、模型或参数有误）"),
    "asr_auth_failed": ErrorSpec(502, "语音识别密钥无效或无权限，请检查语音识别渠道的 API Key"),
    "asr_quota_or_rate": ErrorSpec(502, "语音识别额度不足、欠费或请求过于频繁，请检查账户额度"),
    "asr_timeout": ErrorSpec(502, "语音识别超时，请检查网络后重试"),
    "asr_rejected": ErrorSpec(502, "语音识别服务拒绝了这段音频（格式不支持或内容未通过审核）"),
    "asr_unreachable": ErrorSpec(502, "连不上语音识别服务，请检查网络或渠道地址"),
    "asr_failed": ErrorSpec(502, "语音识别失败，请稍后重试或查看服务端日志"),
    "asr_empty": ErrorSpec(422, "没有识别到有效说话声，请靠近麦克风后再试"),
    "no_active_run": ErrorSpec(409, "当前没有进行中的回复"),
    "task_not_found": ErrorSpec(404, "后台任务不存在"),
    "task_finished": ErrorSpec(409, "任务已结束"),
    "invalid_library": ErrorSpec(400, "知识库标识不合法"),
    # ---- 知识资料 / 知识库 / 图库
    "empty_text": ErrorSpec(422, "内容为空，无法入库"),
    "parse_failed": ErrorSpec(422, "文档解析失败"),
    "storage_failed": ErrorSpec(503, "写入存储失败"),
    "pg_failed": ErrorSpec(503, "数据库暂时不可用"),
    "catalog_unavailable": ErrorSpec(503, "知识库目录暂时不可用"),
    "library_not_found": ErrorSpec(404, "知识库不存在"),
    "library_readonly": ErrorSpec(403, "该知识库为只读"),
    "library_type_mismatch": ErrorSpec(400, "知识库类型不匹配"),
    "library_builtin_protected": ErrorSpec(403, "内置库受保护"),
    "library_exists": ErrorSpec(409, "同名知识库已存在"),
    "library_name_conflict": ErrorSpec(409, "已有同名知识库，无法恢复"),
    "library_directory_managed": ErrorSpec(409, "目录同步的知识库不支持删除"),
    "library_archived": ErrorSpec(409, "该知识库已删除"),
    "library_already_archived": ErrorSpec(409, "该知识库已是删除状态"),
    "library_not_archived": ErrorSpec(409, "该知识库不在删除状态"),
    "library_revision_conflict": ErrorSpec(409, "知识库信息已被修改"),
    "library_type_change_requires_rebuild": ErrorSpec(
        409, "改类型需要先重建索引"),
    "library_mismatch": ErrorSpec(409, "资料不属于该知识库"),
    "invalid_type": ErrorSpec(400, "知识库类型不合法"),
    "invalid_name": ErrorSpec(400, "名称不合法"),
    "invalid_description": ErrorSpec(400, "说明不合法"),
    "invalid_mode": ErrorSpec(400, "模式不合法"),
    "invalid_doc_ids": ErrorSpec(400, "资料标识列表不合法"),
    "invalid_tags": ErrorSpec(400, "标签不合法"),
    "invalid_album": ErrorSpec(400, "相册不存在或不合法"),
    "invalid_note": ErrorSpec(400, "备注不合法"),
    "invalid_query": ErrorSpec(400, "搜索关键词不合法"),
    "invalid_filter": ErrorSpec(400, "筛选条件不合法或互相冲突"),
    "invalid_asset": ErrorSpec(400, "资产标识不合法"),
    "invalid_action": ErrorSpec(400, "批量操作不合法"),
    "document_not_found": ErrorSpec(404, "资料不存在"),
    "document_indexing": ErrorSpec(409, "资料正在建立索引"),
    "item_not_found": ErrorSpec(404, "条目不存在"),
    "item_exists": ErrorSpec(409, "条目已存在"),
    "album_not_found": ErrorSpec(404, "相册不存在"),
    "album_exists": ErrorSpec(409, "相册已存在"),
    "tag_not_found": ErrorSpec(404, "标签不存在"),
    "tag_exists": ErrorSpec(409, "标签已存在"),
    "job_not_found": ErrorSpec(404, "索引作业不存在"),
    "index_job_running": ErrorSpec(409, "已有索引作业在进行"),
    "empty_file": ErrorSpec(400, "文件内容为空"),
    "embedding_unavailable": ErrorSpec(503, "向量空间未就绪"),
    "embedding_space_incompatible": ErrorSpec(409, "目标向量空间不可用或不兼容"),
    "space_in_use": ErrorSpec(409, "该向量空间是默认空间或仍被知识库使用"),
    "space_busy": ErrorSpec(409, "该向量空间正在构建或有排队/运行中的作业"),
    "library_embedding_binding_locked": ErrorSpec(
        409, "该知识库正在重建索引，暂时不能更换向量模型"),
    "embedding_paused": ErrorSpec(400, "向量空间已暂停，请先检测可用性"),
    "job_running": ErrorSpec(409, "该向量空间已有作业在运行，请等待完成"),
    "confirm_required": ErrorSpec(400, "该操作需要显式确认"),
    "asset_store_missing": ErrorSpec(503, "资产存储未装配"),
    "asset_not_found": ErrorSpec(404, "资产不存在"),
    "vision_unavailable": ErrorSpec(503, "图片理解能力未装配"),
    # 已退役（2026-12-27 图库移除画面描述后无代码路径产出）；保留登记仅为历史兼容，不复用语义。
    "caption_empty": ErrorSpec(422, "画面描述为空，无法检索"),
    "unsupported_media_type": ErrorSpec(415, "不支持该文件类型"),
    "library_access_unavailable": ErrorSpec(503, "知识库 AI 访问授权不可用"),
    "unknown_library": ErrorSpec(404, "授权目录里没有该知识库"),
    "library_access_revision_conflict": ErrorSpec(
        409, "知识库授权已被修改"),
    # ---- 配置 / 模型渠道 / 语音渠道 / MCP
    "provider_admin_disabled": ErrorSpec(503, "模型渠道管理未启用"),
    "speech_admin_disabled": ErrorSpec(503, "语音渠道管理未启用"),
    "image_admin_disabled": ErrorSpec(503, "生图渠道管理未启用"),
    "mcp_disabled": ErrorSpec(503, "MCP 服务未启用"),
    "names_unavailable": ErrorSpec(503, "名称服务暂不可用"),
    "names_revision_conflict": ErrorSpec(409, "名称已被修改"),
    "config_write_failed": ErrorSpec(503, "配置写入失败"),
    "invalid_key_reference": ErrorSpec(400, "密钥引用不合法"),
    "capabilities_unavailable": ErrorSpec(503, "能力状态暂不可用"),
    "capability_probe_unavailable": ErrorSpec(503, "能力自检未启用"),
    "invalid_role": ErrorSpec(400, "角色不合法"),
    "probe_failed": ErrorSpec(503, "自检失败"),
    "embedding_spaces_unavailable": ErrorSpec(503, "向量空间管理未启用"),
    "state_unreadable": ErrorSpec(503, "状态读取失败"),
    "build_failed": ErrorSpec(503, "向量空间构建失败"),
    "space_not_ready": ErrorSpec(400, "向量空间尚未就绪"),
    "switch_failed": ErrorSpec(503, "向量空间切换失败"),
    "not_retryable": ErrorSpec(400, "该作业不可重试"),
    "retry_failed": ErrorSpec(503, "作业重试失败"),
    "invalid_space": ErrorSpec(400, "向量空间不合法"),
    "invalid_request": ErrorSpec(400, "请求不合法"),
    "invalid_rerank": ErrorSpec(400, "精排配置不合法"),
    "rerank_unavailable": ErrorSpec(503, "精排管理未启用"),
    # ---- 灵魂 / 敏感内容治理
    "soul_operations_unavailable": ErrorSpec(503, "灵魂运维面未启用"),
    "invalid_limit": ErrorSpec(400, "limit 不合法"),
    "sensitive_unavailable": ErrorSpec(503, "敏感内容治理未启用"),
    "barrier_busy": ErrorSpec(503, "治理屏障正忙，请稍后重试"),
    "hard_delete_unavailable": ErrorSpec(409, "物理擦除未启用"),
    "request_id_reused": ErrorSpec(409, "请求标识已被占用"),
    "request_revoked": ErrorSpec(409, "请求已撤销"),
    "invalid_request_id": ErrorSpec(400, "请求标识不合法"),
    "invalid_scope": ErrorSpec(400, "范围不合法"),
    "invalid_source_version": ErrorSpec(400, "来源版本不合法"),
    "invalid_cursor": ErrorSpec(400, "游标不合法"),
    "invalid_target": ErrorSpec(400, "目标文件不合法"),
    # ---- 虚拟形象 / 形象目录
    "companion_disabled": ErrorSpec(503, "虚拟形象未启用"),
    "companion_avatars_disabled": ErrorSpec(503, "形象目录未启用"),
    "identity_unavailable": ErrorSpec(503, "服务器身份服务暂不可用"),
    "resource_manifest_unavailable": ErrorSpec(503, "资源清单暂不可用"),
    "default_avatar_unavailable": ErrorSpec(503, "初始形象服务暂不可用"),
    "default_avatar_unconfigured": ErrorSpec(409, "初始形象下载源未配置"),
    "avatar_exists": ErrorSpec(409, "同名形象已存在"),
    "avatar_in_use": ErrorSpec(409, "该形象正在使用中"),
    "invalid_avatar_archive": ErrorSpec(400, "形象包不合法"),
    "invalid_avatar_manifest": ErrorSpec(400, "形象描述文件不合法"),
    "avatar_not_found": ErrorSpec(404, "形象不存在"),
    "avatar_switch_failed": ErrorSpec(409, "形象切换失败"),
    "avatar_unavailable": ErrorSpec(503, "形象服务暂不可用"),
    "avatar_file_not_found": ErrorSpec(404, "形象文件不存在"),
    # ---- 观测
    "monitor_unavailable": ErrorSpec(503, "监测数据暂不可用"),
    # ---- AI 文档区（AI 的笔记，只读）
    "notes_unavailable": ErrorSpec(503, "笔记区暂时不可用"),
    "notes_not_found": ErrorSpec(404, "笔记不存在"),
    "notes_invalid_path": ErrorSpec(400, "笔记路径不合法"),
    "notes_unsupported_type": ErrorSpec(415, "只支持 Markdown 文件"),
    "notes_too_large": ErrorSpec(413, "笔记超过大小上限"),
    # ---- 服务端数据备份 / 恢复
    "backup_unavailable": ErrorSpec(503, "备份功能未启用"),
    "backup_in_progress": ErrorSpec(409, "已有备份任务正在运行"),
    "backup_restore_in_progress": ErrorSpec(409, "恢复任务正在进行"),
    "backup_settings_readonly": ErrorSpec(409, "备份配置由服务端环境变量指定，无法在客户端修改"),
    "backup_not_configured": ErrorSpec(409, "尚未设置备份目录"),
    "backup_path_invalid": ErrorSpec(400, "备份目录不合法"),
    "backup_path_conflict": ErrorSpec(409, "备份目录不可用或与受保护目录冲突"),
    "backup_confirm_required": ErrorSpec(400, "该操作需要显式确认"),
    "backup_git_unavailable": ErrorSpec(503, "服务器未安装可用的 git"),
    "backup_git_failed": ErrorSpec(503, "Git 仓库操作失败"),
    "backup_snapshot_not_found": ErrorSpec(404, "找不到指定的备份版本"),
    "backup_config_invalid": ErrorSpec(409, "备份配置不可读或格式非法"),
    "backup_repository_invalid": ErrorSpec(409, "备份仓库状态异常"),
    "backup_repository_missing": ErrorSpec(409, "备份目录不存在或未挂载"),
    "backup_incomplete": ErrorSpec(409, "数据不完整或读取失败，未生成备份"),
    "backup_package_invalid": ErrorSpec(409, "备份包校验失败"),
    "backup_restore_failed": ErrorSpec(409, "恢复失败"),
    "backup_failed": ErrorSpec(409, "备份失败"),
}

# 稳定码清单（升序；供静态说明书/测试枚举，顺序无语义）。
ERROR_CODES: tuple[str, ...] = tuple(sorted(ERROR_SPECS))

# HTTP 状态 → 通用码（未注册码的兜底；例如第三方中间件抛出的 HTTPException）。
_STATUS_CODES: dict[int, str] = {
    400: "invalid_parameter",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    410: "gone",
    413: "file_too_large",
    415: "unsupported_media",
    422: "validation_error",
    500: "internal_error",
    502: "upstream_failed",
    503: "unavailable",
}


def spec_for(code: str) -> ErrorSpec:
    """码 → 契约；未注册码按内部错误兜底（并留一条日志，暴露漏登记）。"""
    spec = ERROR_SPECS.get(str(code or ""))
    if spec is None:
        logger.warning("未登记的错误码（按 internal_error 兜底）：{!r}", code)
        return ERROR_SPECS["internal_error"]
    return spec


def code_for_status(status: int) -> str:
    """HTTP 状态 → 通用错误码（已注册）。"""
    return _STATUS_CODES.get(int(status), "http_error")


def resolve_code(value, *, fallback: str = "invalid_parameter") -> tuple[str, str | None]:
    """把「可能是错误码、也可能是自由文本」的异常文本拆成 (code, detail)。

    域服务里不少地方 ``raise ValueError("embedding_paused")`` 或直接给中文
    句子：命中注册表就照用（detail 取默认值），否则用 fallback 码 + 原文
    作 detail（原文不丢，用户仍能读到具体原因）。
    """
    text = str(value or "").strip()
    if text in ERROR_SPECS:
        return text, None
    return fallback, (text or None)


def error_response(
    code: str,
    detail: str | None = None,
    *,
    status: int | None = None,
    extra: dict | None = None,
    headers: dict[str, str] | None = None,
    request_id: str | None = None,
) -> JSONResponse:
    """构造统一错误信封（router/中间件/异常 handler 唯一出口）。

    ``error`` = 稳定码；``detail`` = 中文提示（缺省取注册表）；``extra`` 允许
    追加字段（如 ``field`` / ``reason`` / ``current_revision`` / ``roles``），
    客户端可从 ``ApiError.body`` 读取；``status`` 缺省取注册表声明。
    请求编号取 ``request_id`` 参数，缺省读当前请求上下文；有编号时同时写入
    响应头 ``X-Request-ID`` 与 body 的 ``request_id``（两者恒一致）。401 统一
    补 ``WWW-Authenticate: Bearer``。
    """
    spec = spec_for(code)
    status_code = int(status or spec.status)
    body: dict = {"error": code, "detail": (detail or "").strip() or spec.detail}
    if extra:
        for key, value in extra.items():
            if key not in ("error", "detail"):
                body[key] = value
    resolved_headers = dict(headers or {})
    trace_id = request_id or current_request_id()
    if trace_id:
        # 追踪字段放最后，避免被业务附加字段同名覆盖（头与体必须同值）。
        body[REQUEST_ID_BODY_KEY] = trace_id
        resolved_headers[REQUEST_ID_HEADER] = trace_id
    if status_code == 401:
        resolved_headers.setdefault("WWW-Authenticate", "Bearer")
    return JSONResponse(
        body,
        status_code=status_code,
        headers=resolved_headers or None,
    )


def bridge_response(status: int, body, *, fallback: str | None = None) -> JSONResponse:
    """域桥的 ``(status, body)`` → HTTP 响应（错误面收口到统一信封）。

    例如 provider/speech/MCP 桥仍以 ``{"error": "<中文>"}``（偶尔带
    ``code``）返回错误；成功面原样透传，错误面把 ``error`` 迁到 ``detail``、
    ``code``/状态映射成稳定码，其余键保留为附加字段。
    """
    status = int(status)
    if status < 400:
        return JSONResponse(body, status_code=status)
    payload = body if isinstance(body, dict) else {}
    declared = payload.get("code")
    code = declared if isinstance(declared, str) and declared in ERROR_SPECS else ""
    if not code:
        code = fallback or code_for_status(status)
    message = payload.get("error")
    if not isinstance(message, str) or not message.strip():
        message = payload.get("detail")
        message = message if isinstance(message, str) else None
    extra = {
        key: value for key, value in payload.items()
        if key not in ("error", "detail", "code")
    }
    if isinstance(declared, str) and declared:
        # 一周期兼容别名：旧客户端/测试曾从 ``code`` 读稳定码；统一后码在
        # ``error``，这里保留一份副本，下一轮客户端改读 ``error`` 后移除。
        extra["code"] = declared
    return error_response(code, message, status=status, extra=extra)


# ---------------------------------------------------------------- 全局异常面

_FIELD_SOURCES = {
    "body": "请求体",
    "query": "查询参数",
    "path": "路径参数",
    "header": "请求头",
    "cookie": "Cookie",
}

_VALIDATION_HINTS = {
    "missing": "为必填项",
    "string_type": "必须是字符串",
    "int_type": "必须是整数",
    "int_parsing": "必须是整数",
    "float_type": "必须是数字",
    "float_parsing": "必须是数字",
    "bool_type": "必须是布尔值",
    "bool_parsing": "必须是布尔值",
    "list_type": "必须是数组",
    "dict_type": "必须是对象",
    "json_invalid": "不是合法的 JSON",
    "bytes_type": "必须是二进制内容",
    "literal_error": "取值不在允许范围",
    "value_error": "取值不合法",
}


def validation_detail(errors) -> str:
    """FastAPI 校验错误 → 一句中文提示（字段名 + 期望形态）。"""
    first = list(errors or [{}])[0] if errors else {}
    loc = [str(part) for part in (first.get("loc") or ())]
    if loc:
        head = _FIELD_SOURCES.get(loc[0], loc[0])
        name = ".".join([head, *loc[1:]])
    else:
        name = "请求参数"
    hint = _VALIDATION_HINTS.get(str(first.get("type") or ""))
    return f"{name} {hint}" if hint else f"{name} 不合法"


def _contains_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in str(text or ""))


def install_error_handlers(app: FastAPI) -> None:
    """安装统一异常处理器（幂等：重复调用以最后一次为准）。

    覆盖三类默认面：``RequestValidationError``（422 列表体）、
    ``StarletteHTTPException``（404/405 等 detail 文本体/HTML）、``Exception``
    （text/plain 500）。处理器只产出统一信封，不泄露堆栈与内部路径。
    """

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request, exc: RequestValidationError):
        return error_response(
            "validation_error", validation_detail(exc.errors()),
            request_id=request_id_from(request))

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request, exc: StarletteHTTPException):
        status = int(getattr(exc, "status_code", 500) or 500)
        code = code_for_status(status)
        detail = getattr(exc, "detail", None)
        # FastAPI/Starlette 自带的 detail 是英文（"Not Found"），不透给用户；
        # 只有显式写的中文 detail 才保留。
        text = detail if isinstance(detail, str) and _contains_cjk(detail) else None
        if text is None and code == "http_error":
            text = f"请求无法完成（HTTP {status}）"
        return error_response(
            code, text, status=status, headers=getattr(exc, "headers", None),
            request_id=request_id_from(request))

    @app.exception_handler(Exception)
    async def _unhandled_error(request, exc: Exception):
        # 未捕获异常由 Starlette 最外层 ServerErrorMiddleware 兜底，不在本请求
        # 中间件的上下文里——编号从 request.scope 取，日志显式绑定同一编号。
        trace_id = request_id_from(request)
        log = logger.bind(request_id=trace_id) if trace_id else logger
        log.opt(exception=exc).error(
            "未捕获异常（{} {}）：{!r}",
            getattr(request, "method", ""),
            getattr(getattr(request, "url", None), "path", ""),
            exc,
        )
        return error_response("internal_error", request_id=trace_id)


__all__ = [
    "ERROR_CODES",
    "ERROR_SPECS",
    "ErrorSpec",
    "bridge_response",
    "code_for_status",
    "error_response",
    "install_error_handlers",
    "resolve_code",
    "spec_for",
    "validation_detail",
]
