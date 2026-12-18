"""diary/chunking.py ——日记检索切片（章节优先，300/50 近似 token）。

token 口径沿用项目既有预算面：按字符数作上界（1 char ≈ 1 token，中文为主
内容宁可切小不超预算）。规则：
1. 全文 ≤ 300 → 整篇一个切片；
2. 全文 > 300 → 按 Markdown 标题分节，逐节切分；
3. 单节 ≤ 300 → 整节一个切片（节标题进切片首部）；
4. 单节 > 300 → 段落优先装箱，目标 300、句边界对齐的重叠 50；段落超长
   按句切，单句超 300 才兜底硬切。
"""

from __future__ import annotations

import re

from src.storage import file_parser as _file_parser

DIARY_CHUNK_TARGET_TOKENS = 300
DIARY_CHUNK_OVERLAP_TOKENS = 50
# 写入 chunk metadata 的切分口径标识；规则变更时递增，夜间对账据此自动重建。
DIARY_CHUNK_PROFILE = "sections-300-50-v1"

_SENTENCE_BREAK = re.compile(r"(?<=[。！？!?])")
_PARAGRAPH_BREAK = re.compile(r"\n\s*\n")


def chunk_diary(doc: _file_parser.ParsedDoc,
                target: int = DIARY_CHUNK_TARGET_TOKENS,
                overlap: int = DIARY_CHUNK_OVERLAP_TOKENS) -> list[str]:
    """日记 ParsedDoc → 检索切片序列（规则见模块 docstring）。"""
    text = str(doc.text or "").strip()
    if not text:
        return []
    if len(text) <= target:
        return [text]
    chunks: list[str] = []
    for head, body in doc.sections:
        body = str(body or "").strip()
        if not body:
            continue
        head = str(head or "").strip()
        for piece in _pack_section(body, target, overlap):
            chunks.append(f"[{head}] {piece}" if head else piece)
    return chunks or _pack_section(text, target, overlap)


def _pack_section(body: str, target: int, overlap: int) -> list[str]:
    if len(body) <= target:
        return [body]
    return _pack_units(_paragraph_units(body, target), target, overlap)


def _paragraph_units(body: str, target: int) -> list[str]:
    """段落保持完整；单段超长才拆成句子单元。"""
    units: list[str] = []
    for raw in _PARAGRAPH_BREAK.split(body):
        para = raw.strip()
        if not para:
            continue
        if len(para) <= target:
            units.append(para)
        else:
            units.extend(_sentence_units(para, target))
    return units


def _sentence_units(text: str, target: int) -> list[str]:
    """按句切分；单句仍超 target 时才硬切（无句读的极端情况）。"""
    units: list[str] = []
    for raw in _SENTENCE_BREAK.split(text):
        sent = raw.strip()
        if not sent:
            continue
        while len(sent) > target:
            units.append(sent[:target])
            sent = sent[target:].strip()
        if sent:
            units.append(sent)
    return units


def _pack_units(units: list[str], target: int, overlap: int) -> list[str]:
    """单元装箱：每片 ≤ target；片间按完整句子回带 ≤ overlap 的重叠。"""
    chunks: list[str] = []
    index = 0
    previous = ""
    while index < len(units):
        prefix = _tail_overlap(previous, overlap) if previous else ""
        # 重叠不得挤掉下一单元：宁可缩短重叠，也不把段落/句子拆开。
        while prefix and len(prefix) + 2 + len(units[index]) > target:
            prefix = _without_first_sentence(prefix)
        parts = [prefix] if prefix else []
        size = len(prefix)
        cursor = index
        while cursor < len(units):
            addition = (2 if parts else 0) + len(units[cursor])  # "\n\n"
            if parts and size + addition > target:
                break
            parts.append(units[cursor])
            size += addition
            cursor += 1
        chunk = "\n\n".join(parts)
        chunks.append(chunk)
        previous = chunk
        index = cursor
    return chunks


def _tail_overlap(text: str, overlap: int) -> str:
    """取上片末尾完整句子，尽量凑满 overlap；单句即超限则不带重叠。"""
    if overlap <= 0:
        return ""
    tail = ""
    for sentence in reversed([s for s in _SENTENCE_BREAK.split(text) if s]):
        candidate = sentence + tail
        if len(candidate) > overlap:
            break
        tail = candidate
    return tail


def _without_first_sentence(text: str) -> str:
    sentences = [s for s in _SENTENCE_BREAK.split(text) if s]
    return "".join(sentences[1:]) if len(sentences) > 1 else ""
