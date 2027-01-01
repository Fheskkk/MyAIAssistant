import { describe, expect, it } from 'vitest'

import { parseStreamFrame } from '../src/ws/stream'

describe('parseStreamFrame', () => {
  it('chunk 帧取 delta 作为文本增量', () => {
    expect(parseStreamFrame(JSON.stringify({ type: 'chunk', session_id: 's', delta: '你' }))).toEqual({
      delta: '你',
    })
  })

  it('done 帧为收尾语义', () => {
    expect(parseStreamFrame(JSON.stringify({ type: 'done' }))).toEqual({ done: true })
  })

  it('run_state 只认合法 state', () => {
    expect(
      parseStreamFrame(
        JSON.stringify({ type: 'run_state', session_id: 's', turn_ref: 'evt_1', state: 'completed' }),
      ),
    ).toEqual({ runState: { turnRef: 'evt_1', state: 'completed' } })
    expect(parseStreamFrame(JSON.stringify({ type: 'run_state', state: '' }))).toEqual({})
  })

  it('confirm_request 结构化成确认帧（proposal_id 原样带回，缺省回退 id）', () => {
    expect(
      parseStreamFrame(
        JSON.stringify({
          type: 'confirm_request',
          id: 'c1',
          proposal_id: 'prop_1',
          scene: 'promote_to_permanent',
          question: '确认执行？',
          options: ['是', '否', 3],
        }),
      ),
    ).toEqual({
      confirmRequest: {
        id: 'c1',
        proposalId: 'prop_1',
        scene: 'promote_to_permanent',
        question: '确认执行？',
        options: ['是', '否'],
      },
    })
    // 旧服务端只给 id：proposal_id 回退 id，scene 缺省空串
    expect(
      parseStreamFrame(JSON.stringify({ type: 'confirm_request', id: 'c2', question: '确认？' })),
    ).toEqual({
      confirmRequest: { id: 'c2', proposalId: 'c2', scene: '', question: '确认？', options: [] },
    })
    // 既无 id 也无 proposal_id：无法回传，整帧忽略
    expect(
      parseStreamFrame(JSON.stringify({ type: 'confirm_request', question: '确认？' })),
    ).toEqual({})
    expect(
      parseStreamFrame(JSON.stringify({ type: 'confirm_request', id: 'c3' })),
    ).toEqual({})
  })

  it('confirm_result 只认契约终态', () => {
    expect(
      parseStreamFrame(
        JSON.stringify({
          type: 'confirm_result',
          id: 'prop_1',
          proposal_id: 'prop_1',
          status: 'executed',
          message: '已确认并执行。',
        }),
      ),
    ).toEqual({
      confirmResult: {
        id: 'prop_1',
        proposalId: 'prop_1',
        status: 'executed',
        message: '已确认并执行。',
      },
    })

    for (const status of ['rejected', 'expired', 'failed', 'unknown']) {
      expect(
        parseStreamFrame(JSON.stringify({ type: 'confirm_result', proposal_id: 'prop_1', status })),
      ).toEqual({
        confirmResult: { id: 'prop_1', proposalId: 'prop_1', status, message: '' },
      })
    }

    // 未知 status / 非字符串 / 缺 proposal_id：忽略整帧，不产生任何产物
    expect(
      parseStreamFrame(JSON.stringify({ type: 'confirm_result', proposal_id: 'prop_1', status: 'applied' })),
    ).toEqual({})
    expect(
      parseStreamFrame(JSON.stringify({ type: 'confirm_result', proposal_id: 'prop_1', status: 1 })),
    ).toEqual({})
    expect(
      parseStreamFrame(JSON.stringify({ type: 'confirm_result', status: 'executed' })),
    ).toEqual({})
  })

  it('emotion 帧留存标签；空标签忽略', () => {
    expect(parseStreamFrame(JSON.stringify({ type: 'emotion', session_id: 's', label: 'happy' })))
      .toEqual({ emotion: { label: 'happy' } })
    expect(parseStreamFrame(JSON.stringify({ type: 'emotion', label: '  ' }))).toEqual({})
    expect(parseStreamFrame(JSON.stringify({ type: 'emotion' }))).toEqual({})
  })

  it('user_message 缺 event_id 或 content 时忽略整帧', () => {
    expect(
      parseStreamFrame(
        JSON.stringify({ type: 'user_message', event_id: 'evt_1', content: '你好', ts: 't' }),
      ),
    ).toEqual({ userMessage: { eventId: 'evt_1', ts: 't', content: '你好' } })
    expect(parseStreamFrame(JSON.stringify({ type: 'user_message', content: '没有id' }))).toEqual({})
  })

  it('语音通话帧解析为结构化事件', () => {
    expect(parseStreamFrame(JSON.stringify({
      type: 'audio_chunk',
      speech_id: 'sp_1',
      seq: 2,
      sample_rate: 16000,
      channels: 1,
      encoding: 'pcm16',
      generation: 3,
    }))).toEqual({
      audioChunk: {
        speechId: 'sp_1',
        seq: 2,
        sampleRate: 16000,
        channels: 1,
        encoding: 'pcm16',
        generation: 3,
      },
    })
    expect(parseStreamFrame(JSON.stringify({ type: 'audio_done', speech_id: 'sp_1', seq: 2 })))
      .toEqual({ audioDone: { speechId: 'sp_1', seq: 2 } })
    expect(parseStreamFrame(JSON.stringify({
      type: 'audio', asset_id: 'ast_1', format: 'wav', speech_id: 'sp_1', seq: 2,
    }))).toEqual({
      audio: { assetId: 'ast_1', format: 'wav', speechId: 'sp_1', seq: 2 },
    })
    expect(parseStreamFrame(JSON.stringify({ type: 'asr_partial', text: '你好' })))
      .toEqual({ asrPartial: { text: '你好' } })
    expect(parseStreamFrame(JSON.stringify({ type: 'asr_discarded' }))).toEqual({ asrDiscarded: true })
    expect(parseStreamFrame(JSON.stringify({
      type: 'user_activity', interrupted_speech_id: 'sp_1', generation: 3,
    }))).toEqual({ userActivity: { interruptedSpeechId: 'sp_1', generation: 3 } })
  })

  it('畸形语音帧忽略整帧且不产生 done', () => {
    expect(parseStreamFrame(JSON.stringify({ type: 'audio_chunk', speech_id: '', seq: 0, sample_rate: 16000 }))).toEqual({})
    expect(parseStreamFrame(JSON.stringify({ type: 'audio_chunk', speech_id: 'sp_1', seq: -1, sample_rate: 16000 }))).toEqual({})
    expect(parseStreamFrame(JSON.stringify({ type: 'audio_done', speech_id: 'sp_1' }))).toEqual({})
    expect(parseStreamFrame(JSON.stringify({ type: 'audio', asset_id: 'other', format: 'wav' }))).toEqual({})
    expect(parseStreamFrame(JSON.stringify({ type: 'asr_partial' }))).toEqual({})
    expect(parseStreamFrame(JSON.stringify({ type: 'user_activity', interrupted_speech_id: 3 })))
      .toEqual({ userActivity: { interruptedSpeechId: null } })
  })

  it('未知 type / 非 JSON / 非对象一律零产物（不误当收尾）', () => {
    expect(parseStreamFrame(JSON.stringify({ type: 'tool_call', name: 'x' }))).toEqual({})
    expect(parseStreamFrame(JSON.stringify({ type: 'citations', citations: [] }))).toEqual({})
    expect(parseStreamFrame(JSON.stringify({ type: 'future_frame', value: 1 }))).toEqual({})
    expect(parseStreamFrame(JSON.stringify({ type: 'speech_notice', kind: 'bad', code: 'x', message: 'y' }))).toEqual({})
    expect(parseStreamFrame(JSON.stringify({ type: 'speech_notice', kind: 'tts', code: 'x', message: '' }))).toEqual({})
    expect(parseStreamFrame('plain text')).toEqual({})
    expect(parseStreamFrame('{"broken"')).toEqual({})
    expect(parseStreamFrame('[1,2,3]')).toEqual({})
    expect(parseStreamFrame('123')).toEqual({})
  })

  it('合法 speech_notice 解析为非收尾通知（不产生 done、不影响音频配对状态字段）', () => {
    const parsed = parseStreamFrame(JSON.stringify({
      type: 'speech_notice', kind: 'tts', code: 'tts_auth_failed', message: '语音播报失败：密钥无效',
    }))
    expect(parsed.done).toBeUndefined()
    expect(parsed.delta).toBeUndefined()
    expect(parsed.speechNotice).toEqual({ kind: 'tts', code: 'tts_auth_failed', message: '语音播报失败：密钥无效' })
  })

  it('intention_notice 解析为安排变更通知（action/title/horizon 与可选字段）', () => {
    const created = parseStreamFrame(JSON.stringify({
      type: 'intention_notice', session_id: 'timeline', action: 'created',
      intention_id: 'int_1', title: '买牛奶', horizon: 'today',
      due_at: '2026-12-28T18:00:00+08:00', recur: 'daily',
      event_id: 'evt_1', ts: '2026-12-28T10:00:00+08:00',
    }))
    expect(created.done).toBeUndefined()
    expect(created.intentionNotice).toEqual({
      action: 'created', intentionId: 'int_1', title: '买牛奶', horizon: 'today',
      dueAt: '2026-12-28T18:00:00+08:00', recur: 'daily',
      eventId: 'evt_1', ts: '2026-12-28T10:00:00+08:00',
    })

    const cancelled = parseStreamFrame(JSON.stringify({
      type: 'intention_notice', action: 'cancelled', intention_id: 'int_2',
      title: '医保方案', horizon: 'month', reason: '不需要了',
    }))
    expect(cancelled.intentionNotice).toEqual({
      action: 'cancelled', intentionId: 'int_2', title: '医保方案', horizon: 'month',
      reason: '不需要了',
    })

    // 未知 action / 缺关键字段：忽略整帧
    expect(parseStreamFrame(JSON.stringify({
      type: 'intention_notice', action: 'updated', intention_id: 'int_1', title: 'x', horizon: 'today',
    }))).toEqual({})
    expect(parseStreamFrame(JSON.stringify({
      type: 'intention_notice', action: 'created', title: 'x', horizon: 'today',
    }))).toEqual({})
    expect(parseStreamFrame(JSON.stringify({
      type: 'intention_notice', action: 'created', intention_id: 'int_1', title: 'x',
    }))).toEqual({})
  })
})
