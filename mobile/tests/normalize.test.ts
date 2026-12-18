import { describe, expect, it } from 'vitest'

import { normalizeHistory } from '../src/api/normalize'

describe('normalizeHistory', () => {
  it('透传 assistant 消息的 incomplete:true；缺省或 false 时不出现该键', () => {
    const out = normalizeHistory({
      messages: [
        { event_id: 'evt_1', ts: '2026-01-01T10:00:00Z', role: 'assistant', content: '残篇', incomplete: true },
        { event_id: 'evt_2', ts: '2026-01-01T10:00:01Z', role: 'assistant', content: '完整回答' },
        { event_id: 'evt_3', ts: '2026-01-01T10:00:02Z', role: 'assistant', content: '显式 false', incomplete: false },
      ],
    })

    expect(out[0]).toMatchObject({ eventId: 'evt_1', incomplete: true })
    expect(out[1].incomplete).toBeUndefined()
    expect(out[2].incomplete).toBeUndefined()
  })

  it('非布尔 true 的 incomplete 值一律当作缺省（不透传）', () => {
    const out = normalizeHistory({
      messages: [
        { event_id: 'evt_1', ts: '2026-01-01T10:00:00Z', role: 'assistant', content: 'x', incomplete: 'yes' },
      ],
    })

    expect(out[0].incomplete).toBeUndefined()
  })
})
