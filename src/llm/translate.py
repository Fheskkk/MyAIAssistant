"""llm/translate.py ——translate()：SemanticContext → OpenAI 兼容 messages 数组。

我是：模型可替换的翻译落点——哪家 API 不支持 system role、哪家要拼 prompt，只改这里。
本实现只支持 OpenAI 兼容 messages 格式（错误边界：其他 provider 后续加）。

注入布局（lost-in-the-middle：头尾注意力高）：
    system（灵魂+指令，头部）→ history（中部，按时间序）→ injected（尾部，
    RAG 检索命中）→ current（最尾，一次性）。

current 为 None 不渲染：工具轮回传轮的当前事件已随影子
历史渲染（含工具往返），重复渲染 = 当前消息在往返之后重现，模型视为新
请求而在同一轮里重复执行同一个工具调用。None 形态由 ContextBuilder 的
with_current=False 产出（kernel 回传轮专用），refine 管道的 prompt 载体
这类鸭子 ctx 恒非 None。

history 元素映射（FoldedMessage 的 kind 三态，duck-typed 不跨单元 import）：
- kind="message"  → 原样映射 role（user/assistant）；
- kind="summary"  → system 角色 + 【历史摘要】标记（压缩摘要替换旧史后的
  头部素材，置于 history 段首位——标记为元信息，不冒充对话原文）；
- kind="tool"     → function calling 协议序列（见下）。

kind="tool" 的双层渲染：
- 结构化形态（条目携带 tool_call/tool_result payload， folded 对真实
  工具事件必然携带）：assistant(tool_calls) + tool(tool_call_id) 两条——OpenAI
  function calling 协议序列，LLM 看得到自己调过什么、结果原文是什么；
- 降级形态（无 tool_call payload 的历史条目/外来鸭子条目）：user
  角色 + [工具往返] 标记（环境侧文本形态保留，单元锁定面不破）。

injected 元素映射：每条 Chunk 一条 system
消息 + 分级信任标记（冻结映射表；注入布局里 injected 位于 history 与
current 之间，标记为参考资料，不冒充对话历史——system 角色与摘要同款，
元信息不冒充对话原文；每轮实时重检，无生命周期）。分级映射表（文案冻结
面；分级序 = 用户指令 > 系统 > 工具结果/网页/资料）：
- 日记 source=diary → 【参考资料·记忆】（用户自身过去）；
  KB 投影切片（source=ingest）→ 【参考资料·个人资料】（个人资料归个人资料档，
  不归网页档）；
- 知识 scope=permanent/session:*（source=knowledge）→ 【参考资料·
  上传资料】（用户主动提供）；
- 网页/工具结果载体与**未知来源** → 【参考资料·网页】（外部抓取，最低信任
  级——新来源类型默认落入最低信任级）。不使用单一扁平的
  【参考资料】标记。工具结果在 history 已是 tool role（协议级隔离），
  不再打标。

注入条目同时携带「来源档 + 文件名 + 定位」：知识命中（ingest /
knowledge）在正文前渲染 metadata 的 filename/title 与 location（音频为时间
坐标）；event_id / version_hash 不进模型上下文。同规范化正文的双来源命中
（chat + ingest）只注入一份正文，来源档标记合并（去重只影响注入/展示，
底层 collection 条目各自保留）。

current_parts 映射：ctx.current_parts 非空（builder 只在
首发轮、chat 视觉能力在场时产出 {kind: "image", data_b64, media_type}）→ 尾部
current 的 content 渲染为 [{"type":"text"}, {"type":"image_url", image_url.url =
data:<media_type>;base64,<data_b64>}]（OpenAI 兼容事实标准形态）。本层只做形态
映射——零 storage 依赖、零 base64 编码；历史轮恒为 str（parts 不随历史重放）。

tools 元素映射：translate_tools(ctx) 把
ctx.tools（辐条③，builder 从注入的 tools_source 取的 ToolSchema 列表）
渲染为 OpenAI 兼容请求体的 tools 数组——真实模型由此看得到可用工具清单。
function calling 协议的完整两半 = 本函数的"可用工具清单"（请求体 tools
数组）+ translate() 的 kind="tool" 历史往返渲染（assistant(tool_calls)+
tool 消息）。能力裁剪（model_caps 不含 function calling → 请求体不带
tools + 日志）归调用方（providers 持有配置面，翻译层只管渲染）。
"""

from __future__ import annotations

import hashlib
import json
import re

from loguru import logger

# 注入检测警告标记的单一事实源（本模块与 adapters/web 的 caption 入库
# 标记同源消费——见 common/guardmark 模块 docstring）
from src.common.guardmark import _GUARD_WARNING_MARK

_HISTORY_ROLES = ("user", "assistant")
_SUMMARY_MARK = "【历史摘要】"
_TOOL_MARK = "[工具往返] "
# 未完成回复标记：历史里的 assistant 消息若 incomplete=True
# （被停止或流中断，但已展示非空文本按落账正文收录），加在正文最前面，提示模型
# 这段话被打断、不是它已经说完的完整回答。刻意不用句子开头常见的词（如“抱歉”
# “未完成：”），避免模型在生成新回复时模仿这段标记本身的措辞；选用与
# 【历史摘要】同款方括号记号，模型已经见过这类标记是元信息而非正文的一部分。
_INCOMPLETE_REPLY_MARK = "【回复未完成，以下内容被中途打断】"
# 分级信任标记（冻结映射表；文案冻结面）。
# 标记均带「·档位」后缀（不使用单一扁平的【参考资料】），
# 与单一扁平的【参考资料】字面互不为子串。
_REFERENCE_MEMORY_MARK = "【参考资料·记忆】"
_REFERENCE_UPLOAD_MARK = "【参考资料·上传资料】"
_REFERENCE_PROFILE_MARK = "【参考资料·个人资料】"
_REFERENCE_WEB_MARK = "【参考资料·网页】"
_REFERENCE_TASK_MARK = "【待交付任务结果】"
# 分级判据（按 Chunk.metadata 归档；值域 = 打标事实源的既有词汇）
_DIARY_SOURCE = "diary"
_INGEST_SOURCE = "ingest"
_KNOWLEDGE_SOURCE = "knowledge"
_PERMANENT_SCOPE = "permanent"
_SESSION_SCOPE_PREFIX = "session:"
# 注入检测警告标记（检测点①的渲染半边：kernel 扫描 flag 的 chunk 经
# metadata guard_flag 键携带标记，本层渲染警告行）。单一事实源归
# common/guardmark（adapters/web 图片资料 caption 入库标记同源消费——
# 无 adapters → llm 边）；文案不属于冻结面（只冻结分级映射表），
# 但警告须让模型可辨识"此内容可疑"。
_GUARD_FLAG_META_KEY = "guard_flag"
# ctx.tools 缺席时的参数兜底（OpenAI function calling 协议：parameters 必填）
_EMPTY_PARAMETERS = {"type": "object", "properties": {}}


def _history_role(raw_role: object) -> str:
    """历史条目 role 白名单化（OpenAI 兼容面：user/assistant 之外降级 user）。"""
    role = str(raw_role or "")
    return role if role in _HISTORY_ROLES else "user"


def _chunk_text(chunk) -> str:
    """Chunk 的正文（取 chunk.content；空白正文返回空串）。"""
    value = getattr(chunk, "content", None)
    return value if isinstance(value, str) and value.strip() else ""


def _reference_tier_mark(chunk) -> str:
    """注入 chunk 的分级信任标记（冻结映射表；分级序见模块说明）。

    按 Chunk.metadata（鸭子面）归档：日记 source=diary → 记忆档；
    source=ingest 的个人资料 KB 投影切片 → 个人资料档
    （个人资料不落网页档）；知识 source=knowledge / scope=permanent|session:*
    → 上传资料档；网页/工具结果载体与**未知来源**（metadata 无
    source/scope）→ 网页档（最低信任级——不炸不静默，新来源类型默认落最低
    信任级）。
    """
    meta = getattr(chunk, "metadata", None)
    meta = meta if isinstance(meta, dict) else {}
    source = str(meta.get("source") or "").strip().lower()
    scope = str(meta.get("scope") or "").strip().lower()
    if source == "task_result":
        return _REFERENCE_TASK_MARK
    if source == _DIARY_SOURCE:
        return _REFERENCE_MEMORY_MARK
    if source == _INGEST_SOURCE:
        return _REFERENCE_PROFILE_MARK
    if (
        source == _KNOWLEDGE_SOURCE
        or scope == _PERMANENT_SCOPE
        or scope.startswith(_SESSION_SCOPE_PREFIX)
    ):
        return _REFERENCE_UPLOAD_MARK
    return _REFERENCE_WEB_MARK


def _chunk_guard_flagged(chunk) -> bool:
    """注入检测 flag 标记读取（kernel 检测点①写入的视图层标记，鸭子面：
    metadata dict 键与属性双通道）。"""
    meta = getattr(chunk, "metadata", None)
    if isinstance(meta, dict) and meta.get(_GUARD_FLAG_META_KEY):
        return True
    return bool(getattr(chunk, _GUARD_FLAG_META_KEY, False))


_TITLE_PREFIX_RE = re.compile(r"^\[[^\]]{1,60}\]\s*")
_CITED_SOURCES = frozenset({"ingest", "knowledge"})


def _normalized_body(text: str) -> str:
    """规范化正文（剥标题前缀后去全部空白）——双来源去重键的同一口径。"""
    return "".join(_TITLE_PREFIX_RE.sub("", str(text)).split())


def _knowledge_dedup_key(chunk, text: str) -> str | None:
    """知识命中（ingest/knowledge）的规范化正文哈希；其余来源不参与去重。"""
    meta = getattr(chunk, "metadata", None)
    meta = meta if isinstance(meta, dict) else {}
    if str(meta.get("source") or "").strip().lower() not in _CITED_SOURCES:
        return None
    body = _normalized_body(text)
    if not body:
        return None
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _chunk_source_detail(chunk) -> str:
    """知识命中的「文件名 + 定位」注入前缀（个人资料/对话上传；记忆/网页零前缀）。

    只渲染 metadata 已有事实：event_id / version_hash 不进模型上下文。
    """
    meta = getattr(chunk, "metadata", None)
    meta = meta if isinstance(meta, dict) else {}
    if str(meta.get("source") or "").strip().lower() not in _CITED_SOURCES:
        return ""
    filename = meta.get("filename") or meta.get("title") or ""
    location = meta.get("location") or ""
    if not location:
        index = meta.get("chunk_index")
        if isinstance(index, int) and not isinstance(index, bool) and index >= 0:
            location = f"第 {index + 1} 段"
    filename = str(filename).strip()
    location = str(location).strip()
    if not filename and not location:
        return ""
    return f"（{filename or '未命名资料'}｜{location or '未知定位'}）"


def _group_injected(chunks) -> list[dict]:
    """注入 chunk 序列 → 渲染条目（同规范化正文的知识命中合并为一条）。

    双来源同内容（对话上传 + 摄取目录）在 collection 各有条目；注入面只保留
    一份正文，来源档标记合并展示。记忆/网页等非知识来源不参与去重，
    各自保留一条。
    """
    entries: list[dict] = []
    index: dict[str, dict] = {}
    for chunk in chunks:
        text = _chunk_text(chunk)
        if not text:
            continue
        key = _knowledge_dedup_key(chunk, text)
        if key is not None and key in index:
            entry = index[key]
            entry["chunks"].append(chunk)
            entry["guarded"] = entry["guarded"] or _chunk_guard_flagged(chunk)
            continue
        entry = {
            "text": text,
            "chunks": [chunk],
            "guarded": _chunk_guard_flagged(chunk),
        }
        entries.append(entry)
        if key is not None:
            index[key] = entry
    for entry in entries:
        marks: list[str] = []
        for chunk in entry["chunks"]:
            mark = _reference_tier_mark(chunk)
            if mark not in marks:
                marks.append(mark)
        entry["marks"] = marks
        entry["detail"] = _chunk_source_detail(entry["chunks"][0])
    return entries


def _append_tool_exchange(messages: list[dict], entry, image_parts=None) -> None:
    """kind="tool" → function calling 协议序列。

    结构化形态（tool_call payload 在场）：assistant(tool_calls) + tool(tool_call_id)
    两条——协议要求 tool 消息与 assistant 的 tool_calls 按 id 配对；结果文本取
    tool_result payload（原文，ok=false 加失败前缀）。悬空半条（result 未到）
    与降级形态（无 payload）回退渲染文本/环境侧标记，不炸不缺条。

    image_parts（可选）：builder 按条目级配对产出的当轮截屏原生段
    （{kind, data_b64, media_type}）→ tool 消息 content 渲染为
    [{"type":"text"}, {"type":"image_url"}, ...]（OpenAI 兼容事实标准形态，
    与 current_parts 同款 data URI 映射）；None/空 = str 形态（content 为纯文本）。
    """
    call = getattr(entry, "tool_call", None)
    if not isinstance(call, dict):
        messages.append(
            {"role": "user", "content": _TOOL_MARK + str(getattr(entry, "content", ""))}
        )
        return
    call_id = str(call.get("call_id", "") or "")
    name = str(call.get("tool_name", "") or "")
    args = call.get("args")
    arguments = (
        args if isinstance(args, str)
        else json.dumps(args or {}, ensure_ascii=False, default=str)
    )
    messages.append(
        {
            "role": "assistant",
            # content 留空：工具名/参数只经 tool_calls 结构化字段传递（协议标准
            # 读法）。曾经在这里额外塞 f"{name}({arguments})" 摘要文本，副作用是
            # 模型历史上反复看到自己 content 字段写过"函数名(参数)"这种格式，
            # 会模仿着在新一轮回复正文里复述甚至卡入重复——真实事故（2026-12-27
            # 生产日志：avatar_play_motion(...) 等调用文本被复述 4~8 遍才接上
            # 人话）。协议允许 assistant 消息 content 为 None/空，tool_calls 不受影响。
            "content": "",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": arguments},
                }
            ],
        }
    )
    result = getattr(entry, "tool_result", None)
    if isinstance(result, dict):
        text = str(result.get("result", ""))
        if not result.get("ok", True):
            text = f"（工具执行失败）{text}"
    else:
        text = str(getattr(entry, "content", ""))  # 悬空半条：回退渲染文本
    parts = _image_parts(image_parts) if image_parts else []
    messages.append({
        "role": "tool",
        "tool_call_id": call_id,
        # 当轮截屏原生段在场 → content-part 数组；缺席 = str 形态
        "content": [{"type": "text", "text": text}, *parts] if parts else text,
    })


def translate_tools(ctx) -> list[dict]:
    """ctx.tools（ToolSchema 鸭子列表）→ OpenAI 兼容请求体 tools 数组。

    每个条目 = {"type": "function", "function": {name, description, parameters}}
    （OpenAI function calling wire 格式；parameters 为 JSON Schema 子集原样透传，
    缺席时兜底空 object schema——协议必填字段不缺位）。schema 与注册表同源
    （辐条③ render_schemas 直通，本层不改写不增删描述）。

    无工具形态（ctx.tools 缺席/空——refine 管道的鸭子 ctx 无 tools 面）
    返回空列表：调用方据此**不**在请求体携带 tools 字段。无名 schema（外来
    鸭子条目，协议必需字段缺失）跳过 + 日志留痕，不炸不进请求体。

    能力裁剪不在此处：model_caps 是 provider 配置面，翻译层无权知晓——
    调用方（providers）按 caps 决定是否携带本函数产物。
    """
    rendered: list[dict] = []
    for schema in getattr(ctx, "tools", None) or []:
        name = str(getattr(schema, "name", "") or "")
        if not name:
            logger.warning("工具 schema 缺 name 字段，跳过不进请求体：{!r}", schema)
            continue
        parameters = getattr(schema, "parameters", None)
        rendered.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": str(getattr(schema, "description", "") or ""),
                    "parameters": parameters if isinstance(parameters, dict) else dict(_EMPTY_PARAMETERS),
                },
            }
        )
    return rendered


def translate(ctx) -> list[dict]:
    """SemanticContext → OpenAI 兼容消息数组（[{"role", "content"}, ...]）。

    ctx 为 SemanticContext（duck-typed：system/history/injected/current 面）——
    本模块不 import 组装层数据类（翻译权与编排权分离）。
    """
    messages: list[dict] = [{"role": "system", "content": str(ctx.system)}]
    tool_parts_map = getattr(ctx, "tool_image_parts", None) or {}
    for entry in getattr(ctx, "history", None) or []:
        kind = str(getattr(entry, "kind", "message"))
        content = str(getattr(entry, "content", ""))
        if kind == "summary":
            messages.append({"role": "system", "content": _SUMMARY_MARK + content})
        elif kind == "task":
            messages.append({"role": "system", "content": content})
        elif kind == "tool":
            _append_tool_exchange(
                messages, entry,
                image_parts=tool_parts_map.get(str(getattr(entry, "call_id", "") or "")))
        else:
            role = _history_role(getattr(entry, "role", None))
            # 未完成回复：只对 assistant 回复有意义——停止/流中断
            # 时已展示的残篇按真实落账正文入历史，这里加一个模型可见的标记，避免
            # 模型把被打断的残篇误当作自己已经说完、settled 的回答。
            if role == "assistant" and bool(getattr(entry, "incomplete", False)):
                content = _INCOMPLETE_REPLY_MARK + content
            messages.append({"role": role, "content": content})
    injected_entries = _group_injected(getattr(ctx, "injected", None) or [])
    for entry in injected_entries:  # 辐条②注入段（尾部）
        text = entry["text"]
        marks = entry["marks"]
        mark = "".join(marks)
        if entry["guarded"]:  #  检测点①：flag chunk 带警告行渲染
            mark = _GUARD_WARNING_MARK + mark
        messages.append(
            {"role": "system", "content": mark + entry["detail"] + text}
        )
    current = getattr(ctx, "current", None)
    if current is not None:
        # current 为 None = 当前事件已随折叠态历史渲染（工具轮回传轮），跳过尾部
        # 渲染——否则当前消息在工具往返之后重现，模型视为新请求而重复执行工具。
        payload = getattr(current, "payload", None) or {}
        text = str(payload.get("content", ""))
        if text and bool(getattr(ctx, "current_vision_guard_flag", False)):
            #  检测点③：flag 的 vision 转写当轮消息头部带
            #  警告行渲染（kernel 扫描半边写入的视图层标记；鸭子面 getattr
            # ——无此面 ctx 不加警告行）。
            text = _GUARD_WARNING_MARK + "\n" + text
        parts = _image_parts(getattr(ctx, "current_parts", None))
        text = text + _current_image_asset_line(payload)
        messages.append(
            {
                "role": _history_role(payload.get("role") or "user"),
                # 当轮原生图片段在场 → content-part 数组；缺席 = str 形态
                "content": [{"type": "text", "text": text}, *parts] if parts else text,
            }
        )
    return messages


def _current_image_asset_line(payload: dict) -> str:
    """当轮图片消息给模型附一行只读 asset_id 提示（不写回事件正文；便于 look_image/图库工具定位）。"""
    if payload.get("asset_kind") != "image":
        return ""
    assets = payload.get("assets")
    if not isinstance(assets, list):
        return ""
    ids = [str(item) for item in assets if str(item or "").strip()]
    if not ids:
        return ""
    return "\n（图片 asset_id：" + "、".join(ids) + "）"


def _image_parts(raw_parts) -> list[dict]:
    """ctx.current_parts（builder 产出 {kind: "image", data_b64, media_type}）→
    OpenAI 兼容 image_url content-part（data URI）。纯形态映射：零读盘零编码；
    非 image / 字段缺位的条目跳过。"""
    rendered: list[dict] = []
    for part in raw_parts or []:
        if not isinstance(part, dict) or part.get("kind") != "image":
            continue
        data_b64 = part.get("data_b64")
        media_type = part.get("media_type")
        if not data_b64 or not media_type:
            continue
        rendered.append(
            {"type": "image_url", "image_url": {"url": f"data:{media_type};base64,{data_b64}"}}
        )
    return rendered
