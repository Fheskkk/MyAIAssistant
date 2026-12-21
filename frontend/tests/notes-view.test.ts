import { createApp, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('vue-router', () => ({
  RouterLink: { template: '<a><slot /></a>' },
}))

vi.mock('../src/api/notes', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/notes')>()
  return {
    ...actual,
    fetchNotesTree: vi.fn(),
    fetchNote: vi.fn(),
  }
})

import { ApiError } from '../src/api/client'
import { fetchNote, fetchNotesTree } from '../src/api/notes'
import { BRAND_FALLBACK, brand } from '../src/stores/brand'
import { connectionState } from '../src/stores/connection'
import NotesView from '../src/views/NotesView.vue'

const mockedTree = vi.mocked(fetchNotesTree)
const mockedNote = vi.mocked(fetchNote)

const TREE = {
  root: 'notes',
  generated_at: '2026-12-21T10:00:00+08:00',
  counts: { files: 2, dirs: 1, bytes: 3000 },
  truncated: false,
  children: [
    {
      type: 'dir' as const,
      name: '周报',
      path: '周报',
      children: [
        {
          type: 'file' as const,
          name: '2026-12.md',
          path: '周报/2026-12.md',
          size: 2103,
          mtime: '2026-12-21T09:12:00+08:00',
        },
      ],
    },
    {
      type: 'file' as const,
      name: '总览.md',
      path: '总览.md',
      size: 897,
      mtime: '2026-12-20T22:03:00+08:00',
    },
  ],
}

const NOTE = {
  path: '周报/2026-12.md',
  name: '2026-12.md',
  size: 2103,
  mtime: '2026-12-21T09:12:00+08:00',
  sha256: '9f2c',
  encoding: 'utf-8',
  content: '# 第 51 周复盘\n\n本周把知识入口合并到 `/knowledge/files`。\n',
  truncated: false,
}

const apps: Array<ReturnType<typeof createApp>> = []

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(NotesView)
  app.mount(host)
  apps.push(app)
  return host
}

async function flush(): Promise<void> {
  for (let index = 0; index < 16; index += 1) await Promise.resolve()
  await nextTick()
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void; reject: (reason: unknown) => void } {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej })
  return { promise, resolve, reject }
}

function buttonByText(host: HTMLElement, text: string): HTMLButtonElement | undefined {
  return [...host.querySelectorAll('button')].find((button) => button.textContent?.trim() === text)
}

beforeEach(() => {
  mockedTree.mockReset()
  mockedNote.mockReset()
  mockedTree.mockResolvedValue(TREE as never)
  mockedNote.mockResolvedValue(NOTE as never)
  connectionState.value = 'connected'
  brand.value = { ...BRAND_FALLBACK, ai_name: '小助手' }
})

afterEach(() => {
  for (const app of apps.splice(0)) app.unmount()
  document.body.innerHTML = ''
  connectionState.value = 'unconfigured'
  brand.value = { ...BRAND_FALLBACK }
})

describe('笔记页（只读）', () => {
  it('页面标题取助手名，目录树按「目录在前」展示', async () => {
    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="notes-title"]')?.textContent).toBe('小助手 的笔记')
    expect(host.textContent).toContain('只读 · 由 AI 维护')
    const rows = [...host.querySelectorAll('.notes-tree-row')].map((row) => row.textContent?.trim())
    expect(rows[0]).toContain('周报')
    expect(rows[1]).toContain('2026-12.md')
    expect(rows[2]).toContain('总览.md')
  })

  it('助手名变化时标题跟着变，取不到名时用「助手笔记」', async () => {
    const host = mount()
    await flush()
    brand.value = { ...BRAND_FALLBACK, ai_name: '日和' }
    await flush()
    expect(host.querySelector('[data-testid="notes-title"]')?.textContent).toBe('日和 的笔记')

    brand.value = { ...BRAND_FALLBACK, ai_name: '  ' }
    await flush()
    expect(host.querySelector('[data-testid="notes-title"]')?.textContent).toBe('助手笔记')
  })

  it('点击文件才拉正文，Markdown 渲染成结构，不加载图片', async () => {
    const host = mount()
    await flush()
    expect(mockedNote).not.toHaveBeenCalled()

    host.querySelector<HTMLElement>('[data-testid="notes-file-周报/2026-12.md"]')?.click()
    await flush()

    expect(mockedNote).toHaveBeenCalledWith('周报/2026-12.md')
    const article = host.querySelector('[data-testid="notes-markdown"]')
    expect(article?.querySelector('h1')?.textContent).toBe('第 51 周复盘')
    expect(article?.querySelector('code')?.textContent).toBe('/knowledge/files')
    expect(host.querySelector('img')).toBeNull()
    expect(host.textContent).toContain('更新于 12-21 09:12')
    expect(host.textContent).toContain('2.1 KB')
  })

  it('页面上没有任何写入控件', async () => {
    const host = mount()
    await flush()
    host.querySelector<HTMLElement>('[data-testid="notes-file-周报/2026-12.md"]')?.click()
    await flush()

    expect(host.querySelector('textarea')).toBeNull()
    expect(host.querySelector('input')).toBeNull()
    expect(host.querySelector('[contenteditable="true"]')).toBeNull()
    const labels = [...host.querySelectorAll('button, a')]
      .map((element) => element.textContent?.trim() ?? '')
    for (const word of ['保存', '编辑', '新建', '删除', '恢复', '上传']) {
      expect(labels.some((label) => label.includes(word))).toBe(false)
    }
  })

  it('空文档区显示动态标题的空态，并提供去对话入口', async () => {
    mockedTree.mockResolvedValue({
      ...TREE,
      counts: { files: 0, dirs: 0, bytes: 0 },
      children: [],
    } as never)
    const host = mount()
    await flush()

    const empty = host.querySelector('[data-testid="notes-empty"]')
    expect(empty?.textContent).toContain('「小助手 的笔记」还空着')
    expect(empty?.textContent).toContain('去对话')
  })

  it('加载中显示骨架，不提前显示空态', async () => {
    const pending = deferred<typeof TREE>()
    mockedTree.mockImplementation(() => pending.promise as never)
    const host = mount()
    await flush()

    expect(host.querySelector('[data-testid="notes-loading"]')).toBeTruthy()
    expect(host.textContent).not.toContain('还空着')

    pending.resolve(TREE)
    await flush()
    expect(host.querySelector('[data-testid="notes-loading"]')).toBeNull()
    expect(host.textContent).toContain('周报')
  })

  it('加载失败显示「暂时打不开」与重试，重试成功后恢复目录', async () => {
    mockedTree.mockRejectedValueOnce(new Error('后端不可达'))
    const host = mount()
    await flush()

    const errorState = host.querySelector('[data-testid="notes-error"]')
    expect(errorState?.textContent).toContain('「小助手 的笔记」暂时打不开')
    expect(errorState?.textContent).toContain('后端不可达')

    buttonByText(host, '重试')?.click()
    await flush()
    expect(host.textContent).toContain('周报')
    expect(host.querySelector('[data-testid="notes-error"]')).toBeNull()
  })

  it('文件 404：提示已经不存在并自动重拉目录', async () => {
    mockedNote.mockRejectedValueOnce(new ApiError('http', 404, '请求失败（HTTP 404）'))
    const host = mount()
    await flush()

    host.querySelector<HTMLElement>('[data-testid="notes-file-周报/2026-12.md"]')?.click()
    await flush()

    expect(host.querySelector('[data-testid="notes-file-missing"]')?.textContent)
      .toContain('这篇笔记已经不存在了')
    expect(mockedTree).toHaveBeenCalledTimes(2)
  })

  it('快速切换两篇笔记时，先到的旧响应不覆盖新内容', async () => {
    const first = deferred<typeof NOTE>()
    const second = deferred<typeof NOTE>()
    mockedNote
      .mockImplementationOnce(() => first.promise as never)
      .mockImplementationOnce(() => second.promise as never)

    const host = mount()
    await flush()

    host.querySelector<HTMLElement>('[data-testid="notes-file-周报/2026-12.md"]')?.click()
    await flush()
    host.querySelector<HTMLElement>('[data-testid="notes-file-总览.md"]')?.click()
    await flush()

    second.resolve({ ...NOTE, path: '总览.md', name: '总览.md', content: '# 总览\n\n新的正文\n' })
    await flush()
    first.resolve({ ...NOTE, content: '# 旧正文\n' })
    await flush()

    const article = host.querySelector('[data-testid="notes-markdown"]')
    expect(article?.textContent).toContain('总览')
    expect(article?.textContent).toContain('新的正文')
    expect(article?.textContent).not.toContain('旧正文')
  })

  it('超长正文只渲染前 2000 行并提示', async () => {
    const longText = Array.from({ length: 2500 }, (_, index) => `第 ${index + 1} 行`).join('\n')
    mockedNote.mockResolvedValueOnce({ ...NOTE, content: longText } as never)
    const host = mount()
    await flush()

    host.querySelector<HTMLElement>('[data-testid="notes-file-周报/2026-12.md"]')?.click()
    await flush()

    expect(host.textContent).toContain('内容过长，仅显示前 2000 行')
    expect(host.textContent).toContain('第 2000 行')
    expect(host.textContent).not.toContain('第 2001 行')
  })

  it('空目录展开后有一行「（空目录）」而不是空白', async () => {
    mockedTree.mockResolvedValue({
      ...TREE,
      counts: { files: 1, dirs: 1, bytes: 900 },
      children: [
        { type: 'dir', name: '灵感', path: '灵感', children: [] },
        { type: 'file', name: '总览.md', path: '总览.md', size: 897, mtime: '2026-12-20T22:03:00+08:00' },
      ],
    } as never)
    const host = mount()
    await flush()

    expect(host.textContent).toContain('（空目录）')
  })
})
