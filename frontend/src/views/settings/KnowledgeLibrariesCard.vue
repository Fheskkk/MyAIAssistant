<script setup lang="ts">
/**
 * KnowledgeLibrariesCard ——记忆页的「知识库」管理面（A2 唯一资料入口契约）。
 *
 * 覆盖：内置 default / 日记 / 图库 + 用户自建库的列表与详情；类型、说明、
 * AI 访问开关、索引状态；新建、改名/改说明/改类型、删除进最近删除、按库重建。
 *
 * 边界（A2 契约）：
 * - 日记库只读：不可改名/改类型/删除，索引由日记页驱动（重建 403）。
 * - 内置库不可删除；删除自建库 = **整库移入最近删除**（库名、说明、类型、AI 授权、
 *   资料与原件都保留，保留 N 天可在「最近删除」恢复；到期或清空才永久删除并释放空间）。
 * - 删库与重建都是破坏性/耗时操作，界面强制二次确认。
 * - 逐库 embedding：每个库可选「跟随全局」（默认空间）或一个已构建的向量空间；
 *   保存走 PATCH `embedding_space_id`（null = 回继承），失败保留原值并提示；
 *   换模型后需要按该库重建索引（日记库由下次保存/夜间对账重建）。
 * - 类型变更要求库内为空（服务端 409 library_type_change_requires_rebuild）。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import {
  createLibrary,
  deleteLibrary,
  getLibraryIndex,
  listEmbeddingSpaces,
  listLibraries,
  rebuildLibraryIndex,
  setLibraryAccess,
  updateLibrary,
} from '../../api/knowledge'
import type {
  EmbeddingSpaceInfo,
  KnowledgeLibrary,
  LibraryIndexStatus,
  LibraryStatus,
  LibraryType,
} from '../../api/knowledge'
import { ApiError } from '../../api/client'
import ErrorBanner from '../../components/ErrorBanner.vue'
import { connectionEpoch } from '../../stores/connectionEpoch'

const emit = defineEmits<{ changed: [] }>()

const libraries = ref<KnowledgeLibrary[]>([])
const loading = ref(false)
const errorText = ref('')
const notice = ref('')
/** notice 是否按「告警」色显示（例如建库成功但授权没开成，可重试）。 */
const noticeWarn = ref(false)

const selectedId = ref('')
/** 逐库索引实时状态（列表里的 index 是列表快照，这里以 /index 为准）。 */
const indexState = ref<LibraryIndexStatus | null>(null)
const detailLoading = ref(false)
/** 可用向量空间清单（逐库 embedding 下拉；读不到时仍显示当前有效空间）。 */
const spaces = ref<EmbeddingSpaceInfo[]>([])
const embeddingSaving = ref(false)
const embeddingChoice = ref('')

const showCreate = ref(false)
const createName = ref('')
const createDescription = ref('')
const createType = ref<LibraryType>('text')
/** 新建时顺手给 AI 授权：默认不勾（与「新库默认不授权」的契约一致）。 */
const createAiAccess = ref(false)
const creating = ref(false)

const editing = ref(false)
const editName = ref('')
const editDescription = ref('')
const editType = ref<LibraryType>('text')
const saving = ref(false)

const confirmDelete = ref(false)
const deleting = ref(false)
const confirmRebuild = ref(false)
const rebuildMode = ref<'missing' | 'full'>('missing')
const rebuilding = ref(false)
const REBUILD_POLL_MS = 600
let rebuildPollTimer: ReturnType<typeof setTimeout> | null = null
let disposed = false

const TYPE_OPTIONS: { value: LibraryType; label: string; hint: string }[] = [
  { value: 'text', label: '文本', hint: '放文档、笔记（上传 txt / md / pdf）' },
  { value: 'image', label: '图片', hint: '放图片条目（图库里管理）' },
  { value: 'mixed', label: '混合', hint: '文档与图片都放' },
]

const TYPE_BY_VALUE: Record<string, string> = {
  text: '文本', image: '图片', mixed: '混合',
}

const STATUS_TEXT: Record<LibraryStatus, string> = {
  active: '正常', indexing: '索引中', error: '索引异常', archived: '已删除',
}

const INDEX_TEXT: Record<string, string> = {
  empty: '还没有资料', ready: '已就绪', partial: '部分待索引',
  indexing: '索引中', error: '索引异常',
}

const selected = computed(
  () => libraries.value.find((item) => item.library_id === selectedId.value) || null)
const isReadonly = computed(() => Boolean(selected.value?.builtin === 'diary'))
const canDelete = computed(() => Boolean(selected.value) && !selected.value?.builtin)
const canRebuild = computed(() => Boolean(selected.value) && !isReadonly.value)
const selectedIndex = computed(() => indexState.value ?? selected.value?.index ?? null)
const needsEmptyForTypeChange = computed(() => {
  const index = selectedIndex.value
  if (!index) return false
  return (index.documents || 0) + (index.chunks || 0) > 0
})

function spaceLabel(space: EmbeddingSpaceInfo): string {
  const provider = space.provider ? `${space.provider}/` : ''
  const model = space.model || space.space_id
  const dims = typeof space.dimensions === 'number' && space.dimensions > 0
    ? ` · ${space.dimensions} 维` : ''
  return `${provider}${model}${dims}`
}

const defaultSpace = computed<EmbeddingSpaceInfo | null>(() => (
  spaces.value.find((space) => space.is_default === true) || null))
const defaultSpaceLabel = computed(() => (
  defaultSpace.value
    ? `（默认：${defaultSpace.value.model || defaultSpace.value.space_id}）` : ''))
const spaceOptions = computed<EmbeddingSpaceInfo[]>(() => {
  const list = spaces.value.filter((space) => (
    space.status === 'active' || space.status === 'ready'))
  const emb = selected.value?.embedding
  if (emb && !emb.inherited && emb.space_id
      && !list.some((space) => space.space_id === emb.space_id)) {
    list.push({
      space_id: emb.space_id,
      provider: emb.provider ?? null,
      model: emb.model ?? null,
      dimensions: emb.dimensions ?? null,
      status: emb.status || 'active',
    })
  }
  return list
})
const embeddingStateText = computed(() => {
  const emb = selected.value?.embedding
  if (!emb) return ''
  if (emb.inherited) {
    const model = emb.model || ''
    const dims = typeof emb.dimensions === 'number' && emb.dimensions > 0
      ? ` · ${emb.dimensions} 维` : ''
    return model
      ? `跟随全局（继承默认空间）：${model}${dims}`
      : '跟随全局（继承默认空间）'
  }
  return `单独指定模型（覆盖默认空间）：${emb.display || emb.model || emb.space_id || ''}`
})

function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    const code = String(error.body?.error || '')
    if (code === 'library_revision_conflict') return '这个库刚被别处改过，已刷新最新状态'
    if (code === 'library_type_change_requires_rebuild') {
      return '库里还有资料，先清空后才能改类型（避免老资料搜不到）'
    }
    if (code === 'library_readonly') return '内置日记库只读：内容请在日记页维护'
    if (code === 'confirm_required') return '删库需要显式确认，资料没有被删除，请刷新后重试'
    if (code === 'library_builtin_protected') return '内置库不能删除'
    if (code === 'library_directory_managed') {
      return '目录同步的知识库由源目录管理，不能移入最近删除'
    }
    if (code === 'library_name_conflict') {
      return '已有同名知识库，请先给在用的同名库改名后再恢复'
    }
    if (code === 'library_not_found') return '这个知识库已经不存在（可能已被删除）'
    if (code === 'index_job_running') return '这个库正在重建索引，等它完成后再删除'
    if (code === 'catalog_unavailable') return '知识库目录暂不可用，资料没有被删除，请稍后重试'
    if (code === 'library_access_unavailable') {
      return 'AI 访问授权暂不可用，库本身没问题，稍后可在「AI 开关」上重试'
    }
    if (code === 'unknown_library') return 'AI 授权目录里暂时找不到这个库，稍后可在「AI 开关」上重试'
    if (code === 'embedding_space_incompatible') {
      return '目标向量模型不可用或不兼容（需要已构建完成且模型可用的向量空间）'
    }
    if (code === 'library_embedding_binding_locked') {
      return '这个库正在重建索引，等完成后再更换向量模型'
    }
    if (code === 'space_in_use') return '这个向量空间仍被知识库使用，不能归档或清理'
    if (code === 'embedding_unavailable') return '向量空间未就绪，暂时不能更换向量模型'
    return error.message
  }
  return error instanceof Error ? error.message : '操作失败，请稍后重试'
}

function numericCount(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function formatDate(value: string | null | undefined): string {
  if (!value) return ''
  const date = new Date(String(value))
  if (Number.isNaN(date.getTime())) return String(value).slice(0, 10)
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
}

async function loadSpaces(): Promise<void> {
  try {
    const body = await listEmbeddingSpaces()
    spaces.value = Array.isArray(body?.spaces) ? body.spaces : []
  } catch {
    // 空间清单读不到时下拉仍展示当前有效空间，不阻塞库管理。
  }
}

function syncEmbeddingChoice(): void {
  const emb = selected.value?.embedding
  embeddingChoice.value = emb && !emb.inherited
    ? String(emb.override || emb.space_id || '')
    : ''
}

async function loadLibraries(keepSelection = true): Promise<void> {
  loading.value = true
  const epoch = connectionEpoch.value
  try {
    const [body] = await Promise.all([
      listLibraries({ includeIndex: true }),
      loadSpaces(),
    ])
    if (epoch !== connectionEpoch.value) return
    libraries.value = body.libraries || []
    if (!keepSelection || !libraries.value.some((item) => item.library_id === selectedId.value)) {
      const first = libraries.value.find((item) => item.status !== 'archived')
      selectedId.value = first?.library_id || libraries.value[0]?.library_id || ''
    }
    if (selectedId.value) await loadDetail(selectedId.value)
    syncEmbeddingChoice()
  } catch (error) {
    if (epoch !== connectionEpoch.value) return
    errorText.value = describeError(error)
  } finally {
    loading.value = false
  }
}

async function loadDetail(libraryId: string): Promise<void> {
  detailLoading.value = true
  try {
    indexState.value = await getLibraryIndex(libraryId)
  } catch (error) {
    // 索引面读不到就回落到列表快照（不阻塞库元信息管理）。
    indexState.value = null
    if (!(error instanceof ApiError && error.status === 403)) {
      errorText.value = describeError(error)
    }
  } finally {
    detailLoading.value = false
  }
}

async function selectLibrary(libraryId: string): Promise<void> {
  selectedId.value = libraryId
  editing.value = false
  confirmDelete.value = false
  confirmRebuild.value = false
  errorText.value = ''
  notice.value = ''
  noticeWarn.value = false
  syncEmbeddingChoice()
  await loadDetail(libraryId)
}

function startCreate(): void {
  showCreate.value = true
  createName.value = ''
  createDescription.value = ''
  createType.value = 'text'
  createAiAccess.value = false
  errorText.value = ''
}

async function submitCreate(): Promise<void> {
  const name = createName.value.trim()
  if (!name) {
    errorText.value = '请填写知识库名称'
    return
  }
  creating.value = true
  errorText.value = ''
  try {
    const created = await createLibrary({
      name,
      description: createDescription.value.trim(),
      type: createType.value,
    })
    showCreate.value = false
    selectedId.value = created.library_id
    if (createAiAccess.value) {
      // 授权单独走 AI 访问接口：失败不回滚建库，只提示可重试（下方 AI 开关）。
      try {
        await setLibraryAccess(created.library_id, true)
        noticeWarn.value = false
        notice.value = `已创建知识库「${created.name}」，AI 可以读这个库`
      } catch (error) {
        noticeWarn.value = true
        notice.value = `已创建知识库「${created.name}」，但没能开启 AI 访问：`
          + `${describeError(error)}。可在下方 AI 开关上重试。`
      }
    } else {
      noticeWarn.value = false
      notice.value = `已创建知识库「${created.name}」`
    }
    await loadLibraries(true)
  } catch (error) {
    errorText.value = describeError(error)
  } finally {
    creating.value = false
  }
}

function startEdit(): void {
  const row = selected.value
  if (!row || isReadonly.value) return
  editing.value = true
  editName.value = row.name
  editDescription.value = row.description || ''
  editType.value = row.type
  errorText.value = ''
}

async function submitEdit(): Promise<void> {
  const row = selected.value
  if (!row) return
  saving.value = true
  errorText.value = ''
  try {
    const payload: {
      name?: string
      description?: string
      type?: LibraryType
      expected_revision?: number
    } = {
      name: editName.value.trim(),
      description: editDescription.value.trim(),
      expected_revision: row.revision,
    }
    if (editType.value !== row.type) payload.type = editType.value
    await updateLibrary(row.library_id, payload)
    editing.value = false
    noticeWarn.value = false
    notice.value = '已保存'
    await loadLibraries(true)
  } catch (error) {
    errorText.value = describeError(error)
    if (error instanceof ApiError && error.status === 409) {
      editing.value = false
      await loadLibraries(true)
    }
  } finally {
    saving.value = false
  }
}

async function changeEmbedding(event: Event): Promise<void> {
  const row = selected.value
  const select = event.target as HTMLSelectElement
  if (!row) return
  const emb = row.embedding
  const previous = emb && !emb.inherited
    ? String(emb.override || emb.space_id || '')
    : ''
  const next = select.value || ''
  if (next === previous && embeddingChoice.value === previous) return
  if (embeddingSaving.value) {
    select.value = embeddingChoice.value
    return
  }
  embeddingSaving.value = true
  errorText.value = ''
  try {
    const updated = await updateLibrary(row.library_id, {
      embedding_space_id: next === '' ? null : next,
      expected_revision: row.revision,
    })
    embeddingChoice.value = next
    noticeWarn.value = false
    if (next === '') {
      notice.value = `「${updated.name}」已改回跟随全局向量模型`
    } else {
      notice.value = `「${updated.name}」已改用 ${updated.embedding?.display || next}`
    }
    if (updated.embedding?.requires_rebuild) {
      notice.value += '；该库还需要重建索引，检索才会用新模型'
    }
    await loadLibraries(true)
  } catch (error) {
    // 失败保留原值（不假装已切换），把服务端原因提示给用户。
    embeddingChoice.value = previous
    select.value = previous
    errorText.value = describeError(error)
    if (error instanceof ApiError && error.body?.error === 'library_revision_conflict') {
      await loadLibraries(true)
    }
  } finally {
    embeddingSaving.value = false
  }
}

async function toggleAccess(next: boolean): Promise<void> {
  const row = selected.value
  if (!row) return
  errorText.value = ''
  try {
    const updated = await updateLibrary(row.library_id, { ai_access: next })
    noticeWarn.value = false
    notice.value = next
      ? `已允许 AI 检索「${updated.name}」`
      : `已关闭 AI 对「${updated.name}」的访问`
    await loadLibraries(true)
  } catch (error) {
    errorText.value = describeError(error)
  }
}

async function submitDelete(): Promise<void> {
  const row = selected.value
  if (!row || !canDelete.value) return
  deleting.value = true
  errorText.value = ''
  try {
    const result = await deleteLibrary(row.library_id)
    confirmDelete.value = false
    const days = numericCount(result.retention_days) ?? 30
    const docs = numericCount(result.document_count)
    const until = formatDate(result.expires_at)
    noticeWarn.value = false
    notice.value = `已将「${row.name}」移入最近删除`
      + (docs !== null ? `（${docs} 份资料）` : '')
      + `，保留 ${days} 天${until ? `（到 ${until}）` : ''}，期间可在「最近删除」恢复；`
      + '到期或清空后才会永久删除并释放空间。'
    selectedId.value = ''
    await loadLibraries(true)
    // 通知记忆页：刷新资料列表、最近删除与存储占用。
    emit('changed')
  } catch (error) {
    errorText.value = describeError(error)
    if (error instanceof ApiError && error.status === 404) {
      // 已被别处删除：刷新列表，别把界面停在旧条目上。
      confirmDelete.value = false
      await loadLibraries(true)
      emit('changed')
    }
  } finally {
    deleting.value = false
  }
}

async function refreshAfterRebuild(
  libraryId: string,
  jobId: string,
): Promise<void> {
  try {
    const status = await getLibraryIndex(libraryId)
    // 请求在途时组件已卸载：不再写状态、不再安排下一次轮询
    if (disposed) return
    if (selectedId.value === libraryId) indexState.value = status
    const job = status.job
    if (job && job.job_id === jobId
      && (job.state === 'queued' || job.state === 'running')) {
      // 大库重建可能持续数分钟：持续轮询直到作业结束或页面卸载（onUnmounted
      // 置位 disposed 并清理定时器，不留下后台轮询）。
      if (rebuildPollTimer) clearTimeout(rebuildPollTimer)
      rebuildPollTimer = setTimeout(() => {
        rebuildPollTimer = null
        if (disposed) return
        void refreshAfterRebuild(libraryId, jobId)
      }, REBUILD_POLL_MS)
      return
    }
  } catch {
    if (disposed) return
    // 作业状态读不到时仍刷新库列表，避免界面停在旧的「需要重建」提示上。
  }
  // 作业完成（或已读取不到运行中状态）：重新拉库列表/详情与 embedding 选择，
  // requires_rebuild 提示随服务器最新状态消失。
  await loadLibraries(true)
  if (disposed) return
  syncEmbeddingChoice()
  emit('changed')
}

async function submitRebuild(): Promise<void> {
  const row = selected.value
  if (!row) return
  rebuilding.value = true
  errorText.value = ''
  try {
    const job = await rebuildLibraryIndex(row.library_id, rebuildMode.value)
    confirmRebuild.value = false
    noticeWarn.value = false
    notice.value = `已开始重建「${row.name}」（${job.mode === 'full' ? '全量重嵌' : '补缺失向量'}），只影响这个库`
    await refreshAfterRebuild(row.library_id, job.job_id)
  } catch (error) {
    errorText.value = describeError(error)
  } finally {
    rebuilding.value = false
  }
}

onMounted(() => {
  void loadLibraries(false)
})

onUnmounted(() => {
  disposed = true
  if (rebuildPollTimer) {
    clearTimeout(rebuildPollTimer)
    rebuildPollTimer = null
  }
})

defineExpose({ reload: () => loadLibraries(true) })
</script>

<template>
  <section class="knowledge-card" data-testid="knowledge-libraries-card">
    <div class="knowledge-head">
      <div>
        <div class="text-sm font-semibold text-slate-200">知识库</div>
        <div class="text-xs text-slate-500 mt-1">
          内置「默认」「日记」「图库」+ 你自建的库。每个库有独立的类型、AI 访问与索引状态；
          删除会把整个库移入「最近删除」（保留期内可恢复，到期或清空才永久删除并释放空间），
          重建只影响该库。
        </div>
      </div>
      <div class="knowledge-upload-actions">
        <button type="button" class="btn-sm" data-testid="library-create-open" @click="startCreate">
          新建知识库
        </button>
      </div>
    </div>

    <form v-if="showCreate" class="library-create" data-testid="library-create-form" @submit.prevent="submitCreate">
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
        <select v-model="createType" class="library-input">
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

    <ErrorBanner v-if="errorText" :message="errorText" />
    <div v-if="notice" class="library-notice" :class="{ warn: noticeWarn }" data-testid="library-notice">{{ notice }}</div>
    <div v-if="loading && !libraries.length" class="placeholder-hint">知识库加载中…</div>

    <div v-else class="library-layout">
      <div class="library-list" data-testid="library-list">
        <button
          v-for="row in libraries"
          :key="row.library_id"
          type="button"
          class="library-row"
          :class="{ active: row.library_id === selectedId }"
          :data-library-id="row.library_id"
          @click="selectLibrary(row.library_id)"
        >
          <span class="library-row-main">
            <span class="library-row-name">
              {{ row.name }}
              <span v-if="row.builtin" class="library-badge">内置</span>
            </span>
            <span class="library-row-meta">
              {{ TYPE_BY_VALUE[row.type] || row.type }} ·
              {{
              (row.index && INDEX_TEXT[row.index.state]) || STATUS_TEXT[row.status]
            }}
              · {{ row.ai_access ? 'AI 可以读' : 'AI 看不到' }}
            </span>
          </span>
        </button>
      </div>

      <div v-if="selected" class="library-detail" data-testid="library-detail">
        <div class="library-detail-head">
          <div>
            <div class="text-sm font-semibold text-slate-200">
              {{ selected.name }}
              <span v-if="selected.builtin" class="library-badge">内置</span>
            </div>
            <div class="library-detail-id">{{ selected.library_id }}</div>
          </div>
          <div class="library-actions">
            <template v-if="!editing && !isReadonly">
              <button type="button" class="btn-sm" data-testid="library-edit" @click="startEdit">编辑</button>
            </template>
          </div>
        </div>

        <div v-if="selected.description && !editing" class="library-desc">{{ selected.description }}</div>

        <div v-if="editing" class="library-edit-form" data-testid="library-edit-form">
          <label class="library-field">
            <span>名称</span>
            <input v-model="editName" class="library-input" maxlength="60" />
          </label>
          <label class="library-field">
            <span>说明</span>
            <input v-model="editDescription" class="library-input" maxlength="200" />
            <em class="library-hint">
              AI 会读这段判断该不该查这个库，例如「读书笔记与论文摘录」「工作周报与会议记录」
            </em>
          </label>
          <label class="library-field">
            <span>
              类型
              <em v-if="needsEmptyForTypeChange" class="library-hint-warn">
                （库内还有资料，改类型需要先把资料移空）
              </em>
            </span>
            <select v-model="editType" class="library-input">
              <option v-for="option in TYPE_OPTIONS" :key="option.value" :value="option.value">
                {{ option.label }}
              </option>
            </select>
          </label>
          <div class="library-actions">
            <button type="button" class="btn-sm" @click="editing = false">取消</button>
            <button type="button" class="btn-sm" :disabled="saving" data-testid="library-edit-save" @click="submitEdit">
              {{ saving ? '保存中…' : '保存' }}
            </button>
          </div>
        </div>

        <div class="library-facts">
          <div class="library-fact">
            <span class="library-fact-label">类型</span>
            <span>{{ selected.type_label || TYPE_BY_VALUE[selected.type] || selected.type }}</span>
          </div>
          <div class="library-fact">
            <span class="library-fact-label">向量模型</span>
            <span>{{ selected.embedding?.display || '跟随全局' }}</span>
          </div>
          <div class="library-fact">
            <span class="library-fact-label">来源</span>
            <span>
              {{
                selected.source_kind === 'ingest' ? '目录摄取'
                  : selected.source_kind === 'diary' ? '日记'
                    : selected.source_kind === 'gallery' ? '图库' : '上传'
              }}
            </span>
          </div>
          <div class="library-fact">
            <span class="library-fact-label">更新时间</span>
            <span>{{ formatDate(selected.updated_at) || '—' }}</span>
          </div>
        </div>

        <div class="library-embedding" data-testid="library-embedding">
          <label class="library-field">
            <span>向量模型</span>
            <select
              class="library-input"
              data-testid="library-embedding-select"
              :value="embeddingChoice"
              :disabled="embeddingSaving"
              @change="changeEmbedding"
            >
              <option value="">跟随全局{{ defaultSpaceLabel }}</option>
              <option v-for="space in spaceOptions" :key="space.space_id" :value="space.space_id">
                {{ spaceLabel(space) }}
              </option>
            </select>
          </label>
          <em class="library-hint" data-testid="library-embedding-state">{{ embeddingStateText }}</em>
          <em v-if="embeddingSaving" class="library-hint">正在保存…</em>
          <em
            v-if="selected.embedding?.requires_rebuild"
            class="library-hint-warn"
            data-testid="library-embedding-rebuild-hint"
          >
            {{ isReadonly
              ? '换模型后，日记会在下次保存或夜间对账时按新模型重建。'
              : '该库还没按当前向量模型重建，请用下方「重建索引」重算（只影响这个库）。' }}
          </em>
        </div>

        <label class="library-switch">
          <input
            type="checkbox"
            :checked="selected.ai_access"
            data-testid="library-ai-access"
            @change="toggleAccess(($event.target as HTMLInputElement).checked)"
          />
          <span data-testid="library-ai-access-label">
            {{ selected.ai_access ? 'AI 可以读这个库' : 'AI 看不到这个库' }}
            <em class="library-hint">
              （与下方「知识库 AI 访问」卡是同一开关；默认关闭）
            </em>
          </span>
        </label>
        <em v-if="selected.builtin === 'diary'" class="library-hint" data-testid="library-diary-access-hint">
          日记库默认可读；不想让 AI 看到，关掉这个开关即可。
        </em>
        <em v-else-if="selected.builtin === 'gallery'" class="library-hint" data-testid="library-gallery-access-hint">
          图库默认关闭；保持关闭时 AI 看不到图库。
        </em>

        <div class="library-index" data-testid="library-index">
          <div class="library-index-head">
            <span class="text-xs font-semibold text-slate-200">索引状态</span>
            <span v-if="detailLoading" class="library-hint">读取中…</span>
            <span class="library-index-state" :class="selectedIndex?.state || 'empty'">
              {{ INDEX_TEXT[selectedIndex?.state || 'empty'] || '未知' }}
            </span>
          </div>
          <div v-if="selectedIndex" class="library-index-grid">
            <span>资料 {{ selectedIndex.documents }}</span>
            <span>片段 {{ selectedIndex.chunks }}</span>
            <span>向量 {{ selectedIndex.vectors }}</span>
            <span v-if="selectedIndex.missing_vectors">待补 {{ selectedIndex.missing_vectors }}</span>
            <span v-if="selectedIndex.failed_documents">失败 {{ selectedIndex.failed_documents }}</span>
          </div>
          <div v-if="selectedIndex?.job" class="library-hint">
            最近作业：{{ selectedIndex.job.state }} · {{ selectedIndex.job.processed }}/{{ selectedIndex.job.total }}
            <template v-if="selectedIndex.job.error"> · {{ selectedIndex.job.error }}</template>
          </div>
          <div v-if="isReadonly" class="library-hint">
            内置日记库的索引由日记页驱动，这里只读。
          </div>
          <div v-else-if="canRebuild" class="library-actions library-rebuild">
            <select v-model="rebuildMode" class="library-input library-mode">
              <option value="missing">补缺失向量（只补没有向量的片段）</option>
              <option value="full">全量重嵌（先清本库向量再重嵌）</option>
            </select>
            <button
              v-if="!confirmRebuild"
              type="button"
              class="btn-sm"
              data-testid="library-rebuild"
              @click="confirmRebuild = true"
            >重建索引</button>
            <template v-else>
              <span class="library-confirm">重建会占用后台算力，只影响这个库。确认？</span>
              <button
                type="button"
                class="btn-sm"
                :disabled="rebuilding"
                data-testid="library-rebuild-confirm"
                @click="submitRebuild"
              >{{ rebuilding ? '已提交…' : '确认重建' }}</button>
              <button type="button" class="btn-sm" @click="confirmRebuild = false">取消</button>
            </template>
          </div>
        </div>

        <div class="library-danger">
          <template v-if="canDelete">
            <template v-if="!confirmDelete">
              <button type="button" class="btn-sm library-delete" data-testid="library-delete" @click="confirmDelete = true">
                删除这个知识库
              </button>
              <span class="library-hint">删除后移入最近删除：保留期内可恢复，不会立刻删除原件。</span>
            </template>
            <template v-else>
              <span class="library-confirm">
                确认删除「{{ selected.name }}」？整个库会移入最近删除，可在保留期内恢复；
                到期或清空后才会永久删除并释放空间。
              </span>
              <button
                type="button"
                class="btn-sm library-delete"
                :disabled="deleting"
                data-testid="library-delete-confirm"
                @click="submitDelete"
              >{{ deleting ? '移入中…' : '移入最近删除' }}</button>
              <button type="button" class="btn-sm" @click="confirmDelete = false">取消</button>
            </template>
          </template>
          <span v-else-if="selected.builtin" class="library-hint">内置库不可删除（可以改名或关闭 AI 访问）。</span>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.library-layout {
  display: flex;
  gap: 12px;
  align-items: flex-start;
}
.library-list {
  flex: 0 0 220px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 460px;
  overflow: auto;
}
.library-row {
  text-align: left;
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-sm);
  background: transparent;
  padding: 7px 9px;
  cursor: pointer;
  color: var(--text);
}
.library-row:hover {
  background: var(--hover-wash);
}
.library-row.active {
  border-color: var(--accent-warm);
  background: color-mix(in srgb, var(--accent-warm) 10%, transparent);
}
.library-row-main {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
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
.library-row-meta {
  font-size: 10px;
  color: var(--text-dim);
}
.library-badge {
  font-size: 9px;
  padding: 0 5px;
  border-radius: 999px;
  border: 1px solid var(--border-soft);
  color: var(--text-dim);
}
.library-detail {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
  border-left: 1px solid var(--border-dim);
  padding-left: 12px;
}
.library-detail-head {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  align-items: flex-start;
}
.library-detail-id {
  font-size: 10px;
  color: var(--text-dim);
  font-family: var(--font-mono);
}
.library-desc {
  font-size: 12px;
  color: var(--text);
  line-height: 1.7;
}
.library-facts {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 18px;
  font-size: 11px;
  color: var(--text);
}
.library-fact {
  display: inline-flex;
  gap: 6px;
}
.library-fact-label {
  color: var(--text-dim);
}
.library-switch {
  display: flex;
  gap: 8px;
  align-items: flex-start;
  font-size: 12px;
  color: var(--text);
}
.library-switch input {
  margin-top: 2px;
}
.library-hint {
  display: block;
  font-size: 10px;
  color: var(--text-dim);
  font-style: normal;
  line-height: 1.6;
}
.library-hint-warn {
  color: var(--warn);
  font-style: normal;
}
.library-embedding {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.library-index {
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-sm);
  padding: 9px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.library-index-head {
  display: flex;
  align-items: center;
  gap: 8px;
}
.library-index-state {
  font-size: 10px;
  padding: 1px 8px;
  border-radius: 999px;
  border: 1px solid var(--border-soft);
  color: var(--text-dim);
}
.library-index-state.ready {
  color: var(--success);
  border-color: var(--success);
}
.library-index-state.partial,
.library-index-state.indexing {
  color: var(--warn);
  border-color: var(--warn);
}
.library-index-state.error {
  color: var(--danger);
  border-color: var(--danger);
}
.library-index-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 14px;
  font-size: 11px;
  color: var(--text);
}
.library-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}
.library-rebuild {
  margin-top: 2px;
}
.library-mode {
  flex: 1;
  min-width: 150px;
}
.library-danger {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  border-top: 1px dashed var(--border-soft);
  padding-top: 8px;
}
.library-confirm {
  font-size: 11px;
  color: var(--warn);
}
.library-delete {
  border-color: var(--danger);
  color: var(--danger);
}
.library-create,
.library-edit-form {
  display: flex;
  flex-direction: column;
  gap: 8px;
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-sm);
  padding: 10px;
  margin-bottom: 10px;
}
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
.library-notice {
  font-size: 12px;
  color: var(--success);
  margin-bottom: 8px;
}
/* 建库成功但 AI 授权没开成：用告警色，避免看成完全成功 */
.library-notice.warn {
  color: var(--warn);
}
</style>
