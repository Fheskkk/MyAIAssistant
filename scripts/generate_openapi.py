#!/usr/bin/env python3
"""生成并校验静态接口说明书（OpenAPI JSON + 中文 Markdown 摘要）。

用法：
    python scripts/generate_openapi.py           # 重新生成 docs/api/ 下的两份产物
    python scripts/generate_openapi.py --check   # 只校验（CI 用；有漂移则退出码 1）

产物：
- docs/api/openapi.json   机器契约（运行时 /openapi.json 仍默认关闭）
- docs/api/server-api.md  中文接口说明书（按域分组 + 错误码表）

为什么需要它：OpenAPI 只在 ``app.openapi()`` 时惰性生成，运行时文档面出厂
关闭，代码改了没人发现文档漂移。本脚本把生成结果落成受版本控制的文件，
CI 用 ``--check`` 做「代码 ↔ 文档」一致性闸（.agent/docs/notes/design/api-contract-audit.md
P1-2）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.adapters.web import WebAdapter  # noqa: E402
from src.adapters.web.openapi_contract import (  # noqa: E402
    API_TITLE,
    TAG_DEFINITIONS,
    error_code_rows,
)
from src.notes import NotesStore  # noqa: E402

OPENAPI_PATH = REPO_ROOT / "docs" / "api" / "openapi.json"
REFERENCE_PATH = REPO_ROOT / "docs" / "api" / "server-api.md"

_HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")


class _Knowledge:
    """最小知识存储鸭子面（只用于让条件注册族出现；生成期不调用）。"""

    def list_documents(self, library_id=None):
        return []


def build_spec() -> dict:
    """用与路由快照测试相同的构造面生成完整 OpenAPI 文档。"""
    with tempfile.TemporaryDirectory(prefix="assistant-openapi-") as tmp:
        root = Path(tmp)
        adapter = WebAdapter(
            SimpleNamespace(root=root),
            asyncio.Queue(),
            assets_root=root,
            knowledge_store=_Knowledge(),
            notes_service=NotesStore(root),
        )
        spec = adapter.app.openapi()
    _annotate_binary_uploads(spec)
    return spec


def _annotate_binary_uploads(spec: dict) -> None:
    """给上传文件参数补 ``format: binary``（OpenAPI 3.1 二进制字符串的标准标注）。

    FastAPI 是否替 `UploadFile` 输出该标注随版本变化（锁定依赖会输出、较旧的
    本地环境不会），而 CI 用锁定依赖跑 ``--check``。这里统一补齐，让不同 FastAPI
    版本生成的静态产物一致，避免「换台机器就报文档漂移」。只改请求体组件里
    ``contentMediaType=application/octet-stream`` 的字符串 schema，不新增字段。
    """
    schemas = (spec.get("components") or {}).get("schemas") or {}
    for name, schema in schemas.items():
        if str(name).startswith("Body_"):
            _mark_binary(schema)


def _mark_binary(node) -> None:
    if isinstance(node, dict):
        if (node.get("type") == "string"
                and node.get("contentMediaType") == "application/octet-stream"):
            node["format"] = "binary"
        for value in node.values():
            _mark_binary(value)
    elif isinstance(node, list):
        for item in node:
            _mark_binary(item)


def _summary(operation: dict) -> str:
    """优先用 handler docstring 的第一行（中文），再退回自动 summary。"""
    text = str(operation.get("description") or operation.get("summary") or "")
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    return line.replace("|", "\\|")


def _statuses(operation: dict) -> str:
    codes = []
    for key in operation.get("responses") or {}:
        try:
            codes.append(int(key))
        except (TypeError, ValueError):
            continue
    return ", ".join(str(code) for code in sorted(set(codes)))


def render_markdown(spec: dict) -> str:
    """把 OpenAPI 文档渲染成按域分组的中文说明书。"""
    info = spec.get("info") or {}
    lines: list[str] = [
        "# 服务端接口说明书（自动生成）",
        "",
        "> 本文件由 `python scripts/generate_openapi.py` 生成，请勿手改；",
        "> CI 用同一脚本的 `--check` 校验它与代码一致。",
        "",
        f"- 标题：{info.get('title') or API_TITLE}",
        f"- 版本：{info.get('version') or ''}",
        "- 鉴权：除 `GET /healthz`（仅回环可达）外，全部接口要求 "
        "`Authorization: Bearer <ASSISTANT_API_TOKEN>`。",
        "- 错误信封：`{\"error\": \"<稳定错误码>\", \"detail\": \"<中文提示>\"}`；"
        "`error` 可枚举（见文末错误码表），`detail` 恒为一句中文。",
        "- 请求编号：每个接口响应带 `X-Request-ID`（CORS 预检除外），"
        "错误体带同值 `request_id`，"
        "服务端日志用同一编号；客户端可传入合法编号（8–64 字符，"
        "字母/数字/`.`/`_`/`-`）关联追踪，非法值由服务端替换。401 带 "
        "`WWW-Authenticate: Bearer`。",
        "- 说明：成功状态码列取自 OpenAPI 自动声明；异步端点实际返回 202、"
        "创建端点可能返回 201/200（schema 尚未逐条声明真实成功码，见审计 P2-8）。",
        "",
        "## 接口分组",
        "",
    ]

    operations: dict[str, list[tuple[str, str, dict]]] = {
        name: [] for name, _ in TAG_DEFINITIONS
    }
    for path, item in (spec.get("paths") or {}).items():
        for method, operation in item.items():
            if method.lower() not in _HTTP_METHODS or not isinstance(operation, dict):
                continue
            tags = operation.get("tags") or ["其他"]
            tag = tags[0] if tags[0] in operations else "其他"
            operations.setdefault(tag, []).append((method.upper(), path, operation))

    for tag, description in TAG_DEFINITIONS:
        rows = operations.get(tag) or []
        if not rows:
            continue
        lines.append(f"### {tag}")
        lines.append("")
        lines.append(f"{description}。")
        lines.append("")
        lines.append("| 方法 | 路径 | 说明 | 声明状态码 |")
        lines.append("| --- | --- | --- | --- |")
        for method, path, operation in rows:
            note = _summary(operation)
            if operation.get("deprecated"):
                note = f"{note}（已废弃）".strip()
            lines.append(f"| {method} | `{path}` | {note} | {_statuses(operation)} |")
        lines.append("")

    lines.extend([
        "## 错误码表",
        "",
        "| 错误码 | HTTP 状态 | 中文提示 |",
        "| --- | --- | --- |",
    ])
    for code, status, detail in error_code_rows():
        lines.append(f"| `{code}` | {status} | {detail} |")
    lines.append("")
    return "\n".join(lines)


def render_outputs() -> dict[Path, str]:
    """返回 {产物路径: 期望内容}（不写盘）。"""
    spec = build_spec()
    spec_text = json.dumps(spec, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    return {
        OPENAPI_PATH: spec_text,
        REFERENCE_PATH: render_markdown(spec),
    }


def _diff_message(path: Path, expected: str) -> str:
    if not path.is_file():
        return f"缺失：{path.relative_to(REPO_ROOT)}（请运行 python scripts/generate_openapi.py）"
    current = path.read_text(encoding="utf-8")
    if current == expected:
        return ""
    return (
        f"与代码不一致：{path.relative_to(REPO_ROOT)}"
        "（请运行 python scripts/generate_openapi.py 后提交）"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成/校验静态接口说明书")
    parser.add_argument(
        "--check",
        action="store_true",
        help="只校验仓库内产物是否与代码一致（不写盘；不一致返回 1）",
    )
    args = parser.parse_args(argv)

    outputs = render_outputs()
    if args.check:
        problems = [message for path, text in outputs.items()
                    if (message := _diff_message(path, text))]
        for message in problems:
            print(message, file=sys.stderr)
        if problems:
            print(f"接口说明书校验失败：{len(problems)} 个文件需要重新生成",
                  file=sys.stderr)
            return 1
        print("接口说明书与代码一致")
        return 0

    for path, text in outputs.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"已生成 {path.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
