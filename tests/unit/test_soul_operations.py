"""SoulOperations：容量门禁、占位符规范化、改名行校验与历史顺序（操作序号）。"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from src.common import crash_hook
from src.soul.operations import FILE_CAPACITY, PROMPT_VERSION, SoulOperations, SoulRejection, committed_view
from src.storage import governance as durable
from tests._memory_event_store import MemoryEventStore


def _names(ai_name='小助手', user_name='测试用户'):
    return SimpleNamespace(ai_name=ai_name, user_name=user_name, revision=1, state='ok')


def _root(tmp_path, *, identity='# 身份\n\n我是小助手。\n', values='# 价值观\n\n诚实第一。\n',
          relationship='# 关系\n\n## 当前状态\n\n平静。\n'):
    root = tmp_path / 'data'
    soul = root / 'soul'
    soul.mkdir(parents=True)
    (soul / 'identity.md').write_text(identity, encoding='utf-8')
    (soul / 'values.md').write_text(values, encoding='utf-8')
    (soul / 'relationship.md').write_text(relationship, encoding='utf-8')
    return root


def _ops(root, names=None):
    return SoulOperations(MemoryEventStore(root), names_provider=lambda: (names or _names()))


def _rid():
    return uuid.uuid4().hex


async def _submit(ops, request, **kwargs):
    return await ops.submit(request, **kwargs)


def _body_paragraph(ops, file):
    """文件里第一个不是纯标题的段落（演化不能改写纯标题段落）及文件当前版本。"""
    view = committed_view(ops.root)
    files = {f['file']: f for f in view['files']}
    paragraph = next(p for p in files[file]['paragraphs'] if p['heading'] is None)
    return paragraph, files[file]['version']


def test_capacity_exceeded_rejects_growth_past_cap_with_detail(tmp_path):
    root = _root(tmp_path)
    ops = _ops(root)
    paragraph, version = _body_paragraph(ops, 'identity.md')
    oversized = 'x' * (FILE_CAPACITY['identity.md'] + 1)
    request = dict(expected_versions={'identity.md': version}, rewrites=[
        dict(file='identity.md', target=paragraph['target'], action='replace',
             new_text=oversized, reason='test')])

    with pytest.raises(SoulRejection) as excinfo:
        ops._prepare(request, actor='refine')

    assert excinfo.value.code == 'capacity_exceeded'
    assert excinfo.value.detail['file'] == 'identity.md'
    assert excinfo.value.detail['capacity'] == FILE_CAPACITY['identity.md']
    assert excinfo.value.detail['after_chars'] > excinfo.value.detail['capacity']


def test_capacity_allows_shrinking_an_already_oversized_file(tmp_path):
    oversized = '身份正文。' * 400
    root = _root(tmp_path, identity=f'# 身份\n\n{oversized}\n')
    ops = _ops(root)
    view = committed_view(root)
    identity = next(f for f in view['files'] if f['file'] == 'identity.md')
    paragraph = next(p for p in identity['paragraphs'] if p['content'].startswith('身份正文。'))
    assert len(paragraph['content']) > FILE_CAPACITY['identity.md']
    shorter = '短一些的身份正文。'
    request = dict(expected_versions={'identity.md': identity['version']}, rewrites=[
        dict(file='identity.md', target=paragraph['target'], action='replace',
             new_text=shorter, reason='压缩')])

    result = ops._prepare(request, actor='refine')

    assert result['status'] == 'ready'


def test_remove_middle_paragraph_leaves_exactly_one_blank_line(tmp_path):
    root = _root(tmp_path, relationship='# 关系\n\n第一段。\n\n要删除的中间段。\n\n第三段。\n')
    ops = _ops(root)
    view = committed_view(root)
    rel = next(f for f in view['files'] if f['file'] == 'relationship.md')
    target_para = next(p for p in rel['paragraphs'] if p['content'].strip() == '要删除的中间段。')
    request = dict(expected_versions={'relationship.md': rel['version']}, rewrites=[
        dict(file='relationship.md', target=target_para['target'], action='remove',
             new_text='', reason='合并压缩')])

    result = ops._prepare(request, actor='refine')

    body = result['after_bodies']['relationship.md']
    assert '要删除的中间段。' not in body
    assert '第一段。\n\n第三段。' in body
    assert '\n\n\n' not in body


def test_remove_last_paragraph_leaves_exactly_one_blank_line(tmp_path):
    root = _root(tmp_path, relationship='# 关系\n\n保留段落。\n\n要删除的最后一段。\n')
    ops = _ops(root)
    view = committed_view(root)
    rel = next(f for f in view['files'] if f['file'] == 'relationship.md')
    target_para = next(p for p in rel['paragraphs'] if p['content'].strip() == '要删除的最后一段。')
    request = dict(expected_versions={'relationship.md': rel['version']}, rewrites=[
        dict(file='relationship.md', target=target_para['target'], action='remove',
             new_text='', reason='合并压缩')])

    result = ops._prepare(request, actor='refine')

    body = result['after_bodies']['relationship.md']
    assert '要删除的最后一段。' not in body
    # 最后一段自己的正则匹配会吞掉文件末尾那个换行符（它不是分隔符，是这段内容
    # 本身的一部分）；向前多吞一个分隔符后，剩下的正文干净利落，没有空行堆积。
    assert body == '# 关系\n\n保留段落。'
    assert '\n\n\n' not in body


def test_remove_middle_paragraph_with_crlf_body_leaves_exactly_one_blank_line(tmp_path):
    root = _root(tmp_path, relationship='# 关系\r\n\r\n第一段。\r\n\r\n要删除的中间段。\r\n\r\n第三段。\r\n')
    ops = _ops(root)
    view = committed_view(root)
    rel = next(f for f in view['files'] if f['file'] == 'relationship.md')
    target_para = next(p for p in rel['paragraphs'] if p['content'].strip() == '要删除的中间段。')
    request = dict(expected_versions={'relationship.md': rel['version']}, rewrites=[
        dict(file='relationship.md', target=target_para['target'], action='remove',
             new_text='', reason='合并压缩')])

    result = ops._prepare(request, actor='refine')

    body = result['after_bodies']['relationship.md']
    assert '要删除的中间段。' not in body
    assert '第一段。\r\n\r\n第三段。' in body
    assert '\r\n\r\n\r\n' not in body


def test_heading_only_paragraph_cannot_be_replaced_by_refine(tmp_path):
    root = _root(tmp_path, values='# 价值观\n\n正文段落。\n')
    ops = _ops(root)
    view = committed_view(root)
    values_file = next(f for f in view['files'] if f['file'] == 'values.md')
    heading_para = next(p for p in values_file['paragraphs'] if p['heading'] == '# 价值观'
                         and p['content'].strip() == '# 价值观')
    request = dict(expected_versions={'values.md': values_file['version']}, rewrites=[
        dict(file='values.md', target=heading_para['target'], action='replace',
             new_text='替换标题', reason='test')])

    with pytest.raises(SoulRejection) as excinfo:
        ops._prepare(request, actor='refine')

    assert excinfo.value.code == 'invalid_target'
    assert excinfo.value.detail['reason'] == 'heading_paragraph'


_HISTORY_ITEM_KEYS = {'version', 'file', 'request_id', 'intent_id', 'actor', 'trigger', 'reason',
                      'prompt_version', 'before_version', 'after_version', 'source_refs',
                      'body_state', 'diff'}
_STATUS_KEYS = {'request_id', 'status', 'before_versions', 'after_versions', 'error', 'retryable'}


class _Crash(Exception):
    pass


def _rewrite_last(ops, request_id, texts):
    """经真实的 preview/submit 提交一次改写：texts 里每个文件的最后一段换成对应文本。"""
    files = {f['file']: f for f in committed_view(ops.root)['files']}
    request = dict(
        expected_versions={name: files[name]['version'] for name in texts},
        rewrites=[dict(file=name, target=files[name]['paragraphs'][-1]['target'], action='replace',
                       new_text=text, reason=f'{request_id}:{name}') for name, text in texts.items()])
    request['preview_hash'] = ops.preview(request, actor='refine')['preview_hash']
    request['request_id'] = request_id
    result = asyncio.run(ops.submit(request, actor='refine'))
    assert result['status'] == 'completed'
    return result


def _history_pairs(ops, **kwargs):
    return [(item['request_id'], item['file']) for item in ops.history(limit=100, **kwargs)['items']]


def _paged_pairs(ops, limit, **kwargs):
    """沿 next_cursor 翻完所有页，按页拼成 (request_id, file) 列表；每页都不能是空页。"""
    pairs, cursor = [], None
    for _ in range(50):
        page = ops.history(limit=limit, cursor=cursor, **kwargs)
        assert 1 <= len(page['items']) <= limit
        pairs += [(item['request_id'], item['file']) for item in page['items']]
        cursor = page['next_cursor']
        if cursor is None:
            return pairs
    raise AssertionError('next_cursor never ended')


def _numbers(root):
    operations = durable.read_state(root, 'soul_versions')['operations']
    return {request_id: op.get('seq') for request_id, op in operations.items()}


def test_history_file_filter_and_paging_keep_the_same_newest_first_order(tmp_path):
    root = _root(tmp_path)
    ops = _ops(root)
    for request_id, names in (('op-e', ['values.md']), ('op-b', ['identity.md']),
                              ('op-d', ['values.md', 'identity.md']),
                              ('op-a', ['relationship.md']), ('op-c', ['values.md'])):
        _rewrite_last(ops, request_id, {name: f'{request_id} 改写 {name}' for name in names})

    everything = [('op-c', 'values.md'), ('op-a', 'relationship.md'), ('op-d', 'identity.md'),
                  ('op-d', 'values.md'), ('op-b', 'identity.md'), ('op-e', 'values.md')]
    assert _history_pairs(ops) == everything
    assert _paged_pairs(ops, 1) == everything
    assert _paged_pairs(ops, 4) == everything
    for name in ('identity.md', 'values.md', 'relationship.md'):
        filtered = [pair for pair in everything if pair[1] == name]
        assert _history_pairs(ops, file=name) == filtered
        assert _paged_pairs(ops, 1, file=name) == filtered
    assert set(ops.history(limit=100)) == {'items', 'next_cursor'}
    assert all(set(item) == _HISTORY_ITEM_KEYS for item in ops.history(limit=100)['items'])


def test_history_of_a_ledger_without_operations_is_empty(tmp_path):
    ops = _ops(_root(tmp_path))

    assert ops.history() == {'items': [], 'next_cursor': None}


@pytest.fixture
def storage_reads(monkeypatch):
    """数一数 durable.read_bytes 读了什么：账本（state/soul_versions.json）几次，版本正文
    （soul_versions/<版本>.txt）几次。"""
    reads = {'ledger': 0, 'bodies': 0}
    real = durable.read_bytes

    def counting(root, relative):
        if relative == 'state/soul_versions.json':
            reads['ledger'] += 1
        elif relative.startswith('soul_versions/'):
            reads['bodies'] += 1
        return real(root, relative)

    monkeypatch.setattr(durable, 'read_bytes', counting)
    return reads


def _many_operations(root, count):
    """同一文件上依次改写的 count 条操作（op-00 最早、序号最小）；正文快照文件不存在。"""
    _write_ledger(root, *(
        _hand_built_operation(f'op-{n:02d}', {'values.md': (f'v{n}', f'v{n + 1}')}, seq=n + 1)
        for n in range(count)))


def test_history_reads_the_ledger_once_per_call_and_builds_only_the_requested_page(
        tmp_path, storage_reads):
    """账本随操作数增长（150 条操作约 4.4 MB）：整个 history() 只读、解析一次账本，
    只为请求的这一页条目读正文，不为每个条目重读整本账本。"""
    root = _root(tmp_path)
    _many_operations(root, 40)
    ops = _ops(root)

    first = ops.history(limit=5)

    assert [item['request_id'] for item in first['items']] == [f'op-{n:02d}' for n in range(39, 34, -1)]
    assert storage_reads == {'ledger': 1, 'bodies': 5}
    second = ops.history(limit=5, cursor=first['next_cursor'])
    assert [item['request_id'] for item in second['items']][0] == 'op-34'
    assert storage_reads == {'ledger': 2, 'bodies': 10}  # 第二次调用：再一次账本、再 5 份正文
    ops.history(file='values.md', limit=3)
    ops.history(file='identity.md', limit=3)  # 没有该文件的条目：读一次账本，不读正文
    assert storage_reads == {'ledger': 4, 'bodies': 13}


def _paged_items(ops, limit, **kwargs):
    """沿 next_cursor 翻完所有页，拼出完整的条目（含 diff、body_state 等所有字段）。"""
    items, cursor = [], None
    for _ in range(50):
        page = ops.history(limit=limit, cursor=cursor, **kwargs)
        items += page['items']
        cursor = page['next_cursor']
        if cursor is None:
            return items
    raise AssertionError('next_cursor never ended')


def test_history_pages_are_slices_of_the_full_listing_with_every_field(tmp_path):
    root = _root(tmp_path)
    ops = _ops(root)
    for request_id, names in (('op-a', ['values.md']), ('op-b', ['identity.md', 'values.md']),
                              ('op-c', ['relationship.md']), ('op-d', ['values.md'])):
        _rewrite_last(ops, request_id, {name: f'{request_id} 改写 {name}' for name in names})
    full = ops.history(limit=100)['items']

    assert len(full) == 5 and all(item['body_state'] == 'available' for item in full)
    assert all(item['diff'] for item in full)
    for limit in (1, 2, 3, 4):
        assert _paged_items(ops, limit) == full
    for name in ('identity.md', 'values.md', 'relationship.md'):
        filtered = [item for item in full if item['file'] == name]
        assert ops.history(file=name, limit=100)['items'] == filtered
        assert _paged_items(ops, 1, file=name) == filtered


def test_cursor_paging_continues_when_a_new_operation_lands_between_two_pages(tmp_path):
    root = _root(tmp_path)
    ops = _ops(root)
    for request_id in ('op-d', 'op-b', 'op-c', 'op-a'):
        _rewrite_last(ops, request_id, {'values.md': f'{request_id} 改写后的正文。'})
    first = ops.history(file='values.md', limit=2)
    assert [item['request_id'] for item in first['items']] == ['op-a', 'op-c']

    _rewrite_last(ops, 'op-e', {'values.md': 'op-e 改写后的正文。'})
    second = ops.history(file='values.md', limit=2, cursor=first['next_cursor'])

    # 新操作排在最前，不会插进已经翻过的位置之后：下一页接着 op-c 往下，不重复也不漏。
    assert [item['request_id'] for item in second['items']] == ['op-b', 'op-d']
    assert second['next_cursor'] is None


def test_each_operation_is_numbered_when_recorded_and_keeps_its_number_through_recovery(
        tmp_path, monkeypatch):
    root = _root(tmp_path)
    ops = _ops(root)
    first = _rewrite_last(ops, 'op-1', {'values.md': '第一次。'})
    _rewrite_last(ops, 'op-2', {'values.md': '第二次。'})

    def crash_after_intent(point, **context):
        if point == 'soul.intent_written':
            raise _Crash(point)

    with monkeypatch.context() as patch:
        patch.setattr(crash_hook, '_crash_hook', crash_after_intent)
        with pytest.raises(_Crash):
            _rewrite_last(ops, 'op-3', {'values.md': '第三次。'})
    assert ops.status('op-3')['status'] == 'pending'
    assert _numbers(root) == {'op-1': 1, 'op-2': 2, 'op-3': 3}
    assert [rid for rid, _ in _history_pairs(ops)] == ['op-2', 'op-1']
    assert '第三次。' not in (root / 'soul' / 'values.md').read_text(encoding='utf-8')

    asyncio.run(ops.recover())

    assert ops.status('op-3')['status'] == 'completed'
    assert '第三次。' in (root / 'soul' / 'values.md').read_text(encoding='utf-8')
    assert _numbers(root) == {'op-1': 1, 'op-2': 2, 'op-3': 3}
    _rewrite_last(ops, 'op-4', {'values.md': '第四次。'})
    assert _numbers(root)['op-4'] == 4
    assert [rid for rid, _ in _history_pairs(ops)] == ['op-4', 'op-3', 'op-2', 'op-1']
    # 序号只是账本内部的排序依据，不进入 status / submit 的返回形状。
    assert set(first) == _STATUS_KEYS
    assert set(ops.status('op-1')) == _STATUS_KEYS


def _hand_built_operation(request_id, versions, seq):
    """账本里一条已完成的操作。versions：{文件: (改写前版本, 改写后版本)}；seq：入账序号。"""
    names = sorted(versions)
    return dict(
        request_id=request_id, status='completed', actor='refine', trigger='nightly', retryable=False,
        seq=seq, intent_id='evt_' + request_id, prompt_version=PROMPT_VERSION,
        fingerprint='fp-' + request_id, error=None,
        rewrites=[dict(file=name, action='replace', new_text='新', reason=f'{request_id}:{name}')
                  for name in names],
        before_bodies={name: '旧' for name in names}, after_bodies={name: '新' for name in names},
        before_versions={name: versions[name][0] for name in names},
        after_versions={name: versions[name][1] for name in names},
        before_metadata={name: {} for name in names}, metadata={name: {} for name in names},
        diffs=[{'file': name, 'diff': ''} for name in names])


def _write_ledger(root, *operations):
    durable.write_state(root, 'soul_versions',
                        {'operations': {op['request_id']: op for op in operations}})


def test_view_lists_the_three_soul_files_with_chars_capacity_and_names(tmp_path):
    root = _root(tmp_path)
    ops = _ops(root)

    view = ops.view()

    assert {f['file'] for f in view['files']} == {'identity.md', 'values.md', 'relationship.md'}
    assert set(view['names']) == {'ai_name', 'user_name', 'revision', 'state'}
    for f in view['files']:
        assert 'chars' in f and 'capacity' in f
