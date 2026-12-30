"""灵魂提炼 v3：小批量、一次一个方面、必须引用原文。

v3 的方案用服务端段落编号（文件#P编号）定位、用 evidence/inherit 换算引用；
本文件钉住提炼行为链：一篇日记一次起步调用、下一篇看到上一篇的提交、已有游标
时也能落盘、单元失败不阻断下一单元、领取等待共享锁、对话增量单独成一个单元、
ai_status 跟读/重读走、重读替换旧派生段落、血缘未知不重读、渠道暂停停轮续跑。
"""

from __future__ import annotations

import asyncio
import json
import types

import pytest

from src.diary.service import DiaryService
from src.events import new_event
from src.llm import health
from src.soul.refine import SoulRefiner
from src.storage import governance as durable
from tests._memory_event_store import MemoryEventStore


class FakeLLM:
    """按调用序返回方案 JSON 文本；记录每次输入材料（断言逐单元/逐方面的材料面）。"""

    def __init__(self, reply):
        self.model = 'fake-soul'
        self.calls: list[str] = []
        self._reply = reply

    async def chat(self, ctx):
        materials = str(ctx.current.payload.get('content') or '')
        self.calls.append(materials)
        yield types.SimpleNamespace(delta=self._reply(len(self.calls) - 1, materials))


class FakeReviewLLM:
    """复核角色客户端：固定接受（不触发复核分支的用例用它占位）。"""

    model = 'fake-review'

    def __init__(self):
        self.calls = 0

    async def chat(self, _ctx):
        self.calls += 1
        yield types.SimpleNamespace(delta=json.dumps(
            {'decision': 'accept', 'reason': 'ok', 'keep_indices': []}))


class RejectOnceReviewLLM:
    """复核角色客户端：第一次调用拒绝，之后固定接受（钉住续问行为）。"""

    model = 'fake-review'

    def __init__(self):
        self.calls = 0

    async def chat(self, _ctx):
        self.calls += 1
        decision = 'reject' if self.calls == 1 else 'accept'
        yield types.SimpleNamespace(delta=json.dumps(
            {'decision': decision, 'reason': 'ok', 'keep_indices': []}))


class RejectAllReviewLLM:
    """复核角色客户端：固定拒绝（钉住清理方案被反复拒绝时不收尾）。"""

    model = 'fake-review'

    def __init__(self):
        self.calls = 0

    async def chat(self, _ctx):
        self.calls += 1
        yield types.SimpleNamespace(delta=json.dumps(
            {'decision': 'reject', 'reason': 'ok', 'keep_indices': []}))


def _root(tmp_path):
    root = tmp_path / 'data'
    (root / 'soul').mkdir(parents=True)
    (root / 'soul' / 'identity.md').write_text('# 身份\n\n名字：小晴\n', encoding='utf-8')
    (root / 'soul' / 'values.md').write_text('# 价值观\n\n保持真诚。\n', encoding='utf-8')
    (root / 'soul' / 'relationship.md').write_text(
        '# 关系\n\n## 当前状态\n\n平静。\n', encoding='utf-8')
    return root


def _diaries(tmp_path, *texts):
    diary = tmp_path / 'diary'
    diary.mkdir()
    for name, text in zip(('2026-10.md', '2026-11.md'), texts):
        (diary / name).write_text(text, encoding='utf-8')
    return diary


def _no_change(_index, _materials):
    return json.dumps({'decision': 'no_change', 'reason': '没有需要改动的内容'})


def _change(*, file='relationship.md', paragraph='relationship.md#P3', action='append',
           text='十月之后更亲近。', reason='十月日记', evidence=('d1',), inherit=()):
    rewrite = {'action': action, 'paragraph': paragraph, 'text': text, 'evidence': list(evidence)}
    if inherit:
        rewrite['inherit'] = list(inherit)
    return json.dumps({'decision': 'change', 'aspect': '近期事实', 'file': file,
                       'reason': reason, 'rewrites': [rewrite]})


def test_soul_refines_diaries_one_call_each(tmp_path):
    root = _root(tmp_path)
    diary = _diaries(tmp_path, '# 十月\n\n十月正文甲。\n', '# 十一月\n\n十一月正文乙。\n')
    llm = FakeLLM(_no_change)
    refiner = SoulRefiner(MemoryEventStore(root), llm, diary, llm_review=FakeReviewLLM())

    assert asyncio.run(refiner.refine()) == 0

    assert len(llm.calls) == 2  # 每篇一次方面评估（第一次就 no_change，单元结束）
    assert '十月正文甲' in llm.calls[0] and '十一月正文乙' not in llm.calls[0]
    assert '十一月正文乙' in llm.calls[1] and '十月正文甲' not in llm.calls[1]
    ledger = durable.read_state(root, 'diary_versions')
    for path in ('2026-10.md', '2026-11.md'):
        record = ledger['sources'][path]['soul']
        assert record['status'] == 'committed'
        assert record['committed_source_version'] == durable.digest((diary / path).read_bytes())
        assert record['pending_transition_id'] is None


def test_soul_two_real_aspects_commit_in_the_same_unit(tmp_path):
    """一个单元里第一次调用改一个方面并提交，第二次调用（「还有
    别的方面吗」）又提出一个不同的、同样有依据的真实改动，也在同一单元里提交；
    第三次调用才是 no_change 结束单元。"""
    root = _root(tmp_path)
    diary = _diaries(tmp_path, '# 十月\n\n十月正文甲。\n')

    def reply(index, materials):
        if index == 0:
            return _change(text='十月之后更亲近。', reason='第一个方面')
        if index == 1:
            # 第二次调用的材料里应该已经带着第一次处理过的方面，证明确实问了
            # “除已处理的方面外还有没有”，不是重新评估同一个方面。
            assert '已评估过的方面' in materials
            return _change(text='周末喜欢安静。', reason='第二个方面')
        return _no_change(index, materials)

    llm = FakeLLM(reply)
    refiner = SoulRefiner(MemoryEventStore(root), llm, diary, llm_review=FakeReviewLLM())

    assert asyncio.run(refiner.refine()) == 2  # 两个方面都提交，各算一次 applied

    assert len(llm.calls) == 3
    assert '已评估过的方面' in llm.calls[1]
    body = (root / 'soul' / 'relationship.md').read_text(encoding='utf-8')
    assert '十月之后更亲近。' in body and '周末喜欢安静。' in body
    ledger = durable.read_state(root, 'diary_versions')
    record = ledger['sources']['2026-10.md']['soul']
    assert record['status'] == 'committed'


def test_soul_rejected_aspect_still_asks_about_the_next_aspect(tmp_path):
    """复核拒绝不是模型的 no_change——继续问下一个方面，第二个方面
    （没有审核门槛的 relationship.md 日常更新）仍能在同一单元里提交。"""
    root = _root(tmp_path)
    diary = _diaries(tmp_path, '# 十月\n\n十月正文甲。\n')

    def reply(index, materials):
        if index == 0:
            # values.md 恒高影响：触发复核，第一次复核固定拒绝。
            return _change(file='values.md', paragraph='values.md#P2',
                           action='append', text='新增一条待复核的价值观。', reason='第一个方面',
                           evidence=('d1',))
        if index == 1:
            assert '已评估过的方面' in materials
            return _change(text='周末喜欢安静。', reason='第二个方面')
        return _no_change(index, materials)

    llm = FakeLLM(reply)
    review = RejectOnceReviewLLM()
    refiner = SoulRefiner(MemoryEventStore(root), llm, diary, llm_review=review)

    assert asyncio.run(refiner.refine()) == 1  # 第一个方面被拒绝，不计入 applied

    assert review.calls == 1  # 只有第一个方面触发复核（values.md 恒高影响）
    assert len(llm.calls) == 3  # 拒绝 -> 续问第二个方面 -> no_change 结束
    values = (root / 'soul' / 'values.md').read_text(encoding='utf-8')
    assert '新增一条待复核的价值观。' not in values  # 被拒绝的改动没有落地
    relationship = (root / 'soul' / 'relationship.md').read_text(encoding='utf-8')
    assert '周末喜欢安静。' in relationship
    ledger = durable.read_state(root, 'diary_versions')
    assert ledger['sources']['2026-10.md']['soul']['status'] == 'committed'


def test_soul_next_diary_sees_previous_commit(tmp_path):
    root = _root(tmp_path)
    diary = _diaries(tmp_path, '# 十月\n\n十月正文甲。\n', '# 十一月\n\n十一月正文乙。\n')

    def reply(index, materials):
        if index == 0:
            return _change(text='十月之后更亲近。')
        return _no_change(index, materials)

    llm = FakeLLM(reply)
    refiner = SoulRefiner(MemoryEventStore(root), llm, diary, llm_review=FakeReviewLLM())

    assert asyncio.run(refiner.refine()) == 1

    assert '十月之后更亲近。' not in llm.calls[0]
    assert '十月之后更亲近。' in llm.calls[1]
    assert (root / 'soul' / 'relationship.md').read_text(encoding='utf-8').count(
        '十月之后更亲近。') == 1


def test_soul_rewrite_with_existing_cursor(tmp_path):
    """已有事件流位点时也要能生成 request_id 并落盘（date 不可直接 JSON 化）。"""
    from datetime import date

    from src.storage.state_store import write_soul_cursor

    root = _root(tmp_path)
    write_soul_cursor(root, date(2026, 1, 1), 0)
    diary = _diaries(tmp_path, '# 十月\n\n十月正文甲。\n', '# 十一月\n\n十一月正文乙。\n')

    def reply(index, materials):
        if index == 0:
            return _change(text='游标存在时也要落盘。')
        return _no_change(index, materials)

    refiner = SoulRefiner(MemoryEventStore(root), FakeLLM(reply), diary,
                         llm_review=FakeReviewLLM())

    assert asyncio.run(refiner.refine()) == 1
    assert '游标存在时也要落盘。' in (
        root / 'soul' / 'relationship.md').read_text(encoding='utf-8')


def test_soul_one_diary_failure_does_not_block_next(tmp_path):
    """单篇解析失败（JSON 非法重试一次仍失败）只记一次失败计数，不阻断同一轮里的下一篇；
    未到 3 次上限前仍是 running（可再次领取重试），不是直接 failed/parked。"""
    root = _root(tmp_path)
    diary = _diaries(tmp_path, '# 十月\n\n十月正文甲。\n', '# 十一月\n\n十一月正文乙。\n')
    replies = ['不是JSON', '仍然不是JSON', _no_change(0, '')]
    llm = FakeLLM(lambda index, _materials: replies[index])
    refiner = SoulRefiner(MemoryEventStore(root), llm, diary, llm_review=FakeReviewLLM())

    assert asyncio.run(refiner.refine()) == 0

    assert len(llm.calls) == 3  # 第一篇：JSON 重试 1 次后放弃（本单元结束）；第二篇仍被处理
    ledger = durable.read_state(root, 'diary_versions')
    first = ledger['sources']['2026-10.md']['soul']
    assert first['status'] == 'running' and first['pending_transition_id'] is not None
    assert ledger['transitions'][first['pending_transition_id']]['attempts'] == 1
    assert ledger['sources']['2026-11.md']['soul']['status'] == 'committed'
    consumption = durable.read_state(root, 'soul_consumption')
    assert consumption['status'] == 'failed' and consumption['error'] == 'extraction_failed'


def test_event_batch_partial_success_then_failure_commits_once_and_does_not_count_as_an_attempt(
        tmp_path):
    """一次事件批次的单元内，第一个方面先真的提交了改动，第二个方面
    （「还有别的方面吗」）才失败——按已提交的改动收尾（一次提交、位点推进），
    失败记成问题但不计入这个批次的失败次数（不是「这个批次失败一次」）。"""
    root = _root(tmp_path)
    writer = MemoryEventStore(root)
    asyncio.run(writer.append(new_event(
        'message', None, role='user', content='对话增量甲', channel='test')))

    def reply(index, _materials):
        if index == 0:
            # 事件批次的证据是 u*（批内用户消息编号），不是 d*（日记片段）。
            return _change(text='对话增量甲之后更亲近。', reason='第一个方面', evidence=('u1',))
        return '不是JSON'  # 第二次与反问重试都非法 JSON -> extraction_failed

    llm = FakeLLM(reply)
    refiner = SoulRefiner(writer, llm, tmp_path / 'diary', llm_review=FakeReviewLLM())

    assert asyncio.run(refiner.refine()) == 1  # 第一个方面的改动算一次 applied

    assert len(llm.calls) == 3  # 改动 + 失败的第二次 + 反问重试（仍失败）
    body = (root / 'soul' / 'relationship.md').read_text(encoding='utf-8')
    assert '对话增量甲之后更亲近。' in body
    consumption = durable.read_state(root, 'soul_consumption')
    assert consumption['status'] == 'needs_review'
    assert consumption['error'] == 'extraction_failed'
    recent = consumption['recent_units'][-1]
    assert recent['outcome'] == 'changed' and recent['error'] == 'extraction_failed'
    # 没有把这次失败计入这个批次的失败次数：event_attempts 里不该留下记录。
    assert not consumption.get('event_attempts')
    assert not consumption.get('skipped_batches')


def test_failing_event_batch_is_attempted_once_per_run_and_skipped_after_three_runs(tmp_path):
    """同一个事件批次每轮只尝试一次（失败后本轮不再重取同一批次重评），
    由下一轮重新尝试；连续 3 轮失败后才跳过（位点推进，记入 skipped_batches）。"""
    root = _root(tmp_path)
    writer = MemoryEventStore(root)
    asyncio.run(writer.append(new_event(
        'message', None, role='user', content='对话增量甲', channel='test')))
    llm = FakeLLM(lambda index, _materials: '不是JSON')
    refiner = SoulRefiner(writer, llm, tmp_path / 'diary', llm_review=FakeReviewLLM())

    assert asyncio.run(refiner.refine()) == 0
    assert len(llm.calls) == 2  # 本轮只尝试这一个批次一次（含反问重试），不反复重取
    consumption = durable.read_state(root, 'soul_consumption')
    assert consumption['status'] == 'failed' and consumption['error'] == 'extraction_failed'
    assert not consumption.get('skipped_batches')  # 第 1 次失败：还没到上限

    assert asyncio.run(refiner.refine()) == 0
    assert len(llm.calls) == 4  # 第二轮同一批次再尝试一次
    consumption = durable.read_state(root, 'soul_consumption')
    assert not consumption.get('skipped_batches')  # 第 2 次失败：仍未到上限

    assert asyncio.run(refiner.refine()) == 0
    assert len(llm.calls) == 6  # 第三轮：第 3 次失败，到达上限，跳过
    consumption = durable.read_state(root, 'soul_consumption')
    assert len(consumption['skipped_batches']) == 1
    assert consumption['skipped_batches'][0]['error'] == 'extraction_failed'

    # 跳过之后游标已越过这个批次：下一轮没有事件批次可处理了，只剩日记（0 篇）。
    assert asyncio.run(refiner.refine()) == 0
    assert len(llm.calls) == 6  # 没有新调用：批次已被跳过，位点已推进


def test_claim_waits_for_shared_ledger_lock(tmp_path):
    """领取方遇到账本锁被占用时，应等待重试而不是抛 BlockingIOError。"""
    import threading

    from src.storage import diary_source as diary

    root = tmp_path / 'data'
    root.mkdir()
    source = tmp_path / 'diary'
    source.mkdir()
    (source / '2026-10.md').write_text('# 十月\n\n正文。\n', encoding='utf-8')

    held, release = threading.Event(), threading.Event()

    def hold():
        with durable.domain_lock(root, 'diary_versions'):
            held.set()
            release.wait(5)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert held.wait(5)
    try:
        async def run():
            task = asyncio.create_task(
                diary.claim_diary_async(root, source, '2026-10.md', 'soul'))
            await asyncio.sleep(0.12)
            assert not task.done()
            release.set()
            return await asyncio.wait_for(task, 5)

        transition = asyncio.run(run())
    finally:
        release.set()
        thread.join(5)
    assert transition['consumer'] == 'soul'


def test_soul_event_increment_is_its_own_call(tmp_path):
    root = _root(tmp_path)
    diary = _diaries(tmp_path, '# 十月\n\n十月正文甲。\n', '# 十一月\n\n十一月正文乙。\n')
    writer = MemoryEventStore(root)
    asyncio.run(writer.append(new_event(
        'message', None, role='user', content='对话增量甲', channel='test')))
    llm = FakeLLM(_no_change)
    refiner = SoulRefiner(writer, llm, diary, llm_review=FakeReviewLLM())

    assert asyncio.run(refiner.refine()) == 0

    assert len(llm.calls) == 3  # 事件批次一次评估 + 两篇日记各一次评估，均 no_change
    assert '对话增量甲' in llm.calls[0] and '十月正文甲' not in llm.calls[0]
    assert '十月正文甲' in llm.calls[1] and '对话增量甲' not in llm.calls[1]
    assert '十一月正文乙' in llm.calls[2] and '对话增量甲' not in llm.calls[2]


def test_soul_conversation_batch_marks_an_incomplete_ai_reply(tmp_path):
    """批次材料里的未完成回复（被停止/中断但
    已展示非空文本）渲染带（未完成）标记，和原文库/提示词历史同款事实；AI 消息
    本就不编号、只作上下文，这里只多一个可见标记，不改变引用规则。"""
    root = _root(tmp_path)
    diary = _diaries(tmp_path, '# 十月\n\n十月正文甲。\n')
    writer = MemoryEventStore(root)
    asyncio.run(writer.append(new_event(
        'message', None, role='user', content='上周三我们聊了什么', channel='test')))
    asyncio.run(writer.append(new_event(
        'message', None, role='assistant', content='我先说这么多', channel='test',
        model='fake', incomplete=True)))
    llm = FakeLLM(_no_change)
    refiner = SoulRefiner(writer, llm, diary, llm_review=FakeReviewLLM())

    assert asyncio.run(refiner.refine()) == 0

    batch_material = llm.calls[0]
    assert '我先说这么多' in batch_material
    assert 'AI（未完成）' in batch_material


# ---- 日记读取门禁 -----------------------------------------------------------------


def test_diary_access_check_false_skips_diary_without_reading_or_failing(tmp_path):
    """'diary' 未授权时：日记正文不进 LLM 材料、日记单元保持 pending（不领取、
    不推进游标/阅读状态）、不记失败——本轮状态仍是 committed（没有任何问题）。"""
    root = _root(tmp_path)
    diary = _diaries(tmp_path, '# 十月\n\n十月正文甲。\n')
    writer = MemoryEventStore(root)
    llm = FakeLLM(_no_change)
    refiner = SoulRefiner(
        writer, llm, diary, llm_review=FakeReviewLLM(),
        diary_access_check=lambda: False)

    applied = asyncio.run(refiner.refine())

    assert applied == 0
    assert llm.calls == []  # 日记正文从未进入材料，更没有发给 LLM
    ledger = durable.read_state(root, 'soul_consumption')
    assert ledger.get('status') == 'committed'
    assert ledger.get('error') is None

    from src.storage import diary_source as diary_source_unit

    inventory = diary_source_unit.list_diary_sources(diary, root=root)
    source = inventory['sources'][0]
    assert diary_source_unit.needs_consumer(source, 'soul') is True
    assert source['consumers']['soul']['pending_transition_id'] is None


def test_diary_access_check_raising_is_treated_as_unauthorised(tmp_path):
    """门禁回调本身抛异常：按未授权处理（失败关闭），不读日记、不崩演化循环。"""
    root = _root(tmp_path)
    diary = _diaries(tmp_path, '# 十月\n\n十月正文甲。\n')
    writer = MemoryEventStore(root)
    llm = FakeLLM(_no_change)

    def boom():
        raise RuntimeError('授权记录读取失败')

    refiner = SoulRefiner(
        writer, llm, diary, llm_review=FakeReviewLLM(), diary_access_check=boom)

    applied = asyncio.run(refiner.refine())

    assert applied == 0
    assert llm.calls == []


def test_reauthorising_diary_lets_the_next_run_process_it_normally(tmp_path):
    """同一篇日记：未授权的那一轮跳过，重新授权后的下一轮正常处理并提交。"""
    root = _root(tmp_path)
    diary = _diaries(tmp_path, '# 十月\n\n十月正文甲。\n')
    writer = MemoryEventStore(root)
    authorised = {'value': False}

    def check():
        return authorised['value']

    llm = FakeLLM(lambda index, materials: _change(reason='重新授权后处理'))
    refiner = SoulRefiner(
        writer, llm, diary, llm_review=FakeReviewLLM(), diary_access_check=check)

    first = asyncio.run(refiner.refine())
    assert first == 0
    assert llm.calls == []

    authorised['value'] = True
    second = asyncio.run(refiner.refine())

    assert second >= 1
    assert llm.calls  # 重新授权后日记正文确实进了材料


def test_revoking_diary_during_a_run_stops_the_remaining_units_without_failing(tmp_path):
    """运行中途撤销 'diary' 授权（用户看到「正在整理日记」时关掉开关）：已经在处理
    的这一篇照常收尾，后面的日记不再被领取、读取或发给 LLM，保持 pending，不记
    失败（本轮状态仍是 committed）；重新授权后的下一轮把它处理掉。"""
    from src.storage import diary_source as diary_source_unit

    root = _root(tmp_path)
    diary = _diaries(tmp_path, '# 十月\n\n十月正文甲。\n', '# 十一月\n\n十一月正文乙。\n')
    writer = MemoryEventStore(root)
    state = {'authorised': True}

    def check():
        return state['authorised']

    class RevokingLLM(FakeLLM):
        async def chat(self, ctx):
            state['authorised'] = False  # 用户在第一篇的 LLM 调用期间关掉 'diary'
            async for item in super().chat(ctx):
                yield item

    llm = RevokingLLM(_no_change)
    refiner = SoulRefiner(
        writer, llm, diary, llm_review=FakeReviewLLM(), diary_access_check=check)

    assert asyncio.run(refiner.refine()) == 0

    assert len(llm.calls) == 1
    assert '十月正文甲' in llm.calls[0]
    assert not any('十一月正文乙' in call for call in llm.calls)  # 第二篇正文没有发给 LLM
    ledger = durable.read_state(root, 'soul_consumption')
    assert ledger.get('status') == 'committed'
    assert ledger.get('error') is None  # 没有记失败
    inventory = diary_source_unit.list_diary_sources(diary, root=root)
    by_path = {source['source_path']: source for source in inventory['sources']}
    assert diary_source_unit.needs_consumer(by_path['2026-10.md'], 'soul') is False
    second = by_path['2026-11.md']
    assert diary_source_unit.needs_consumer(second, 'soul') is True  # 仍是 pending
    assert second['consumers']['soul']['pending_transition_id'] is None  # 没被领取

    state['authorised'] = True  # 重新授权：下一轮按既有逻辑处理剩下的那篇
    asyncio.run(refiner.refine())

    assert len(llm.calls) == 2
    assert '十一月正文乙' in llm.calls[1]


# ---- 日记 ai_status 依赖的灵魂消费者行为 -----------------------------------------------
# 读完与改动后重读、重读时对旧日记派生段落的处理、渠道暂停时的停轮与续跑。

DAY = '2026-12-03'
AFFECTED_MARKER = '必须在这次评估里 replace 或 remove 以下段落'


def _affected_tags(materials: str) -> list[str]:
    """从「必须替换/移除」指令块里取出受影响的段落 id 列表（file#Pn）。"""
    lines = materials.splitlines()
    start = next(i for i, line in enumerate(lines) if AFFECTED_MARKER in line)
    tags: list[str] = []
    for line in lines[start + 1:]:
        if not line.startswith('- '):
            break
        tags.extend(line.split('：', 1)[1].split('、'))
    return tags


def _cite_diary(_index, materials):
    """首次读到日记：把要点追加到 relationship.md 的内容段，引用这篇日记（d1）。"""
    return _change(text='今天很开心。', reason='日记', evidence=('d1',))


def _cite_diary_with_unknown_parent(_index, _materials):
    """首次读到日记：同时继承一个本身没有任何引用（血缘 unknown）的段落——新段落的
    inherited_refs 非空但 source_refs 为空，operations.py 据此判定 lineage='mixed'。"""
    return json.dumps({'decision': 'change', 'aspect': '近期事实', 'file': 'relationship.md',
                       'reason': '日记', 'rewrites': [{
                           'action': 'append', 'paragraph': 'relationship.md#P3',
                           'text': '今天很开心。', 'reason': '日记',
                           'evidence': ['d1'], 'inherit': ['identity.md#P2']}]})


def _replace_derived(_index, materials, *, action='replace', inherit=False):
    """重读被改过的日记：对「必须替换」指令里点名的段落做改写（默认 replace）。"""
    tag = _affected_tags(materials)[0]
    file = tag.split('#', 1)[0]
    rewrite = {'action': action, 'paragraph': tag, 'text': '今天不太开心。', 'reason': '日记改了'}
    if inherit:
        rewrite['evidence'] = []
        rewrite['inherit'] = [tag]  # 继承被替代版本本身的段落 = 恰是被禁止的做法
    else:
        rewrite['evidence'] = ['d1']
    return json.dumps({'decision': 'change', 'aspect': '日记更新', 'file': file,
                       'reason': '日记改了', 'rewrites': [rewrite]})


def test_diary_ai_status_follows_the_soul_reading_and_rereading_an_edited_diary(tmp_path):
    root = _root(tmp_path)
    svc = DiaryService(root)
    svc.save(DAY, '# 12-03\n\n今天很开心。\n')
    assert svc.read(DAY)['ai_status'] == 'unread'
    llm = FakeLLM(_no_change)
    refiner = SoulRefiner(MemoryEventStore(root), llm, svc.directory, llm_review=FakeReviewLLM())

    asyncio.run(refiner.refine())
    assert len(llm.calls) == 1
    assert svc.read(DAY)['ai_status'] == 'read'
    assert svc.calendar('2026-12-01', '2026-12-31')['entries'][0]['ai_status'] == 'read'
    asyncio.run(refiner.refine())
    assert len(llm.calls) == 1  # 读过的版本不会再读

    svc.save(DAY, '# 12-03\n\n今天很开心。\n晚上下雨了。\n')
    assert svc.read(DAY)['ai_status'] == 'pending_reread'
    asyncio.run(refiner.refine())
    assert len(llm.calls) == 2 and '晚上下雨了' in llm.calls[1]
    assert svc.read(DAY)['ai_status'] == 'read'


def test_soul_rereads_an_edited_diary_and_replaces_the_paragraph_derived_from_the_old_version(
        tmp_path):
    root = _root(tmp_path)
    svc = DiaryService(root)
    svc.save(DAY, '# 12-03\n\n今天很开心。\n')

    steps = [_cite_diary, _no_change, _replace_derived, _no_change]

    def reply(index, materials):
        return steps[index](index, materials)

    llm = FakeLLM(reply)
    refiner = SoulRefiner(MemoryEventStore(root), llm, svc.directory, llm_review=FakeReviewLLM())
    relationship = root / 'soul' / 'relationship.md'
    assert asyncio.run(refiner.refine()) == 1
    assert '今天很开心。' in relationship.read_text(encoding='utf-8')
    assert len(llm.calls) == 2  # 一次改动 + 一次「还有别的方面吗」no_change 结束单元

    svc.save(DAY, '# 12-03\n\n今天不太开心。\n')
    assert asyncio.run(refiner.refine()) == 1

    # 第二次（重读被改过的日记）的材料带着「必须替换」指令；第一次没有旧版可替换
    assert AFFECTED_MARKER not in llm.calls[0]
    assert AFFECTED_MARKER in llm.calls[2]
    assert len(llm.calls) == 4
    text = relationship.read_text(encoding='utf-8')
    assert '今天不太开心。' in text and '今天很开心。' not in text
    assert svc.read(DAY)['ai_status'] == 'read'


@pytest.mark.parametrize('second_reply,error', [
    pytest.param(_no_change, 'source_replacement_missing', id='no-rewrite'),
    pytest.param(lambda i, m: _replace_derived(i, m, action='append'),
                 'source_replacement_missing', id='append-instead-of-replace'),
])
def test_soul_keeps_an_edited_diary_pending_until_the_derived_paragraph_is_replaced(
        tmp_path, second_reply, error):
    """没有按「必须替换」指令改写受影响段落：方案映射阶段 source_replacement_missing，
    反问重试一次仍不通过记 plan_rejected，灵魂文件不动，日记停在待重读。"""
    root = _root(tmp_path)
    svc = DiaryService(root)
    svc.save(DAY, '# 12-03\n\n今天很开心。\n')
    steps = [_cite_diary, _no_change, second_reply, second_reply]

    def reply(index, materials):
        return steps[index](index, materials)

    llm = FakeLLM(reply)
    refiner = SoulRefiner(MemoryEventStore(root), llm, svc.directory, llm_review=FakeReviewLLM())
    relationship = root / 'soul' / 'relationship.md'
    assert asyncio.run(refiner.refine()) == 1
    derived_text = relationship.read_text(encoding='utf-8')
    svc.save(DAY, '# 12-03\n\n今天不太开心。\n')

    assert asyncio.run(refiner.refine()) == 0
    assert relationship.read_text(encoding='utf-8') == derived_text
    assert svc.read(DAY)['ai_status'] == 'pending_reread'
    consumption = durable.read_state(root, 'soul_consumption')
    assert consumption['error'] == 'plan_rejected'
    assert consumption['status'] == 'needs_review'

    # 未到 3 次失败上限：下一轮仍会领到同一篇日记重试，不是直接搁置
    ledger = durable.read_state(root, 'diary_versions')
    record = ledger['sources'][DAY + '.md']['soul']
    assert record['status'] == 'running' and record['pending_transition_id']


def test_soul_inheriting_only_the_superseded_diary_version_is_evidence_missing_then_succeeds_on_retry(
        tmp_path):
    """继承「被替代那一版」日记的旧依据：引用在继承时被剥离到空，inherit 本身不再
    足够——第一次方案映射阶段 evidence_missing，内置的反问重试一次；
    重试里改成引用新版日记（d1）才成功落地。"""
    root = _root(tmp_path)
    svc = DiaryService(root)
    svc.save(DAY, '# 12-03\n\n今天很开心。\n')
    steps = [_cite_diary, _no_change,
             lambda i, m: _replace_derived(i, m, inherit=True),  # 第一次：只继承，无新证据
             lambda i, m: _replace_derived(i, m),  # 反问重试：改引用 d1（新版日记）成功
             _no_change]

    def reply(index, materials):
        return steps[index](index, materials)

    llm = FakeLLM(reply)
    refiner = SoulRefiner(MemoryEventStore(root), llm, svc.directory, llm_review=FakeReviewLLM())
    relationship = root / 'soul' / 'relationship.md'
    assert asyncio.run(refiner.refine()) == 1
    svc.save(DAY, '# 12-03\n\n今天不太开心。\n')

    assert asyncio.run(refiner.refine()) == 1
    text = relationship.read_text(encoding='utf-8')
    assert '今天不太开心。' in text and '今天很开心。' not in text
    assert svc.read(DAY)['ai_status'] == 'read'
    assert durable.read_state(root, 'soul_consumption')['error'] is None
    assert len(llm.calls) == 5  # 2（首次读） + 3（evidence_missing + 反问重试成功 + 还有别的方面）


def test_soul_inherit_pointing_at_a_refless_paragraph_is_evidence_missing(tmp_path):
    """继承一个本身没有任何引用的段落（出厂模板文字那种）不能当作依据：即使不涉及
    「被替代版本」，inherit 解析出的 source_refs 仍为空，映射阶段 evidence_missing，
    反问重试仍坚持同样的无依据继承时记 plan_rejected。"""
    root = _root(tmp_path)
    svc = DiaryService(root)
    svc.save(DAY, '# 12-03\n\n今天很开心。\n')

    def _inherit_refless(_index, _materials):
        return json.dumps({'decision': 'change', 'aspect': '近期事实', 'file': 'relationship.md',
                           'reason': '日记', 'rewrites': [{
                               'action': 'append', 'paragraph': 'relationship.md#P3',
                               'text': '今天很开心。', 'reason': '日记',
                               'evidence': [], 'inherit': ['identity.md#P2']}]})

    llm = FakeLLM(_inherit_refless)
    refiner = SoulRefiner(MemoryEventStore(root), llm, svc.directory, llm_review=FakeReviewLLM())

    assert asyncio.run(refiner.refine()) == 0

    assert len(llm.calls) == 2  # 第一次 + 反问重试（同一无依据继承），仍失败
    consumption = durable.read_state(root, 'soul_consumption')
    assert consumption['error'] == 'plan_rejected'


def test_soul_rewrites_a_paragraph_with_unknown_lineage_and_keeps_mixed_mark(tmp_path):
    """重读改了内容的日记：派生段落血缘不明（mixed/unknown）时仍按新证据改写，
    改写后的段落保留「部分来源不明」标记（lineage=mixed），不被静默标成 known。"""
    from src.soul.operations import committed_view

    root = _root(tmp_path)
    svc = DiaryService(root)
    svc.save(DAY, '# 12-03\n\n今天很开心。\n')
    steps = [_cite_diary_with_unknown_parent, _no_change, _replace_derived, _no_change]
    llm = FakeLLM(lambda index, materials: steps[index](index, materials))
    refiner = SoulRefiner(MemoryEventStore(root), llm, svc.directory, llm_review=FakeReviewLLM())
    relationship = root / 'soul' / 'relationship.md'
    assert asyncio.run(refiner.refine()) == 1
    svc.save(DAY, '# 12-03\n\n今天不太开心。\n')

    assert asyncio.run(refiner.refine()) == 1
    assert len(llm.calls) == 4  # 首次读 2 次 + 重读 2 次（改写 + 下一方面 no_change）
    text = relationship.read_text(encoding='utf-8')
    assert '今天不太开心。' in text and '今天很开心。' not in text
    assert svc.read(DAY)['ai_status'] == 'read'
    assert durable.read_state(root, 'soul_consumption')['error'] is None
    paragraphs = [
        paragraph
        for file in committed_view(root)['files'] if file['file'] == 'relationship.md'
        for paragraph in file['paragraphs']
    ]
    rewritten = next(p for p in paragraphs if '今天不太开心。' in p['content'])
    assert rewritten['lineage'] == 'mixed'


def test_soul_auto_retries_a_legacy_parked_review_failed_diary_once_reviewer_is_ready(tmp_path):
    """旧账本里因复核失败搁置的日记（没有 parked_at/ parked_error）：模型恢复后下一轮自动重试。"""
    from src.storage import diary_source

    root = _root(tmp_path)
    svc = DiaryService(root)
    svc.save(DAY, '# 12-03\n\n今天很开心。\n')
    transition = asyncio.run(
        diary_source.claim_diary_async(root, svc.directory, DAY + '.md', 'soul'))
    asyncio.run(diary_source.park_diary_transition_async(
        root, transition, error='review_failed'))
    ledger = durable.read_state(root, 'diary_versions')
    consumer = ledger['sources'][DAY + '.md']['soul']
    consumer.pop('parked_error', None)
    consumer.pop('parked_at', None)
    durable.write_state(root, 'diary_versions', ledger)
    assert svc.read(DAY)['ai_status'] == 'failed'

    llm = FakeLLM(_no_change)
    refiner = SoulRefiner(MemoryEventStore(root), llm, svc.directory, llm_review=FakeReviewLLM())
    assert asyncio.run(refiner.refine()) == 0

    assert len(llm.calls) == 1
    assert svc.read(DAY)['ai_status'] == 'read'
    assert durable.read_state(root, 'soul_consumption')['error'] is None


def test_soul_channel_pause_stops_the_run_and_a_later_run_reads_the_diaries(tmp_path):
    root = _root(tmp_path)
    svc = DiaryService(root)
    days = ('2026-12-03', '2026-12-04')
    svc.save(days[0], '# 12-03\n\n今天很开心。\n')
    svc.save(days[1], '# 12-04\n\n今天下雨。\n')
    paused = health.LLMChannelUnavailableError(
        '渠道冷却中（insufficient_quota）', provider='dashscope', model='fake-soul',
        info=health.FailureInfo(error_code='insufficient_quota', error_source='billing',
                                retryable=False, pause=True, http_status=403))
    assert health.is_channel_pause_error(paused)

    def reply(index, _materials):
        if index == 0:
            raise paused
        return _no_change(index, _materials)

    llm = FakeLLM(reply)
    refiner = SoulRefiner(MemoryEventStore(root), llm, svc.directory, llm_review=FakeReviewLLM())

    with pytest.raises(health.LLMChannelUnavailableError):
        asyncio.run(refiner.refine())
    # 渠道暂停是停轮不是失败：只调用了一次，第二篇没轮到；两篇既没被标成已读，也没被标成失败
    assert len(llm.calls) == 1
    assert [svc.read(day)['ai_status'] for day in days] == ['unread', 'unread']
    assert durable.read_state(root, 'soul_consumption').get('status') not in (
        'failed', 'needs_review')

    assert asyncio.run(refiner.refine()) == 0
    assert len(llm.calls) == 3  # 续跑：先补上暂停时领到的那篇，再读第二篇（各一次 no_change）
    assert [svc.read(day)['ai_status'] for day in days] == ['read', 'read']


def test_soul_rereads_edited_diary_and_clears_affected_paragraphs_across_files(tmp_path):
    """日记改版后受影响段落分布在两个文件：按文件逐轮清理（一个方案只改一个文件），
    全部清完才收尾——日记变回已读，两个文件里的旧版引用都换掉。"""
    root = _root(tmp_path)
    svc = DiaryService(root)
    svc.save(DAY, '# 12-03\n\n今天很开心。\n')

    def first(index, materials):
        if index == 0:
            return _change(text='今天很开心。', reason='日记', evidence=('d1',))
        if index == 1:
            return json.dumps({
                'decision': 'change', 'aspect': '价值观补充', 'file': 'values.md',
                'reason': '日记', 'rewrites': [{
                    'action': 'append', 'paragraph': 'values.md#P2',
                    'text': '记下这条原则。', 'reason': '日记', 'evidence': ['d1']}]})
        return _no_change(index, materials)

    llm = FakeLLM(first)
    refiner = SoulRefiner(MemoryEventStore(root), llm, svc.directory,
                          llm_review=FakeReviewLLM())
    assert asyncio.run(refiner.refine()) == 2
    assert svc.read(DAY)['ai_status'] == 'read'

    svc.save(DAY, '# 12-03\n\n今天不太开心。\n')
    assert svc.read(DAY)['ai_status'] == 'pending_reread'

    def second(index, materials):
        if AFFECTED_MARKER not in materials:
            return _no_change(index, materials)
        tag = _affected_tags(materials)[0]
        file = tag.split('#', 1)[0]
        text = '今天不太开心。' if file == 'relationship.md' else '换成新的原则。'
        return json.dumps({
            'decision': 'change', 'aspect': '清理旧引用', 'file': file,
            'reason': '日记改了', 'rewrites': [{
                'action': 'replace', 'paragraph': tag, 'text': text,
                'reason': '日记改了', 'evidence': ['d1']}]})

    llm2 = FakeLLM(second)
    refiner2 = SoulRefiner(MemoryEventStore(root), llm2, svc.directory,
                           llm_review=FakeReviewLLM())
    assert asyncio.run(refiner2.refine()) == 2
    assert len(llm2.calls) == 3  # 两个文件各一次清理 + 收尾 no_change
    assert svc.read(DAY)['ai_status'] == 'read'
    relationship = (root / 'soul' / 'relationship.md').read_text(encoding='utf-8')
    values = (root / 'soul' / 'values.md').read_text(encoding='utf-8')
    assert '今天不太开心。' in relationship and '今天很开心。' not in relationship
    assert '换成新的原则。' in values and '记下这条原则。' not in values
    assert durable.read_state(root, 'soul_consumption')['error'] is None


def test_soul_rereads_edited_diary_and_clears_more_than_three_affected_paragraphs(tmp_path):
    """同一文件里受影响段落超过一次方案的 3 条改写上限：分批清理，清完为止。"""
    root = tmp_path / 'data'
    (root / 'soul').mkdir(parents=True)
    (root / 'soul' / 'identity.md').write_text('# 身份\n\n名字：小晴\n', encoding='utf-8')
    (root / 'soul' / 'values.md').write_text('# 价值观\n\n保持真诚。\n', encoding='utf-8')
    (root / 'soul' / 'relationship.md').write_text(
        '# 关系\n\n一段。\n\n二段。\n\n三段。\n\n四段。\n', encoding='utf-8')
    svc = DiaryService(root)
    svc.save(DAY, '# 12-03\n\n今天很开心。\n')

    def first(index, materials):
        if index == 0:
            rewrites = [
                {'action': 'append', 'paragraph': f'relationship.md#P{n}',
                 'text': text, 'reason': '日记', 'evidence': ['d1']}
                for n, text in ((2, '甲。'), (3, '乙。'), (4, '丙。'))]
            return json.dumps({'decision': 'change', 'aspect': '近期事实',
                               'file': 'relationship.md', 'reason': '日记',
                               'rewrites': rewrites})
        if index == 1:
            return json.dumps({'decision': 'change', 'aspect': '又一方面',
                               'file': 'relationship.md', 'reason': '日记',
                               'rewrites': [{'action': 'append',
                                             'paragraph': 'relationship.md#P8',
                                             'text': '丁。', 'reason': '日记',
                                             'evidence': ['d1']}]})
        return _no_change(index, materials)

    llm = FakeLLM(first)
    refiner = SoulRefiner(MemoryEventStore(root), llm, svc.directory,
                          llm_review=FakeReviewLLM())
    assert asyncio.run(refiner.refine()) == 4  # 3 + 1 条引用旧版日记的新段落
    assert svc.read(DAY)['ai_status'] == 'read'

    svc.save(DAY, '# 12-03\n\n今天不太开心。\n')

    def replace_planned(index, materials):
        if AFFECTED_MARKER not in materials:
            return _no_change(index, materials)
        tags = _affected_tags(materials)
        rewrites = [{'action': 'replace', 'paragraph': tag,
                     'text': f'新版{tag.split("#", 1)[1]}。', 'reason': '日记改了',
                     'evidence': ['d1']} for tag in tags[:3]]
        return json.dumps({'decision': 'change', 'aspect': '清理旧引用',
                           'file': 'relationship.md', 'reason': '日记改了',
                           'rewrites': rewrites})

    llm2 = FakeLLM(replace_planned)
    refiner2 = SoulRefiner(MemoryEventStore(root), llm2, svc.directory,
                           llm_review=FakeReviewLLM())
    assert asyncio.run(refiner2.refine()) == 4
    assert len(llm2.calls) == 3  # 3 条 + 1 条 + 收尾 no_change
    assert svc.read(DAY)['ai_status'] == 'read'
    relationship = (root / 'soul' / 'relationship.md').read_text(encoding='utf-8')
    assert relationship.count('新版') == 4
    for old in ('甲。', '乙。', '丙。', '丁。'):
        assert old not in relationship


def test_soul_does_not_mark_edited_diary_read_while_affected_paragraphs_remain(tmp_path):
    """清理方案被复核拒绝、受影响段落没清掉：不能把日记误标为已读，保留过渡并按失败记账。"""
    root = _root(tmp_path)
    svc = DiaryService(root)
    svc.save(DAY, '# 12-03\n\n今天很开心。\n')

    def first(index, materials):
        if index == 0:
            return json.dumps({
                'decision': 'change', 'aspect': '价值观补充', 'file': 'values.md',
                'reason': '日记', 'rewrites': [{
                    'action': 'append', 'paragraph': 'values.md#P2',
                    'text': '记下这条原则。', 'reason': '日记', 'evidence': ['d1']}]})
        return _no_change(index, materials)

    llm = FakeLLM(first)
    refiner = SoulRefiner(MemoryEventStore(root), llm, svc.directory,
                          llm_review=FakeReviewLLM())
    assert asyncio.run(refiner.refine()) == 1
    assert svc.read(DAY)['ai_status'] == 'read'

    svc.save(DAY, '# 12-03\n\n今天不太开心。\n')
    review = RejectAllReviewLLM()
    llm2 = FakeLLM(_replace_derived)
    refiner2 = SoulRefiner(MemoryEventStore(root), llm2, svc.directory,
                           llm_review=review)
    assert asyncio.run(refiner2.refine()) == 0

    assert len(llm2.calls) == 1  # 清理额度 = 受影响段落数（1）：拒绝一次后停手
    assert review.calls == 1
    assert svc.read(DAY)['ai_status'] == 'pending_reread'  # 没被误标为已读
    ledger = durable.read_state(root, 'diary_versions')
    record = ledger['sources'][DAY + '.md']['soul']
    assert record['status'] == 'running' and record['pending_transition_id']
    transition = ledger['transitions'][record['pending_transition_id']]
    assert transition['attempts'] == 1
    consumption = durable.read_state(root, 'soul_consumption')
    assert consumption['error'] == 'plan_rejected'


def test_soul_keeps_pending_after_partial_cleanup_failure_and_finishes_next_run(tmp_path):
    """清理一轮成功、下一轮失败且受影响段落还没清完：有改动落地不计失败次数、
    不标已读、保留过渡；下一轮接着把剩下的受影响段落清完才变回已读。"""
    root = _root(tmp_path)
    svc = DiaryService(root)
    svc.save(DAY, '# 12-03\n\n今天很开心。\n')

    def first(index, materials):
        if index == 0:
            return _change(text='今天很开心。', reason='日记', evidence=('d1',))
        if index == 1:
            return json.dumps({
                'decision': 'change', 'aspect': '价值观补充', 'file': 'values.md',
                'reason': '日记', 'rewrites': [{
                    'action': 'append', 'paragraph': 'values.md#P2',
                    'text': '记下这条原则。', 'reason': '日记', 'evidence': ['d1']}]})
        return _no_change(index, materials)

    llm = FakeLLM(first)
    refiner = SoulRefiner(MemoryEventStore(root), llm, svc.directory,
                          llm_review=FakeReviewLLM())
    assert asyncio.run(refiner.refine()) == 2
    svc.save(DAY, '# 12-03\n\n今天不太开心。\n')

    state = {'fail_remaining': True}

    def second(index, materials):
        if AFFECTED_MARKER not in materials:
            return _no_change(index, materials)
        tags = _affected_tags(materials)
        tag = next((t for t in tags if t.startswith('relationship.md#')), tags[0])
        file = tag.split('#', 1)[0]
        if state['fail_remaining'] and file == 'values.md':
            return '不是JSON'
        text = '今天不太开心。' if file == 'relationship.md' else '换成新的原则。'
        return json.dumps({
            'decision': 'change', 'aspect': '清理旧引用', 'file': file,
            'reason': '日记改了', 'rewrites': [{
                'action': 'replace', 'paragraph': tag, 'text': text,
                'reason': '日记改了', 'evidence': ['d1']}]})

    llm2 = FakeLLM(second)
    refiner2 = SoulRefiner(MemoryEventStore(root), llm2, svc.directory,
                           llm_review=FakeReviewLLM())
    assert asyncio.run(refiner2.refine()) == 1  # relationship 已清，values 那轮失败

    assert len(llm2.calls) == 3  # 1 次成功 + values 的 JSON 解析重试 2 次
    assert svc.read(DAY)['ai_status'] == 'pending_reread'  # 没被误标为已读
    ledger = durable.read_state(root, 'diary_versions')
    record = ledger['sources'][DAY + '.md']['soul']
    assert record['status'] == 'running' and record['pending_transition_id']
    transition = ledger['transitions'][record['pending_transition_id']]
    assert transition['attempts'] == 0  # 有改动落地：不计入单元失败次数
    consumption = durable.read_state(root, 'soul_consumption')
    assert consumption['status'] == 'needs_review'
    assert consumption['error'] == 'extraction_failed'

    state['fail_remaining'] = False
    assert asyncio.run(refiner2.refine()) == 1  # 下一轮把剩下的 values 清完
    assert svc.read(DAY)['ai_status'] == 'read'
    values = (root / 'soul' / 'values.md').read_text(encoding='utf-8')
    assert '换成新的原则。' in values and '记下这条原则。' not in values
    assert durable.read_state(root, 'soul_consumption')['error'] is None


def test_soul_auto_rearms_a_parked_diary_when_rules_revision_is_older(tmp_path):
    """旧规则修订号下搁置的日记（如 plan_rejected）在修订号升级后自动解除并重读，
    不需要改动日记正文。"""
    from src.soul.refine import REFINE_RULES_REVISION
    from src.storage import diary_source

    root = _root(tmp_path)
    svc = DiaryService(root)
    svc.save(DAY, '# 12-03\n\n今天很开心。\n')
    transition = asyncio.run(
        diary_source.claim_diary_async(root, svc.directory, DAY + '.md', 'soul'))
    asyncio.run(diary_source.park_diary_transition_async(
        root, transition, error='plan_rejected',
        rules_revision=REFINE_RULES_REVISION - 1))
    assert svc.read(DAY)['ai_status'] == 'failed'

    llm = FakeLLM(_no_change)
    refiner = SoulRefiner(MemoryEventStore(root), llm, svc.directory,
                          llm_review=FakeReviewLLM())
    assert asyncio.run(refiner.refine()) == 0

    assert len(llm.calls) == 1
    assert svc.read(DAY)['ai_status'] == 'read'
    assert durable.read_state(root, 'soul_consumption')['error'] is None
