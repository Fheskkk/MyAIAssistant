<script setup lang="ts">
/**
 * 渠道管理面板：渠道台账（地址/密钥状态/模型数/余额），
 * 支持添加渠道（走拉取向导）、编辑、删除、拉取模型与余额探测。
 *
 * A10b：模型归属渠道——展开渠道即看到该渠道的模型（名 + 用途标签），
 * 独立「模型库」页退场。被用途绑定的模型不允许直接删除，先提示改绑。
 * 渠道与模型均显示真实 enabled 并提供启停开关（失败保留原状态并提示）。
 */
import { computed, ref } from 'vue'
import { apiRequest } from '../../api/client'
import ChannelPullDialog from './ChannelPullDialog.vue'
import ModelEditorModal from './ModelEditorModal.vue'
import {
  balanceBusy,
  balances,
  deleteLibraryModel,
  fetchBalance,
  healthText,
  library,
  libraryCountOf,
  loadLibrary,
  loadProviders,
  modelPriceSummary,
  modelsOfProvider,
  providerBilling,
  providerDisplayName,
  providerId,
  providers,
  providersError,
  providersLoading,
  roleLabel,
  rolesBoundTo,
  saveModelEnabled,
  saveProviderEnabled,
  type BillingMode,
  type LibraryModel,
  type ModelHealth,
  type ModelProviderRow,
} from '../../stores/modelAdmin'

const emit = defineEmits<{ 'open-purposes': [] }>()

const pullOpen = ref(false)
const pullProvider = ref<ModelProviderRow | null>(null)
const copied = ref('')
/** 展开的渠道（渠道名 → 是否展开）；默认收起，点「N 个模型」或箭头展开。 */
const expanded = ref<Record<string, boolean>>({})
const editorOpen = ref(false)
const editing = ref<LibraryModel | null>(null)
const editorProvider = ref('')

const editOpen = ref(false)
/** 内部 ID：创建后不可修改（编辑弹窗只读展示）。 */
const editName = ref('')
const editDisplayName = ref('')
const editBaseUrl = ref('')
const editApiKey = ref('')
const editBilling = ref<BillingMode>('api')
const editShowKey = ref(false)
const editBusy = ref(false)
const editError = ref('')
/** 编辑前的渠道行：只提交真正改动的字段（只改显示名不碰地址/密钥，避免多余热载）。 */
const editRow = ref<ModelProviderRow | null>(null)

const deleteTarget = ref('')
/** 删除确认里同时显示显示名与内部 ID（重名时避免删错）。 */
const deleteDisplayName = ref('')
const deleteBusy = ref(false)
const deleteError = ref('')

const totalModels = computed(() => library.value.length)

/** 重名显示名（允许重名）：标题旁补内部 ID 消歧，避免删错渠道。 */
const duplicatedNames = computed(() => {
  const counts = new Map<string, number>()
  for (const row of providers.value) {
    const name = providerDisplayName(row)
    counts.set(name, (counts.get(name) ?? 0) + 1)
  }
  return new Set([...counts].filter(([, count]) => count > 1).map(([name]) => name))
})

/** 内部 ID 不做常驻副标题：只在悬浮提示里补充（重名时标题旁另有 ID 后缀）。 */
function channelTitleHover(row: ModelProviderRow): string {
  return providerId(row) === providerDisplayName(row)
    ? providerDisplayName(row)
    : `${providerDisplayName(row)}（内部 ID：${providerId(row)}）`
}

function libraryCount(provider: string): number {
  return libraryCountOf(provider)
}

function channelErrors(row: ModelProviderRow): ModelHealth[] {
  return row.health?.errors ?? []
}

function errorModelName(err: ModelHealth): string {
  return err.model && err.model !== '*' ? err.model : '渠道'
}

function categoryClass(value: string): string {
  if (value === '视觉') return 'is-vision'
  if (value === '语音') return 'is-voice'
  if (value === '向量') return 'is-vector'
  if (value === '文本') return 'is-text'
  return 'is-other'
}

function balanceText(name: string): string {
  const info = balances.value[name]
  if (!info) return '余额未查询'
  if (!info.available) return info.note || '未获取到余额'
  if (typeof info.balance === 'number') {
    const currency = info.currency ? `${info.currency} ` : ''
    return `余额 ${currency}${info.balance.toFixed(2)}`
  }
  if (typeof info.limit === 'number') {
    const currency = info.currency ? `${info.currency} ` : ''
    return `额度上限 ${currency}${info.limit.toFixed(2)}`
  }
  return '已获取余额'
}

async function refresh(): Promise<void> {
  await Promise.all([loadProviders(), loadLibrary()])
}

// ── 渠道 / 模型启停（真实 enabled 写面；失败保留原状态并就地提示） ──

const providerToggleBusy = ref('')
const providerToggleErrors = ref<Record<string, string>>({})
const modelToggleBusy = ref('')
const modelToggleErrors = ref<Record<string, string>>({})

async function toggleProvider(row: ModelProviderRow): Promise<void> {
  const id = providerId(row)
  if (providerToggleBusy.value) return
  const next = row.enabled === false
  providerToggleBusy.value = id
  providerToggleErrors.value = { ...providerToggleErrors.value, [id]: '' }
  try {
    await saveProviderEnabled(id, next)
  } catch (error) {
    providerToggleErrors.value = {
      ...providerToggleErrors.value,
      [id]: `渠道没有${next ? '启用' : '停用'}成功：${error instanceof Error ? error.message : String(error)}`,
    }
  } finally {
    providerToggleBusy.value = ''
  }
}

async function toggleModel(model: LibraryModel): Promise<void> {
  if (modelToggleBusy.value) return
  const next = model.enabled === false
  modelToggleBusy.value = model.ref
  modelToggleErrors.value = { ...modelToggleErrors.value, [model.ref]: '' }
  try {
    await saveModelEnabled(model, next)
  } catch (error) {
    modelToggleErrors.value = {
      ...modelToggleErrors.value,
      [model.ref]: `模型没有${next ? '启用' : '停用'}成功：${error instanceof Error ? error.message : String(error)}`,
    }
  } finally {
    modelToggleBusy.value = ''
  }
}

function openAdd(): void {
  pullProvider.value = null
  pullOpen.value = true
}

function openPull(row: ModelProviderRow): void {
  pullProvider.value = row
  pullOpen.value = true
}

function closePull(): void {
  pullOpen.value = false
  pullProvider.value = null
  void refresh()
}

function onPullSaved(): void {
  pullOpen.value = false
  pullProvider.value = null
  void refresh()
}

function openEdit(row: ModelProviderRow): void {
  editRow.value = row
  editName.value = providerId(row)
  editDisplayName.value = providerDisplayName(row)
  editBaseUrl.value = row.base_url
  editApiKey.value = ''
  editBilling.value = providerBilling(row)
  editShowKey.value = false
  editError.value = ''
  editOpen.value = true
}

function closeEdit(): void {
  if (!editBusy.value) editOpen.value = false
}

const DISPLAY_NAME_MAX = 40

/** 显示名归一（与服务端同规则）：可中文，去首尾空白，最长 40 字，拒绝控制字符。 */
function cleanDisplayName(raw: string): { value?: string; error?: string } {
  const text = raw.trim()
  if ([...text].some((char) => /\p{Cc}/u.test(char))) {
    return { error: '显示名称不能包含换行、制表等控制字符。' }
  }
  if ([...text].length > DISPLAY_NAME_MAX) {
    return { error: `显示名称最多 ${DISPLAY_NAME_MAX} 个字符。` }
  }
  return { value: text }
}

async function saveEdit(): Promise<void> {
  if (editBusy.value) return
  editError.value = ''
  const display = cleanDisplayName(editDisplayName.value)
  if (display.error) {
    editError.value = display.error
    return
  }
  const baseUrl = editBaseUrl.value.trim()
  if (!/^https?:\/\//.test(baseUrl)) {
    editError.value = 'Base URL 需要以 http(s):// 开头。'
    return
  }
  const row = editRow.value
  const body: Record<string, string> = {}
  // 只回传真正改动的字段：内部 ID 永不回传；地址/密钥没改就不发，避免多余热载。
  if (row && display.value !== providerDisplayName(row)) body.display_name = display.value ?? ''
  if (row && baseUrl !== row.base_url) body.base_url = baseUrl
  if (row && editBilling.value !== providerBilling(row)) body.billing = editBilling.value
  const apiKey = editApiKey.value.trim()
  if (apiKey) body.api_key = apiKey
  if (!Object.keys(body).length) {
    editOpen.value = false
    return
  }
  editBusy.value = true
  try {
    await apiRequest('PUT', `config/providers/${encodeURIComponent(editName.value)}`, body)
    editOpen.value = false
    await loadProviders()
  } catch (error) {
    editError.value = error instanceof Error ? error.message : String(error)
  } finally {
    editBusy.value = false
  }
}

function askDelete(row: ModelProviderRow): void {
  deleteTarget.value = providerId(row)
  deleteDisplayName.value = providerDisplayName(row)
  deleteError.value = ''
}

function cancelDelete(): void {
  if (!deleteBusy.value) {
    deleteTarget.value = ''
    deleteDisplayName.value = ''
  }
  deleteError.value = ''
}

async function confirmDelete(): Promise<void> {
  if (deleteBusy.value || !deleteTarget.value) return
  deleteBusy.value = true
  deleteError.value = ''
  try {
    await apiRequest('DELETE', `config/providers/${encodeURIComponent(deleteTarget.value)}`)
    deleteTarget.value = ''
    deleteDisplayName.value = ''
    await refresh()
  } catch (error) {
    deleteError.value = error instanceof Error ? error.message : String(error)
  } finally {
    deleteBusy.value = false
  }
}

async function copyUrl(row: ModelProviderRow): Promise<void> {
  if (!row.base_url) return
  try {
    await navigator.clipboard.writeText(row.base_url)
  } catch {
    const input = document.createElement('textarea')
    input.value = row.base_url
    document.body.appendChild(input)
    input.select()
    document.execCommand('copy')
    input.remove()
  }
  copied.value = providerId(row)
  setTimeout(() => {
    if (copied.value === providerId(row)) copied.value = ''
  }, 1200)
}

// ── 渠道内模型（A10b：模型库并入渠道详情） ──

function toggleExpand(name: string): void {
  expanded.value = { ...expanded.value, [name]: !expanded.value[name] }
}

function openAddModel(provider: string): void {
  editing.value = null
  editorProvider.value = provider
  editorOpen.value = true
}

function openEditModel(model: LibraryModel): void {
  editing.value = model
  editorProvider.value = model.provider
  editorOpen.value = true
}

function onModelSaved(): void {
  editorOpen.value = false
  editing.value = null
}

const modelDeleteTarget = ref<LibraryModel | null>(null)
const modelDeleteBusy = ref(false)
const modelDeleteError = ref('')

/** 被用途绑定的用途中文名（非空 = 禁止删除，先改绑）。 */
const modelDeleteBoundRoles = computed(() =>
  modelDeleteTarget.value ? rolesBoundTo(modelDeleteTarget.value.ref) : [],
)

function askDeleteModel(model: LibraryModel): void {
  modelDeleteTarget.value = model
  modelDeleteError.value = ''
}

function cancelDeleteModel(): void {
  if (!modelDeleteBusy.value) modelDeleteTarget.value = null
  modelDeleteError.value = ''
}

/** 有绑定 → 不删，跳到用途配置改绑；无绑定 → 确认后删除。 */
async function confirmDeleteModel(): Promise<void> {
  const target = modelDeleteTarget.value
  if (!target || modelDeleteBusy.value) return
  if (modelDeleteBoundRoles.value.length) {
    modelDeleteTarget.value = null
    emit('open-purposes')
    return
  }
  modelDeleteBusy.value = true
  modelDeleteError.value = ''
  try {
    await deleteLibraryModel(target.ref)
    modelDeleteTarget.value = null
  } catch (error) {
    modelDeleteError.value = error instanceof Error ? error.message : String(error)
  } finally {
    modelDeleteBusy.value = false
  }
}
</script>

<template>
  <div class="mm-panel" data-testid="model-channels-panel">
    <div class="mm-head">
      <div>
        <h2 class="mm-title">渠道管理</h2>
        <p class="mm-sub">接入 OpenAI 兼容渠道，统一管理地址、密钥与模型。展开渠道即可增删模型、查看用途绑定。</p>
      </div>
      <div class="mm-head-actions">
        <button type="button" class="mm-btn mm-btn--ghost" :disabled="providersLoading" @click="refresh">
          {{ providersLoading ? '刷新中…' : '刷新' }}
        </button>
        <button type="button" class="mm-btn mm-btn--primary" data-testid="channel-add" @click="openAdd">
          ＋ 添加渠道
        </button>
      </div>
    </div>

    <div v-if="providersLoading && !providers.length" class="mm-card mm-empty">
      <div class="mm-empty-title">正在读取渠道…</div>
    </div>
    <div v-else-if="providersError && !providers.length" class="mm-card mm-empty">
      <div class="mm-empty-title">渠道面板暂不可达</div>
      <div class="mm-empty-sub">{{ providersError }}</div>
      <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="refresh">重试</button>
    </div>
    <div v-else-if="!providers.length" class="mm-card mm-empty">
      <div class="mm-empty-icon" aria-hidden="true">⛁</div>
      <div class="mm-empty-title">从接入第一个渠道开始</div>
      <div class="mm-empty-sub">添加渠道 → 拉取模型 → 勾选并补全标签/价格 → 在用途配置里绑定。</div>
      <div class="mm-empty-flow">
        <span class="mm-flow-step"><b>1</b>添加渠道</span>
        <span class="mm-flow-arrow">→</span>
        <span class="mm-flow-step"><b>2</b>勾选模型</span>
        <span class="mm-flow-arrow">→</span>
        <span class="mm-flow-step"><b>3</b>绑定用途</span>
      </div>
      <button type="button" class="mm-btn mm-btn--primary" @click="openAdd">＋ 添加第一个渠道</button>
      <div class="mm-hint" style="margin-top: 10px">完整密钥仅存本机环境配置，界面只显示设置状态。</div>
    </div>

    <template v-else>
      <div v-if="providersError" class="mm-banner mm-banner--err" role="alert">
        刷新没有成功，下面还是上次读取的渠道：{{ providersError }}
        <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="refresh">重试</button>
      </div>
      <div class="mm-ch-list" data-testid="model-channel-list">
      <div class="mm-list-caption">
        <span>{{ providers.length }} 个渠道 · {{ totalModels }} 个模型</span>
        <span class="mm-hint">拉取只得到候选，勾选后才加入渠道</span>
      </div>
      <article
        v-for="row in providers"
        :key="providerId(row)"
        class="mm-ch-row"
        :class="{ 'is-disabled': row.enabled === false }"
        data-testid="model-channel-row"
        :data-provider-id="providerId(row)"
      >
        <div class="mm-ch-name">
          <span class="mm-ch-avatar">{{ providerDisplayName(row).slice(0, 1).toUpperCase() }}</span>
          <div class="mm-ch-name-main">
            <div class="mm-ch-name-line">
              <span class="mm-ch-title" :title="channelTitleHover(row)">{{ providerDisplayName(row) }}</span>
              <span
                v-if="duplicatedNames.has(providerDisplayName(row))"
                class="mm-ch-id"
                :title="`内部 ID：${providerId(row)}`"
              >· {{ providerId(row) }}</span>
              <span class="mm-tag" :class="row.source === 'tracked' ? 'is-text' : 'is-other'">
                {{ row.source === 'tracked' ? '出厂预置' : '本机自建' }}
              </span>
              <span v-if="providerBilling(row) === 'plan'" class="mm-tag is-role" data-testid="channel-plan-tag">套餐</span>
              <span v-if="row.enabled === false" class="mm-tag is-warn" data-testid="channel-disabled-tag">已停用</span>
            </div>
            <div class="mm-ch-url" :title="row.base_url">{{ row.base_url }}</div>
          </div>
        </div>

        <div class="mm-ch-models">
          <button
            type="button"
            class="mm-link"
            :aria-expanded="expanded[providerId(row)] ? 'true' : 'false'"
            :data-testid="`channel-models-toggle-${providerId(row)}`"
            @click="toggleExpand(providerId(row))"
          >
            {{ libraryCount(providerId(row)) }} 个模型 {{ expanded[providerId(row)] ? '▴' : '▾' }}
          </button>
          <span class="mm-dim">{{ expanded[providerId(row)] ? '收起详情' : '展开详情' }}</span>
        </div>

        <div class="mm-ch-status">
          <button
            type="button"
            class="mm-switch"
            :class="{ 'is-on': row.enabled !== false }"
            :data-testid="`channel-enabled-toggle-${providerId(row)}`"
            :aria-pressed="row.enabled !== false ? 'true' : 'false'"
            :aria-label="row.enabled !== false ? `停用渠道 ${providerDisplayName(row)}` : `启用渠道 ${providerDisplayName(row)}`"
            :title="row.enabled !== false ? '点击停用渠道（保留配置与用途绑定，运行期不可用）' : '点击启用渠道'"
            :disabled="providerToggleBusy !== ''"
            @click="toggleProvider(row)"
          >
            <i class="mm-switch-dot" aria-hidden="true"></i>
            {{ row.enabled !== false ? '已启用' : '已停用' }}
          </button>
          <span class="mm-status">
            <i class="mm-dot" :class="row.api_key_set ? 'is-ok' : 'is-warn'"></i>
            {{ row.api_key_set ? '密钥已设' : '密钥未设' }}
          </span>
          <span class="mm-ch-balance" :class="{ 'mm-dim': !balances[providerId(row)] }">
            {{ balanceText(providerId(row)) }}
          </span>
          <span v-if="channelErrors(row).length" class="mm-status is-danger">
            <i class="mm-dot is-bad"></i>渠道异常
          </span>
        </div>

        <div class="mm-ch-actions">
          <button type="button" class="mm-icon-btn" title="拉取模型" aria-label="拉取模型" @click="openPull(row)">⭳</button>
          <button
            type="button"
            class="mm-icon-btn"
            title="查询余额"
            aria-label="查询余额"
            :disabled="balanceBusy === providerId(row)"
            @click="fetchBalance(providerId(row))"
          >{{ balanceBusy === providerId(row) ? '…' : '¥' }}</button>
          <button type="button" class="mm-icon-btn" title="复制地址" aria-label="复制地址" @click="copyUrl(row)">
            {{ copied === providerId(row) ? '✓' : '⧉' }}
          </button>
          <button type="button" class="mm-icon-btn" title="编辑" aria-label="编辑" @click="openEdit(row)">✎</button>
          <button type="button" class="mm-icon-btn is-danger" title="删除" aria-label="删除" @click="askDelete(row)">🗑</button>
        </div>

        <div v-if="channelErrors(row).length" class="mm-ch-health">
          <div class="mm-banner mm-banner--err" role="alert" data-testid="channel-health-alert">
            <div v-for="err in channelErrors(row)" :key="`${err.model}-${err.error_code}`">
              <b>{{ errorModelName(err) }}</b>：{{ healthText(err) }}
            </div>
          </div>
        </div>

        <div v-if="providerToggleErrors[providerId(row)]" class="mm-ch-health">
          <div
            class="mm-banner mm-banner--err"
            role="alert"
            :data-testid="`channel-toggle-error-${providerId(row)}`"
          >
            {{ providerToggleErrors[providerId(row)] }}
          </div>
        </div>

        <!-- 渠道详情：该渠道的模型（模型名 + 用途标签）；独立模型库页已并入这里 -->
        <section
          v-if="expanded[providerId(row)]"
          class="mm-ch-models-list"
          :data-testid="`channel-models-${providerId(row)}`"
        >
          <div class="mm-ch-models-head">
            <span class="mm-ch-models-title">该渠道的模型</span>
            <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="openAddModel(providerId(row))">
              ＋ 添加模型
            </button>
          </div>
          <div v-if="!modelsOfProvider(providerId(row)).length" class="mm-ch-models-empty">
            这个渠道还没有模型。可以「拉取模型」勾选，也可以手动添加。
          </div>
          <div v-else class="mm-ch-model-list">
            <div
              v-for="model in modelsOfProvider(providerId(row))"
              :key="model.ref"
              class="mm-ch-model"
              :class="{ 'is-disabled': model.enabled === false }"
              :data-model-ref="model.ref"
            >
              <div class="mm-ch-model-main">
                <span class="mm-model-name" :title="model.ref">{{ model.model }}</span>
                <span class="mm-tag" :class="categoryClass(model.category)">{{ model.category }}</span>
                <span v-if="model.enabled === false" class="mm-tag is-warn" data-testid="model-disabled-tag">已停用</span>
                <span
                  v-for="token in rolesBoundTo(model.ref)"
                  :key="token"
                  class="mm-tag is-role"
                  :title="`用途：${roleLabel(token)}`"
                >{{ roleLabel(token) }}</span>
                <span v-if="!rolesBoundTo(model.ref).length" class="mm-dim mm-ch-model-free">未被用途使用</span>
              </div>
              <div class="mm-ch-model-meta">
                <span class="mm-modality">
                  <span class="mm-mod">{{ model.input_modalities.join(' + ') || '—' }}</span>
                  <span class="mm-arrow" aria-hidden="true">→</span>
                  <span class="mm-mod">{{ model.output_modalities.join(' + ') || '—' }}</span>
                </span>
                <span class="mm-ch-model-price">{{ modelPriceSummary(model.price, providerBilling(row)) }}</span>
              </div>
              <div class="mm-row-actions">
                <button
                  type="button"
                  class="mm-switch mm-switch--sm"
                  :class="{ 'is-on': model.enabled !== false }"
                  :data-testid="`model-enabled-toggle-${model.ref}`"
                  :aria-pressed="model.enabled !== false ? 'true' : 'false'"
                  :aria-label="model.enabled !== false ? `停用模型 ${model.ref}` : `启用模型 ${model.ref}`"
                  :title="model.enabled !== false ? '停用该模型（保留标签与用途绑定，运行期不可用）' : '启用该模型'"
                  :disabled="modelToggleBusy !== ''"
                  @click="toggleModel(model)"
                >
                  <i class="mm-switch-dot" aria-hidden="true"></i>
                  {{ model.enabled !== false ? '已启用' : '已停用' }}
                </button>
                <button type="button" class="mm-icon-btn" title="编辑模型" aria-label="编辑模型" @click="openEditModel(model)">✎</button>
                <button type="button" class="mm-icon-btn is-danger" title="删除模型" aria-label="删除模型" @click="askDeleteModel(model)">🗑</button>
              </div>
              <div
                v-if="modelToggleErrors[model.ref]"
                class="mm-ch-model-error"
                role="alert"
                :data-testid="`model-toggle-error-${model.ref}`"
              >
                {{ modelToggleErrors[model.ref] }}
              </div>
            </div>
          </div>
        </section>
      </article>
      </div>
    </template>

    <ChannelPullDialog
      v-if="pullOpen"
      :provider="pullProvider"
      @close="closePull"
      @saved="onPullSaved"
    />

    <!-- 添加 / 编辑模型（默认带上所属渠道） -->
    <ModelEditorModal
      v-if="editorOpen"
      :key="editing?.ref ?? `new-${editorProvider}`"
      :model="editing"
      :default-provider="editorProvider"
      @close="editorOpen = false"
      @saved="onModelSaved"
    />

    <!-- 编辑渠道 -->
    <div v-if="editOpen" class="mm-modal-layer">
      <div class="mm-scrim" @click="closeEdit"></div>
      <div class="mm-modal mm-modal--sm" role="dialog" aria-modal="true" aria-label="编辑渠道">
        <div class="mm-modal-head">
          <span class="mm-modal-glyph" aria-hidden="true">✎</span>
          <span class="mm-modal-title">编辑渠道 · {{ editDisplayName.trim() || editName }}</span>
          <button type="button" class="mm-icon-btn mm-modal-x" aria-label="关闭" @click="closeEdit">✕</button>
        </div>
        <div class="mm-field">
          <label class="mm-label">显示名称</label>
          <input
            v-model="editDisplayName"
            class="mm-input"
            data-testid="channel-edit-display-name"
            maxlength="40"
            placeholder="如 Kimi 主力"
            autocomplete="off"
          />
        </div>
        <div class="mm-field">
          <label class="mm-label">计费方式</label>
          <div class="mm-chips" data-testid="channel-edit-billing">
            <button
              type="button"
              class="mm-chip"
              :aria-pressed="editBilling === 'api'"
              data-testid="channel-edit-billing-api"
              @click="editBilling = 'api'"
            >按量 API</button>
            <button
              type="button"
              class="mm-chip"
              :aria-pressed="editBilling === 'plan'"
              data-testid="channel-edit-billing-plan"
              @click="editBilling = 'plan'"
            >套餐</button>
          </div>
          <div class="mm-hint">套餐渠道不按 token 计价，只统计调用次数与 token，不算花费。</div>
        </div>
        <div class="mm-field">
          <label class="mm-label">Base URL<em>*</em></label>
          <input
            v-model="editBaseUrl"
            class="mm-input mm-input--mono"
            data-testid="channel-edit-base-url"
            autocomplete="off"
            spellcheck="false"
          />
        </div>
        <div class="mm-field">
          <label class="mm-label">API Key</label>
          <div class="mm-input-row">
            <input
              v-model="editApiKey"
              class="mm-input mm-input--mono"
              :type="editShowKey ? 'text' : 'password'"
              placeholder="留空 = 保留旧密钥"
              autocomplete="new-password"
            />
            <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="editShowKey = !editShowKey">
              {{ editShowKey ? '隐藏' : '显示' }}
            </button>
          </div>
        </div>
        <div v-if="editError" class="mm-banner mm-banner--err" role="alert">{{ editError }}</div>
        <div class="mm-modal-foot">
          <button type="button" class="mm-btn mm-btn--ghost" :disabled="editBusy" @click="closeEdit">取消</button>
          <button type="button" class="mm-btn mm-btn--primary" :disabled="editBusy" @click="saveEdit">
            {{ editBusy ? '保存中…' : '保存' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 删除渠道 -->
    <div v-if="deleteTarget" class="mm-modal-layer">
      <div class="mm-scrim" @click="cancelDelete"></div>
      <div class="mm-modal mm-modal--sm" role="dialog" aria-modal="true" aria-label="删除渠道">
        <div class="mm-modal-head">
          <span class="mm-modal-glyph is-danger" aria-hidden="true">!</span>
          <span class="mm-modal-title">删除渠道</span>
          <button type="button" class="mm-icon-btn mm-modal-x" aria-label="关闭" @click="cancelDelete">✕</button>
        </div>
        <p class="mm-modal-text">
          确定删除渠道 <b>{{ deleteDisplayName }}</b>（内部 ID <span class="mm-mono">{{ deleteTarget }}</span>）？该渠道下的 {{ libraryCount(deleteTarget) }} 个模型条目会一并移除。
        </p>
        <div class="mm-hint">仍被用途配置引用的渠道会被后端拒绝删除——请先改绑引用角色。</div>
        <div v-if="deleteError" class="mm-banner mm-banner--err" role="alert">{{ deleteError }}</div>
        <div class="mm-modal-foot">
          <button type="button" class="mm-btn mm-btn--ghost" :disabled="deleteBusy" @click="cancelDelete">取消</button>
          <button type="button" class="mm-btn mm-btn--danger" :disabled="deleteBusy" @click="confirmDelete">
            {{ deleteBusy ? '删除中…' : '确认删除' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 删除模型：被用途绑定时禁止删除，先改绑 -->
    <div v-if="modelDeleteTarget" class="mm-modal-layer">
      <div class="mm-scrim" @click="cancelDeleteModel"></div>
      <div class="mm-modal mm-modal--sm" role="dialog" aria-modal="true" aria-label="删除模型">
        <div class="mm-modal-head">
          <span class="mm-modal-glyph is-danger" aria-hidden="true">!</span>
          <span class="mm-modal-title">删除模型</span>
          <button type="button" class="mm-icon-btn mm-modal-x" aria-label="关闭" @click="cancelDeleteModel">✕</button>
        </div>
        <template v-if="modelDeleteBoundRoles.length">
          <p class="mm-modal-text">
            <span class="mm-mono">{{ modelDeleteTarget.ref }}</span> 仍被这些用途使用：
          </p>
          <div class="mm-banner mm-banner--warn" data-testid="model-delete-bound">
            先到「用途配置」改成别的模型，再回来删除。这里不会自动解绑，避免把正在用的用途改坏。
          </div>
          <ul class="mm-bound-list">
            <li v-for="token in modelDeleteBoundRoles" :key="token">
              <span class="mm-tag is-role">{{ roleLabel(token) }}</span>
              <span class="mm-mono mm-dim">{{ token }}</span>
            </li>
          </ul>
        </template>
        <template v-else>
          <p class="mm-modal-text">
            确定删除模型 <span class="mm-mono">{{ modelDeleteTarget.ref }}</span>？只移除标签与价格元数据，不会删除渠道或模型本身。
          </p>
        </template>
        <div v-if="modelDeleteError" class="mm-banner mm-banner--err" role="alert">{{ modelDeleteError }}</div>
        <div class="mm-modal-foot">
          <button type="button" class="mm-btn mm-btn--ghost" :disabled="modelDeleteBusy" @click="cancelDeleteModel">
            {{ modelDeleteBoundRoles.length ? '知道了' : '取消' }}
          </button>
          <button
            v-if="modelDeleteBoundRoles.length"
            type="button"
            class="mm-btn mm-btn--primary"
            data-testid="model-delete-rebind"
            @click="confirmDeleteModel"
          >去用途配置改绑</button>
          <button
            v-else
            type="button"
            class="mm-btn mm-btn--danger"
            :disabled="modelDeleteBusy"
            @click="confirmDeleteModel"
          >{{ modelDeleteBusy ? '删除中…' : '确认删除' }}</button>
        </div>
      </div>
    </div>
  </div>
</template>
