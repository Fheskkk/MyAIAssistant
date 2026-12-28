<script setup lang="ts">
/**
 * KnowledgeView —— 「知识库」一级页面（记忆页管理功能的独立入口）。
 *
 * 布局：左栏知识库清单 + 新建入口 + AI 授权汇总/告警 + 每行的 AI 访问小开关；
 * 右栏选中库详情（LibraryDetailPanel）或新建知识库表单。资料区与「最近删除」入口
 * 在后续阶段接入（见 .agent/docs/plans/007-knowledge-base-page/）。
 *
 * 数据源：`GET /knowledge/libraries?include=index`（服务端已按 diary → gallery → 名称
 * 排序）；`default` 库已退役，前端再做一层防御过滤，即使旧后端返回也不显示。
 * 支持 `?library=<library_id>` 预选：仅当该库在可见非归档清单里才生效，否则回落第一个
 * 非归档可见库。读取失败显示可重试错误，不拿空清单冒充成功。
 *
 * AI 访问授权（`GET/PUT /knowledge/access`）由本页统一管理：
 * - 开关一律带当前 `revision` 做乐观并发；成功后用返回的整份视图同步状态；
 * - `state !== 'ready'`（授权记录未初始化完/损坏）时禁用全部开关并给出对应说明；
 * - 库名与简介一律以 `listLibraries()` 为准（access 视图的 name 不读库表改名）。
 */
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { apiRequest, ApiError } from '../api/client'
import { createLibrary, listLibraries, setLibraryAccess } from '../api/knowledge'
import type { KnowledgeLibrary, LibraryAccessView, LibraryStatus, LibraryType } from '../api/knowledge'
import ErrorBanner from '../components/ErrorBanner.vue'
import KnowledgeTrashCard from './settings/KnowledgeTrashCard.vue'
import LibraryDetailPanel from './knowledge/LibraryDetailPanel.vue'

const route = useRoute()

const PENDING_TEXT = '授权记录尚未初始化：首次初始化还没有完成，后端会自动重试，请稍候再试。'
  + '在此之前所有知识库均不可被 AI 访问。'
const UNAVAILABLE_TEXT = '授权记录暂不可读，所有知识库均不可被 AI 访问。'
  + '记录文件（后端的 state/library_access.json）损坏或格式不合法时，后端不会自动重试，'
  + '需要先修复这个文件，再重新打开本页；只是库目录暂时读不到时，稍后重新打开本页即可。'

const TYPE_OPTIONS: { value: LibraryType; label: string; hint: string }[] = [
  { value: 'text', label: '文本', hint: '放文档、笔记（上传 txt / md / pdf）' },
  { value: 'image', label: '图片', hint: '放图片条目（图库里管理）' },
  { value: 'mixed', label: '混合', hint: '文档与图片都放' },
]

const TYPE_BY_VALUE: Record<string, string> = {
  text: '文本', image: '图片', mixed: '混合',
}

const INDEX_TEXT: Record<string, string> = {
  empty: '还没有资料', ready: '已就绪', partial: '部分待索引',
  indexing: '索引中', error: '索引异常',
}

const STATUS_TEXT: Record<LibraryStatus, string> = {
  active: '正常', indexing: '索引中', error: '索引异常', archived: '已删除',
}

const libraries = ref<KnowledgeLibrary[]>([])
const selectedId = ref('')
const loading = ref(false)
const listError = ref('')
const actionError = ref('')
const notice = ref('')
const noticeWarn = ref(false)

const accessView = ref<LibraryAccessView | null>(null)
const togglingId = ref('')
/** 右栏视图：选中库详情 / 最近删除。 */
const mode = ref<'library' | 'trash'>('library')
const detailPanel = ref<{ reload: () => Promise<void> } | null>(null)
const trashCard = ref<{ reload: () => Promise<void> } | null>(null)

const showCreate = ref(false)
const createName = ref('')
const createDescription = ref('')
const createType = ref<LibraryType>('text')
const createAiAccess = ref(false)
const creating = ref(false)
const createError = ref('')

/** 可见库：排除已退役的 default（旧后端防御；新后端已不返回它），沿用后端排序。 */
const visibleLibraries = computed(() =>
  libraries.value.filter((lib) => lib.library_id !== 'default'))

const selected = computed(
  () => visibleLibraries.value.find((lib) => lib.library_id === selectedId.value) || null)

const aiEnabledCount = computed(
  () => visibleLibraries.value.filter((lib) => lib.ai_access).length)

const accessReady = computed(() => accessView.value?.state === 'ready')

const accessUnreadyText = computed(() => {
  if (!accessView.value || accessView.value.state === 'ready') return ''
  return accessView.value.state === 'pending' ? PENDING_TEXT : UNAVAILABLE_TEXT
})

function typeLabel(lib: KnowledgeLibrary): string {
  return lib.type_label || TYPE_BY_VALUE[lib.type] || lib.type || ''
}

function indexLabel(lib: KnowledgeLibrary): string {
  return (lib.index && INDEX_TEXT[lib.index.state]) || STATUS_TEXT[lib.status] || ''
}

function pickInitial(list: KnowledgeLibrary[]): string {
  const active = list.filter((lib) => lib.status !== 'archived')
  const wanted = String(route.query?.library || '').trim()
  if (wanted) {
    const hit = active.find((lib) => lib.library_id === wanted)
    if (hit) return hit.library_id
  }
  return active[0]?.library_id || list[0]?.library_id || ''
}

async function loadLibraries(keepSelection = true): Promise<void> {
  loading.value = true
  listError.value = ''
  try {
    const body = await listLibraries({ includeIndex: true })
    libraries.value = Array.isArray(body?.libraries) ? body.libraries : []
    const visible = libraries.value.filter((lib) => lib.library_id !== 'default')
    if (keepSelection && visible.some((lib) => lib.library_id === selectedId.value)) {
      return
    }
    selectedId.value = pickInitial(visible)
  } catch (error) {
    libraries.value = []
    selectedId.value = ''
    listError.value = error instanceof Error ? error.message : String(error)
  } finally {
    loading.value = false
  }
}

async function reloadAccess(): Promise<void> {
  try {
    accessView.value = await apiRequest<LibraryAccessView>('GET', 'knowledge/access')
  } catch {
    accessView.value = { state: 'unavailable', revision: 0, libraries: [] }
  }
}

function selectLibrary(libraryId: string): void {
  mode.value = 'library'
  showCreate.value = false
  selectedId.value = libraryId
}

function openTrash(): void {
  showCreate.value = false
  mode.value = 'trash'
}

function describeAccessError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 409) return '授权状态已被其他地方修改，请确认后重试'
    if (error.status === 404) return '知识库目录里暂时找不到这个库'
    if (error.status === 400) return '请求格式有误，请刷新后重试'
    if (error.status === 503) return '授权记录暂不可写，请稍后重试'
  }
  return error instanceof Error ? error.message : '操作失败，请稍后重试'
}

async function toggleAccess(libraryId: string, next: boolean): Promise<void> {
  if (!accessReady.value || togglingId.value) return
  const view = accessView.value
  if (!view) return
  togglingId.value = libraryId
  actionError.value = ''
  notice.value = ''
  noticeWarn.value = false
  try {
    const updated = await setLibraryAccess(libraryId, next, view.revision)
    accessView.value = updated
    const row = updated.libraries.find((item) => item.library_id === libraryId)
    const value = row ? row.ai_access : next
    libraries.value = libraries.value.map((lib) => (
      lib.library_id === libraryId ? { ...lib, ai_access: value } : lib))
    const target = libraries.value.find((lib) => lib.library_id === libraryId)
    notice.value = value
      ? `已允许 AI 检索「${target?.name || libraryId}」`
      : `已关闭 AI 对「${target?.name || libraryId}」的访问`
    void loadLibraries(true)
  } catch (error) {
    actionError.value = describeAccessError(error)
    if (error instanceof ApiError && (error.status === 409 || error.status === 404)) {
      await reloadAccess()
      await loadLibraries(true)
    }
  } finally {
    togglingId.value = ''
  }
}

function onPanelToggleAccess(next: boolean): void {
  if (selected.value) void toggleAccess(selected.value.library_id, next)
}

function onPanelNotice(text: string): void {
  noticeWarn.value = false
  notice.value = text
}

function onPanelChanged(): void {
  void loadLibraries(true)
  if (mode.value === 'trash') void trashCard.value?.reload()
}

async function onTrashChanged(): Promise<void> {
  await Promise.all([loadLibraries(true), reloadAccess()])
  if (mode.value === 'library' && detailPanel.value) {
    await detailPanel.value.reload()
  }
}

function startCreate(): void {
  mode.value = 'library'
  showCreate.value = true
  createName.value = ''
  createDescription.value = ''
  createType.value = 'text'
  createAiAccess.value = false
  createError.value = ''
}

async function submitCreate(): Promise<void> {
  const name = createName.value.trim()
  if (!name) {
    createError.value = '请填写知识库名称'
    return
  }
  creating.value = true
  createError.value = ''
  try {
    const created = await createLibrary({
      name,
      description: createDescription.value.trim(),
      type: createType.value,
    })
    showCreate.value = false
    mode.value = 'library'
    selectedId.value = created.library_id
    if (createAiAccess.value) {
      // 授权单独走 AI 访问接口：失败不回滚建库，只提示可重试（下方 AI 开关）。
      try {
        const revision = accessView.value?.state === 'ready'
          ? accessView.value.revision : undefined
        const updated = await setLibraryAccess(created.library_id, true, revision)
        accessView.value = updated
        noticeWarn.value = false
        notice.value = `已创建知识库「${created.name}」，AI 可以读这个库`
      } catch (error) {
        noticeWarn.value = true
        notice.value = `已创建知识库「${created.name}」，但没能开启 AI 访问：`
          + `${describeAccessError(error)}。可在下方 AI 开关上重试。`
      }
    } else {
      noticeWarn.value = false
      notice.value = `已创建知识库「${created.name}」`
    }
    await loadLibraries(true)
  } catch (error) {
    createError.value = error instanceof Error ? error.message : '创建失败，请稍后重试'
  } finally {
    creating.value = false
  }
}

onMounted(() => {
  void loadLibraries(false)
  void reloadAccess()
})

defineExpose({
  reload: async () => {
    await Promise.all([loadLibraries(true), reloadAccess()])
  },
})
</script>

<template>
  <div class="knowledge-page">
    <div class="page-header">
      <div>
        <div class="page-title">知识库</div>
        <div class="page-desc">
          管理各知识库的简介、AI 访问、索引与文字资料；日记正文和图库照片仍在「日记」「图库」页维护。
        </div>
      </div>
    </div>

    <div class="knowledge-body">
      <ErrorBanner v-if="actionError" :message="actionError" />
      <div v-if="notice" class="library-notice" :class="{ warn: noticeWarn }" data-testid="knowledge-notice">
        {{ notice }}
      </div>

      <div v-if="listError">
        <ErrorBanner :message="listError" />
        <button type="button" class="btn-sm" data-testid="knowledge-view-retry" @click="loadLibraries(true)">
          重试
        </button>
      </div>

      <div v-else-if="loading && !libraries.length" class="placeholder-hint" data-testid="knowledge-view-loading">
        知识库加载中…
      </div>

      <div v-else class="library-layout" data-testid="knowledge-layout">
        <aside class="knowledge-side">
          <div class="knowledge-side-head">
            <button
              type="button"
              class="btn-sm knowledge-create-open"
              data-testid="library-create-open"
              @click="startCreate"
            >+ 新建知识库</button>
          </div>

          <div
            v-if="accessReady"
            class="library-hint knowledge-access-summary"
            data-testid="knowledge-access-summary"
          >
            AI 已开启 {{ aiEnabledCount }} / {{ visibleLibraries.length }} 个库
          </div>
          <div
            v-else-if="accessUnreadyText"
            class="library-access-banner"
            data-testid="knowledge-access-unready"
          >{{ accessUnreadyText }}</div>

          <div class="library-list" data-testid="knowledge-library-list">
            <div v-if="!visibleLibraries.length" class="placeholder-hint" data-testid="knowledge-library-empty">
              还没有可用的知识库。
            </div>
            <div
              v-for="lib in visibleLibraries"
              :key="lib.library_id"
              class="library-row"
              :class="{ active: mode === 'library' && lib.library_id === selectedId }"
              :data-library-id="lib.library_id"
              data-testid="knowledge-library-row"
              role="button"
              tabindex="0"
              @click="selectLibrary(lib.library_id)"
              @keydown.enter.prevent="selectLibrary(lib.library_id)"
              @keydown.space.prevent="selectLibrary(lib.library_id)"
            >
              <span class="library-row-main">
                <span class="library-row-name">
                  {{ lib.name }}
                  <span v-if="lib.builtin" class="library-badge" data-testid="knowledge-library-builtin-badge">内置</span>
                  <span v-if="lib.source_kind === 'directory'" class="library-badge">目录同步</span>
                </span>
                <span class="library-row-meta">
                  {{ typeLabel(lib) }} · {{ indexLabel(lib) }}
                </span>
              </span>
              <button
                type="button"
                role="switch"
                class="switch library-row-switch"
                :class="{ on: lib.ai_access }"
                :aria-checked="lib.ai_access ? 'true' : 'false'"
                :aria-label="`${lib.ai_access ? '关闭' : '开启'}「${lib.name}」的 AI 访问`"
                :data-testid="`knowledge-row-access-${lib.library_id}`"
                :disabled="!accessReady || togglingId === lib.library_id"
                @click.stop="toggleAccess(lib.library_id, !lib.ai_access)"
              ><span class="sr-only">{{ lib.ai_access ? '已开启' : '已关闭' }}</span></button>
            </div>
          </div>

          <button
            type="button"
            class="library-trash-entry"
            :class="{ active: mode === 'trash' }"
            data-testid="library-trash-entry"
            @click="openTrash"
          >🗑 最近删除</button>
        </aside>

        <div class="knowledge-main">
          <form
            v-if="showCreate"
            class="library-create"
            data-testid="library-create-form"
            @submit.prevent="submitCreate"
          >
            <div class="library-create-title">新建知识库</div>
            <ErrorBanner v-if="createError" :message="createError" />
            <label class="library-field">
              <span>名称</span>
              <input v-model="createName" class="library-input" maxlength="60" placeholder="例如：读书笔记" />
            </label>
            <label class="library-field">
              <span>说明</span>
              <input v-model="createDescription" class="library-input" maxlength="200" placeholder="这个库放什么（可选）" />
              <em class="library-hint">
                AI 会读这段判断该不该查这个库，例如「读书笔记与论文摘录」「工作周报与会议记录」
              </em>
            </label>
            <label class="library-field">
              <span>类型</span>
              <select v-model="createType" class="library-input" data-testid="library-create-type">
                <option v-for="option in TYPE_OPTIONS" :key="option.value" :value="option.value">
                  {{ option.label }} · {{ option.hint }}
                </option>
              </select>
            </label>
            <label class="library-switch library-create-access">
              <input
                v-model="createAiAccess"
                type="checkbox"
                data-testid="library-create-ai-access"
              />
              <span>
                让 AI 可以读这个库
                <em class="library-hint">默认不勾；建好后也能随时打开</em>
              </span>
            </label>
            <div class="library-actions">
              <button type="button" class="btn-sm" @click="showCreate = false">取消</button>
              <button type="submit" class="btn-sm" :disabled="creating" data-testid="library-create-submit">
                {{ creating ? '创建中…' : '创建' }}
              </button>
            </div>
          </form>

          <template v-else-if="mode === 'trash'">
            <KnowledgeTrashCard
              ref="trashCard"
              :libraries="libraries"
              @changed="onTrashChanged"
            />
          </template>
          <template v-else-if="selected">
            <LibraryDetailPanel
              ref="detailPanel"
              :key="selected.library_id"
              :library="selected"
              :libraries="visibleLibraries"
              :access-state="accessView?.state || 'unavailable'"
              :access-busy="togglingId === selected.library_id"
              @changed="onPanelChanged"
              @notice="onPanelNotice"
              @toggle-access="onPanelToggleAccess"
            />
          </template>
          <div v-else class="placeholder-hint" data-testid="knowledge-library-no-selection">
            请从左侧选择一个知识库。
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.knowledge-body {
  padding: 16px 24px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.library-layout {
  display: flex;
  gap: 12px;
  align-items: flex-start;
}
.knowledge-side {
  flex: 0 0 250px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.knowledge-side-head { display: flex; }
.knowledge-access-summary { margin-bottom: 2px; }
.library-access-banner {
  font-size: 11px;
  line-height: 1.6;
  color: var(--warn);
  border: 1px solid var(--chip-warn-border);
  background: var(--chip-warn-bg);
  border-radius: var(--radius-sm);
  padding: 6px 8px;
}
.library-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 70vh;
  overflow: auto;
}
.library-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  text-align: left;
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-sm);
  background: transparent;
  padding: 7px 9px;
  cursor: pointer;
  color: var(--text);
}
.library-row:hover { background: var(--hover-wash); }
.library-row.active {
  border-color: var(--accent-warm);
  background: color-mix(in srgb, var(--accent-warm) 10%, transparent);
}
.library-row-main {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
  flex: 1;
}
.library-row-name {
  font-size: 12px;
  color: var(--text-hi);
  display: flex;
  align-items: center;
  gap: 6px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.library-row-meta { font-size: 10px; color: var(--text-dim); }
.library-row-switch { flex: none; }
.library-trash-entry {
  text-align: left;
  border: 1px dashed var(--border-soft);
  border-radius: var(--radius-sm);
  background: transparent;
  padding: 7px 9px;
  cursor: pointer;
  color: var(--text-dim);
  font-size: 12px;
}
.library-trash-entry:hover { background: var(--hover-wash); }
.library-trash-entry.active {
  border-color: var(--accent-warm);
  color: var(--text-hi);
  background: color-mix(in srgb, var(--accent-warm) 10%, transparent);
}
.library-badge {
  font-size: 9px;
  padding: 0 5px;
  border-radius: 999px;
  border: 1px solid var(--border-soft);
  color: var(--text-dim);
}
.knowledge-main { flex: 1; min-width: 0; }
.library-create {
  display: flex;
  flex-direction: column;
  gap: 8px;
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-sm);
  padding: 10px;
  margin-bottom: 10px;
}
.library-create-title { font-size: 13px; font-weight: 600; color: var(--text-body); }
.library-field {
  display: flex;
  flex-direction: column;
  gap: 3px;
  font-size: 11px;
  color: var(--text-dim);
}
.library-input {
  padding: 4px 8px;
  border: 1px solid var(--border-soft);
  border-radius: 6px;
  background: var(--input-bg);
  color: var(--text);
  font-size: 12px;
}
.library-actions { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.library-switch { display: flex; gap: 8px; align-items: flex-start; font-size: 12px; color: var(--text); }
.library-switch input { margin-top: 2px; }
.library-hint {
  display: block;
  font-size: 10px;
  color: var(--text-dim);
  font-style: normal;
  line-height: 1.6;
}
.library-notice { font-size: 12px; color: var(--success); }
.library-notice.warn { color: var(--warn); }
</style>
