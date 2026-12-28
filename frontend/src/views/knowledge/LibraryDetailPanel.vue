<script setup lang="ts">
/**
 * LibraryDetailPanel —— 「知识库」页右栏的选中库详情与操作。
 *
 * 负责：简介/名称/类型编辑（内置库只开放简介）、AI 访问主开关、逐库向量模型、
 * 索引状态与重建（日记库不显示重建，索引由日记页与夜间对账维护）、删除自建库
 * （整库移入最近删除，二次确认）。
 *
 * 边界：
 * - 内置库（日记、图库）名称与类型固定，只能改「AI 检索简介」与 AI 访问；
 * - 目录同步库（source_kind='directory'）不显示删除按钮；还没有库表行的合成库
 *   （source_kind='directory' 且没有 updated_at）不支持在这里改简介；
 * - 重建轮询：作业处于 queued/running 时持续轮询到结束；组件卸载/切库后停止，
 *   迟到的响应不再写状态也不再安排下一次轮询；
 * - AI 访问开关的并发控制（expected_revision/409/非 ready 禁用）与错误文案在父页面
 *   KnowledgeView 统一处理，本组件只按 props.accessState 禁用并发出 toggle-access。
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import {
  deleteLibrary,
  getLibraryIndex,
  listEmbeddingSpaces,
  rebuildLibraryIndex,
  updateLibrary,
} from '../../api/knowledge'
import type {
  EmbeddingSpaceInfo,
  KnowledgeLibrary,
  LibraryIndexStatus,
  LibraryType,
} from '../../api/knowledge'
import { ApiError } from '../../api/client'
import ErrorBanner from '../../components/ErrorBanner.vue'
import KnowledgeFilesTable from '../settings/KnowledgeFilesTable.vue'

const props = defineProps<{
  library: KnowledgeLibrary
  /** 可见库清单（资料表的库清单；单库模式下只用来显示库名）。 */
  libraries?: KnowledgeLibrary[]
  /** 授权记录状态：非 ready 时禁用主开关（原因由父页面提示条说明）。 */
  accessState: 'ready' | 'pending' | 'unavailable'
  /** 当前库的授权切换是否在途（父页面防连点）。 */
  accessBusy?: boolean
}>()

const emit = defineEmits<{
  changed: []
  notice: [text: string]
  'toggle-access': [next: boolean]
}>()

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

const REBUILD_POLL_MS = 600

const errorText = ref('')
const indexState = ref<LibraryIndexStatus | null>(null)
const detailLoading = ref(false)

const spaces = ref<EmbeddingSpaceInfo[]>([])
const embeddingSaving = ref(false)
const embeddingChoice = ref('')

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
let rebuildPollTimer: ReturnType<typeof setTimeout> | null = null
let disposed = false
const filesTable = ref<{ reload: () => Promise<void> } | null>(null)

const isBuiltin = computed(() => Boolean(props.library.builtin))
const isDiary = computed(
  () => props.library.builtin === 'diary' || props.library.library_id === 'diary')
/** 只有配置方案/目录登记表、还没有库表行的合成库：后端 PATCH 会 404，不支持改简介。 */
const isSyntheticDirectory = computed(
  () => !isBuiltin.value && props.library.source_kind === 'directory' && !props.library.updated_at)
const isDirectoryManaged = computed(() => props.library.source_kind === 'directory')
const canEdit = computed(() => !isSyntheticDirectory.value)
const canDelete = computed(() => !isBuiltin.value && !isDirectoryManaged.value)
const canRebuild = computed(() => !isDiary.value)
const selectedIndex = computed(() => indexState.value ?? props.library.index ?? null)
const needsEmptyForTypeChange = computed(() => {
  const index = selectedIndex.value
  if (!index) return false
  return (index.documents || 0) + (index.chunks || 0) > 0
})
const accessSwitchDisabled = computed(
  () => props.accessState !== 'ready' || Boolean(props.accessBusy))
/** 日记/图库摘要：用真实的索引计数；读不到时不拿 0 冒充（显示「暂时读取不到」）。 */
const diaryDocuments = computed(() => {
  const value = selectedIndex.value?.documents
  return typeof value === 'number' && Number.isFinite(value) ? value : null
})
const galleryDocuments = computed(() => {
  const value = selectedIndex.value?.documents
  return typeof value === 'number' && Number.isFinite(value) ? value : null
})
/** 其他库（自建库、目录同步库）在右栏挂单库模式下传的文字资料表。 */
const showsFilesTable = computed(() => !isDiary.value && props.library.library_id !== 'gallery')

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
  const emb = props.library.embedding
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
  const emb = props.library.embedding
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
    if (code === 'library_builtin_protected') return '内置库的类型不可修改（资料归属与检索口径依赖它）'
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

function describeDeleteError(error: unknown): string {
  if (error instanceof ApiError) {
    const code = String(error.body?.error || '')
    if (code === 'library_builtin_protected') return '内置库不可删除（可以编辑简介或关闭 AI 访问）'
  }
  return describeError(error)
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
  const emb = props.library.embedding
  embeddingChoice.value = emb && !emb.inherited
    ? String(emb.override || emb.space_id || '')
    : ''
}

async function loadDetail(libraryId: string): Promise<void> {
  detailLoading.value = true
  try {
    const status = await getLibraryIndex(libraryId)
    if (disposed) return
    if (props.library.library_id === libraryId) indexState.value = status
  } catch (error) {
    if (disposed) return
    indexState.value = null
    if (!(error instanceof ApiError && error.status === 403)) {
      errorText.value = describeError(error)
    }
  } finally {
    if (!disposed) detailLoading.value = false
  }
}

function startEdit(): void {
  if (!canEdit.value) return
  editing.value = true
  editName.value = props.library.name
  editDescription.value = props.library.description || ''
  editType.value = props.library.type
  errorText.value = ''
}

async function submitEdit(): Promise<void> {
  const row = props.library
  saving.value = true
  errorText.value = ''
  try {
    const description = editDescription.value.trim()
    const payload: {
      name?: string
      description?: string
      type?: LibraryType
      expected_revision?: number
    } = {
      description,
      expected_revision: row.revision,
    }
    if (!isBuiltin.value) {
      payload.name = editName.value.trim()
      if (editType.value !== row.type) payload.type = editType.value
    }
    await updateLibrary(row.library_id, payload)
    editing.value = false
    emit('notice', '已保存')
    emit('changed')
  } catch (error) {
    errorText.value = describeError(error)
    if (error instanceof ApiError
      && String(error.body?.error || '') === 'library_revision_conflict') {
      editing.value = false
      emit('changed')
    }
  } finally {
    saving.value = false
  }
}

async function changeEmbedding(event: Event): Promise<void> {
  const row = props.library
  const select = event.target as HTMLSelectElement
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
    let message = next === ''
      ? `「${updated.name}」已改回跟随全局向量模型`
      : `「${updated.name}」已改用 ${updated.embedding?.display || next}`
    if (updated.embedding?.requires_rebuild) {
      message += '；该库还需要重建索引，检索才会用新模型'
    }
    emit('notice', message)
    emit('changed')
  } catch (error) {
    // 失败保留原值（不假装已切换），把服务端原因提示给用户。
    embeddingChoice.value = previous
    select.value = previous
    errorText.value = describeError(error)
    if (error instanceof ApiError && error.body?.error === 'library_revision_conflict') {
      emit('changed')
    }
  } finally {
    embeddingSaving.value = false
  }
}

function toggleAccess(): void {
  if (accessSwitchDisabled.value) return
  emit('toggle-access', !props.library.ai_access)
}

async function submitDelete(): Promise<void> {
  const row = props.library
  if (!canDelete.value) return
  deleting.value = true
  errorText.value = ''
  try {
    const result = await deleteLibrary(row.library_id)
    confirmDelete.value = false
    const days = numericCount(result.retention_days) ?? 30
    const docs = numericCount(result.document_count)
    const until = formatDate(result.expires_at)
    emit(
      'notice',
      `已将「${row.name}」移入最近删除`
      + (docs !== null ? `（${docs} 份资料）` : '')
      + `，保留 ${days} 天${until ? `（到 ${until}）` : ''}，期间可在左侧「最近删除」恢复；`
      + '到期或清空后才会永久删除并释放空间。',
    )
    emit('changed')
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) {
      // 已被别处删除：刷新列表，别把界面停在旧条目上。
      confirmDelete.value = false
      emit('notice', '这个知识库已经不存在（可能已被删除），列表已刷新')
      emit('changed')
      return
    }
    errorText.value = describeDeleteError(error)
  } finally {
    deleting.value = false
  }
}

async function refreshAfterRebuild(libraryId: string, jobId: string): Promise<void> {
  try {
    const status = await getLibraryIndex(libraryId)
    // 请求在途时组件已卸载/切库：不再写状态、不再安排下一次轮询。
    if (disposed) return
    if (props.library.library_id === libraryId) indexState.value = status
    const job = status.job
    if (job && job.job_id === jobId
      && (job.state === 'queued' || job.state === 'running')) {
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
  if (disposed) return
  if (props.library.library_id === libraryId) {
    await loadDetail(libraryId)
    syncEmbeddingChoice()
  }
  emit('changed')
}

async function submitRebuild(): Promise<void> {
  const row = props.library
  rebuilding.value = true
  errorText.value = ''
  try {
    const job = await rebuildLibraryIndex(row.library_id, rebuildMode.value)
    confirmRebuild.value = false
    emit(
      'notice',
      `已开始重建「${row.name}」（${job.mode === 'full' ? '全量重嵌' : '补缺失向量'}），只影响这个库`,
    )
    await refreshAfterRebuild(row.library_id, job.job_id)
  } catch (error) {
    errorText.value = describeError(error)
  } finally {
    rebuilding.value = false
  }
}

watch(
  () => props.library.library_id,
  (nextLibraryId, previousId) => {
    if (nextLibraryId === previousId) return
    editing.value = false
    confirmDelete.value = false
    confirmRebuild.value = false
    indexState.value = null
    errorText.value = ''
    syncEmbeddingChoice()
    void loadDetail(nextLibraryId)
  },
)

watch(
  () => [props.library.embedding?.override, props.library.embedding?.space_id,
    props.library.embedding?.inherited],
  () => syncEmbeddingChoice(),
)

async function onFilesChanged(): Promise<void> {
  await loadDetail(props.library.library_id)
  syncEmbeddingChoice()
  emit('changed')
}

async function reload(): Promise<void> {
  await loadDetail(props.library.library_id)
  syncEmbeddingChoice()
  if (filesTable.value) await filesTable.value.reload()
}

defineExpose({ reload })

onMounted(() => {
  syncEmbeddingChoice()
  void loadSpaces()
  void loadDetail(props.library.library_id)
})

onUnmounted(() => {
  disposed = true
  if (rebuildPollTimer) {
    clearTimeout(rebuildPollTimer)
    rebuildPollTimer = null
  }
})
</script>

<template>
  <section class="library-detail" data-testid="knowledge-library-detail">
    <div class="library-detail-head">
      <div>
        <div class="library-detail-name">
          {{ library.name }}
          <span v-if="library.builtin" class="library-badge">内置</span>
          <span v-if="isDirectoryManaged" class="library-badge">目录同步</span>
        </div>
        <div class="library-detail-id">{{ library.library_id }}</div>
      </div>
      <div class="library-actions">
        <template v-if="!editing && canEdit">
          <button type="button" class="btn-sm" data-testid="library-edit" @click="startEdit">编辑</button>
        </template>
      </div>
    </div>

    <div v-if="library.description && !editing" class="library-desc" data-testid="knowledge-library-description">
      {{ library.description }}
    </div>
    <div v-else-if="!editing" class="library-desc library-desc-empty" data-testid="knowledge-library-description">
      还没有写简介——写一句这个库放什么，AI 更容易找对地方。
    </div>

    <div v-if="editing" class="library-edit-form" data-testid="library-edit-form">
      <label class="library-field">
        <span>名称</span>
        <input
          v-model="editName"
          class="library-input"
          maxlength="60"
          :disabled="isBuiltin"
          data-testid="library-edit-name"
        />
        <em v-if="isBuiltin" class="library-hint">内置库名称固定</em>
      </label>
      <label class="library-field">
        <span>AI 检索简介（说明）</span>
        <input
          v-model="editDescription"
          class="library-input"
          maxlength="200"
          data-testid="library-edit-description"
        />
        <em class="library-hint">
          写给 AI 判断要不要查这个库用，不影响日记页/图库页顶部的功能说明文字。
        </em>
      </label>
      <label class="library-field">
        <span>
          类型
          <em v-if="isBuiltin" class="library-hint">内置库类型固定</em>
          <em v-else-if="needsEmptyForTypeChange" class="library-hint-warn">
            （库内还有资料，改类型需要先把资料移空）
          </em>
        </span>
        <select
          v-model="editType"
          class="library-input"
          :disabled="isBuiltin"
          data-testid="library-edit-type"
        >
          <option v-for="option in TYPE_OPTIONS" :key="option.value" :value="option.value">
            {{ option.label }}
          </option>
        </select>
      </label>
      <div class="library-actions">
        <button type="button" class="btn-sm" @click="editing = false">取消</button>
        <button
          type="button"
          class="btn-sm"
          :disabled="saving"
          data-testid="library-edit-save"
          @click="submitEdit"
        >
          {{ saving ? '保存中…' : '保存' }}
        </button>
      </div>
    </div>

    <div v-if="isSyntheticDirectory" class="library-hint" data-testid="library-synthetic-hint">
      配置/目录同步的库暂不支持在这里改简介。
    </div>

    <div class="library-facts">
      <div class="library-fact">
        <span class="library-fact-label">类型</span>
        <span>{{ library.type_label || TYPE_BY_VALUE[library.type] || library.type }}</span>
      </div>
      <div class="library-fact">
        <span class="library-fact-label">向量模型</span>
        <span>{{ library.embedding?.display || '跟随全局' }}</span>
      </div>
      <div class="library-fact">
        <span class="library-fact-label">来源</span>
        <span>
          {{
            library.source_kind === 'ingest' ? '目录摄取'
              : library.source_kind === 'diary' ? '日记'
                : library.source_kind === 'gallery' ? '图库' : '上传'
          }}
        </span>
      </div>
      <div class="library-fact">
        <span class="library-fact-label">更新时间</span>
        <span>{{ formatDate(library.updated_at) || '—' }}</span>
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
        v-if="library.embedding?.requires_rebuild"
        class="library-hint-warn"
        data-testid="library-embedding-rebuild-hint"
      >
        {{ isDiary
          ? '换模型后，日记会在下次保存或夜间对账时按新模型重建。'
          : '该库还没按当前向量模型重建，请用下方「重建索引」重算（只影响这个库）。' }}
      </em>
    </div>

    <div class="library-access-row">
      <button
        type="button"
        role="switch"
        class="switch"
        :class="{ on: library.ai_access }"
        :aria-checked="library.ai_access ? 'true' : 'false'"
        :aria-label="`${library.ai_access ? '关闭' : '开启'}「${library.name}」的 AI 访问`"
        :disabled="accessSwitchDisabled"
        data-testid="library-ai-access"
        @click="toggleAccess"
      ><span class="sr-only">{{ library.ai_access ? '已开启' : '已关闭' }}</span></button>
      <span class="library-access-text" data-testid="library-ai-access-label">
        {{ library.ai_access ? 'AI 可以读这个库' : 'AI 看不到这个库' }}
      </span>
    </div>
    <em v-if="library.builtin === 'diary'" class="library-hint" data-testid="library-diary-access-hint">
      日记库默认可读；不想让 AI 看到，关掉这个开关即可。
    </em>
    <em v-else-if="library.builtin === 'gallery'" class="library-hint" data-testid="library-gallery-access-hint">
      图库默认关闭；保持关闭时 AI 看不到图库，也不能帮你写照片备注。
    </em>
    <em v-if="accessState !== 'ready'" class="library-hint" data-testid="library-access-disabled-hint">
      授权记录未就绪，暂时不能切换 AI 访问开关。
    </em>

    <div class="library-data" data-testid="library-data-section">
      <div class="library-data-title">资料</div>
      <template v-if="library.library_id === 'diary'">
        <div class="library-data-summary" data-testid="library-diary-summary">
          <template v-if="diaryDocuments !== null">
            已索引 {{ diaryDocuments }} 篇日记
          </template>
          <template v-else>日记数量暂时读取不到</template>
        </div>
        <div class="library-hint">日记正文只在日记页创建、修改和删除。</div>
        <RouterLink to="/diary" data-testid="knowledge-diary-link">前往日记页 →</RouterLink>
      </template>
      <template v-else-if="library.library_id === 'gallery'">
        <div class="library-data-summary" data-testid="library-gallery-summary">
          <template v-if="galleryDocuments !== null">
            已收录 {{ galleryDocuments }} 张照片
          </template>
          <template v-else>照片数量暂时读取不到</template>
        </div>
        <RouterLink to="/gallery" data-testid="knowledge-gallery-link">进入图库管理照片 →</RouterLink>
      </template>
      <template v-else>
        <div v-if="isDirectoryManaged" class="library-hint" data-testid="library-files-directory-hint">
          目录同步的资料由源目录管理，不能在这里删除。
        </div>
        <KnowledgeFilesTable
          v-if="showsFilesTable"
          :key="library.library_id"
          ref="filesTable"
          :libraries="libraries || []"
          :libraries-ready="true"
          :fixed-library-id="library.library_id"
          @changed="onFilesChanged"
        />
      </template>
    </div>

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
      <div v-if="isDiary" class="library-hint" data-testid="library-diary-index-hint">
        日记索引由日记保存与夜间对账自动维护。
      </div>
      <div v-else-if="canRebuild" class="library-actions library-rebuild">
        <select v-model="rebuildMode" class="library-input library-mode" data-testid="library-rebuild-mode">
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

    <ErrorBanner v-if="errorText" :message="errorText" />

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
            确认删除「{{ library.name }}」？整个库会移入最近删除，可在保留期内恢复；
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
      <span v-else-if="isDirectoryManaged" class="library-hint" data-testid="library-directory-hint">
        目录同步的库由源目录管理，不能在这里删除。
      </span>
      <span v-else-if="isBuiltin" class="library-hint">内置库不可删除（可以编辑简介或关闭 AI 访问）。</span>
    </div>
  </section>
</template>

<style scoped>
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
.library-detail-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--text-hi);
  display: flex;
  align-items: center;
  gap: 6px;
}
.library-detail-id {
  font-size: 10px;
  color: var(--text-dim);
  font-family: var(--font-mono);
}
.library-badge {
  font-size: 9px;
  padding: 0 5px;
  border-radius: 999px;
  border: 1px solid var(--border-soft);
  color: var(--text-dim);
}
.library-desc { font-size: 12px; color: var(--text); line-height: 1.7; }
.library-desc-empty { color: var(--text-dim); }
.library-facts {
  display: flex;
  flex-wrap: wrap;
  gap: 8px 18px;
  font-size: 11px;
  color: var(--text);
}
.library-fact { display: inline-flex; gap: 6px; }
.library-fact-label { color: var(--text-dim); }
.library-link-row { font-size: 12px; }
.library-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}
.library-edit-form,
.library-create {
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
.library-hint {
  display: block;
  font-size: 10px;
  color: var(--text-dim);
  font-style: normal;
  line-height: 1.6;
}
.library-hint-warn { color: var(--warn); font-style: normal; }
.library-embedding { display: flex; flex-direction: column; gap: 4px; }
.library-data { display: flex; flex-direction: column; gap: 6px; }
.library-data-title { font-size: 12px; font-weight: 600; color: var(--text-hi); }
.library-data-summary { font-size: 12px; color: var(--text); }
.library-access-row { display: flex; align-items: center; gap: 8px; }
.library-access-text { font-size: 12px; color: var(--text); }
.library-index {
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-sm);
  padding: 9px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.library-index-head { display: flex; align-items: center; gap: 8px; }
.library-index-state {
  font-size: 10px;
  padding: 1px 8px;
  border-radius: 999px;
  border: 1px solid var(--border-soft);
  color: var(--text-dim);
}
.library-index-state.ready { color: var(--success); border-color: var(--success); }
.library-index-state.partial,
.library-index-state.indexing { color: var(--warn); border-color: var(--warn); }
.library-index-state.error { color: var(--danger); border-color: var(--danger); }
.library-index-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 14px;
  font-size: 11px;
  color: var(--text);
}
.library-rebuild { margin-top: 2px; }
.library-mode { flex: 1; min-width: 150px; }
.library-danger {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  border-top: 1px dashed var(--border-soft);
  padding-top: 8px;
}
.library-confirm { font-size: 11px; color: var(--warn); }
.library-delete { border-color: var(--danger); color: var(--danger); }
</style>
