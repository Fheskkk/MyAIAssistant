/**
 * 临时诊断页（核查完成后删除）：用生产组件 + 生产运行时真实渲染日记 Markdown。
 * 不修改任何产品代码。
 */
import '../../src/style.css'
import { createApp, defineComponent, h, onMounted, ref } from 'vue'
import {
  defaultValueCtx,
  Editor,
  editorViewCtx,
  preserveSourceCtx,
  rootCtx,
} from '@milkdown/kit/core'
import { clipboard } from '@milkdown/kit/plugin/clipboard'
import { history } from '@milkdown/kit/plugin/history'
import { indent } from '@milkdown/kit/plugin/indent'
import { listener } from '@milkdown/kit/plugin/listener'
import { trailing } from '@milkdown/kit/plugin/trailing'
import { commonmark } from '@milkdown/kit/preset/commonmark'
import { gfm, taskCheckboxPlugin } from '@milkdown/kit/preset/gfm'
import DiaryMarkdownEditor from '../../src/components/DiaryMarkdownEditor.vue'

interface Case {
  id: string
  title: string
  markdown: string
}

const CASES: Case[] = [
  {
    id: 'task',
    title: '1 任务列表（用户反馈：- [ ] / - [x]）',
    markdown: '- [ ] 买牛奶\n- [x] 已寄出快递\n- 普通项目',
  },
  {
    id: 'lists',
    title: '2 无序 / 有序列表（- * + 与 1. 2.）',
    markdown: '- 苹果\n* 香蕉\n+ 橙子\n\n1. 第一\n2. 第二\n\n3. 从三开始\n4. 第四',
  },
  {
    id: 'nest-space',
    title: '3a 嵌套列表（空格缩进 2/4）',
    markdown: '- 一级\n  - 两空格二级\n    - 四空格三级',
  },
  {
    id: 'nest-tab',
    title: '3b 嵌套列表（制表符缩进）',
    markdown: '- 一级\n\t- 制表符二级\n\t\t- 制表符三级',
  },
  {
    id: 'table',
    title: '4 表格（含对齐）',
    markdown: '| 名称 | 数量 | 备注 |\n| :--- | ---: | :---: |\n| 苹果 | 3 | 红 |\n| 梨 | 12 | 黄 |',
  },
  {
    id: 'code',
    title: '5 代码块 / 行内代码 / 引用',
    markdown: '行内 `const a = 1` 结束\n\n```ts\nfunction f() {\n\treturn 1\n}\n```\n\n> 引用第一行\n> 引用第二行',
  },
  {
    id: 'deco',
    title: '6 标题 / 链接 / 图片 / 分隔线 / 删除线',
    markdown: '# 一级标题\n## 二级标题\n### 三级标题\n\n[链接](https://example.com) ![图片](https://example.com/a.png)\n\n---\n\n~~删除线~~ **加粗** *斜体*',
  },
  {
    id: 'escape',
    title: '7 转义 / 软换行 / 硬换行',
    markdown: '转义：\\*不是斜体\\* \\# 不是标题\n\n软换行第一行\n软换行第二行\n\n硬换行第一行  \n硬换行第二行\n\n硬换行反斜杠\\\n第二行',
  },
]

const App = defineComponent({
  setup() {
    const typing = ref('')
    const fixHost = ref<HTMLDivElement | null>(null)

    onMounted(async () => {
      // 统计每个用例真实 DOM
      for (const item of CASES) {
        const root = document.querySelector(`[data-case="${item.id}"]`)
        if (!root) continue
        const out = root.querySelector('.out')
        const li = root.querySelectorAll('li').length
        const taskLi = root.querySelectorAll('li[data-item-type="task"]').length
        const boxes = root.querySelectorAll('input[type="checkbox"]').length
        const tables = root.querySelectorAll('table').length
        const pres = root.querySelectorAll('pre').length
        if (out) out.textContent = `li=${li} taskLi=${taskLi} checkbox=${boxes} table=${tables} pre=${pres}`
      }
      // 修复验证：同一运行时装上 taskCheckboxPlugin
      if (fixHost.value) {
        const editor = await Editor.make()
          .config((ctx) => {
            ctx.set(rootCtx, fixHost.value as HTMLElement)
            ctx.set(defaultValueCtx, '- [ ] 买牛奶\n- [x] 已寄出快递\n- 普通项目')
            ctx.set(preserveSourceCtx, true)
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
        const view = editor.ctx.get(editorViewCtx)
        view.dom.setAttribute('aria-label', '修复验证')
      }
    })

    const cases = CASES.map((item) => h('section', { class: 'case', 'data-case': item.id }, [
      h('h3', item.title),
      h('pre', { class: 'src' }, item.markdown),
      h(DiaryMarkdownEditor as never, { modelValue: item.markdown }),
      h('div', { class: 'out' }, '统计中…'),
    ]))

    return () => h('div', [
      h('h2', 'A. 生产组件 DiaryMarkdownEditor 的真实渲染'),
      ...cases,
      h('section', { class: 'case', 'data-case': 'typing' }, [
        h('h3', 'B. 空白编辑器：模拟键盘输入'),
        h('p', { class: 'note' }, 'CDP 会在这里逐字输入：- [ ] 买牛奶 / - 普通 / Tab 嵌套'),
        h(DiaryMarkdownEditor as never, {
          modelValue: typing.value,
          'onUpdate:modelValue': (v: string) => { typing.value = v },
        }),
        h('div', { class: 'out' }, () => `当前 Markdown 原文：\n${typing.value}`),
      ]),
      h('section', { class: 'case' }, [
        h('h3', 'C. 修复验证：gfm + taskCheckboxPlugin（仅探针）'),
        h('p', { class: 'note' }, '若复选框出现，说明缺少插件注册就是被吞的原因'),
        h('div', { class: 'editor-box', ref: fixHost }),
      ]),
    ])
  },
})

createApp(App).mount('#app')

// CDP 辅助
;(window as unknown as Record<string, unknown>).__probe = {
  focusTyping: () => {
    const root = document.querySelector('[data-case="typing"] .ProseMirror') as HTMLElement | null
    if (!root) return false
    root.focus()
    const sel = window.getSelection()
    const target = root.querySelector('p') ?? root
    const range = document.createRange()
    range.selectNodeContents(target)
    range.collapse(false)
    sel?.removeAllRanges()
    sel?.addRange(range)
    return true
  },
  typingDom: () => document.querySelector('[data-case="typing"] .ProseMirror')?.innerHTML ?? '',
  typingMd: () => {
    const out = document.querySelector('[data-case="typing"] .out')
    return out?.textContent ?? ''
  },
  caseHtml: (id: string) => document.querySelector(`[data-case="${id}"] .ProseMirror`)?.innerHTML ?? '',
  fixHtml: () => document.querySelector('.editor-box .ProseMirror')?.innerHTML ?? '',
  focusFix: () => {
    const root = document.querySelector('.editor-box .ProseMirror') as HTMLElement | null
    if (!root) return false
    root.focus()
    return true
  },
}
