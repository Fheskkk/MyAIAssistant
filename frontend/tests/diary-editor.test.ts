import { beforeEach, describe, expect, it, vi } from 'vitest'
import { createApp, defineComponent, h, nextTick, ref } from 'vue'

const mocks = vi.hoisted(() => {
  let markdownListener: ((markdown: string) => void) | null = null
  const instances: Array<{ current: string }> = []
  const destroy = vi.fn(async () => {})
  const getMarkdown = vi.fn(function (this: { current: string }) { return this.current })
  const setMarkdown = vi.fn(function (this: { current: string }, markdown: string) {
    this.current = markdown
  })
  let changeHandler: ((markdown: string, external: boolean) => void) | null = null
  const create = vi.fn(async (
    _host: HTMLElement,
    initial: string,
    onChange: (markdown: string, external: boolean) => void,
  ) => {
    const instance = { current: initial }
    instances.push(instance)
    changeHandler = onChange
    markdownListener = (markdown) => {
      instance.current = markdown
      onChange(markdown, false)
    }
    return {
      getMarkdown: () => getMarkdown.call(instance),
      setMarkdown: (markdown: string) => setMarkdown.call(instance, markdown),
      destroy,
    }
  })
  return {
    create, getMarkdown, setMarkdown, instances,
    emitMarkdown: (markdown: string) => markdownListener?.(markdown),
    emitExternal: (markdown: string) => changeHandler?.(markdown, true),
    resetListener: () => { markdownListener = null; changeHandler = null },
  }
})

vi.mock('../src/lib/diaryMarkdownRuntime', () => ({
  createDiaryMarkdownEditor: mocks.create,
}))

import DiaryMarkdownEditor from '../src/components/DiaryMarkdownEditor.vue'

const apps: Array<ReturnType<typeof createApp>> = []

async function mount(initial = '# 原正文') {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const value = ref(initial)
  const Root = defineComponent({
    setup() {
      return () => h(DiaryMarkdownEditor, {
        modelValue: value.value,
        'onUpdate:modelValue': (next: string) => { value.value = next },
      })
    },
  })
  const app = createApp(Root)
  app.mount(host)
  apps.push(app)
  for (let i = 0; i < 12; i += 1) await Promise.resolve()
  await nextTick()
  return { host, value }
}

beforeEach(async () => {
  for (const app of apps.splice(0)) app.unmount()
  await Promise.resolve()
  vi.clearAllMocks()
  mocks.resetListener()
  mocks.instances.length = 0
  document.body.innerHTML = ''
})

describe('DiaryMarkdownEditor', () => {
  it('创建即时编辑器并把输入同步为 Markdown 草稿', async () => {
    const { host, value } = await mount()
    expect(mocks.create).toHaveBeenCalledTimes(1)
    expect(host.querySelector('.milkdown-host.is-ready')).toBeTruthy()

    mocks.emitMarkdown('# 新输入')
    await nextTick()
    expect(value.value).toBe('# 新输入')
    // 草稿经 v-model 回流时，不应重置编辑器内容或撤销光标。
    expect(mocks.setMarkdown).not.toHaveBeenCalled()
  })

  it('外部切换日期或保存回填时更新编辑器', async () => {
    const { value } = await mount('第一篇')
    value.value = '第二篇'
    await nextTick()
    expect(mocks.setMarkdown).toHaveBeenCalledWith('第二篇')
  })

  it('程序化回填不向父组件回写草稿', async () => {
    const { value } = await mount('第一篇')
    mocks.emitExternal('第一篇·序列化差异')
    await nextTick()
    expect(value.value).toBe('第一篇')
  })

  it('运行时加载失败时降级为可编辑文本框', async () => {
    mocks.create.mockRejectedValueOnce(new Error('chunk load failed'))
    const { host, value } = await mount('保留正文')
    const textarea = host.querySelector('textarea.fallback-textarea') as HTMLTextAreaElement
    expect(textarea).toBeTruthy()
    expect(textarea.value).toBe('保留正文')
    textarea.value = '降级后的修改'
    textarea.dispatchEvent(new Event('input', { bubbles: true }))
    await nextTick()
    expect(value.value).toBe('降级后的修改')
  })
})
