import { afterEach, describe, expect, it } from 'vitest'
import {
  createDiaryMarkdownEditor,
  type DiaryMarkdownEditorHandle,
} from '../src/lib/diaryMarkdownRuntime'

let editor: DiaryMarkdownEditorHandle | null = null
let host: HTMLDivElement | null = null

afterEach(async () => {
  await editor?.destroy()
  editor = null
  host?.remove()
  host = null
})

describe('日记 Markdown 运行时', () => {
  it('读取和回填 Markdown，并清理危险链接协议', async () => {
    host = document.createElement('div')
    document.body.appendChild(host)
    const changes: Array<{ markdown: string; external: boolean }> = []
    editor = await createDiaryMarkdownEditor(host, '# 标题\n\n- 第一项\n- 第二项', (markdown, external) => {
      changes.push({ markdown, external })
    })

    expect(editor.getMarkdown()).toContain('# 标题')
    expect(host.querySelector('h1')?.textContent).toBe('标题')
    expect(host.querySelectorAll('li').length).toBe(2)
    expect(host.querySelector('.ProseMirror')?.getAttribute('aria-label')).toContain('日记正文')

    editor.setMarkdown('[危险链接](javascript:alert(1))\n\n<img src=x onerror=alert(1)>')
    const link = host.querySelector('a')
    expect(link?.getAttribute('href') ?? '').not.toMatch(/^\s*javascript:/i)
    expect(host.querySelector('img[onerror], script')).toBeNull()
    expect(changes.some((change) => change.external)).toBe(true)
  })
})
