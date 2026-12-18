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

  it('confirm_request 结构化成确认帧', () => {
    expect(
      parseStreamFrame(
        JSON.stringify({
          type: 'confirm_request',
          id: 'c1',
          question: '确认执行？',
          options: ['是', '否', 3],
        }),
      ),
    ).toEqual({
      confirmRequest: { id: 'c1', question: '确认执行？', options: ['是', '否'] },
    })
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
    expect(parseStreamFrame(JSON.stringify({ type: 'emotion', label: 'joy' }))).toEqual({})
    expect(parseStreamFrame(JSON.stringify({ type: 'citations', citations: [] }))).toEqual({})
    expect(parseStreamFrame('plain text')).toEqual({})
    expect(parseStreamFrame('{"broken"')).toEqual({})
    expect(parseStreamFrame('[1,2,3]')).toEqual({})
    expect(parseStreamFrame('123')).toEqual({})
  })
})
