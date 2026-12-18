import { describe, expect, it } from 'vitest'

import {
  normalizeConfig,
  normalizeMessageList,
  normalizeSessionList,
  normalizeVoiceAssetMap,
} from '../src/api/normalize'

describe('normalizeMessageList', () => {
  it('读取当前全局历史 messages 信封，并过滤非法资产', () => {
    const list = normalizeMessageList({
      messages: [
        {
          event_id: 'evt_1',
          ts: '2026-01-01T00:00:00+08:00',
          role: 'user',
          content: '你好',
          assets: ['ast_a', '', 3],
          asset_kind: 'image',
          session_id: 'ses_1',
        },
        { role: 'assistant', content: '你好呀', model: 'm', proactive: true },
        'not-an-object',
      ],
    })

    expect(list).toHaveLength(2)
    expect(list[0]).toMatchObject({
      event_id: 'evt_1',
      role: 'user',
      content: '你好',
      assets: ['ast_a'],
      asset_kind: 'image',
      session_id: 'ses_1',
    })
    expect(list[1]).toMatchObject({ content: '你好呀', proactive: true })
    expect(list[1].assets).toBeUndefined()
    expect(list[1].asset_kind).toBeUndefined()
  })

  it('client_message_id 条件透传（非空 string 才注入）', () => {
    const list = normalizeMessageList([
      { role: 'user', content: 'a', client_message_id: 'cmid-1' },
      { role: 'user', content: 'b', client_message_id: '' },
      { role: 'user', content: 'c' },
    ])

    expect(list[0].client_message_id).toBe('cmid-1')
    expect(list[1].client_message_id).toBeUndefined()
    expect(list[2].client_message_id).toBeUndefined()
  })

  it('incomplete 条件透传（仅 true 才注入；false/缺席均不注入键）', () => {
    const list = normalizeMessageList([
      { role: 'assistant', content: '说到一半', incomplete: true },
      { role: 'assistant', content: '完整回复', incomplete: false },
      { role: 'assistant', content: '没有未完成标记的回复' },
    ])

    expect(list[0].incomplete).toBe(true)
    expect(list[1].incomplete).toBeUndefined()
    expect(list[2].incomplete).toBeUndefined()
  })
})

describe('normalizeSessionList', () => {
  it('读取当前裸数组并按 last_ts 降序，丢弃无 session_id 项', () => {
    const sessions = normalizeSessionList([
      { session_id: 'ses_old', last_ts: '2026-01-01T00:00:00+08:00' },
      { session_id: 'ses_new', last_ts: '2026-01-03T00:00:00+08:00', preview: '新' },
      { session_id: '', last_ts: '2026-01-04T00:00:00+08:00' },
    ])

    expect(sessions.map((s) => s.session_id)).toEqual(['ses_new', 'ses_old'])
    expect(sessions[0].preview).toBe('新')
  })
})

describe('normalizeVoiceAssetMap', () => {
  it('按 seq 排序、跳过非 ast_ 条目并读取 group_id', () => {
    const map = normalizeVoiceAssetMap({
      messages: {
        msg_1: [
          { asset_id: 'ast_b', format: 'wav', group_id: 'g1', seq: 2 },
          { asset_id: 'ast_a', seq: 1 },
          { asset_id: 'bad', seq: 0 },
          { asset_id: 'ast_c', format: '', group_id: 'g0', seq: 0 },
        ],
        msg_2: [{ asset_id: 'not-an-asset' }],
      },
    })

    expect(Object.keys(map)).toEqual(['msg_1'])
    expect(map.msg_1.map((a) => a.assetId)).toEqual(['ast_c', 'ast_a', 'ast_b'])
    expect(map.msg_1[0].format).toBe('wav')
    expect(map.msg_1[0].speechId).toBe('g0')
    expect(map.msg_1[2].speechId).toBe('g1')
  })
})

describe('normalizeConfig', () => {
  it('读取当前 roles.chat 与 providers 字符串清单', () => {
    expect(
      normalizeConfig({
        roles: { chat: 'chat-model' },
        providers: ['p1', 'p2', ''],
      }),
    ).toEqual({ chat: 'chat-model', providers: ['p1', 'p2'] })
    expect(normalizeConfig(null)).toEqual({ chat: '', providers: [] })
  })
})
