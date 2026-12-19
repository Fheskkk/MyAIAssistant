import { afterEach, describe, expect, it } from 'vitest'
import {
  createDiaryMarkdownEditor,
  type DiaryMarkdownEditorHandle,
} from '../src/lib/diaryMarkdownRuntime'

let editors: DiaryMarkdownEditorHandle[] = []
let host: HTMLDivElement | null = null

afterEach(async () => {
  for (const editor of editors) await editor.destroy()
  editors = []
  host?.remove()
  host = null
})

async function mount(
  markdown: string,
  onChange: (markdown: string, external: boolean) => void = () => {},
) {
  host = document.createElement('div')
  document.body.appendChild(host)
  const editor = await createDiaryMarkdownEditor(host, markdown, onChange)
  editors.push(editor)
  return {
    editor,
    host,
    view: host.querySelector('.ProseMirror') as HTMLElement,
  }
}

const SAMPLE = [
  '# 一级标题',
  '## 二级标题',
  '### 三级标题',
  '#### 四级标题',
  '##### 五级标题',
  '###### 六级标题',
  '',
  '**粗体** *斜体* ~~删除线~~ `行内代码`',
  '',
  '- 客厅',
  '  - 茶几',
  '    - 遥控器',
  '- 卧室',
  '',
  '1. 第一项',
  '2. 第二项',
  '   1. 嵌套一',
  '   2. 嵌套二',
  '',
  '- [ ] 未完成',
  '- [x] 已完成',
  '',
  '> 引用一句',
  '',
  '```js',
  'const a = 1',
  '```',
  '',
  '| 名称 | 数量 |',
  '| --- | --- |',
  '| 苹果 | 2 |',
  '',
  '[链接](https://example.com) ![示例图片](data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==)',
  '',
  '---',
  '',
  '转义：\\*不是斜体\\*',
  '',
  '硬换行第一行  ',
  '硬换行第二行',
].join('\n')

describe('日记 Markdown 运行时', () => {
  it('读取和回填 Markdown，并清理危险链接协议', async () => {
    const changes: Array<{ markdown: string; external: boolean }> = []
    const { editor, host: container } = await mount(
      '# 标题\n\n- 第一项\n- 第二项',
      (markdown, external) => { changes.push({ markdown, external }) },
    )

    expect(editor.getMarkdown()).toContain('# 标题')
    expect(container.querySelector('h1')?.textContent).toBe('标题')
    expect(container.querySelectorAll('li').length).toBe(2)
    expect(container.querySelector('.ProseMirror')?.getAttribute('aria-label')).toContain('日记正文')

    editor.setMarkdown('[危险链接](javascript:alert(1))\n\n<img src=x onerror=alert(1)>')
    const link = container.querySelector('a')
    expect(link?.getAttribute('href') ?? '').not.toMatch(/^\s*javascript:/i)
    expect(container.querySelector('img[onerror], script')).toBeNull()
    expect(changes.some((change) => change.external)).toBe(true)
  })

  it('渲染 h1–h6 与行内格式', async () => {
    const { view } = await mount(SAMPLE)
    for (let level = 1; level <= 6; level += 1) {
      const heading = view.querySelector(`h${level}`)
      expect(heading?.textContent).toBe(`${['一', '二', '三', '四', '五', '六'][level - 1]}级标题`)
    }
    expect(view.querySelector('strong')?.textContent).toBe('粗体')
    expect(view.querySelector('em')?.textContent).toBe('斜体')
    expect(view.querySelector('del')?.textContent).toBe('删除线')
    expect(view.querySelector('p code')?.textContent).toBe('行内代码')
    expect(view.querySelector('blockquote')?.textContent).toContain('引用一句')
    expect(view.querySelector('pre code')?.textContent).toContain('const a = 1')
    expect(view.querySelectorAll('table th')).toHaveLength(2)
    expect(view.querySelectorAll('table td')).toHaveLength(2)
    expect(view.querySelector('a')?.getAttribute('href')).toBe('https://example.com')
    expect(view.querySelector('img')?.getAttribute('src')).toBe(
      'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==',
    )
    expect(view.querySelector('hr')).toBeTruthy()
    expect(view.querySelectorAll('br').length).toBeGreaterThanOrEqual(1)
    const text = view.textContent ?? ''
    expect(text).toContain('*不是斜体*')
  })

  it('保留无序/有序列表的层级结构并原样存回', async () => {
    const { view, editor } = await mount(SAMPLE)
    const bulletRoot = view.querySelector('ul')
    expect(bulletRoot).toBeTruthy()
    expect(bulletRoot?.querySelector('li > ul > li > ul > li')?.textContent).toContain('遥控器')
    expect(view.querySelectorAll('ol li').length).toBe(4)
    expect(view.querySelector('ol li ol li')?.textContent).toContain('嵌套一')

    const markdown = editor.getMarkdown()
    expect(markdown).toContain('- 客厅')
    expect(markdown).toContain('  - 茶几')
    expect(markdown).toContain('1. 第一项')
    expect(markdown).toContain('- [ ] 未完成')
    expect(markdown).toContain('- [x] 已完成')
  })

  it('任务列表渲染可勾选复选框并回写正确语法', async () => {
    const { view, editor } = await mount('- [ ] 未完成\n- [x] 已完成\n')
    const boxes = Array.from(
      view.querySelectorAll<HTMLInputElement>('input.milkdown-task-checkbox'),
    )
    expect(boxes).toHaveLength(2)
    expect(boxes[0].checked).toBe(false)
    expect(boxes[1].checked).toBe(true)

    boxes[0].click()
    expect(boxes[0].checked).toBe(true)
    const markdown = editor.getMarkdown()
    expect(markdown).toContain('- [x] 未完成')
    expect(markdown).toContain('- [x] 已完成')
  })
})
