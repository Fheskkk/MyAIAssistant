"""灵魂提炼 v3 的非常规失败路径。

复用 test_soul_refine_per_diary.py 的假 LLM/假评审与根目录构造；只覆盖那个
文件尚未钉住的三类失败：方案调用抛出代码 bug（unexpected_error）、
回看/复核调用抛出渠道暂停错误时未经窄化异常类型拦截。
另含失败日志的诊断面：extraction_failed 必须带阶段/错误码/HTTP 状态/模型身份/
耗时/返回长度/单元标识与异常堆栈，且不写材料正文与密钥。
"""

from __future__ import annotations

import asyncio
import contextlib
import types

import httpx
import pytest
from loguru import logger

from src.events import new_event
from src.llm import health
from src.soul.refine import SoulRefiner
from src.storage import governance as durable
from tests._memory_event_store import MemoryEventStore
from src.storage.state_store import read_soul_cursor
from tests.unit.test_soul_refine_per_diary import (
    FakeLLM,
    FakeReviewLLM,
    _change,
    _no_change,
    _root,
)


@contextlib.contextmanager
def _captured_warnings():
    """捕获 WARNING 及以上的 loguru 记录（record 字典，含 exception/extras）。"""
    records: list[dict] = []
    sink = logger.add(lambda message: records.append(message.record), level="WARNING")
    try:
        yield records
    finally:
        logger.remove(sink)


def _logging_lines(records: list[dict], needle: str) -> list[str]:
    return [str(record["message"]) for record in records if needle in str(record["message"])]



def test_plan_call_keyerror_is_unexpected_error_not_extraction_failed(tmp_path):
    """方案调用抛出一个非渠道、非超时的代码 bug（这里用 KeyError 模拟）
    必须归一为 unexpected_error，不计入 event_attempts/skipped_batches，位点不动；
    下一次用能正常工作的假 LLM 跑同一批次仍会被重新处理。"""
    root = _root(tmp_path)
    writer = MemoryEventStore(root)
    asyncio.run(writer.append(new_event(
        'message', None, role='user', content='对话增量甲', channel='test')))

    class BuggyLLM:
        model = 'fake-soul'

        def __init__(self):
            self.calls = 0

        async def chat(self, _ctx):
            self.calls += 1
            raise KeyError('bad_provider_response_shape')
            yield  # pragma: no cover — 让函数体仍是 async generator

    llm = BuggyLLM()
    refiner = SoulRefiner(writer, llm, tmp_path / 'diary', llm_review=FakeReviewLLM())

    before_cursor = read_soul_cursor(root)
    assert asyncio.run(refiner.refine()) == 0

    assert llm.calls == 1  # 代码 bug 不触发反问重试（反问重试只对非法 JSON）
    consumption = durable.read_state(root, 'soul_consumption')
    assert consumption['status'] == 'needs_review'
    assert consumption['error'] == 'unexpected_error'
    assert not consumption.get('event_attempts')
    assert not consumption.get('skipped_batches')
    assert read_soul_cursor(root) == before_cursor  # 位点不动

    # 下一轮换一个能正常工作的假 LLM：同一批次被重新领取处理（不是跳过/搁置）。
    def reply2(index, materials):
        if index == 0:
            return _change(text='对话增量甲之后更亲近。', reason='第一个方面', evidence=('u1',))
        return _no_change(index, materials)

    llm2 = FakeLLM(reply2)
    refiner2 = SoulRefiner(writer, llm2, tmp_path / 'diary', llm_review=FakeReviewLLM())
    assert asyncio.run(refiner2.refine()) == 1
    body = (root / 'soul' / 'relationship.md').read_text(encoding='utf-8')
    assert '对话增量甲之后更亲近。' in body


def _pause_error_not_unavailable() -> health.LLMTransportError:
    """渠道暂停错误（is_channel_pause_error 为真），但不是 LLMChannelUnavailableError——
    用来钉住「不能只窄化拦截一种暂停异常类型」。"""
    info = health.FailureInfo(
        error_code='connection_failed', error_source='network',
        retryable=True, pause=True, max_attempts=1)
    exc = health.LLMTransportError(
        '网络连接失败', provider='fake', model='fake-model', info=info)
    assert health.is_channel_pause_error(exc)
    assert not isinstance(exc, health.LLMChannelUnavailableError)
    return exc


class _FakeLookback:
    """回看替身：available() 恒真，run() 直接抛出给定异常（不碰真实工具循环）。"""

    def __init__(self, exc: Exception):
        self._exc = exc
        self.calls = 0

    def available(self) -> bool:
        return True

    async def run(self, *_a, **_kw):
        self.calls += 1
        raise self._exc


def test_lookback_pause_error_propagates_uncaught_through_refine(tmp_path):
    """回看调用抛出渠道暂停错误（is_channel_pause_error 为真，但不是
    LLMChannelUnavailableError）必须原样上抛穿过 refiner.refine()，不降级为无回看
    单发、不记一次单元失败；位点不动、灵魂文件不变、soul_consumption 不落盘新状态。"""
    root = _root(tmp_path)
    diary = tmp_path / 'diary'
    diary.mkdir()
    (diary / '2026-10.md').write_text('# 十月\n\n十月正文甲。\n', encoding='utf-8')
    pause_error = _pause_error_not_unavailable()
    lookback = _FakeLookback(pause_error)
    llm = FakeLLM(_no_change)
    refiner = SoulRefiner(
        MemoryEventStore(root), llm, diary, llm_review=FakeReviewLLM(), lookback=lookback)

    before_cursor = read_soul_cursor(root)
    before_consumption = durable.read_state(root, 'soul_consumption')

    with pytest.raises(health.LLMTransportError):
        asyncio.run(refiner.refine())

    assert lookback.calls == 1
    assert llm.calls == []  # 方案调用从未发生（回看先于方案调用失败）
    assert read_soul_cursor(root) == before_cursor
    assert durable.read_state(root, 'soul_consumption') == before_consumption
    ledger = durable.read_state(root, 'diary_versions')
    assert ledger.get('sources', {}).get('2026-10.md', {}).get('soul', {}).get(
        'status') != 'committed'


def test_review_pause_error_propagates_uncaught_through_refine(tmp_path):
    """复核调用（高影响改写，例如 values.md）抛出渠道暂停错误（同上，
    不是 LLMChannelUnavailableError）必须原样上抛，不计为 review_failed、不提交
    任何改动、不计入单元失败次数。"""
    root = _root(tmp_path)
    diary = tmp_path / 'diary'
    diary.mkdir()
    (diary / '2026-10.md').write_text('# 十月\n\n十月正文甲。\n', encoding='utf-8')
    pause_error = _pause_error_not_unavailable()

    def reply(index, materials):
        # values.md 恒高影响：触发复核。
        return _change(file='values.md', paragraph='values.md#P2',
                       action='append', text='新增一条待复核的价值观。',
                       reason='高影响方面', evidence=('d1',))

    class PausingReviewLLM:
        model = 'fake-review'

        def __init__(self):
            self.calls = 0

        async def chat(self, _ctx):
            self.calls += 1
            raise pause_error
            yield  # pragma: no cover

    llm = FakeLLM(reply)
    review = PausingReviewLLM()
    refiner = SoulRefiner(MemoryEventStore(root), llm, diary, llm_review=review)

    before_consumption = durable.read_state(root, 'soul_consumption')

    with pytest.raises(health.LLMTransportError):
        asyncio.run(refiner.refine())

    assert review.calls == 1
    values = (root / 'soul' / 'values.md').read_text(encoding='utf-8')
    assert '新增一条待复核的价值观。' not in values
    assert durable.read_state(root, 'soul_consumption') == before_consumption
    ledger = durable.read_state(root, 'diary_versions')
    assert ledger.get('sources', {}).get('2026-10.md', {}).get('soul', {}).get(
        'status') != 'committed'


# ---------------------------------------------------------------- 失败日志诊断面


class _RaisingLLM:
    """方案调用直接抛指定异常；带 provider/model 身份（失败日志要能定位渠道）。"""

    def __init__(self, exc: BaseException) -> None:
        self.model = 'fake-soul'
        self._config = types.SimpleNamespace(provider='fake-provider')
        self.exc = exc
        self.calls = 0

    async def chat(self, _ctx):
        self.calls += 1
        raise self.exc
        yield  # pragma: no cover — 让函数体仍是 async generator


def _upstream_error() -> health.LLMUpstreamError:
    """非暂停的渠道错误（如 502）：带 HTTP 状态/上游错误码/请求 id 与密钥形串。"""
    request = httpx.Request('POST', 'https://upstream.invalid/v1/chat/completions')
    response = httpx.Response(502, request=request)
    info = health.FailureInfo(
        error_code='upstream_unavailable', error_source='upstream', retryable=False,
        pause=False, http_status=502, provider_code='server_error',
        message='upstream exploded sk-abcdef123456 Bearer tok-abc',
        request_id='req-42', max_attempts=1,
    )
    return health.LLMUpstreamError(
        '上游 502', request=request, response=response,
        provider='fake-provider', model='fake-soul', info=info)


def _one_message(root):
    asyncio.run(MemoryEventStore(root).append(new_event(
        'message', None, role='user', content='对话里的私密内容甲', channel='test')))


def test_extraction_failed_logs_call_diagnostics_without_content(tmp_path):
    """调用失败（渠道 502）落一条可独立定位的失败日志：阶段、错误码、HTTP 状态、
    上游错误码与请求 id、provider/model、耗时、单元标识与异常堆栈；密钥形串脱敏，
    对话正文不进日志。"""
    root = _root(tmp_path)
    _one_message(root)
    llm = _RaisingLLM(_upstream_error())
    refiner = SoulRefiner(MemoryEventStore(root), llm, tmp_path / 'diary',
                          llm_review=FakeReviewLLM())

    with _captured_warnings() as records:
        assert asyncio.run(refiner.refine()) == 0

    line = next(message for message in _logging_lines(records, 'extraction_failed')
                if 'stage=' in message)
    for expected in ('unit=event', 'stage=call', 'exc=LLMUpstreamError',
                     'error_code=upstream_unavailable', 'http_status=502',
                     'provider_code=server_error', 'upstream_request_id=req-42',
                     'provider=fake-provider', 'model=fake-soul',
                     'elapsed_ms=', 'calls=1', 'attempt=1', 'messages=1'):
        assert expected in line, (expected, line)
    all_text = '\n'.join(str(record['message']) for record in records)
    assert 'sk-abcdef123456' not in all_text and 'Bearer tok-abc' not in all_text
    assert '私密内容甲' not in all_text
    failure_records = [record for record in records
                       if 'extraction_failed' in str(record['message'])]
    assert any(record['exception'] is not None for record in failure_records)  # 堆栈没被吞

    consumption = durable.read_state(root, 'soul_consumption')
    assert consumption['status'] == 'failed' and consumption['error'] == 'extraction_failed'


def test_extraction_failed_logs_parse_diagnostics_not_model_text(tmp_path):
    """解析失败两次：日志给出阶段/原因/返回长度/次数，但不写模型原文
    （原文可能回显日记或对话内容）。"""
    root = _root(tmp_path)
    _one_message(root)
    llm = FakeLLM(lambda _index, _materials: '抱歉，这里复述了一段日记原文甲')
    refiner = SoulRefiner(MemoryEventStore(root), llm, tmp_path / 'diary',
                          llm_review=FakeReviewLLM())

    with _captured_warnings() as records:
        assert asyncio.run(refiner.refine()) == 0

    retry_line = next(message for message in _logging_lines(records, '反问重试')
                      if 'stage=parse' in message)
    assert 'attempt=1' in retry_line and 'reason=invalid_json' in retry_line
    final_line = next(message for message in _logging_lines(records, 'extraction_failed')
                      if 'stage=parse' in message)
    for expected in ('reason=invalid_json', 'chars=', 'attempt=2', 'calls=1',
                     'json_error=', 'model=fake-soul'):
        assert expected in final_line, (expected, final_line)
    all_text = '\n'.join(str(record['message']) for record in records)
    assert '复述了一段日记原文甲' not in all_text


def test_extraction_failed_logs_timeout_stage(tmp_path):
    """裸超时（非渠道错误）也要标成 call_timeout，而不是与普通调用失败混在一起。"""
    root = _root(tmp_path)
    _one_message(root)
    llm = _RaisingLLM(TimeoutError('read timeout'))
    refiner = SoulRefiner(MemoryEventStore(root), llm, tmp_path / 'diary',
                          llm_review=FakeReviewLLM())

    with _captured_warnings() as records:
        assert asyncio.run(refiner.refine()) == 0

    line = next(message for message in _logging_lines(records, 'extraction_failed')
                if 'stage=' in message)
    assert 'stage=call_timeout' in line and 'exc=TimeoutError' in line


def test_extraction_failed_logs_diary_identity_without_body(tmp_path):
    """日记单元失败：日志点名日记文件名/版本/过渡 id/第几次，但不写日记正文。"""
    root = _root(tmp_path)
    diary = tmp_path / 'diary'
    diary.mkdir()
    (diary / '2026-10.md').write_text('# 十月\n\n十月正文甲。\n', encoding='utf-8')
    llm = FakeLLM(lambda _index, _materials: '不是JSON')
    refiner = SoulRefiner(MemoryEventStore(root), llm, diary, llm_review=FakeReviewLLM())

    with _captured_warnings() as records:
        assert asyncio.run(refiner.refine()) == 0

    line = next(message for message in _logging_lines(records, 'extraction_failed')
                if 'unit=diary' in message)
    for expected in ('diary=2026-10.md', 'version=', 'transition=', 'unit_attempt=1',
                     'stage=parse'):
        assert expected in line, (expected, line)
    all_text = '\n'.join(str(record['message']) for record in records)
    assert '十月正文甲' not in all_text

