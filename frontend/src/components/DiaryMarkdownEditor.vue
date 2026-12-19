<script setup lang="ts">
/**
 * DiaryMarkdownEditor —— 日记专用的即时渲染 Markdown 编辑器。
 *
 * 编辑区直接呈现标题、列表、引用等格式，没有源码/预览切换；v-model 始终
 * 保存 Markdown 原文。父组件回传相同正文时不重置编辑器，只有切换日期或
 * 保存回填等外部变化才调用 setMarkdown。重型编辑器按需动态加载；加载失败
 * 时降级为普通 textarea，保证日记仍可查看和编辑。
 */
import '@milkdown/kit/prose/view/style/prosemirror.css'
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { DiaryMarkdownEditorHandle } from '../lib/diaryMarkdownRuntime'

const props = defineProps<{ modelValue: string }>()
const emit = defineEmits<{ 'update:modelValue': [value: string] }>()

const host = ref<HTMLDivElement | null>(null)
const ready = ref(false)
const failed = ref(false)
let editor: DiaryMarkdownEditorHandle | null = null
let disposed = false
let creating = false

async function mountEditor(): Promise<void> {
  if (!host.value || creating || disposed) return
  creating = true
  try {
    const { createDiaryMarkdownEditor } = await import('../lib/diaryMarkdownRuntime')
    if (!host.value || disposed) return
    const instance = await createDiaryMarkdownEditor(
      host.value,
      props.modelValue,
      (markdown, external) => {
        // 切换日期/保存回填属于程序更新，不能让页面误显示“有未保存修改”。
        if (!external && markdown !== props.modelValue) emit('update:modelValue', markdown)
      },
    )
    if (disposed) {
      await instance.destroy()
      return
    }
    editor = instance
    ready.value = true
    // 创建期间父组件若已切换日期，以最新值为准。
    if (props.modelValue !== instance.getMarkdown()) instance.setMarkdown(props.modelValue)
  } catch (error) {
    console.warn('日记即时编辑器加载失败，已降级为纯文本编辑', error)
    failed.value = true
    ready.value = false
  } finally {
    creating = false
  }
}

watch(() => props.modelValue, (next) => {
  if (!editor || !ready.value) return
  let current = ''
  try { current = editor.getMarkdown() } catch { return }
  if (next !== current) editor.setMarkdown(next)
})

onMounted(() => { void mountEditor() })

onBeforeUnmount(() => {
  disposed = true
  const instance = editor
  editor = null
  ready.value = false
  if (instance) void instance.destroy().catch(() => { /* 组件已卸载 */ })
})

function onFallbackInput(event: Event): void {
  emit('update:modelValue', (event.target as HTMLTextAreaElement).value)
}
</script>

<template>
  <div class="markdown-editor-shell">
    <div
      ref="host"
      v-show="!failed"
      class="milkdown-host"
      :class="{ 'is-ready': ready }"
      data-testid="diary-markdown-editor"
    ></div>
    <textarea
      v-if="failed"
      class="fallback-textarea"
      :value="modelValue"
      aria-label="日记正文（纯文本编辑）"
      spellcheck="false"
      @input="onFallbackInput"
    ></textarea>
    <div v-if="failed" class="fallback-note">
      即时渲染编辑器加载失败，当前为纯 Markdown 编辑；保存与日记数据不受影响。
    </div>
  </div>
</template>

<style scoped>
.markdown-editor-shell {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.milkdown-host {
  flex: 1;
  min-height: clamp(20rem, 46vh, 36rem);
  overflow: auto;
  background: var(--bg-1);
  border: 1px solid var(--border);
  border-radius: 0.5rem;
  color: var(--text-body);
  font-size: 0.92rem;
  line-height: 1.75;
}
.milkdown-host:not(.is-ready) {
  visibility: hidden;
}
.milkdown-host :deep(.milkdown) {
  min-height: 100%;
}
.milkdown-host :deep(.ProseMirror) {
  min-height: clamp(20rem, 46vh, 36rem);
  padding: 0.9rem 1.1rem;
  outline: none;
}
/* 只作用于日记编辑区：Tailwind 预检会清空标题字号/字重与列表符号，
   这里按 Markdown 语义补回，避免影响其他页面。 */
.milkdown-host :deep(.ProseMirror h1),
.milkdown-host :deep(.ProseMirror h2),
.milkdown-host :deep(.ProseMirror h3),
.milkdown-host :deep(.ProseMirror h4),
.milkdown-host :deep(.ProseMirror h5),
.milkdown-host :deep(.ProseMirror h6) {
  color: var(--text-hi);
  font-weight: 650;
  line-height: 1.35;
  margin: 1.05em 0 0.5em;
}
.milkdown-host :deep(.ProseMirror h1) { font-size: 1.45rem; }
.milkdown-host :deep(.ProseMirror h2) { font-size: 1.22rem; }
.milkdown-host :deep(.ProseMirror h3) { font-size: 1.06rem; }
.milkdown-host :deep(.ProseMirror h4) { font-size: 0.98rem; font-weight: 600; }
.milkdown-host :deep(.ProseMirror h5) { font-size: 0.92rem; font-weight: 600; }
.milkdown-host :deep(.ProseMirror h6) {
  font-size: 0.88rem;
  font-weight: 600;
  color: var(--text);
}
.milkdown-host :deep(.ProseMirror p) { margin: 0.55em 0; }
.milkdown-host :deep(.ProseMirror strong) { font-weight: 650; }
.milkdown-host :deep(.ProseMirror del) { color: var(--text-dim); }
.milkdown-host :deep(.ProseMirror a) { color: var(--accent); text-decoration: underline; }
.milkdown-host :deep(.ProseMirror ul),
.milkdown-host :deep(.ProseMirror ol) {
  margin: 0.55em 0;
  padding-left: 1.55em;
}
.milkdown-host :deep(.ProseMirror ul) { list-style: disc outside; }
.milkdown-host :deep(.ProseMirror ol) { list-style: decimal outside; }
.milkdown-host :deep(.ProseMirror ul ul) { list-style-type: circle; }
.milkdown-host :deep(.ProseMirror ul ul ul) { list-style-type: square; }
.milkdown-host :deep(.ProseMirror li) { margin: 0.16em 0; }
.milkdown-host :deep(.ProseMirror li::marker) { color: var(--accent-dim); }
.milkdown-host :deep(.ProseMirror li > p) { margin: 0.1em 0; }
.milkdown-host :deep(.ProseMirror li > ul),
.milkdown-host :deep(.ProseMirror li > ol) { margin: 0.15em 0; }
/* 任务列表：GFM 预置只给 schema，勾选框由 taskCheckboxPlugin 以行内控件插入。 */
.milkdown-host :deep(.ProseMirror li[data-item-type="task"]) {
  position: relative;
  list-style: none;
  padding-left: 1.5em;
}
.milkdown-host :deep(.ProseMirror li[data-item-type="task"] > input.milkdown-task-checkbox) {
  position: absolute;
  left: 0;
  top: 0.42em;
  width: 0.95em;
  height: 0.95em;
  margin: 0;
  accent-color: var(--accent);
  cursor: pointer;
}
.milkdown-host :deep(.ProseMirror li[data-item-type="task"][data-checked="true"] > p) {
  color: var(--text-dim);
}
.milkdown-host :deep(.ProseMirror blockquote) {
  border-left: 3px solid var(--accent-dim);
  padding-left: 0.8rem;
  color: var(--text-dim);
  margin: 0.7em 0;
}
.milkdown-host :deep(.ProseMirror blockquote p) { margin: 0.25em 0; }
.milkdown-host :deep(.ProseMirror hr) {
  border: none;
  border-top: 1px solid var(--border);
  margin: 1.1em 0;
}
.milkdown-host :deep(.ProseMirror img) {
  max-width: 100%;
  height: auto;
  border-radius: 0.4rem;
}
.milkdown-host :deep(.ProseMirror code) {
  background: var(--bg-3);
  border-radius: 0.25rem;
  padding: 0.1rem 0.3rem;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.86em;
}
.milkdown-host :deep(.ProseMirror pre) {
  background: var(--bg-3);
  border-radius: 0.5rem;
  padding: 0.7rem;
  overflow: auto;
}
.milkdown-host :deep(.ProseMirror pre code) { background: transparent; padding: 0; }
.milkdown-host :deep(.ProseMirror table) {
  border-collapse: collapse;
  width: 100%;
  margin: 0.8em 0;
}
.milkdown-host :deep(.ProseMirror th),
.milkdown-host :deep(.ProseMirror td) {
  border: 1px solid var(--border);
  padding: 0.4rem 0.55rem;
  text-align: left;
}
.fallback-textarea {
  flex: 1;
  min-height: clamp(20rem, 46vh, 36rem);
  width: 100%;
  resize: vertical;
  background: var(--bg-1);
  border: 1px solid var(--border);
  border-radius: 0.5rem;
  padding: 0.8rem;
  color: var(--text-body);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 0.9rem;
  line-height: 1.6;
}
.fallback-note {
  margin-top: 0.35rem;
  color: var(--warn, #e0a458);
  font-size: 0.75rem;
}
</style>
