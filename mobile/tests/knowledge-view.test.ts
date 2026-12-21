// @vitest-environment jsdom

import { createApp, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 「我的 → 知识库」只读页：
 * - 列出名称、说明（截断）、AI 可读状态、资料数与更新时间；
 * - 旧服务端/字段缺失降级：说明未填写、状态未知，不报错不白屏；
 * - 不提供建库/删库/选库入口，文案指向电脑端。
 */

const api = vi.hoisted(() => ({ apiRequest: vi.fn() }))

vi.mock('../src/api/client', () => ({
  apiRequest: api.apiRequest,
  ApiError: class ApiError extends Error {},
}))

import KnowledgeView from '../src/views/KnowledgeView.vue'

const CATALOG = {
  default_library_id: 'default',
  count: 3,
  libraries: [
    {
      library_id: 'default',
      name: '默认知识库',
      description: '家庭资料、说明书与长期笔记',
      ai_access: true,
      index: { documents: 12 },
      updated_at: '2026-12-01T10:00:00+08:00',
    },
    {
      library_id: 'proj',
      name: '项目资料',
      description: '',
      ai_access: false,
      index: { documents: 3 },
    },
    {
      library_id: 'old',
      name: '旧服务端库',
    },
  ],
}

async function flush(): Promise<void> {
  for (let index = 0; index < 20; index += 1) await Promise.resolve()
  await nextTick()
  for (let index = 0; index < 20; index += 1) await Promise.resolve()
  await nextTick()
}

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(KnowledgeView).mount(host)
  return host
}

function cards(host: HTMLElement): HTMLElement[] {
  return [...host.querySelectorAll('[data-testid="knowledge-library-item"]')] as HTMLElement[]
}

function aiStates(host: HTMLElement): string[] {
  return [...host.querySelectorAll('[data-testid="knowledge-ai-state"]')]
    .map((item) => item.textContent?.trim() ?? '')
}

function descriptions(host: HTMLElement): string[] {
  return [...host.querySelectorAll('[data-testid="knowledge-description"]')]
    .map((item) => item.textContent?.trim() ?? '')
}

beforeEach(() => {
  document.body.innerHTML = ''
  api.apiRequest.mockReset()
  api.apiRequest.mockResolvedValue(CATALOG)
})

describe('KnowledgeView 只读库列表', () => {
  it('渲染名称、说明、AI 状态、资料数与更新时间', async () => {
    const host = mount()
    await flush()

    const rows = cards(host)
    expect(rows).toHaveLength(3)
    expect(host.textContent).toContain('共 3 个知识库')

    const first = rows[0].textContent ?? ''
    expect(first).toContain('默认知识库')
    expect(first).toContain('家庭资料、说明书与长期笔记')
    expect(first).toContain('12 件资料')
    expect(first).toContain('更新 2026-12-01')
    expect(aiStates(host)[0]).toBe('AI 可读')

    // 只请求库清单，不拉资料列表，也不发任何写请求
    expect(api.apiRequest).toHaveBeenCalledTimes(1)
    expect(api.apiRequest).toHaveBeenCalledWith('GET', 'knowledge/libraries?include=index')
  })

  it('AI 关闭明确显示「AI 不可读」', async () => {
    const host = mount()
    await flush()

    expect(aiStates(host)).toEqual(['AI 可读', 'AI 不可读', '状态未知'])
    expect(cards(host)[1].textContent).toContain('3 件资料')
  })

  it('空说明与缺说明都显示「说明未填写」', async () => {
    const host = mount()
    await flush()

    expect(descriptions(host)).toEqual([
      '家庭资料、说明书与长期笔记',
      '说明未填写',
      '说明未填写',
    ])
  })

  it('长说明放在两行截断容器里，标题保留全文', async () => {
    const longText = '很长的说明'.repeat(40)
    api.apiRequest.mockResolvedValue({
      libraries: [
        { library_id: 'long', name: '长说明库', description: longText, ai_access: true },
      ],
    })
    const host = mount()
    await flush()

    const description = host.querySelector('[data-testid="knowledge-description"]') as HTMLElement
    expect(description.getAttribute('title')).toBe(longText)
    expect(description.className).toContain('library-description')
  })

  it('只读：列表内没有任何建库/删库/选库按钮，文案指向电脑端', async () => {
    const host = mount()
    await flush()

    for (const card of cards(host)) {
      expect(card.querySelectorAll('button')).toHaveLength(0)
    }
    const text = host.textContent ?? ''
    expect(text).toContain('建库、改说明和 AI 开关请在电脑端')
    expect(text).toContain('手机端只读')
  })
})

describe('KnowledgeView 旧服务端与失败降级', () => {
  it('旧服务端缺 description / ai_access / index / updated_at 时逐项降级，不报错', async () => {
    api.apiRequest.mockResolvedValue({
      default_library_id: 'default',
      libraries: [
        {
          library_id: 'default',
          name: '默认知识库',
          retrieval: {},
          generation: {},
          ai_access: true,
        },
        {
          library_id: 'proj',
          name: '项目资料',
          retrieval: {},
          generation: {},
        },
      ],
    })
    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="knowledge-load-failure"]')).toBeNull()
    expect(host.querySelector('[data-testid="knowledge-page"]')).not.toBeNull()
    expect(cards(host)).toHaveLength(2)
    expect(descriptions(host)).toEqual(['说明未填写', '说明未填写'])
    expect(aiStates(host)).toEqual(['AI 可读', '状态未知'])
    // 没有 index / updated_at 时不显示资料数与更新时间
    expect(host.querySelector('[data-testid="knowledge-meta"]')).toBeNull()
  })

  it('空列表显示空态，不白屏', async () => {
    api.apiRequest.mockResolvedValue({ default_library_id: 'default', libraries: [], count: 0 })
    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="knowledge-empty"]')?.textContent)
      .toContain('还没有知识库')
    expect(cards(host)).toHaveLength(0)
  })

  it('读取失败显示可重试提示，重试成功后恢复列表', async () => {
    api.apiRequest.mockRejectedValueOnce(new Error('network'))
    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="knowledge-load-failure"]')?.textContent)
      .toContain('读取失败')
    expect(cards(host)).toHaveLength(0)

    ;(host.querySelector('[data-testid="knowledge-load-failure"] button') as HTMLElement).click()
    await flush()

    expect(host.querySelector('[data-testid="knowledge-load-failure"]')).toBeNull()
    expect(cards(host)).toHaveLength(3)
  })
})
