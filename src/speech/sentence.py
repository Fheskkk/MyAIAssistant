"""句级切分纯函数。

句级流式 TTS 的切句器：输入累积文本与上次切点，输出本次切出的完整句与新切点。
零 I/O、零状态、零依赖 speech 其他模块（A11 AST 扫描钉死）——web 适配器 render
每次累积后调用，flush/软 flush 经 flush_remainder 取回残余。

切句规则表：
- 中文六标记 。！？；…\\n：无条件句末；
- 半角四标记 .!?;：后随空白 / 文本结尾 / CJK 字符才算句末；半角 `.` 另须不是
  小数（3.14 不切）且所在词不是缩写（e.g. / i.e. / U.S. 式「单字母+点」串与
  Mr./Dr. 等常见称谓）；
- 引号 / 括号内的标点不提前切句；标点后紧跟的闭合引号 / 括号并入前一句，
  其后仍是边界才切（未闭合的引号 / 括号等后续文本补齐）；
- 句末标点保留在句内；切出句 strip 后非空；
- 零内容段（只含标记与空白，如「。。」）不成句：切点直接越过；
- 内容字数（不计标记与空白）短于 min_chars 的句并入下一句；末尾短句无后句可并时
  不切出，留在残余里由 flush 取回；
- cursor 之前的文本永不重切；cursor 只前进。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_CJK_TERMINATORS = frozenset("。！？；…\n")
_ASCII_TERMINATORS = frozenset(".!?;")
_ALL_MARKERS = _CJK_TERMINATORS | _ASCII_TERMINATORS
# CJK 部首…统一表意（含假名/扩展 A）/ 兼容表意 / CJK 标点 / 全角形式
_CJK_RE = re.compile("[\u2e80-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")
# 「单字母+点」串（e.g. / i.e. / U.S.；流式中途的 "e." 同样不切）
_INITIALS_RE = re.compile(r"(?:[A-Za-z]\.)+")
_ABBREVIATIONS = frozenset({"mr.", "mrs.", "ms.", "dr.", "prof.", "vs.", "st."})
# 成对包裹标记：左 → 期望的右（引号 / 括号 / 书名号）。ASCII 双引号特殊处理
#（既可开也可合，按栈顶翻转），单引号不追踪（英文撇号太常见）。
_OPEN_TO_CLOSE = {
    '"': '"', "“": "”", "‘": "’", "「": "」", "『": "』", "《": "》",
    "(": ")", "（": "）", "[": "]", "【": "】", "{": "}", "〈": "〉",
}
_CLOSERS = frozenset({*_OPEN_TO_CLOSE.values(), "'"})


@dataclass(frozen=True)
class SentenceSplit:
    sentences: tuple[str, ...]   # 本次切出的完整句（已 strip，非空）
    cursor: int                  # 新切点（累积文本的字符偏移）


def _is_abbreviation(text: str, dot: int) -> bool:
    """dot 处的 `.` 是否收尾一个缩写词（向前取 ASCII 字母与点组成的词）。"""
    start = dot
    while start > 0 and (text[start - 1].isascii() and
                         (text[start - 1].isalpha() or text[start - 1] == ".")):
        start -= 1
    word = text[start:dot + 1]
    return bool(_INITIALS_RE.fullmatch(word)) or word.lower() in _ABBREVIATIONS


def _is_terminator(text: str, i: int) -> bool:
    """i 处是否句末候选标记（不含后随边界判定）。"""
    ch = text[i]
    if ch in _CJK_TERMINATORS:
        return True
    if ch not in _ASCII_TERMINATORS:
        return False
    if ch == ".":
        # 小数：点两侧均为数字（3.14 / 1,000.50）——句末的 3.14. 仍可收句
        if i > 0 and text[i - 1].isdigit() and i + 1 < len(text) and text[i + 1].isdigit():
            return False
        if _is_abbreviation(text, i):
            return False
    return True


def _boundary_ok(text: str, end: int, *, strong: bool = False) -> bool:
    """end 处是否为句边界：strong（CJK 句末）无条件；否则 文本尾 / 空白 / CJK。"""
    if strong or end >= len(text):
        return True
    return text[end].isspace() or bool(_CJK_RE.match(text[end]))


def _track_mark(ch: str, stack: list[str]) -> None:
    """更新未闭合引号 / 括号栈（ASCII 双引号按栈顶翻转）。"""
    if ch == '"':
        if stack and stack[-1] == '"':
            stack.pop()
        else:
            stack.append('"')
        return
    expected = _OPEN_TO_CLOSE.get(ch)
    if expected is not None:
        stack.append(expected)
        return
    if ch in _CLOSERS and stack and stack[-1] == ch:
        stack.pop()


def _split_end(text: str, i: int, stack: list[str]) -> int | None:
    """句末候选 → 切点（end 独占）；不满足边界 / 处于未闭合包裹内 = None。"""
    if not _is_terminator(text, i):
        return None
    if stack:
        # 标点后紧跟的闭合标记按栈序收尾；未收全（仍在引号/括号内）不切
        end = i + 1
        remaining = list(stack)
        while end < len(text) and remaining and text[end] == remaining[-1]:
            remaining.pop()
            end += 1
        if remaining:
            return None
    else:
        end = i + 1
        while end < len(text) and text[end] in _CLOSERS:
            end += 1
    return end if _boundary_ok(text, end, strong=text[i] in _CJK_TERMINATORS) else None


def _content_len(segment: str) -> int:
    return sum(1 for c in segment if not c.isspace() and c not in _ALL_MARKERS)


def split_sentences(text: str, cursor: int = 0, *, min_chars: int = 2) -> SentenceSplit:
    """从 cursor 切出完整句（规则见模块 docstring）；返回句元组与新切点。"""
    cursor = max(0, min(int(cursor), len(text)))
    out: list[str] = []
    seg_start = cursor
    stack: list[str] = []
    i = cursor
    while i < len(text):
        end = _split_end(text, i, stack)
        if end is not None:
            segment = text[seg_start:end]
            n = _content_len(segment)
            if n == 0:
                seg_start = end            # 零内容段：越过，不成句
                stack.clear()
                i = end
                continue
            if n >= min_chars:
                out.append(segment.strip())
                seg_start = end
                stack.clear()
                i = end
                continue
            # 短句挂起，并入下一句：按普通字符继续扫描（闭合标记在后续迭代入栈）
        _track_mark(text[i], stack)
        i += 1
    return SentenceSplit(tuple(out), seg_start)


def flush_remainder(text: str, cursor: int) -> str:
    """cursor 之后的残余（strip 后可空）——flush / 软 flush 把它当末句提交。"""
    return text[max(0, int(cursor)):].strip()
