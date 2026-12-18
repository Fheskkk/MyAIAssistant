"""SoulRenderer：三部分全文拼接、不截尾、失败回退与渲染缓存。"""

from __future__ import annotations

from types import SimpleNamespace

from src.soul.render import SoulRenderer
from src.storage import governance as durable


def _names(ai_name='小助手', user_name='测试用户'):
    return SimpleNamespace(ai_name=ai_name, user_name=user_name, revision=1, state='ok')


def _names_provider(names=None):
    holder = {'value': names or _names()}

    def provider():
        return holder['value']
    provider.holder = holder
    return provider


def _soul_dir(tmp_path, *, identity='# 身份\n\n名字：{{ai_name}}\n',
              values='# 价值观\n\n诚实第一。\n',
              relationship='# 关系\n\n用户名：{{user_name}}\n'):
    root = tmp_path / 'data'
    soul = root / 'soul'
    soul.mkdir(parents=True)
    (soul / 'identity.md').write_text(identity, encoding='utf-8')
    (soul / 'values.md').write_text(values, encoding='utf-8')
    (soul / 'relationship.md').write_text(relationship, encoding='utf-8')
    return soul


def test_render_full_never_truncates_even_far_above_old_budget(tmp_path):
    long_para = '很长的内容。' * 1000
    soul = _soul_dir(tmp_path, identity=f'# 身份\n\n{long_para}', values=f'# 价值观\n\n{long_para}',
                      relationship=f'# 关系\n\n{long_para}')
    renderer = SoulRenderer(soul, names_provider=_names_provider())

    text = renderer.render_full()

    assert len(text) > 12000
    assert text.count(long_para) == 3


def test_render_substitutes_placeholders(tmp_path):
    soul = _soul_dir(tmp_path)
    renderer = SoulRenderer(soul, names_provider=_names_provider(_names('小晴', '阿风')))

    text = renderer.render_full()

    assert '名字：小晴' in text
    assert '用户名：阿风' in text
    assert '{{' not in text


def test_render_leaves_unknown_token_verbatim(tmp_path):
    soul = _soul_dir(tmp_path, values='# 价值观\n\n{{unknown_token}} 不是已知占位符。')
    renderer = SoulRenderer(soul, names_provider=_names_provider())

    text = renderer.render_full()

    assert '{{unknown_token}}' in text


def test_render_falls_back_to_last_success_when_ledger_becomes_unreadable(tmp_path, monkeypatch):
    soul = _soul_dir(tmp_path)
    renderer = SoulRenderer(soul, names_provider=_names_provider())
    good_text = renderer.render_full()
    assert good_text

    # 改一下文件内容使签名变化，强制下一次渲染绕过缓存、真正尝试解析账本。
    (soul / 'values.md').write_text('# 价值观\n\n诚实第一，且已改动。\n', encoding='utf-8')

    from src.soul import operations as operations_module

    def boom(_root):
        raise durable.StateUnreadable('state_unreadable')
    monkeypatch.setattr(operations_module, 'committed_view', boom)

    text, report = renderer.render_with_report()

    assert text == good_text
    assert report['state'] == 'stale'


def test_render_returns_unavailable_without_any_previous_success(tmp_path, monkeypatch):
    soul = _soul_dir(tmp_path)
    renderer = SoulRenderer(soul, names_provider=_names_provider())

    from src.soul import operations as operations_module

    def boom(_root):
        raise durable.StateUnreadable('state_unreadable')
    monkeypatch.setattr(operations_module, 'committed_view', boom)

    text, report = renderer.render_with_report()

    assert text == ''
    assert report['state'] == 'unavailable'


def test_render_cache_hit_skips_ledger_read(tmp_path, monkeypatch):
    soul = _soul_dir(tmp_path)
    renderer = SoulRenderer(soul, names_provider=_names_provider())
    renderer.render_with_report()

    from src.soul import operations as operations_module
    calls = {'count': 0}
    original = operations_module.committed_view

    def counting(root):
        calls['count'] += 1
        return original(root)
    monkeypatch.setattr(operations_module, 'committed_view', counting)

    renderer.render_with_report()

    assert calls['count'] == 0


def test_render_lists_missing_file_in_read_errors_and_renders_it_empty(tmp_path):
    soul = _soul_dir(tmp_path)
    (soul / 'values.md').unlink()
    renderer = SoulRenderer(soul, names_provider=_names_provider())

    text, report = renderer.render_with_report()

    assert report['state'] == 'ok'
    assert {'file': 'values.md', 'state': 'missing'} in report['read_errors']
    assert '诚实第一' not in text


def test_render_cache_invalidated_after_a_write(tmp_path):
    soul = _soul_dir(tmp_path)
    renderer = SoulRenderer(soul, names_provider=_names_provider())
    first = renderer.render_full()

    (soul / 'values.md').write_text('# 价值观\n\n新的价值表述。', encoding='utf-8')
    second = renderer.render_full()

    assert first != second
    assert '新的价值表述。' in second
