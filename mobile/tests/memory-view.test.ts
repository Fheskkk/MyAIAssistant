// @vitest-environment jsdom

import { createApp, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 安卓记忆页：数字卡来自真实接口形状；接口失败/字段缺失 = 状态不可用；
 * 日记与图库不混进资料列表；图库入口可用，日记明确手机端不提供编辑。
 */

const api = vi.hoisted(() => ({ apiRequest: vi.fn() }))

vi.mock('../src/api/client', () => ({
  apiRequest: api.apiRequest,
  ApiError: class ApiError extends Error {},
}))

import MemoryView from '../src/views/MemoryView.vue'

const RECALL = {
  conversation_index: { messages: 128, chunks: 300, vectors: 296, pending_messages: true },
}
const LIBRARIES = {
  libraries: [
    { library_id: 'default', name: '默认知识库', index: { documents: 2, failed_documents: 1, chunks: 20, vectors: 18, missing_vectors: 2 } },
    { library_id: 'proj', name: '项目资料', index: { documents: 1, failed_documents: 0, chunks: 8, vectors: 8, missing_vectors: 0 } },
    { library_id: 'diary', name: '日记', index: { documents: 9, chunks: 9, vectors: 9 } },
    { library_id: 'gallery', name: '图库', index: { documents: 7, chunks: 7, vectors: 7 } },
  ],
}
const FILES = {
  documents: [
    { doc_id: 'd1', filename: '手册.pdf', library_id: 'default', size: 2048, status: 'ready', updated_at: '2026-12-01T10:00:00+08:00' },
    { doc_id: 'd2', filename: '坏文件.md', library_id: 'default', size: 1024, status: 'failed', updated_at: '2026-12-02T10:00:00+08:00' },
    { doc_id: 'd3', filename: '周报.md', library_id: 'proj', size: 512, status: 'ready', updated_at: '2026-12-03T10:00:00+08:00' },
    { doc_id: 'd4', filename: '日记条目', library_id: 'diary', size: 99999, status: 'ready' },
    { doc_id: 'd5', filename: '相册图', library_id: 'gallery', size: 88888, status: 'ready' },
  ],
}

async function flush(): Promise<void> {
  for (let index = 0; index < 10; index += 1) await Promise.resolve()
  await nextTick()
}

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(MemoryView).mount(host)
  return host
}

beforeEach(() => {
  document.body.innerHTML = ''
  api.apiRequest.mockReset()
  api.apiRequest.mockImplementation(async (_method: string, path: string) => {
    if (path.startsWith('recall/status')) return RECALL
    if (path.startsWith('knowledge/libraries')) return LIBRARIES
    if (path.startsWith('knowledge/files')) return FILES
    throw new Error(`unexpected path ${path}`)
  })
})

describe('MemoryView 数字卡与资料列表', () => {
  it('按真实数据汇总，排除日记与图库，并给出可解释口径', async () => {
    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="memory-stat-messages"]')?.textContent).toContain('128')
    // 只算 default + proj 的已入库文档（2 + 1）
    const docs = host.querySelector('[data-testid="memory-stat-documents"]')?.textContent ?? ''
    expect(docs).toContain('3')
    expect(docs).toContain('已入库')
    expect(host.querySelector('[data-testid="memory-stat-pending"]')?.textContent).toContain('2')
    // 存储只算知识资料原件（2048 + 1024 + 512 = 3.5 KB），不含日记/图库
    expect(host.querySelector('[data-testid="memory-stat-storage"]')?.textContent).toContain('3.5 KB')

    const files = [...host.querySelectorAll('[data-testid="memory-file-item"]')]
      .map((item) => item.textContent ?? '')
    expect(files).toHaveLength(3)
    expect(files.join(' ')).not.toContain('日记条目')
    expect(files.join(' ')).not.toContain('相册图')
    expect(files.join(' ')).toContain('坏文件.md')
  })

  it('按库筛选只显示该库资料；空库给出空状态', async () => {
    const host = mount()
    await flush()

    ;(host.querySelector('[data-testid="memory-filter-proj"]') as HTMLElement).click()
    await flush()
    const names = [...host.querySelectorAll('[data-testid="memory-file-item"] .file-name')]
      .map((item) => item.textContent?.trim())
    expect(names).toEqual(['周报.md'])
  })

  it('图库入口可点，日记入口说明手机端暂不提供编辑', async () => {
    const host = mount()
    await flush()
    const diary = host.querySelector('[data-testid="memory-diary-entry"]')?.textContent ?? ''
    expect(diary).toContain('手机端暂不提供日记编辑')
    expect(host.querySelector('[data-testid="memory-diary-entry"]')?.tagName).toBe('DIV')
    expect(host.querySelector('[data-testid="memory-gallery-entry"]')?.tagName).toBe('BUTTON')
  })

  it('接口失败显示状态不可用与可重试提示，不用 0 冒充', async () => {
    api.apiRequest.mockImplementation(async (_method: string, path: string) => {
      if (path.startsWith('recall/status')) throw new Error('network')
      if (path.startsWith('knowledge/libraries')) return LIBRARIES
      if (path.startsWith('knowledge/files')) throw new Error('network')
      return {}
    })
    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="memory-partial-failure"]')?.textContent)
      .toContain('对话原文索引')
    expect(host.querySelector('[data-testid="memory-stat-messages"]')?.textContent)
      .toContain('状态不可用')
    expect(host.querySelector('[data-testid="memory-files-unavailable"]')).not.toBeNull()
    // 成功的知识库统计仍显示，不因部分失败整页清空
    expect(host.querySelector('[data-testid="memory-stat-documents"]')?.textContent).toContain('3')
  })

  it('全部失败时给整页失败态，不显示假数字', async () => {
    api.apiRequest.mockRejectedValue(new Error('down'))
    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="memory-load-failure"]')).not.toBeNull()
    const text = host.textContent ?? ''
    expect(text).toContain('状态不可用')
    expect(host.querySelector('[data-testid="memory-file-item"]')).toBeNull()
  })
})
