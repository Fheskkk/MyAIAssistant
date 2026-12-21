<script setup lang="ts">
/**
 * NotesView（notes）——「<助手名> 的笔记」只读页。
 *
 * 左栏是 AI 文档区的目录树，右栏是 Markdown 预览；页面没有任何写入能力：
 * 没有编辑框、没有新建/删除/恢复/上传按钮，也不放右键菜单。
 * 数据只来自两个只读接口：GET /notes/tree 与 GET /notes/file?path=。
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { ApiError } from '../api/client'
import {
  fetchNote,
  fetchNotesTree,
  notesErrorDetail,
  type NoteFile,
  type NotesTreeCounts,
  type NotesTreeNode,
} from '../api/notes'
import ErrorBanner from '../components/ErrorBanner.vue'
import { notesTitle } from '../lib/notesTitle'
import { renderNotesMarkdown } from '../lib/notesMarkdown'
import { brand } from '../stores/brand'
import { connectionState } from '../stores/connection'
import { connectionEpoch } from '../stores/connectionEpoch'

/** 预览最多渲染的行数（服务端上限 256 KiB，这里只防旧服务端返回超大正文）。 */
const MAX_PREVIEW_LINES = 2000

interface TreeRow {
  type: 'dir' | 'file' | 'empty'
  name: string
  path: string
  depth: number
  size?: number
}

const title = computed(() => notesTitle(brand.value.ai_name))

const tree = ref<NotesTreeNode[]>([])
const counts = ref<NotesTreeCounts>({ files: 0, dirs: 0, bytes: 0 })
const treeLoading = ref(true)
const treeLoaded = ref(false)
const treeError = ref('')
const expanded = ref<Set<string>>(new Set())

const currentPath = ref('')
const note = ref<NoteFile | null>(null)
const noteLoading = ref(false)
const noteError = ref('')
const noteMissing = ref(false)
/** 窄窗（< 900px）两态：目录 ↔ 预览；宽窗恒为三栏形态。 */
const mobilePreview = ref(false)
const notice = ref('')

let treeGeneration = 0
let noteGeneration = 0
let expandedInitialized = false
let noticeTimer: ReturnType<typeof setTimeout> | null = null

const rows = computed<TreeRow[]>(() => {
  const result: TreeRow[] = []
  const walk = (nodes: NotesTreeNode[], depth: number): void => {
    for (const node of nodes) {
      if (node.type === 'dir') {
        result.push({ type: 'dir', name: node.name, path: node.path, depth })
        if (!expanded.value.has(node.path)) continue
        const children = Array.isArray(node.children) ? node.children : []
        if (!children.length) {
          result.push({ type: 'empty', name: '（空目录）', path: `${node.path}/__empty`, depth: depth + 1 })
        } else {
          walk(children, depth + 1)
        }
      } else {
        result.push({ type: 'file', name: node.name, path: node.path, depth, size: node.size })
      }
    }
  }
  walk(tree.value, 0)
  return result
})

const preview = computed(() => {
  const content = note.value?.content ?? ''
  const lines = content.split('\n')
  const clipped = lines.length > MAX_PREVIEW_LINES
  return {
    html: renderNotesMarkdown(lines.slice(0, MAX_PREVIEW_LINES).join('\n')),
    clipped,
    lines: lines.length,
  }
})

const offline = computed(() => connectionState.value === 'unconfigured')

function formatBytes(value: number): string {
  const size = Number.isFinite(value) ? Math.max(0, value) : 0
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`
  return `${(size / 1024 / 1024).toFixed(1)} MB`
}

/** 后端已是北京时间 ISO 串，这里只截取「MM-DD HH:mm」，不做时区换算。 */
function formatMtime(value: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(value ?? '')
  if (!match) return value || '时间未知'
  return `${match[2]}-${match[3]} ${match[4]}:${match[5]}`
}

function findFile(nodes: NotesTreeNode[], path: string): NotesTreeNode | null {
  for (const node of nodes) {
    if (node.type === 'file') {
      if (node.path === path) return node
      continue
    }
    const hit = findFile(Array.isArray(node.children) ? node.children : [], path)
    if (hit) return hit
  }
  return null
}

function collectDirs(nodes: NotesTreeNode[], into: Set<string>): void {
  for (const node of nodes) {
    if (node.type !== 'dir') continue
    into.add(node.path)
    collectDirs(Array.isArray(node.children) ? node.children : [], into)
  }
}

/** 首次成功加载默认展开全部目录；之后只保留仍存在的展开项（记住用户折叠）。 */
function syncExpanded(nodes: NotesTreeNode[]): void {
  const known = new Set<string>()
  collectDirs(nodes, known)
  if (!expandedInitialized) {
    expandedInitialized = true
    expanded.value = known
    return
  }
  expanded.value = new Set([...expanded.value].filter((path) => known.has(path)))
}

function toggleDir(path: string): void {
  const next = new Set(expanded.value)
  if (next.has(path)) next.delete(path)
  else next.add(path)
  expanded.value = next
}

async function loadTree(): Promise<void> {
  const generation = ++treeGeneration
  const epoch = connectionEpoch.value
  treeLoading.value = true
  treeError.value = ''
  try {
    const data = await fetchNotesTree()
    if (generation !== treeGeneration || epoch !== connectionEpoch.value) return
    tree.value = Array.isArray(data?.children) ? data.children : []
    counts.value = data?.counts ?? { files: 0, dirs: 0, bytes: 0 }
    treeLoaded.value = true
    syncExpanded(tree.value)
    // 当前打开的文件在刷新后消失：右栏改显「已经不存在了」，等用户刷新目录。
    if (currentPath.value && !findFile(tree.value, currentPath.value)) {
      note.value = null
      noteMissing.value = true
    }
  } catch (error) {
    if (generation !== treeGeneration || epoch !== connectionEpoch.value) return
    treeError.value = notesErrorDetail(error)
  } finally {
    if (generation === treeGeneration) treeLoading.value = false
  }
}

async function loadNote(path: string): Promise<void> {
  const generation = ++noteGeneration
  const epoch = connectionEpoch.value
  noteLoading.value = true
  noteError.value = ''
  noteMissing.value = false
  try {
    const data = await fetchNote(path)
    // 竞态：只认最后一次选择；换连接后旧响应也作废。
    if (generation !== noteGeneration || epoch !== connectionEpoch.value) return
    if (path !== currentPath.value) return
    note.value = data
  } catch (error) {
    if (generation !== noteGeneration || epoch !== connectionEpoch.value) return
    note.value = null
    if (error instanceof ApiError && error.status === 404) {
      noteMissing.value = true
      void loadTree()
    } else {
      noteError.value = notesErrorDetail(error)
    }
  } finally {
    if (generation === noteGeneration) noteLoading.value = false
  }
}

function selectFile(path: string): void {
  mobilePreview.value = true
  if (path === currentPath.value && note.value) return
  currentPath.value = path
  void loadNote(path)
}

function backToList(): void {
  mobilePreview.value = false
}

async function refresh(): Promise<void> {
  await loadTree()
  if (currentPath.value && !noteMissing.value) await loadNote(currentPath.value)
}

function refreshTreeOnly(): void {
  noteMissing.value = false
  void loadTree()
}

function flash(message: string): void {
  notice.value = message
  if (noticeTimer) clearTimeout(noticeTimer)
  noticeTimer = setTimeout(() => { notice.value = '' }, 2400)
}

/** 复制正文：复制不算修改，允许；失败时提示手动选中复制。 */
async function copyContent(): Promise<void> {
  const text = note.value?.content ?? ''
  if (!text) return
  try {
    if (!navigator.clipboard) throw new Error('clipboard unavailable')
    await navigator.clipboard.writeText(text)
    flash('已复制正文')
  } catch {
    flash('复制失败——请手动选中正文复制')
  }
}

function breadcrumb(path: string): string[] {
  return path.split('/').filter(Boolean)
}

onMounted(() => { void loadTree() })

onUnmounted(() => {
  if (noticeTimer) clearTimeout(noticeTimer)
})

watch(connectionEpoch, () => {
  // 换后端：上一台的目录与正文一律丢弃，重新拉新服务的树。
  tree.value = []
  counts.value = { files: 0, dirs: 0, bytes: 0 }
  treeLoaded.value = false
  treeError.value = ''
  treeLoading.value = true
  expandedInitialized = false
  expanded.value = new Set()
  currentPath.value = ''
  note.value = null
  noteError.value = ''
  noteMissing.value = false
  mobilePreview.value = false
  void loadTree()
})
</script>

<template>
  <main
    class="notes-page"
    :class="{ 'is-preview-open': mobilePreview && !!currentPath }"
    data-testid="notes-page"
  >
    <div class="page-header">
      <div class="page-header-copy">
        <div class="page-title" data-testid="notes-title">{{ title }}</div>
        <div class="page-desc">AI 自己维护的 Markdown 笔记。这里只看不改，想让他改就在对话里说。</div>
      </div>
      <div class="page-header-actions">
        <span class="badge badge-purple notes-readonly" title="你在对话里让他改">只读 · 由 AI 维护</span>
        <button type="button" class="btn-sm" :disabled="treeLoading" @click="refresh">
          {{ treeLoading ? '刷新中…' : '刷新' }}
        </button>
      </div>
    </div>

    <div class="notes-body">
      <div v-if="treeError && treeLoaded" class="notes-error-row" role="group" aria-label="笔记刷新失败">
        <ErrorBanner :message="treeError" />
        <button type="button" class="btn-sm" :disabled="treeLoading" @click="refresh">
          {{ treeLoading ? '重试中…' : '重试' }}
        </button>
      </div>
      <p v-if="notice" class="notes-notice" role="status">{{ notice }}</p>

      <div
        v-if="treeLoading && !treeLoaded"
        class="notes-loading"
        data-testid="notes-loading"
        aria-hidden="true"
      >
        <div class="notes-loading-tree">
          <div v-for="row in 6" :key="row" class="loading-skeleton-line"></div>
        </div>
        <div class="notes-loading-preview">
          <div class="loading-skeleton-bar"></div>
          <div v-for="row in 5" :key="row" class="loading-skeleton-line"></div>
        </div>
      </div>

      <div v-else-if="!treeLoaded && treeError" class="page-state" data-testid="notes-error">
        <strong>「{{ title }}」暂时打不开</strong>
        <span>{{ treeError }}</span>
        <span v-if="offline">还没有连接后端服务器，先到「设置 · 连接」里填地址和访问令牌。</span>
        <div class="page-state-actions">
          <button type="button" class="btn-sm" :disabled="treeLoading" @click="refresh">
            {{ treeLoading ? '重试中…' : '重试' }}
          </button>
          <RouterLink v-if="offline" to="/settings/connection" class="btn-sm">去设置</RouterLink>
        </div>
      </div>

      <div
        v-else-if="treeLoaded && counts.files === 0"
        class="page-state"
        data-testid="notes-empty"
      >
        <strong>「{{ title }}」还空着</strong>
        <span>在对话里让他写第一篇，例如：把今天的想法整理成笔记。</span>
        <div class="page-state-actions">
          <RouterLink to="/" class="btn-sm">去对话</RouterLink>
          <button type="button" class="btn-sm" :disabled="treeLoading" @click="refresh">
            {{ treeLoading ? '刷新中…' : '刷新' }}
          </button>
        </div>
      </div>

      <div v-else class="notes-panes">
        <aside class="notes-tree-pane page-card" aria-label="笔记目录">
          <div class="notes-pane-head">
            <span class="notes-pane-title">目录</span>
            <span class="notes-pane-meta">{{ counts.files }} 篇 · {{ formatBytes(counts.bytes) }}</span>
          </div>
          <div v-if="treeLoading" class="notes-tree-skeleton" aria-hidden="true">
            <div v-for="row in 3" :key="row" class="loading-skeleton-line"></div>
          </div>
          <ul class="notes-tree" role="tree">
            <li v-for="row in rows" :key="row.path" role="none">
              <button
                v-if="row.type === 'dir'"
                type="button"
                role="treeitem"
                class="notes-tree-row notes-tree-row--dir"
                :style="{ paddingLeft: `${10 + row.depth * 14}px` }"
                :aria-expanded="expanded.has(row.path)"
                :data-testid="`notes-dir-${row.path}`"
                @click="toggleDir(row.path)"
              >
                <span class="notes-tree-caret" aria-hidden="true">{{ expanded.has(row.path) ? '▾' : '▸' }}</span>
                <span class="notes-tree-name" :title="row.name">{{ row.name }}</span>
              </button>
              <button
                v-else-if="row.type === 'file'"
                type="button"
                role="treeitem"
                class="notes-tree-row notes-tree-row--file"
                :class="{ 'is-current': row.path === currentPath }"
                :style="{ paddingLeft: `${10 + row.depth * 14}px` }"
                :aria-current="row.path === currentPath ? 'true' : undefined"
                :data-testid="`notes-file-${row.path}`"
                @click="selectFile(row.path)"
              >
                <span class="notes-tree-caret" aria-hidden="true">·</span>
                <span class="notes-tree-name" :title="row.name">{{ row.name }}</span>
                <span v-if="typeof row.size === 'number'" class="notes-tree-size">{{ formatBytes(row.size) }}</span>
              </button>
              <span
                v-else
                class="notes-tree-row notes-tree-row--empty"
                :style="{ paddingLeft: `${10 + row.depth * 14}px` }"
              >{{ row.name }}</span>
            </li>
          </ul>
          <p v-if="!rows.length" class="notes-tree-hint">这个文档区还没有可显示的 Markdown 文件。</p>
        </aside>

        <section class="notes-preview-pane page-card" aria-label="笔记内容">
          <div class="notes-preview-head">
            <button type="button" class="btn-sm notes-back" @click="backToList">← 目录</button>
            <span v-if="currentPath" class="notes-breadcrumb" :title="currentPath">
              <template v-for="(part, index) in breadcrumb(currentPath)" :key="`${part}-${index}`">
                <span v-if="index" class="notes-breadcrumb-sep" aria-hidden="true">/</span>
                <span class="notes-breadcrumb-part">{{ part }}</span>
              </template>
            </span>
            <span v-else class="notes-breadcrumb notes-breadcrumb--idle">未选择笔记</span>
            <button
              v-if="note && note.content"
              type="button"
              class="btn-sm notes-copy"
              @click="copyContent"
            >复制正文</button>
          </div>

          <div v-if="noteLoading" class="notes-preview-skeleton" aria-hidden="true">
            <div class="loading-skeleton-line"></div>
            <div class="loading-skeleton-line"></div>
            <div class="loading-skeleton-line"></div>
          </div>

          <div v-else-if="noteMissing" class="page-state page-state--plain" data-testid="notes-file-missing">
            <strong>这篇笔记已经不存在了</strong>
            <span>可能刚被 AI 删掉或改名，刷新目录后再选一篇。</span>
            <div class="page-state-actions">
              <button type="button" class="btn-sm" :disabled="treeLoading" @click="refreshTreeOnly">
                {{ treeLoading ? '刷新中…' : '刷新目录' }}
              </button>
            </div>
          </div>

          <div v-else-if="noteError" class="notes-file-error">
            <ErrorBanner :message="noteError" />
            <button type="button" class="btn-sm" :disabled="noteLoading" @click="selectFile(currentPath)">
              重试
            </button>
          </div>

          <div v-else-if="!note" class="page-state page-state--plain notes-idle" data-testid="notes-idle">
            <strong>从左侧目录选一篇笔记</strong>
            <span>这里显示 Markdown 预览，内容由 AI 自己维护。</span>
          </div>

          <template v-else>
            <article
              class="notes-markdown"
              data-testid="notes-markdown"
              v-html="preview.html"
            ></article>
            <p v-if="!note.content.trim()" class="notes-tree-hint">这篇笔记是空的。</p>
            <p v-if="preview.clipped" class="notes-clipped">
              内容过长，仅显示前 {{ MAX_PREVIEW_LINES }} 行。
            </p>
            <div class="notes-preview-foot">
              <span>更新于 {{ formatMtime(note.mtime) }}</span>
              <span aria-hidden="true">·</span>
              <span>{{ formatBytes(note.size) }}</span>
              <span aria-hidden="true">·</span>
              <span>{{ preview.lines }} 行</span>
            </div>
          </template>
        </section>
      </div>
    </div>
  </main>
</template>

<style scoped>
.notes-page {
  min-height: 100%;
  display: flex;
  flex-direction: column;
}
.notes-readonly { flex-shrink: 0; }
.notes-body {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 0 24px 24px;
}
.notes-error-row { display: flex; align-items: flex-start; gap: 8px; }
.notes-error-row > :first-child { flex: 1; min-width: 0; }
.notes-notice {
  margin: 0;
  padding: 7px 12px;
  border: 1px solid var(--accent-dim);
  border-radius: var(--radius-sm);
  color: var(--text-body);
  font-size: 12.5px;
}
.notes-loading { display: flex; gap: 14px; }
.notes-loading-tree,
.notes-loading-preview {
  border: 1px solid var(--card-border);
  border-radius: var(--radius-md);
  background: var(--card-bg);
  padding: 16px;
}
.notes-loading-tree { width: 268px; flex: 0 0 268px; }
.notes-loading-preview { flex: 1; min-width: 0; }

.notes-panes {
  flex: 1;
  min-height: 0;
  display: flex;
  align-items: stretch;
  gap: 14px;
}
.notes-tree-pane {
  width: 268px;
  flex: 0 0 268px;
  display: flex;
  flex-direction: column;
  min-height: 0;
  max-height: calc(100vh - 210px);
}
.notes-pane-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}
.notes-pane-title { font-size: 12px; font-weight: 600; letter-spacing: .06em; color: var(--text-dim); }
.notes-pane-meta { font-size: 11px; color: var(--text-dim); font-variant-numeric: tabular-nums; }
.notes-tree {
  list-style: none;
  margin: 0;
  padding: 0 0 4px;
  overflow-y: auto;
  flex: 1;
  min-height: 0;
}
.notes-tree-row {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 8px;
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: none;
  color: var(--nav-text);
  font: inherit;
  font-size: 12.5px;
  text-align: left;
  cursor: pointer;
}
.notes-tree-row--file { color: var(--text); }
.notes-tree-row--dir { color: var(--text-body); font-weight: 500; }
.notes-tree-row:hover { background: var(--nav-hover-bg); border-color: var(--nav-hover-border); }
.notes-tree-row:focus-visible { outline: 2px solid var(--focus-outline); outline-offset: 1px; }
.notes-tree-row.is-current {
  background: var(--nav-active-bg);
  border-color: var(--nav-active-border, var(--border-soft));
  color: var(--nav-active-text);
  font-weight: 600;
}
.notes-tree-row--empty {
  color: var(--text-dim);
  font-size: 11.5px;
  font-style: italic;
  cursor: default;
}
.notes-tree-row--empty:hover { background: none; border-color: transparent; }
.notes-tree-caret { width: 12px; flex: 0 0 12px; color: var(--text-dim); font-size: 10px; text-align: center; }
.notes-tree-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.notes-tree-size { flex: 0 0 auto; font-size: 10.5px; color: var(--text-dim); font-variant-numeric: tabular-nums; }
.notes-tree-hint { margin: 8px 2px 0; font-size: 12px; color: var(--text-dim); line-height: 1.6; }

.notes-preview-pane {
  flex: 1;
  min-width: 0;
  min-height: 0;
  max-height: calc(100vh - 210px);
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.notes-preview-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--border-dim);
  margin-bottom: 12px;
}
.notes-breadcrumb {
  flex: 1;
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 12px;
  color: var(--text-dim);
  overflow: hidden;
  white-space: nowrap;
}
.notes-breadcrumb--idle { font-style: italic; }
.notes-breadcrumb-part { overflow: hidden; text-overflow: ellipsis; }
.notes-breadcrumb-sep { color: var(--text-dim); opacity: .6; }
.notes-back { display: none; }
.notes-copy { flex: 0 0 auto; }
.notes-preview-skeleton { display: flex; flex-direction: column; gap: 8px; }
.notes-file-error { display: flex; align-items: flex-start; gap: 8px; }
.notes-file-error > :first-child { flex: 1; min-width: 0; }
.notes-idle { border: 0; }
.notes-clipped { margin: 8px 0 0; font-size: 11.5px; color: var(--warn); }
.notes-preview-foot {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: auto;
  padding-top: 12px;
  border-top: 1px solid var(--border-dim);
  font-size: 11.5px;
  color: var(--text-dim);
  font-variant-numeric: tabular-nums;
}
.notes-markdown {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding-right: 4px;
  color: var(--text-body);
  font-size: 13.5px;
  line-height: 1.75;
  overflow-wrap: anywhere;
}
.notes-markdown :deep(h1),
.notes-markdown :deep(h2),
.notes-markdown :deep(h3),
.notes-markdown :deep(h4),
.notes-markdown :deep(h5),
.notes-markdown :deep(h6) {
  margin: 14px 0 8px;
  color: var(--text-bright);
  line-height: 1.4;
}
.notes-markdown :deep(h1) { font-size: 19px; }
.notes-markdown :deep(h2) { font-size: 16.5px; }
.notes-markdown :deep(h3) { font-size: 15px; }
.notes-markdown :deep(h4),
.notes-markdown :deep(h5),
.notes-markdown :deep(h6) { font-size: 13.5px; }
.notes-markdown :deep(p) { margin: 0 0 10px; }
.notes-markdown :deep(ul),
.notes-markdown :deep(ol) { margin: 0 0 10px; padding-left: 22px; }
.notes-markdown :deep(li) { margin: 2px 0; }
.notes-markdown :deep(blockquote) {
  margin: 0 0 10px;
  padding: 6px 12px;
  border-left: 3px solid var(--accent-dim);
  color: var(--text);
  background: var(--hover-wash);
  border-radius: 0 var(--radius-sm) var(--radius-sm) 0;
}
.notes-markdown :deep(blockquote p) { margin: 0; }
.notes-markdown :deep(hr) {
  margin: 14px 0;
  border: 0;
  border-top: 1px solid var(--border-dim);
}
.notes-markdown :deep(code) {
  padding: 1px 5px;
  border-radius: 4px;
  background: var(--code-bg);
  color: var(--code-text);
  font-family: var(--font-mono);
  font-size: 12.5px;
}
.notes-markdown :deep(pre.notes-code) {
  margin: 0 0 10px;
  padding: 10px 12px;
  border-radius: var(--radius-sm);
  background: var(--code-bg);
  color: var(--code-text);
  overflow-x: auto;
  white-space: pre-wrap;
}
.notes-markdown :deep(pre.notes-code code) { padding: 0; background: none; }
.notes-markdown :deep(a) { color: var(--accent-strong, var(--accent)); text-decoration: underline; }
.notes-markdown :deep(strong) { color: var(--text-bright); }

/* 窄窗：目录与预览二选一，点文件进预览，返回键回目录。 */
@media (max-width: 900px) {
  .notes-body { padding: 0 16px 20px; }
  .notes-panes { display: block; }
  .notes-tree-pane,
  .notes-preview-pane { width: auto; max-height: none; }
  .notes-page.is-preview-open .notes-tree-pane { display: none; }
  .notes-page:not(.is-preview-open) .notes-preview-pane { display: none; }
  .notes-back { display: inline-flex; }
  .notes-loading-tree { display: none; }
}
</style>
