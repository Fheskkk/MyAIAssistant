// @vitest-environment jsdom

/**
 * 「我的 → <助手名> 的笔记」只读覆盖层：
 * - 列表态按目录分组、文件行右对齐大小、底部合计；
 * - 预览态只读渲染 Markdown（无编辑、无新建/删除/恢复/上传入口）；
 * - 空态/加载态/失败态三套文案，失败可重试且保留上次目录；
 * - 单篇 404 →「这篇笔记已经不存在了 + 刷新目录」，并自动重拉目录；
 * - 返回键先回列表再关覆盖层；列表滚动位置在往返后保持；
 * - 快速切文件时旧响应不覆盖新内容（代次计数）。
 */
import { createApp, h, nextTick } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  fetchNotesTree: vi.fn(),
  fetchNote: vi.fn(),
  notesFailure: vi.fn((error: { kind?: string } | null) => error?.kind ?? 'unknown'),
  notesFailureDetail: vi.fn(
    (error: { detail?: string } | null) => error?.detail ?? '读取失败，请稍后重试。',
  ),
}))

vi.mock('../src/api/notes', () => api)

vi.mock('../src/stores/brand', async () => {
  const { reactive } = await import('vue')
  return {
    brand: reactive({ ai_name: 'zero', user_name: '用户', app_title: 'zero' }),
    avatars: reactive({ ai: '', user: '' }),
  }
})

const back = vi.hoisted(() => ({
  handler: null as null | (() => void),
  removed: 0,
}))

vi.mock('@capacitor/app', () => ({
  App: {
    addListener: vi.fn(async (_event: string, handler: () => void) => {
      back.handler = handler
      return { remove: vi.fn(async () => { back.removed += 1 }) }
    }),
  },
}))

import NotesView from '../src/views/NotesView.vue'
import { brand } from '../src/stores/brand'

const TREE = {
  root: 'notes',
  generated_at: '2026-12-21T10:00:00+08:00',
  counts: { files: 3, dirs: 1, bytes: 6144 },
  truncated: false,
  children: [
    {
      type: 'dir',
      name: '周报',
      path: '周报',
      children: [
        { type: 'file', name: '2026-12.md', path: '周报/2026-12.md', size: 2150, mtime: '2026-12-21T09:12:00+08:00' },
        { type: 'file', name: '2026-11.md', path: '周报/2026-11.md', size: 1843, mtime: '2026-11-30T20:00:00+08:00' },
      ],
    },
    { type: 'file', name: '总览.md', path: '总览.md', size: 2151, mtime: '2026-12-20T22:03:00+08:00' },
  ],
}

function notePayload(path: string, name: string, content: string): Record<string, unknown> {
  return {
    path,
    name,
    size: content.length,
    mtime: '2026-12-21T09:12:00+08:00',
    sha256: 'abc',
    encoding: 'utf-8',
    content,
    truncated: false,
  }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 20; index += 1) await Promise.resolve()
  await nextTick()
  for (let index = 0; index < 20; index += 1) await Promise.resolve()
  await nextTick()
}

function mount(): { host: HTMLElement; closes: () => number; unmount: () => void } {
  document.body.innerHTML = ''
  const host = document.createElement('div')
  document.body.appendChild(host)
  let closeCount = 0
  const app = createApp({
    render: () => h(NotesView as never, { onClose: () => { closeCount += 1 } }),
  })
  app.mount(host)
  return { host, closes: () => closeCount, unmount: () => app.unmount() }
}

function rows(host: HTMLElement): HTMLElement[] {
  return [...host.querySelectorAll('[data-testid="notes-file"]')] as HTMLElement[]
}

function listBody(host: HTMLElement): HTMLElement {
  return host.querySelector('[data-testid="notes-list"]') as HTMLElement
}

beforeEach(() => {
  api.fetchNotesTree.mockReset()
  api.fetchNote.mockReset()
  back.handler = null
  back.removed = 0
  brand.ai_name = 'zero'
  api.fetchNotesTree.mockResolvedValue(TREE)
  api.fetchNote.mockImplementation(async (path: string) => {
    const name = path.split('/').pop() ?? path
    return notePayload(path, name, `# ${name}\n\n正文第一段。`)
  })
})

describe('NotesView 列表态', () => {
  it('按目录分组列出文件、大小与合计，标题取助手名', async () => {
    const { host, unmount } = mount()
    await flush()

    expect(host.querySelector('[data-testid="notes-title"]')?.textContent).toBe('zero 的笔记')
    expect(host.querySelector('[data-testid="notes-sub"]')?.textContent).toContain('只读 · 由 AI 维护')

    const groups = [...host.querySelectorAll('[data-testid="notes-group"]')] as HTMLElement[]
    expect(groups).toHaveLength(2)
    expect(groups[0]?.querySelector('.notes-group-title')?.textContent?.trim()).toBe('周报')
    // 根目录组不显示组标题：只有目录组有标题
    expect(groups[1]?.querySelector('.notes-group-title')).toBeNull()

    expect(rows(host).map((row) => row.querySelector('.notes-row-name')?.textContent))
      .toEqual(['2026-12.md', '2026-11.md', '总览.md'])
    expect(rows(host)[0]?.textContent).toContain('2.1 KB')
    expect(host.querySelector('[data-testid="notes-total"]')?.textContent).toBe('共 3 篇 · 6.0 KB')
    unmount()
  })

  it('严格只读：没有输入框、可编辑区，也没有新建/删除/恢复/上传按钮', async () => {
    const { host, unmount } = mount()
    await flush()

    expect(host.querySelectorAll('input, textarea, [contenteditable="true"]')).toHaveLength(0)
    const labels = [...host.querySelectorAll('button')].map((item) => item.textContent ?? '')
    for (const label of labels) {
      expect(label).not.toMatch(/保存|新建|编辑|删除|恢复|上传/)
    }
    unmount()
  })

  it('空文档区是正常状态：显示「还空着」，不是错误也不是白屏', async () => {
    api.fetchNotesTree.mockResolvedValue({
      root: 'notes',
      counts: { files: 0, dirs: 0, bytes: 0 },
      truncated: false,
      children: [],
    })
    const { host, unmount } = mount()
    await flush()

    expect(host.querySelector('[data-testid="notes-empty"]')?.textContent)
      .toContain('「zero 的笔记」还空着')
    expect(host.querySelector('[data-testid="notes-empty"]')?.textContent)
      .toContain('在对话里让他写点东西')
    expect(host.querySelector('[data-testid="notes-load-failure"]')).toBeNull()
    expect(host.querySelector('[data-testid="notes-total"]')).toBeNull()
    unmount()
  })

  it('名字为空时整串退回「助手笔记」，不出现 undefined', async () => {
    brand.ai_name = '   '
    const { host, unmount } = mount()
    await flush()

    expect(host.querySelector('[data-testid="notes-title"]')?.textContent).toBe('助手笔记')
    expect(host.textContent).not.toContain('undefined')
    unmount()
  })

  it('加载中显示骨架，不显示「空」文案', async () => {
    api.fetchNotesTree.mockReturnValue(new Promise(() => {}))
    const { host, unmount } = mount()
    await flush()

    expect(host.querySelector('[data-testid="notes-loading"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="notes-empty"]')).toBeNull()
    unmount()
  })

  it('读取失败显示「暂时打不开 + detail + 重试」，重试成功后恢复列表', async () => {
    api.fetchNotesTree.mockRejectedValueOnce({ kind: 'unavailable', detail: '笔记区暂时不可用' })
    const { host, unmount } = mount()
    await flush()

    const failure = host.querySelector('[data-testid="notes-load-failure"]') as HTMLElement
    expect(failure.textContent).toContain('「zero 的笔记」暂时打不开')
    expect(failure.textContent).toContain('笔记区暂时不可用')
    expect(rows(host)).toHaveLength(0)

    ;(host.querySelector('[data-testid="notes-retry"]') as HTMLElement).click()
    await flush()

    expect(host.querySelector('[data-testid="notes-load-failure"]')).toBeNull()
    expect(rows(host)).toHaveLength(3)
    unmount()
  })

  it('刷新失败时保留上次读到的目录，并在顶部提示', async () => {
    const { host, unmount } = mount()
    await flush()

    api.fetchNotesTree.mockRejectedValueOnce({ kind: 'unavailable', detail: '刷新失败原因' })
    ;(host.querySelector('[data-testid="notes-refresh"]') as HTMLElement).click()
    await flush()

    expect(rows(host)).toHaveLength(3)
    expect(host.querySelector('[data-testid="notes-stale-banner"]')?.textContent)
      .toContain('刷新失败原因')
    unmount()
  })

  it('长目录名与长文件名单行省略，完整路径放 title', async () => {
    const longName = `${'很长的文件名'.repeat(20)}.md`
    api.fetchNotesTree.mockResolvedValue({
      root: 'notes',
      counts: { files: 1, dirs: 1, bytes: 10 },
      truncated: false,
      children: [
        {
          type: 'dir',
          name: '很长的目录名',
          path: `很长的目录名/${'子目录'.repeat(20)}`,
          children: [{ type: 'file', name: longName, path: `很长的目录名/${longName}`, size: 10 }],
        },
      ],
    })
    const { host, unmount } = mount()
    await flush()

    const name = host.querySelector('.notes-row-name') as HTMLElement
    expect(name.className).toContain('notes-row-name')
    expect(name.getAttribute('title')).toBe(`很长的目录名/${longName}`)
    const groupTitle = host.querySelector('.notes-group-title') as HTMLElement
    expect(groupTitle.getAttribute('title')).toBe(`很长的目录名/${'子目录'.repeat(20)}`)
    unmount()
  })
})

describe('NotesView 预览态', () => {
  it('点文件进入预览：标题为文件名、面包屑为目录路径、正文按 Markdown 渲染', async () => {
    const { host, unmount } = mount()
    await flush()

    rows(host)[0]?.click()
    await flush()

    expect(api.fetchNote).toHaveBeenCalledWith('周报/2026-12.md')
    expect(host.querySelector('[data-testid="notes-title"]')?.textContent).toBe('2026-12.md')
    expect(host.querySelector('[data-testid="notes-sub"]')?.textContent?.trim())
      .toBe('周报 / 2026-12.md')
    expect(host.querySelector('[data-testid="notes-content"] h1')?.textContent).toBe('2026-12.md')
    expect(host.querySelector('[data-testid="notes-meta"]')?.textContent)
      .toMatch(/更新于 12-21 09:12/)
    // 预览态也没有输入框/编辑区
    expect(host.querySelectorAll('input, textarea, [contenteditable="true"]')).toHaveLength(0)
    unmount()
  })

  it('空正文给出明确空态，不显示空白页', async () => {
    api.fetchNote.mockResolvedValue(notePayload('总览.md', '总览.md', ''))
    const { host, unmount } = mount()
    await flush()

    rows(host)[2]?.click()
    await flush()

    expect(host.querySelector('[data-testid="notes-empty-content"]')?.textContent)
      .toContain('还没有内容')
    expect(host.querySelector('[data-testid="notes-content"]')).toBeNull()
    unmount()
  })

  it('超过 2000 行只渲染前 2000 行并提示', async () => {
    const lines = Array.from({ length: 2001 }, (_item, index) => `第 ${index + 1} 行`)
    api.fetchNote.mockResolvedValue(notePayload('总览.md', '总览.md', lines.join('\n')))
    const { host, unmount } = mount()
    await flush()

    rows(host)[2]?.click()
    await flush()

    expect(host.querySelector('[data-testid="notes-truncated"]')?.textContent)
      .toContain('仅显示前 2000 行')
    const text = host.querySelector('[data-testid="notes-content"]')?.textContent ?? ''
    expect(text).toContain('第 2000 行')
    expect(text).not.toContain('第 2001 行')
    expect(host.querySelector('[data-testid="notes-meta"]')?.textContent).toContain('2001 行')
    unmount()
  })

  it('单篇读取失败给 detail 与重试', async () => {
    api.fetchNote.mockRejectedValueOnce({ kind: 'unavailable', detail: '笔记区暂时不可用' })
    const { host, unmount } = mount()
    await flush()

    rows(host)[0]?.click()
    await flush()

    const failure = host.querySelector('[data-testid="notes-note-failure"]') as HTMLElement
    expect(failure.textContent).toContain('「zero 的笔记」暂时打不开')
    expect(failure.textContent).toContain('笔记区暂时不可用')

    ;(host.querySelector('[data-testid="notes-note-retry"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="notes-content"] h1')?.textContent).toBe('2026-12.md')
    unmount()
  })

  it('单篇 404 →「已经不存在了 + 刷新目录」并自动重拉目录', async () => {
    api.fetchNote.mockRejectedValueOnce({ kind: 'not_found', detail: '笔记不存在' })
    const { host, unmount } = mount()
    await flush()
    const treeCalls = api.fetchNotesTree.mock.calls.length

    rows(host)[0]?.click()
    await flush()

    expect(host.querySelector('[data-testid="notes-note-missing"]')?.textContent)
      .toContain('这篇笔记已经不存在了')
    expect(api.fetchNotesTree.mock.calls.length).toBe(treeCalls + 1)

    ;(host.querySelector('[data-testid="notes-refresh-tree"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="notes-list"]')).toBeTruthy()
    expect(rows(host)).toHaveLength(3)
    unmount()
  })

  it('快速切文件：后到的旧响应不覆盖新内容（代次计数）', async () => {
    let resolveFirst: (value: unknown) => void = () => {}
    api.fetchNote
      .mockImplementationOnce(() => new Promise((resolve) => { resolveFirst = resolve }))
      .mockResolvedValueOnce(notePayload('2026-11.md', '2026-11.md', '# 新选中的'))

    const { host, unmount } = mount()
    await flush()

    rows(host)[0]?.click()
    await flush()
    ;(host.querySelector('[data-testid="notes-back"]') as HTMLElement).click()
    await flush()
    rows(host)[1]?.click()
    await flush()

    expect(host.querySelector('[data-testid="notes-content"] h1')?.textContent).toBe('新选中的')

    resolveFirst(notePayload('周报/2026-12.md', '2026-12.md', '# 迟到的旧内容'))
    await flush()

    expect(host.querySelector('[data-testid="notes-content"] h1')?.textContent).toBe('新选中的')
    unmount()
  })
})

describe('NotesView 返回与滚动', () => {
  it('返回按钮先回列表，再关覆盖层', async () => {
    const { host, closes, unmount } = mount()
    await flush()

    rows(host)[0]?.click()
    await flush()
    expect(host.querySelector('[data-testid="notes-preview"]')).toBeTruthy()

    ;(host.querySelector('[data-testid="notes-back"]') as HTMLElement).click()
    await flush()
    expect(host.querySelector('[data-testid="notes-list"]')).toBeTruthy()
    expect(host.querySelector('[data-testid="notes-preview"]')).toBeNull()
    expect(closes()).toBe(0)

    ;(host.querySelector('[data-testid="notes-back"]') as HTMLElement).click()
    await flush()
    expect(closes()).toBe(1)
    unmount()
  })

  it('安卓返回键走同一条路径：先回列表再关闭', async () => {
    const { host, closes, unmount } = mount()
    await flush()

    rows(host)[0]?.click()
    await flush()
    back.handler?.()
    await flush()
    expect(host.querySelector('[data-testid="notes-list"]')).toBeTruthy()
    expect(closes()).toBe(0)

    back.handler?.()
    await flush()
    expect(closes()).toBe(1)
    unmount()
  })

  it('列表滚动位置在「列表 → 预览 → 列表」往返后保持', async () => {
    const { host, unmount } = mount()
    await flush()

    listBody(host).scrollTop = 248
    rows(host)[0]?.click()
    await flush()
    ;(host.querySelector('[data-testid="notes-back"]') as HTMLElement).click()
    await flush()

    expect(listBody(host).scrollTop).toBe(248)
    unmount()
  })

  it('卸载时移除返回键监听，避免覆盖层关闭后仍抢返回键', async () => {
    const { unmount } = mount()
    await flush()
    unmount()
    await flush()
    expect(back.removed).toBe(1)
  })
})
