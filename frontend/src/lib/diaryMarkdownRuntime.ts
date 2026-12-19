/**
 * 日记 Markdown 编辑器运行时（按需加载）。
 *
 * 只启用 CommonMark/GFM、历史、剪贴板、缩进和监听插件；不启用代码高亮、
 * 公式、AI、图片上传或块级菜单。原文始终通过 getMarkdown/setMarkdown 以
 * Markdown 形式交换，ProseMirror 负责即时渲染与安全的 DOM 解析。
 *
 * GFM 预置只带任务列表的 schema 与命令，勾选框需要单独注册
 * taskCheckboxPlugin，否则 `- [ ]` 会退化成普通列表项。
 */
import {
  defaultValueCtx,
  Editor,
  editorViewCtx,
  preserveSourceCtx,
  rootCtx,
} from '@milkdown/kit/core'
import { clipboard } from '@milkdown/kit/plugin/clipboard'
import { history } from '@milkdown/kit/plugin/history'
import { indent, indentConfig, type IndentConfigOptions } from '@milkdown/kit/plugin/indent'
import { listener, listenerConfigCtx, listenerCtx } from '@milkdown/kit/plugin/listener'
import { trailing } from '@milkdown/kit/plugin/trailing'
import { commonmark } from '@milkdown/kit/preset/commonmark'
import { gfm, taskCheckboxPlugin } from '@milkdown/kit/preset/gfm'
import { getMarkdown, setMarkdown as applyMarkdown } from '@milkdown/kit/utils'

/** Tab 与 Markdown 的 4 空格缩进保持一致；列表内 Tab 仍由列表快捷键嵌套。 */
const INDENT_WIDTH = 4

const EXTERNAL_UPDATE_ORIGIN = 'diary-markdown-external'

export interface DiaryMarkdownEditorHandle {
  getMarkdown: () => string
  setMarkdown: (markdown: string) => void
  destroy: () => Promise<unknown>
}

export async function createDiaryMarkdownEditor(
  host: HTMLElement,
  initialMarkdown: string,
  onChange: (markdown: string, external: boolean) => void,
): Promise<DiaryMarkdownEditorHandle> {
  const editor = await Editor.make()
    .config((ctx) => {
      ctx.set(rootCtx, host)
      ctx.set(defaultValueCtx, initialMarkdown)
      // 未修改的块尽量沿用原始 Markdown，避免一次小改动导致全文格式规范化。
      ctx.set(preserveSourceCtx, true)
      ctx.set(listenerConfigCtx, { debounce: 0 })
      ctx.set<IndentConfigOptions, 'indentConfig'>(indentConfig.key, {
        type: 'space',
        size: INDENT_WIDTH,
      })
    })
    .use(commonmark)
    .use(gfm)
    .use(taskCheckboxPlugin)
    .use(history)
    .use(clipboard)
    .use(indent)
    .use(trailing)
    .use(listener)
    .create()

  editor.action((ctx) => {
    const view = ctx.get(editorViewCtx)
    view.dom.setAttribute('aria-label', '日记正文（即时 Markdown 编辑）')
    view.dom.setAttribute('spellcheck', 'false')
    ctx.get(listenerCtx).markdownUpdated((_ctx, markdown, _prev, info) => {
      onChange(markdown, info.origins.includes(EXTERNAL_UPDATE_ORIGIN))
    })
  })

  return {
    getMarkdown: () => editor.action(getMarkdown()),
    setMarkdown: (markdown) => {
      editor.action(applyMarkdown(markdown, { origin: EXTERNAL_UPDATE_ORIGIN }))
    },
    destroy: () => editor.destroy(),
  }
}
