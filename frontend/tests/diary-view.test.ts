import { createApp, ref } from 'vue'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { DiarySaveResult } from '../src/api/diary'

vi.mock('../src/api/diary', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/diary')>()
  return {
    ...actual,
    getCalendar: vi.fn(async () => []),
    getDiary: vi.fn(async (day: string) => ({
      date: day, exists: true, markdown: '原始正文', version: 'v1',
      updated_at: null, ai_status: 'read',
    })),
    saveDiary: vi.fn(async (day: string, markdown: string) => ({
      date: day, exists: true, markdown, version: 'v2',
      updated_at: null, ai_status: 'pending_reread', index: { status: 'ready', error: null },
    })),
    importDiaryFile: vi.fn(),
    listDiary: vi.fn(async () => []),
  }
})

vi.mock('../src/stores/connectionEpoch', () => ({ connectionEpoch: ref(0) }))

// 视图测试聚焦日记状态与操作；编辑器自身的双向同步由 diary-editor.test.ts 覆盖。
vi.mock('../src/components/DiaryMarkdownEditor.vue', async () => {
  const { defineComponent, h } = await import('vue')
  return {
    default: defineComponent({
      name: 'DiaryMarkdownEditor',
      props: { modelValue: { type: String, default: '' } },
      emits: ['update:modelValue'],
      setup(props, { emit }) {
        return () => h('textarea', {
          class: 'editor-textarea',
          'aria-label': '日记正文（Markdown）',
          value: props.modelValue,
          onInput: (event: Event) => emit(
            'update:modelValue', (event.target as HTMLTextAreaElement).value),
        })
      },
    }),
  }
})

import { getCalendar, getDiary, importDiaryFile, saveDiary, DiaryImportError } from '../src/api/diary'
import { __resetDiaryImportForTests } from '../src/stores/diaryImport'
import DiaryView from '../src/views/DiaryView.vue'

const mockedSave = vi.mocked(saveDiary)
const mockedGet = vi.mocked(getDiary)
const mockedCalendar = vi.mocked(getCalendar)
const mockedImport = vi.mocked(importDiaryFile)

function selectFiles(host: HTMLElement, files: File[]): void {
  const input = host.querySelector('input[type="file"]') as HTMLInputElement
  Object.defineProperty(input, 'files', { value: files, configurable: true })
  input.dispatchEvent(new Event('change'))
}

const apps: Array<ReturnType<typeof createApp>> = []

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(DiaryView)
  app.mount(host)
  apps.push(app)
  return host
}

async function flush(): Promise<void> {
  for (let i = 0; i < 16; i += 1) await Promise.resolve()
}

beforeEach(() => {
  vi.clearAllMocks()
  __resetDiaryImportForTests()
  for (const app of apps.splice(0)) app.unmount()
  document.body.innerHTML = ''
})

describe('DiaryView', () => {
  it('挂载后加载当天日记并渲染日历', async () => {
    const host = mount()
    await flush()
    expect(mockedGet).toHaveBeenCalled()
    expect(host.textContent).toContain('日记')
    expect(host.querySelector('.cal-grid')).toBeTruthy()
    const textarea = host.querySelector('textarea') as HTMLTextAreaElement
    expect(textarea.value).toBe('原始正文')
  })

  it('读取失败显示错误与重试，重试成功后恢复正文', async () => {
    mockedGet.mockRejectedValueOnce(new Error('日记服务不可用'))
    const host = mount()
    await flush()

    expect(host.textContent).toContain('日记服务不可用')
    const retry = Array.from(host.querySelectorAll('button'))
      .find((b) => b.textContent?.trim() === '重试') as HTMLButtonElement
    expect(retry).toBeTruthy()
    retry.click()
    await flush()

    expect((host.querySelector('textarea') as HTMLTextAreaElement).value).toBe('原始正文')
    expect(host.textContent).not.toContain('日记服务不可用')
  })

  it('修改后保存调用 saveDiary', async () => {
    const host = mount()
    await flush()
    const textarea = host.querySelector('textarea') as HTMLTextAreaElement
    textarea.value = '原始正文·改'
    textarea.dispatchEvent(new Event('input', { bubbles: true }))
    await flush()
    const buttons = Array.from(host.querySelectorAll('button'))
    const saveBtn = buttons.find((b) => b.textContent?.includes('保存')) as HTMLButtonElement
    expect(saveBtn.disabled).toBe(false)
    saveBtn.click()
    await flush()
    expect(mockedSave).toHaveBeenCalledTimes(1)
    expect(mockedSave.mock.calls[0][1]).toBe('原始正文·改')
  })

  it('Ctrl+S 保存当前日记并拦下默认保存页面，离开日记页后不再生效', async () => {
    const host = mount()
    await flush()
    const textarea = host.querySelector('textarea') as HTMLTextAreaElement
    textarea.value = '原始正文·快捷键'
    textarea.dispatchEvent(new Event('input', { bubbles: true }))
    await flush()

    const shortcut = new KeyboardEvent('keydown', {
      key: 's', ctrlKey: true, bubbles: true, cancelable: true,
    })
    textarea.dispatchEvent(shortcut)
    await flush()
    expect(shortcut.defaultPrevented).toBe(true)
    expect(mockedSave).toHaveBeenCalledTimes(1)
    expect(mockedSave.mock.calls[0][1]).toBe('原始正文·快捷键')

    // 没有改动时按 Ctrl+S 不重复提交，但仍拦下默认保存页面。
    const idle = new KeyboardEvent('keydown', {
      key: 's', ctrlKey: true, bubbles: true, cancelable: true,
    })
    textarea.dispatchEvent(idle)
    await flush()
    expect(idle.defaultPrevented).toBe(true)
    expect(mockedSave).toHaveBeenCalledTimes(1)

    // 离开日记页后快捷键不再拦截（其他页面按 Ctrl+S 不受影响）。
    for (const app of apps.splice(0)) app.unmount()
    const elsewhere = new KeyboardEvent('keydown', {
      key: 's', ctrlKey: true, bubbles: true, cancelable: true,
    })
    document.dispatchEvent(elsewhere)
    expect(elsewhere.defaultPrevented).toBe(false)
    expect(mockedSave).toHaveBeenCalledTimes(1)
  })

  it('保存响应不含正文时仍保留编辑器草稿并清除未保存状态', async () => {
    const host = mount()
    await flush()
    const day = mockedGet.mock.calls[0][0]
    mockedSave.mockResolvedValueOnce({
      date: day, version: 'v3', updated_at: null,
      ai_status: 'pending_reread', index: { status: 'ready', error: null },
    } as unknown as DiarySaveResult)
    const textarea = host.querySelector('textarea') as HTMLTextAreaElement
    textarea.value = '修改后的正文'
    textarea.dispatchEvent(new Event('input', { bubbles: true }))
    await flush()
    const saveBtn = Array.from(host.querySelectorAll('button'))
      .find((b) => b.textContent?.includes('保存')) as HTMLButtonElement
    saveBtn.click()
    await flush()

    expect((host.querySelector('textarea') as HTMLTextAreaElement).value).toBe('修改后的正文')
    expect(host.querySelector('.foot-saved')?.textContent).toContain('已保存')
    expect(saveBtn.disabled).toBe(true)
  })

  it('文件选择框支持多选，并依次导入全部文件', async () => {
    mockedImport.mockImplementation(async (file) => ({
      date: file.name.slice(0, 10), exists: true, markdown: '导入正文', version: 'v1',
      updated_at: null, ai_status: 'unread',
    }))
    const host = mount()
    await flush()
    const input = host.querySelector('input[type="file"]') as HTMLInputElement
    const first = new File(['一'], '2026-12-01.md')
    const second = new File(['二'], '2026-12-02.md')

    expect(input.multiple).toBe(true)
    selectFiles(host, [first, second])
    await flush()

    expect(mockedImport).toHaveBeenCalledTimes(2)
    expect(mockedImport.mock.calls.map(([file]) => file.name)).toEqual([
      '2026-12-01.md', '2026-12-02.md',
    ])
    expect(host.querySelector('.diary-notice')?.textContent).toContain('已保存 2 个文件')
    expect(host.querySelector('.diary-notice')?.textContent).toContain('后台自动完成')
  })

  it('某个文件导入失败后继续处理其余文件，并显示失败明细', async () => {
    mockedImport
      .mockRejectedValueOnce(new Error('无法确定导入日期'))
      .mockResolvedValueOnce({
        date: '2026-12-02', exists: true, markdown: '导入正文', version: 'v1',
        updated_at: null, ai_status: 'unread',
      })
    const host = mount()
    await flush()

    selectFiles(host, [new File(['一'], '2026-12-01.md'), new File(['二'], '2026-12-02.md')])
    await flush()

    expect(mockedImport).toHaveBeenCalledTimes(2)
    expect(mockedGet).toHaveBeenCalledWith('2026-12-02')
    expect(host.querySelector('[data-testid="error-banner"]')?.textContent)
      .toContain('2026-12-01.md：无法确定导入日期')
    expect(host.querySelector('.diary-notice')?.textContent).toContain('成功 1 个，失败 1 个')
  })

  it('导入期间显示进度，切换页面后继续上传并恢复进度', async () => {
    const resolvers: Array<(value: DiarySaveResult) => void> = []
    mockedImport.mockImplementation(() => new Promise<DiarySaveResult>((resolve) => {
      resolvers.push(resolve)
    }))
    const importedResult = (date: string): DiarySaveResult => ({
      date, exists: true, markdown: '导入正文', version: 'v1',
      updated_at: null, ai_status: 'unread',
    })
    const host = mount()
    await flush()
    selectFiles(host, [
      new File(['一'], '2026-12-01.md'),
      new File(['二'], '2026-12-02.md'),
      new File(['三'], '2026-12-03.md'),
    ])
    await flush()
    expect(host.querySelector('[role="progressbar"]')?.textContent).toContain('0 / 3')

    // 切换页面：卸载视图后导入循环继续，重新挂载恢复同一份进度。
    for (const app of apps.splice(0)) app.unmount()
    document.body.innerHTML = ''
    const host2 = mount()
    await flush()
    expect(host2.querySelector('[role="progressbar"]')?.textContent).toContain('0 / 3')

    resolvers[0](importedResult('2026-12-01'))
    await flush()
    expect(host2.querySelector('[role="progressbar"]')?.textContent).toContain('1 / 3')

    resolvers[1](importedResult('2026-12-02'))
    await flush()
    resolvers[2](importedResult('2026-12-03'))
    await flush()
    expect(host2.querySelector('[role="progressbar"]')).toBeNull()
    expect(host2.querySelector('.diary-notice')?.textContent).toContain('已保存 3 个文件')
    expect(mockedGet).toHaveBeenCalledWith('2026-12-03')
  })

  it('重复导入相同内容时计入跳过并提示', async () => {
    mockedImport.mockImplementation(async (file) => ({
      date: file.name.slice(0, 10), exists: true, markdown: '导入正文', version: 'v1',
      updated_at: null, ai_status: 'read', changed: false,
    }))
    const host = mount()
    await flush()
    selectFiles(host, [new File(['一'], '2026-12-01.md'), new File(['二'], '2026-12-02.md')])
    await flush()
    expect(mockedImport).toHaveBeenCalledTimes(2)
    expect(host.querySelector('.diary-notice')?.textContent)
      .toContain('跳过 2 个（内容未变化）')
  })

  it('年月选择器可直接跳转到远期月份', async () => {
    const host = mount()
    await flush()
    mockedCalendar.mockClear()
    const picker = host.querySelector('input[type="month"]') as HTMLInputElement
    expect(picker).toBeTruthy()
    picker.value = '2021-05'
    picker.dispatchEvent(new Event('input'))
    await flush()
    expect(mockedCalendar).toHaveBeenCalledWith('2021-05-01', '2021-05-31')
  })

  it('点击今天回到当前月份并打开当天日记', async () => {
    const host = mount()
    await flush()
    const now = new Date()
    const pad = (n: number) => String(n).padStart(2, '0')
    const today = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`
    mockedGet.mockClear()
    const button = Array.from(host.querySelectorAll('button'))
      .find((item) => item.textContent?.trim() === '今天') as HTMLButtonElement
    button.click()
    await flush()
    expect(mockedGet).toHaveBeenCalledWith(today)
  })

  it('服务短暂不可用（502）时自动重试并成功', async () => {
    vi.useFakeTimers()
    try {
      mockedImport
        .mockRejectedValueOnce(new DiaryImportError('导入失败（HTTP 502）', 502))
        .mockResolvedValueOnce({
          date: '2026-12-01', exists: true, markdown: '导入正文', version: 'v1',
          updated_at: null, ai_status: 'unread',
        })
      const host = mount()
      await flush()
      selectFiles(host, [new File(['一'], '2026-12-01.md')])
      await flush()
      await vi.runAllTimersAsync()
      await flush()
      expect(mockedImport).toHaveBeenCalledTimes(2)
      expect(host.querySelector('.diary-notice')?.textContent).toContain('已保存 2026-12-01')
    } finally {
      vi.useRealTimers()
    }
  })

  it('重试耗尽后保留失败项并可手动重试', async () => {
    vi.useFakeTimers()
    try {
      mockedImport.mockRejectedValue(new DiaryImportError('导入失败（HTTP 502）', 502))
      const host = mount()
      await flush()
      selectFiles(host, [new File(['一'], '2026-12-01.md')])
      await flush()
      await vi.runAllTimersAsync()
      await flush()
      expect(mockedImport).toHaveBeenCalledTimes(6)
      const retryBtn = Array.from(host.querySelectorAll('button'))
        .find((item) => item.textContent?.includes('重试失败项')) as HTMLButtonElement
      expect(retryBtn).toBeTruthy()

      mockedImport.mockResolvedValue({
        date: '2026-12-01', exists: true, markdown: '导入正文', version: 'v1',
        updated_at: null, ai_status: 'unread',
      })
      retryBtn.click()
      await vi.runAllTimersAsync()
      await flush()
      expect(host.querySelector('.diary-notice')?.textContent).toContain('已保存 2026-12-01')
      expect(host.querySelector('.diary-notice')?.textContent).not.toContain('重试失败项')
    } finally {
      vi.useRealTimers()
    }
  })
})
