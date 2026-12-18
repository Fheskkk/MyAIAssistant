"""占位符正文规范化（to_placeholders）：把 AI 名和用户名换成 {{ai_name}}/{{user_name}} 的规则。"""

from __future__ import annotations

from types import SimpleNamespace

from src.soul import placeholders


def _names(ai_name='小助手', user_name='测试用户'):
    return SimpleNamespace(ai_name=ai_name, user_name=user_name)


def test_to_placeholders_skips_short_names_outside_convention_lines():
    # 短名字（<2 字符）只在约定行换占位符，正文其余位置保留原文，
    # 避免把单字名字误换成普通文字里的同一个字。
    names = _names(ai_name='灵', user_name='风')
    text = '名字：灵\n\n灵在这里，风也在这里。'

    converted = placeholders.to_placeholders(text, names)

    assert converted == '名字：{{ai_name}}\n\n灵在这里，风也在这里。'
