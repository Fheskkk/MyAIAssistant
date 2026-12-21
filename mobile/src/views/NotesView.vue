<script setup lang="ts">
/**
 * 安卓「我的 → <助手名> 的笔记」覆盖层（严格只读）。
 *
 * 形状：列表态（按目录分组的文件树）↔ 预览态（Markdown 只读渲染）两态切换，
 * 返回键先回列表、再关覆盖层。底部四页签不变，由 App.vue 的 `tabbarVisible`
 * 在覆盖层打开时隐藏。
 *
 * 只读约束：没有输入框、没有新建/编辑/删除/恢复/上传入口，也没有长按菜单；
 * 唯一「写」类风险是复制正文，正文允许选中复制（不算修改）。
 *
 * 状态口径：
 * - 空文档区是正常状态（服务端 200 空树）→「还空着」，不是错误；
 * - 加载失败给「暂时打不开 + detail + 重试」，并保留上一次成功读到的目录；
 * - 单篇 404 →「这篇笔记已经不存在了 + 刷新目录」，同时自动重拉目录；
 * - 切文件用代次计数丢弃过期响应，先到的旧响应不会覆盖新内容。
 *
 * 标题只来自 `brand.ai_name`（`notesTitle`），为空时整串退回「助手笔记」。
 */
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import { App as CapacitorApp } from '@capacitor/app'
import type { PluginListenerHandle } from '@capacitor/core'

import {
  fetchNote,
  fetchNotesTree,
  notesFailure,
  notesFailureDetail,
  type NotesNote,
  type NotesTree,
} from '../api/notes'
import {
  countNotesFiles,
  groupNotesByDir,
  sumNotesBytes,
  type NoteGroup,
  type NoteTreeFile,
} from '../core/notesTree'
import { notesTitle } from '../core/notesTitle'
import { renderNotesMarkdown } from '../core/notesMarkdown'
import { brand } from '../stores/brand'

const emit = defineEmits<{ (event: 'close'): void }>()

/** 只渲染前 2000 行：服务端 256 KiB 上限下正常不触发，防旧服务端返回超大正文。 */
const MAX_RENDER_LINES = 2000
/** 目录条目过多时给一句提示（服务端 truncated 防御位）。 */
const TREE_TRUNCATED_HINT = '目录条目过多，只显示服务端返回的前部分。'

const title = computed(() => notesTitle(brand.ai_name))
const emptyTitle = computed(() => `「${title.value}」还空着`)
const errorTitle = computed(() => `「${title.value}」暂时打不开`)

const tree = ref<NotesTree | null>(null)
const groups = ref<NoteGroup[]>([])
const treeLoading = ref(true)
const treeError = ref('')

const mode = ref<'list' | 'preview'>('list')
const current = ref<NoteTreeFile | null>(null)

const note = ref<NotesNote | null>(null)
const noteLoading = ref(false)
const noteError = ref('')
const noteMissing = ref(false)

const listRef = ref<HTMLElement | null>(null)
const previewRef = ref<HTMLElement | null>(null)
/** 列表滚动位置：进预览前记住，回列表后还原（不丢阅读位置）。 */
let listScrollTop = 0
let treeGeneration = 0
let noteGeneration = 0
let backHandle: PluginListenerHandle | null = null

const headerTitle = computed(() => (
  mode.value === 'preview' ? (current.value?.name ?? '') : title.value
))

const breadcrumb = computed(() => (
  (current.value?.path ?? '').split('/').filter(Boolean).join(' / ')
))

const totalFiles = computed(() => {
  const server = tree.value?.counts.files ?? 0
  return server > 0 ? server : countNotesFiles(groups.value)
})

const totalBytes = computed(() => {
  const server = tree.value?.counts.bytes ?? 0
  return server > 0 ? server : sumNotesBytes(groups.value)
})

const footerText = computed(() => `共 ${totalFiles.value} 篇 · ${formatBytes(totalBytes.value)}`)

const truncatedTree = computed(() => tree.value?.truncated === true)

const noteLines = computed(() => {
  const content = (note.value?.content ?? '').replace(/\n+$/, '')
  return content ? content.split('\n').length : 0
})

const noteTruncated = computed(() => (
  note.value?.truncated === true || noteLines.value > MAX_RENDER_LINES
))

const renderedBody = computed(() => {
  const content = note.value?.content ?? ''
  if (!content) return ''
  if (noteLines.value <= MAX_RENDER_LINES) return renderNotesMarkdown(content)
  return renderNotesMarkdown(content.split('\n').slice(0, MAX_RENDER_LINES).join('\n'))
})

const noteMeta = computed(() => {
  const parts: string[] = []
  const mtime = formatShortTime(note.value?.mtime ?? null)
  if (mtime) parts.push(`更新于 ${mtime}`)
  parts.push(noteLines.value ? `${noteLines.value} 行` : '空文件')
  parts.push(formatBytes(note.value?.size ?? 0))
  return parts.join(' · ')
})

/** 字节口径与图库/记忆页一致（B / KB / MB），不在这里另造单位。 */
function formatBytes(value: number | null): string {
  const bytes = Number(value || 0)
  if (bytes <= 0) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

/** 服务端 mtime 已是北京时间（+08:00），这里只格式化，不做时区换算。 */
function formatShortTime(value: string | null): string {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  const pad = (part: number): string => String(part).padStart(2, '0')
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} `
    + `${pad(date.getHours())}:${pad(date.getMinutes())}`
}

async function loadTree(): Promise<void> {
  const generation = ++treeGeneration
  treeLoading.value = true
  treeError.value = ''
  try {
    const data = await fetchNotesTree()
    if (generation !== treeGeneration) return
    tree.value = data
    groups.value = groupNotesByDir(data.children)
  } catch (error) {
    if (generation !== treeGeneration) return
    // 保留上一次成功读到的目录，只在顶部提示条说明刷新失败。
    treeError.value = notesFailureDetail(error)
  } finally {
    if (generation === treeGeneration) treeLoading.value = false
  }
}

async function loadNote(file: NoteTreeFile): Promise<void> {
  const generation = ++noteGeneration
  note.value = null
  noteError.value = ''
  noteMissing.value = false
  noteLoading.value = true
  try {
    const data = await fetchNote(file.path)
    if (generation !== noteGeneration) return
    note.value = data
    await nextTick()
    if (generation === noteGeneration && previewRef.value) previewRef.value.scrollTop = 0
  } catch (error) {
    if (generation !== noteGeneration) return
    if (notesFailure(error) === 'not_found') {
      noteMissing.value = true
      void loadTree()
    } else {
      noteError.value = notesFailureDetail(error)
    }
  } finally {
    if (generation === noteGeneration) noteLoading.value = false
  }
}

function openNote(file: NoteTreeFile): void {
  listScrollTop = listRef.value?.scrollTop ?? listScrollTop
  current.value = file
  mode.value = 'preview'
  void loadNote(file)
}

function retryNote(): void {
  const file = current.value
  if (file) void loadNote(file)
}

async function backToList(): Promise<void> {
  noteGeneration += 1 // 丢弃在途的文件响应
  mode.value = 'list'
  current.value = null
  note.value = null
  noteError.value = ''
  noteMissing.value = false
  noteLoading.value = false
  await nextTick()
  if (listRef.value) listRef.value.scrollTop = listScrollTop
}

/** 文件已不存在：回列表并重拉目录（路径随 AI 改名而变）。 */
function refreshAfterMissing(): void {
  void backToList()
  void loadTree()
}

/** 返回键/返回按钮：先回列表，再关覆盖层。 */
function goBack(): void {
  if (mode.value === 'preview') {
    void backToList()
    return
  }
  emit('close')
}

onMounted(() => {
  void loadTree()
  CapacitorApp.addListener('backButton', () => goBack())
    .then((handle) => { backHandle = handle })
    .catch(() => {
      /* 浏览器 dev 无原生返回键：界面上的返回按钮兜底 */
    })
})

onUnmounted(() => {
  treeGeneration += 1
  noteGeneration += 1
  void backHandle?.remove()
  backHandle = null
})
</script>

<template>
  <div class="notes-shell" role="dialog" aria-label="AI 笔记" data-testid="notes-page">
    <header class="notes-header">
      <button
        class="notes-back"
        type="button"
        aria-label="返回"
        data-testid="notes-back"
        @click="goBack"
      >←</button>
      <span class="notes-title" :title="headerTitle" data-testid="notes-title">{{ headerTitle }}</span>
      <button
        v-if="mode === 'list'"
        class="notes-refresh"
        type="button"
        data-testid="notes-refresh"
        :disabled="treeLoading"
        @click="loadTree"
      >{{ treeLoading ? '刷新中…' : '刷新' }}</button>
    </header>

    <p class="notes-sub" data-testid="notes-sub">
      <template v-if="mode === 'preview'">{{ breadcrumb }}</template>
      <template v-else>只读 · 由 AI 维护</template>
    </p>

    <main v-if="mode === 'list'" ref="listRef" class="notes-body" data-testid="notes-list">
      <div v-if="treeLoading && !groups.length" class="notes-skeleton" data-testid="notes-loading">
        <span v-for="row in 3" :key="row" class="notes-skeleton-row" />
      </div>

      <div
        v-else-if="treeError && !groups.length"
        class="notes-failure"
        data-testid="notes-load-failure"
      >
        <strong>{{ errorTitle }}</strong>
        <span>{{ treeError }}</span>
        <button type="button" data-testid="notes-retry" @click="loadTree">重试</button>
      </div>

      <template v-else>
        <p v-if="treeError" class="notes-banner" data-testid="notes-stale-banner">
          刷新失败，下面是上次读到的目录：{{ treeError }}
        </p>

        <p v-if="!groups.length" class="notes-empty" data-testid="notes-empty">
          <strong>{{ emptyTitle }}</strong>
          <span>在对话里让他写点东西，这里就能看到。</span>
        </p>

        <template v-else>
          <section
            v-for="group in groups"
            :key="group.path || '__root__'"
            class="notes-group"
            data-testid="notes-group"
          >
            <h2 v-if="group.path" class="notes-group-title" :title="group.path">
              {{ group.path }}
            </h2>
            <button
              v-for="file in group.files"
              :key="file.path"
              type="button"
              class="notes-row"
              data-testid="notes-file"
              @click="openNote(file)"
            >
              <span class="notes-row-name" :title="file.path">{{ file.name }}</span>
              <span class="notes-row-size">{{ formatBytes(file.size) }}</span>
            </button>
          </section>

          <p v-if="truncatedTree" class="notes-hint" data-testid="notes-tree-truncated">
            {{ TREE_TRUNCATED_HINT }}
          </p>
        </template>
      </template>
    </main>

    <main v-else ref="previewRef" class="notes-body notes-preview" data-testid="notes-preview">
      <p v-if="noteLoading" class="notes-loading" data-testid="notes-note-loading">正在打开…</p>

      <div v-else-if="noteMissing" class="notes-failure" data-testid="notes-note-missing">
        <strong>这篇笔记已经不存在了</strong>
        <span>可能刚被 AI 改名或删掉，刷新目录看看。</span>
        <button type="button" data-testid="notes-refresh-tree" @click="refreshAfterMissing">
          刷新目录
        </button>
      </div>

      <div v-else-if="noteError" class="notes-failure" data-testid="notes-note-failure">
        <strong>{{ errorTitle }}</strong>
        <span>{{ noteError }}</span>
        <button type="button" data-testid="notes-note-retry" @click="retryNote">重试</button>
      </div>

      <template v-else-if="note">
        <p v-if="noteTruncated" class="notes-banner" data-testid="notes-truncated">
          内容过长，仅显示前 2000 行。
        </p>
        <p v-if="!note.content.trim()" class="notes-empty-md" data-testid="notes-empty-content">
          这篇笔记还没有内容。
        </p>
        <article
          v-else
          class="notes-md"
          data-testid="notes-content"
          v-html="renderedBody"
        />
        <p class="notes-meta" data-testid="notes-meta">{{ noteMeta }}</p>
      </template>
    </main>

    <footer
      v-if="mode === 'list' && groups.length && !treeLoading"
      class="notes-foot"
      data-testid="notes-total"
    >{{ footerText }}</footer>
  </div>
</template>

<style scoped>
.notes-shell {
  position: fixed;
  inset: 0;
  /* 与记忆页（73）/知识库页（74）同族；低于图库、设置（75）。 */
  z-index: 74;
  display: flex;
  flex-direction: column;
  padding-top: var(--safe-top);
  background:
    radial-gradient(110% 46% at 100% 0%, rgba(236, 127, 107, 0.10), transparent 62%),
    linear-gradient(180deg, var(--plum-deep), var(--bg));
}

.notes-header {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border);
}

.notes-back {
  flex: none;
  width: 34px;
  height: 34px;
  border-radius: 10px;
  font-size: 18px;
  color: var(--text);
}

.notes-back:active {
  background: rgba(240, 132, 107, 0.12);
}

.notes-title {
  flex: 1;
  min-width: 0;
  font-size: 17px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.notes-refresh {
  flex: none;
  padding: 6px 12px;
  border-radius: 9px;
  border: 1px solid var(--border);
  color: var(--text-dim);
  font-size: 12.5px;
}

.notes-refresh:disabled {
  opacity: 0.5;
}

.notes-sub {
  margin: 0;
  padding: 6px 14px 0;
  font-size: 11.5px;
  color: var(--text-faint);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.notes-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  -webkit-overflow-scrolling: touch;
  padding: 10px 12px 16px;
}

.notes-preview {
  padding-bottom: calc(16px + var(--safe-bottom));
}

.notes-group + .notes-group {
  margin-top: 12px;
}

.notes-group-title {
  margin: 0 0 4px;
  padding: 0 4px;
  font-size: 11.5px;
  font-weight: 500;
  color: var(--text-faint);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.notes-row {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 11px 12px;
  border-radius: 11px;
  border: 1px solid var(--border);
  background: var(--panel);
}

.notes-row + .notes-row {
  margin-top: 6px;
}

.notes-row:active {
  background: var(--panel-2);
}

.notes-row-name {
  flex: 1;
  min-width: 0;
  font-size: 13.5px;
  text-align: left;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.notes-row-size {
  flex: none;
  font-size: 11px;
  color: var(--text-faint);
  font-variant-numeric: tabular-nums;
}

.notes-skeleton {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.notes-skeleton-row {
  height: 42px;
  border-radius: 11px;
  border: 1px solid var(--border);
  background: linear-gradient(90deg, var(--panel), var(--panel-2), var(--panel));
  opacity: 0.6;
}

.notes-empty,
.notes-loading {
  margin: 0;
  padding: 26px 14px;
  text-align: center;
  border: 1px dashed var(--border);
  border-radius: 12px;
  color: var(--text-dim);
  font-size: 12.5px;
  line-height: 1.7;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.notes-empty strong {
  font-size: 14px;
  font-weight: 600;
  color: var(--text);
}

.notes-failure {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
  padding: 12px 14px;
  border-radius: 12px;
  border: 1px solid rgba(232, 189, 133, 0.32);
  background: rgba(232, 189, 133, 0.10);
  color: var(--warn);
  font-size: 12px;
  line-height: 1.6;
}

.notes-failure strong {
  font-size: 13.5px;
  color: var(--text);
}

.notes-failure button {
  padding: 4px 12px;
  border-radius: 8px;
  border: 1px solid var(--border);
  color: var(--text);
  font-size: 12px;
}

.notes-banner {
  margin: 0 0 10px;
  padding: 8px 10px;
  border-radius: 9px;
  border: 1px solid rgba(232, 189, 133, 0.28);
  background: rgba(232, 189, 133, 0.08);
  color: var(--warn);
  font-size: 11.5px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}

.notes-hint {
  margin: 10px 4px 0;
  font-size: 11px;
  color: var(--text-faint);
}

.notes-foot {
  flex: none;
  padding: 8px 14px calc(8px + var(--safe-bottom));
  border-top: 1px solid var(--border);
  font-size: 11px;
  color: var(--text-faint);
}

/* ── 只读 Markdown 预览 ── */

.notes-md {
  font-size: 13.5px;
  line-height: 1.75;
  color: var(--text);
  overflow-wrap: anywhere;
  user-select: text;
  -webkit-user-select: text;
}

.notes-md :deep(h1),
.notes-md :deep(h2),
.notes-md :deep(h3),
.notes-md :deep(h4),
.notes-md :deep(h5),
.notes-md :deep(h6) {
  margin: 14px 0 6px;
  line-height: 1.4;
  font-weight: 600;
}

.notes-md :deep(h1) { font-size: 18px; }
.notes-md :deep(h2) { font-size: 16px; }
.notes-md :deep(h3) { font-size: 15px; }
.notes-md :deep(h4),
.notes-md :deep(h5),
.notes-md :deep(h6) { font-size: 14px; }

.notes-md :deep(p) {
  margin: 8px 0;
}

.notes-md :deep(ul),
.notes-md :deep(ol) {
  margin: 8px 0;
  padding-left: 20px;
}

.notes-md :deep(li) {
  margin: 3px 0;
}

.notes-md :deep(blockquote) {
  margin: 8px 0;
  padding: 4px 10px;
  border-left: 2px solid var(--accent-warm, #ec7f6b);
  color: var(--text-dim);
  background: rgba(255, 255, 255, 0.03);
  border-radius: 0 8px 8px 0;
}

.notes-md :deep(code) {
  padding: 1px 5px;
  border-radius: 5px;
  background: var(--panel-2);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12.5px;
}

.notes-md :deep(pre) {
  margin: 8px 0;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: var(--panel);
  overflow-x: auto;
  white-space: pre-wrap;
  word-break: break-word;
}

.notes-md :deep(pre code) {
  padding: 0;
  background: none;
  font-size: 12.5px;
  line-height: 1.6;
}

.notes-md :deep(a) {
  color: var(--accent, #e3a6c0);
  text-decoration: underline;
  overflow-wrap: anywhere;
}

.notes-md :deep(hr) {
  margin: 14px 0;
  border: none;
  border-top: 1px solid var(--border);
}

.notes-md :deep(strong) {
  font-weight: 600;
}

.notes-empty-md {
  margin: 0;
  padding: 20px 12px;
  text-align: center;
  font-size: 12.5px;
  color: var(--text-faint);
}

.notes-meta {
  margin: 16px 0 0;
  padding-top: 10px;
  border-top: 1px solid var(--border);
  font-size: 11px;
  color: var(--text-faint);
  font-variant-numeric: tabular-nums;
}
</style>
