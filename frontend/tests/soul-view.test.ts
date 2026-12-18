import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import SoulView from '../src/views/SoulView.vue'

vi.mock('../src/api/client', async () => {
  const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
  return {
    ...actual,
    apiRequest: vi.fn(),
    authHeaders: vi.fn(() => undefined),
    currentApiBase: vi.fn(() => '/'),
    joinUrl: vi.fn((_base: string, path: string) => `http://assistant.test/${path}`),
    noteUnauthorized: vi.fn(),
  }
})

const mockedRequest = vi.mocked(apiRequest)

function paragraph(start: number, end: number, content: string) {
  return {
    target: { version: 'soul-v1', start, end, text_hash: 'h', coordinate_system: 'unicode-char-v1' },
    content,
    lineage: 'known',
    added_refs: [],
    inherited_refs: [],
  }
}

const SOUL_PAYLOAD = {
  files: [
    {
      key: 'identity', file: 'identity.md', path: 'data/soul/identity.md',
      content: '# 身份\n\n名字：{{ai_name}}\n', content_hash: 'ch1', version: 'soul-v1',
      mtime: null, paragraphs: [paragraph(0, 4, '# 身份'), paragraph(5, 20, '名字：{{ai_name}}')],
      chars: 20, capacity: 1200,
    },
    {
      key: 'values', file: 'values.md', path: 'data/soul/values.md',
      content: '# 价值观\n\n诚实第一。\n', content_hash: 'ch2', version: 'soul-v2',
      mtime: null, paragraphs: [paragraph(0, 20, '诚实第一。')], chars: 6, capacity: 1600,
    },
    {
      key: 'relationship', file: 'relationship.md', path: 'data/soul/relationship.md',
      content: '# 关系\n\n用户名：{{user_name}}\n', content_hash: 'ch3', version: 'soul-v3',
      mtime: null, paragraphs: [paragraph(0, 20, '用户名：{{user_name}}')], chars: 10, capacity: 3200,
    },
  ],
  file_states: {
    identity: { state: 'readable', error: null },
    values: { state: 'readable', error: null },
    relationship: { state: 'readable', error: null },
  },
  names: { ai_name: '小助手', user_name: '用户', revision: 3, state: 'ok' },
  render: {
    state: 'ok', rendered_hash: 'rh1', file_versions: { 'identity.md': 'soul-v1' },
    files: [
      { file: 'identity.md', chars: 20, capacity: 1200 },
      { file: 'values.md', chars: 6, capacity: 1600 },
      { file: 'relationship.md', chars: 10, capacity: 3200 },
    ],
    total_chars: 36, read_errors: [],
    names: { ai_name: '小助手', user_name: '用户', revision: 3, state: 'ok' },
    observation: 'preview',
  },
  last_injection: null,
  status: {},
}

const HISTORY_PAYLOAD = {
  items: [
    {
      version: 'soul-v0', file: 'identity.md', request_id: 'req_1', actor: 'refine',
      trigger: 'nightly', reason: '近期对话里多次确认了这条身份描述。',
      body_state: 'available', diff: '- 旧\n+ 新', source_refs: [],
    },
  ],
  next_cursor: null,
}

function mountPage(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(SoulView).mount(host)
  return host
}

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
}

beforeEach(() => {
  mockedRequest.mockReset()
  mockedRequest.mockImplementation(async (_method: string, path: string) => {
    if (path === 'soul') return SOUL_PAYLOAD
    if (path.startsWith('soul/history')) return HISTORY_PAYLOAD
    throw new Error(`unexpected path: ${path}`)
  })
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('灵魂页（纯只读）', () => {
  it('读取失败显示错误与重试，重试成功后恢复概览', async () => {
    mockedRequest.mockRejectedValueOnce(new Error('后端不可达'))
    const host = mountPage()
    await flush()

    expect(host.textContent).toContain('后端不可达')
    const retry = [...host.querySelectorAll('button')].find((b) => b.textContent?.trim() === '重试')
    expect(retry).toBeTruthy()
    retry?.dispatchEvent(new Event('click'))
    await flush()

    expect(host.textContent).toContain('注入概览')
    expect(host.textContent).not.toContain('后端不可达')
  })

  it('展开演化历史：显示演化记录，但不提供可点击的撤销控件', async () => {
    const host = mountPage()
    await flush()

    const historyButton = [...host.querySelectorAll('button')].find((b) => b.textContent === '演化历史')
    historyButton?.dispatchEvent(new Event('click'))
    await flush()

    expect(host.textContent).toContain('近期对话里多次确认了这条身份描述。')
    expect(host.textContent).toContain('identity.md')
    expect([...host.querySelectorAll('button')].map((b) => b.textContent?.trim()))
      .not.toContain('撤销此操作')
  })
})
