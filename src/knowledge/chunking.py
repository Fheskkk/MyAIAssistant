"""knowledge/chunking.py ——结构化摘要与检索切片（纯规则，零 LLM）。

切块与摘要的上限都是参数（调用方经 KnowledgeConfig 注入生效值）：
- structured_summary：标题层级 + 首句，摘要上限/节数上限可配；
- split_long：超长段落按句边界硬切（每片 ≤ hard_max）；
- chunk_section：段落分片 → ≤ target 装箱，节标题进每个切片首部；
- chunk_doc：sections 优先，无 sections 回退 (title, 全文)。

所有切片的最终长度还会被 embedding 模型的输入预算收紧（按 retrieval.
embedding_max_input_tokens 留余量换算字符上界），避免长片段超过向量模型单条
输入上限被拒收；配置的 target/hard_max 只作为该预算内的期望值。
"""

from __future__ import annotations

import re

from src.knowledge.config import (
    CHUNK_HARD_MAX_CHARS,
    CHUNK_TARGET_CHARS,
    SUMMARY_MAX_CHARS,
    SUMMARY_MAX_SECTIONS,
)
from src.retrieval.config import embedding_input_char_budget
from src.storage import file_parser as _file_parser


def first_sentence(text: str, limit: int = 120) -> str:
    """节正文首句（结构化摘要的"首句"半边，纯规则）。"""
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        m = re.search(r"[。！？!?]", s)
        return (s[: m.end()] if m else s)[:limit]
    return ""


def structured_summary(doc: _file_parser.ParsedDoc,
                       max_sections: int = SUMMARY_MAX_SECTIONS, *,
                       max_chars: int = SUMMARY_MAX_CHARS) -> str:
    """结构化摘要（三档处理表：标题层级+首句，**不调 LLM**）。

    形态：「【资料】{title}」+ 每节一行「- {节标题}：{首句}」——injected 段
    的消费形态。无 sections（空文档/纯 PDF 空文本）时退化为 title 行。
    """
    lines = [f"【资料】{doc.title}"]
    count = 0
    for head, body in doc.sections:
        if count >= max_sections:
            lines.append(f"（其余 {len(doc.sections) - max_sections} 节略）")
            break
        sent = first_sentence(body)
        lines.append(f"- {head}" + (f"：{sent}" if sent else ""))
        count += 1
    if count == 0 and (doc.text or "").strip():
        sent = first_sentence(doc.text)
        lines.append(f"- {doc.title}" + (f"：{sent}" if sent else ""))
    return "\n".join(lines)[:max_chars]


def _positive(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} 必须是正整数：{value!r}")
    return value


def effective_chunk_limits(target_chars: int, hard_max_chars: int, *,
                           max_chars: int | None = None) -> tuple[int, int]:
    """生效的 (target, hard_max)：均不超过 embedding 模型输入字符预算；target ≤ hard_max。"""
    limit = (embedding_input_char_budget()
             if max_chars is None else _positive(max_chars, "max_chars"))
    hard_max = min(_positive(hard_max_chars, "hard_max_chars"), limit)
    target = min(_positive(target_chars, "target_chars"), hard_max)
    return target, hard_max


def split_long(text: str, hard_max_chars: int = CHUNK_HARD_MAX_CHARS, *,
               max_chars: int | None = None) -> list[str]:
    """超长段落按句边界硬切（每片 ≤ hard_max；纯检索切片，不保拼接恒等）。"""
    limit = (embedding_input_char_budget()
             if max_chars is None else _positive(max_chars, "max_chars"))
    hard_max_chars = min(_positive(hard_max_chars, "hard_max_chars"), limit)
    pieces: list[str] = []
    buf = ""
    for sent in re.split(r"(?<=[。！？!?])", text):
        s = sent.strip()
        if not s:
            continue
        if buf and len(buf) + len(s) > hard_max_chars:
            pieces.append(buf)
            buf = s
        else:
            buf = f"{buf}{s}" if buf else s
        while len(buf) > hard_max_chars:  # 单句超长（无句读）按硬上限再切
            pieces.append(buf[:hard_max_chars])
            buf = buf[hard_max_chars:]
    if buf:
        pieces.append(buf)
    return pieces


def chunk_section(head: str, body: str,
                  target_chars: int = CHUNK_TARGET_CHARS,
                  hard_max_chars: int = CHUNK_HARD_MAX_CHARS, *,
                  max_chars: int | None = None) -> list[str]:
    """一节 → 检索切片（段落分片 → ≤target 装箱；节标题进每个切片首部——
    标题 token 随切片可检索，中档"深处标记"命中不受装箱影响）。

    标题前缀计入每个切片的长度预算；过长的标题会被截断，保证最终切片不超硬上限。"""
    limit = (embedding_input_char_budget()
             if max_chars is None else _positive(max_chars, "max_chars"))
    target_chars, hard_max_chars = effective_chunk_limits(
        target_chars, hard_max_chars, max_chars=limit)
    head_text = str(head or "").strip()
    prefix = f"[{head_text}] " if head_text else ""
    if len(prefix) >= hard_max_chars:
        room = max(1, hard_max_chars // 2)
        head_text = head_text[: max(0, room - 4)]
        prefix = f"[{head_text}…] " if head_text else ""
    body_target = target_chars
    body_hard = hard_max_chars
    if prefix:
        body_hard = max(1, hard_max_chars - len(prefix))
        body_target = min(max(1, target_chars - len(prefix)), body_hard)
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
    pieces: list[str] = []
    for para in paragraphs:
        pieces.extend(split_long(para, body_hard, max_chars=limit))
    chunks: list[str] = []
    buf = ""
    for piece in pieces:
        cand = f"{buf}\n{piece}" if buf else piece
        if buf and len(cand) > body_target:
            chunks.append(buf)
            buf = piece
        else:
            buf = cand
    if buf:
        chunks.append(buf)
    if prefix:
        chunks = [f"{prefix}{c}" for c in chunks] or [f"[{head_text}]"]
    return chunks


def chunk_doc(doc: _file_parser.ParsedDoc,
              target_chars: int = CHUNK_TARGET_CHARS,
              hard_max_chars: int = CHUNK_HARD_MAX_CHARS, *,
              max_chars: int | None = None) -> list[str]:
    """ParsedDoc → 检索切片序列（sections 优先；无 sections 回退 (title, 全文)）。"""
    limit = (embedding_input_char_budget()
             if max_chars is None else _positive(max_chars, "max_chars"))
    chunks: list[str] = []
    for head, body in doc.sections:
        chunks.extend(chunk_section(
            str(head), str(body), target_chars, hard_max_chars, max_chars=limit))
    if not chunks and (doc.text or "").strip():
        chunks = chunk_section(
            doc.title, doc.text, target_chars, hard_max_chars, max_chars=limit)
    return chunks
