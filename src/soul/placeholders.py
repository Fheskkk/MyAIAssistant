"""灵魂占位符：{{ai_name}}/{{user_name}} 的渲染替换与正文规范化。

纯函数、零 IO。render_placeholders() 在渲染期把占位符换成当前名字；
to_placeholders() 在写入期把正文里的名字原文换回占位符，保证存档永远是
占位符形态（历史、差异、复核材料也是）。
"""
from __future__ import annotations

import re

AI_NAME_TOKEN = '{{ai_name}}'
USER_NAME_TOKEN = '{{user_name}}'

_DEFAULT_USER_NAME = '用户'
_ASCII_NAME_RE = re.compile(r'^[A-Za-z0-9\-_.]+$')
# ASCII 名字的词边界：左边紧邻字母/数字/下划线/连字符/句点都算复合词的一部分
# （不换）；右边紧邻字母/数字/下划线/连字符都算复合词（不换），但右边的句点只在
# 其后再跟字母或数字时才算复合词的一部分（'Hi zero.' 的结尾句点允许转换，
# 'zero.ai' 的句点后紧跟字母则不允许）。
_ASCII_BOUNDARY_LEFT = r'[A-Za-z0-9_\-.]'
_ASCII_BOUNDARY_RIGHT = r'(?:[A-Za-z0-9_\-]|\.(?=[A-Za-z0-9]))'

_TOKEN_RE = re.compile(re.escape(AI_NAME_TOKEN) + '|' + re.escape(USER_NAME_TOKEN))

# 约定行：“名字：<ai_name>” / “用户名：<user_name>”，冒号可全角可半角，
# 两侧允许空格；用户名可能带一个尾随的句号“。”，换成占位符后保留该句号。
_IDENTITY_LINE_RE = re.compile(r'^([ \t]*)名字([：:])[ \t]*(\S.*?)[ \t]*$', re.MULTILINE)
_RELATIONSHIP_LINE_RE = re.compile(r'^([ \t]*)用户名([：:])[ \t]*(\S.*?)[ \t]*$', re.MULTILINE)


def render_placeholders(text: str, names) -> str:
    """一遍正则扫描替换这两个 token；替换出的文字不再被二次扫描。"""
    mapping = {AI_NAME_TOKEN: names.ai_name, USER_NAME_TOKEN: names.user_name}
    return _TOKEN_RE.sub(lambda m: mapping[m.group(0)], text)


def _split_keepends(text: str) -> list[str]:
    # str.splitlines(keepends=True) 把 \r\n 当一个行尾，逐行换行风格原样保留。
    return text.splitlines(keepends=True)


def _line_ending(line: str) -> tuple[str, str]:
    for ending in ('\r\n', '\n', '\r'):
        if line.endswith(ending):
            return line[: -len(ending)], ending
    return line, ''


def _convert_convention_line(line: str, pattern: re.Pattern, token: str, value: str) -> str | None:
    """命中“名字：<value>”/“用户名：<value>”形式时，返回换成占位符的整行，否则 None。"""
    body, ending = _line_ending(line)
    match = pattern.match(body)
    if not match:
        return None
    indent, colon_char, current = match.group(1), match.group(2), match.group(3)
    trailing = ''
    if current.endswith('。') and current[:-1] == value:
        current, trailing = current[:-1], '。'
    if current != value:
        return None
    label = '名字' if token == AI_NAME_TOKEN else '用户名'
    return f'{indent}{label}{colon_char}{token}{trailing}{ending}'


def _replace_outside_tokens(text: str, needle: str, replacement: str, *, ascii_boundary: bool) -> str:
    if not needle:
        return text
    parts = _TOKEN_RE.split(text)
    tokens = _TOKEN_RE.findall(text)
    pattern = re.escape(needle)
    if ascii_boundary:
        pattern = rf'(?<!{_ASCII_BOUNDARY_LEFT}){pattern}(?!{_ASCII_BOUNDARY_RIGHT})'
    compiled = re.compile(pattern)
    converted = [compiled.sub(replacement, part) for part in parts]
    out = [converted[0]]
    for token, part in zip(tokens, converted[1:]):
        out.append(token)
        out.append(part)
    return ''.join(out)


def to_placeholders(text: str, names) -> str:
    """把正文里当前名字的原文形态换成占位符；幂等，CRLF/LF 原样保留。"""
    ai_name, user_name = names.ai_name, names.user_name
    lines = _split_keepends(text)
    converted_lines = []
    for line in lines:
        replaced = _convert_convention_line(line, _IDENTITY_LINE_RE, AI_NAME_TOKEN, ai_name)
        if replaced is None:
            replaced = _convert_convention_line(line, _RELATIONSHIP_LINE_RE, USER_NAME_TOKEN, user_name)
        converted_lines.append(replaced if replaced is not None else line)
    result = ''.join(converted_lines)

    candidates = []
    if len(ai_name) >= 2:
        candidates.append((ai_name, AI_NAME_TOKEN))
    if len(user_name) >= 2 and user_name != _DEFAULT_USER_NAME:
        candidates.append((user_name, USER_NAME_TOKEN))
    # 先换更长的名字，避免一个名字是另一个名字子串时的错误部分匹配。
    candidates.sort(key=lambda pair: len(pair[0]), reverse=True)
    for name, token in candidates:
        ascii_boundary = bool(_ASCII_NAME_RE.match(name))
        result = _replace_outside_tokens(result, name, token, ascii_boundary=ascii_boundary)
    return result
