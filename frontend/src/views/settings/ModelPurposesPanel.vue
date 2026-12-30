<script setup lang="ts">
/**
 * 用途配置面板：为 Agent 的每项职责指定模型（候选 = 渠道里已添加的模型），
 * 选中后展示其模态与价格；语音配置（渠道 / tts-asr / 参数 / 试听）并入本面板。
 *
 * A10b：各模型用途统一为「先渠道、再模型」的两级下拉；不再有独立模型库页。
 */
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import RoleModelSelect from '../../components/RoleModelSelect.vue'
import EmbeddingSpacesCard from './EmbeddingSpacesCard.vue'
import RerankStatusCard from './RerankStatusCard.vue'
import SpeechServiceCard from './SpeechServiceCard.vue'
import ImageServiceCard from './ImageServiceCard.vue'
import {
  findLibraryModel,
  healthText,
  library,
  libraryGroups,
  loadRoles,
  modelPriceSummary,
  modelRefLabel,
  providerBilling,
  providerId,
  providers,
  rerankLibraryGroups,
  roleAvailability,
  roles,
  rolesError,
  rolesLoading,
  saveRole as persistRole,
  type LibraryModel,
} from '../../stores/modelAdmin'

const emit = defineEmits<{ 'open-channels': [] }>()
const props = defineProps<{ focusRole?: string }>()

/** 对话页提示条深链接带过来的用途角色（只认契约里的角色 token，防选择器注入）。 */
const focusRole = computed(() => (
  /^[a-z_]{1,32}$/.test(props.focusRole ?? '') ? props.focusRole ?? '' : ''
))
const rootEl = ref<HTMLElement | null>(null)

onMounted(async () => {
  if (!focusRole.value) return
  await nextTick()
  const card = rootEl.value?.querySelector<HTMLElement>(`[data-role="${focusRole.value}"]`)
  if (card && typeof card.scrollIntoView === 'function') {
    card.scrollIntoView({ block: 'center', behavior: 'smooth' })
  }
})

interface PurposeDef {
  token: string
  name: string
  icon: string
  desc: string
}

const PURPOSES: PurposeDef[] = [
  { token: 'chat', name: '主对话', icon: '💬', desc: '平时聊天时 AI 使用的模型' },
  { token: 'soul_refine', name: '灵魂提炼', icon: '🌙', desc: 'AI 从聊天和日记里慢慢沉淀自己的性格与想法 · 建议选更聪明的模型' },
  { token: 'soul_review', name: '灵魂复核', icon: '🔎', desc: '对影响较大的改动再独立核对一遍 · 没选时沿用「灵魂提炼」的模型' },
  { token: 'compress', name: '压缩', icon: '🗜', desc: '聊天内容太长时整理成摘要 · 保留重要信息和进度' },
  { token: 'injection_guard', name: '守卫', icon: '🛡', desc: '检查对话里有没有人诱导 AI 做不该做的事' },
  { token: 'task_runner', name: '任务执行', icon: '⚙', desc: 'AI 在后台自己处理任务和定时安排时用的模型' },
  { token: 'vision', name: '识图', icon: '👁', desc: '看懂图片和截图 · 给 AI 发图片前要先选它' },
  { token: 'embedding', name: '向量', icon: '🧩', desc: '把知识库和聊天记录整理成方便搜索的资料 · 更换后需要重新整理' },
  { token: 'rerank', name: '重排', icon: '🎯', desc: '搜索资料时把更相关的结果排在前面 · 没选或关闭时按普通顺序显示，不影响使用' },
]

interface PurposeRow extends PurposeDef {
  binding: string
  model: LibraryModel | null
}

const busy = ref('')
const errors = ref<Record<string, string>>({})
const ok = ref<Record<string, boolean>>({})
const okTimers = new Map<string, ReturnType<typeof setTimeout>>()

const purposeRows = computed<PurposeRow[]>(() =>
  PURPOSES.map((def) => {
    const binding = roles.value[def.token] ?? ''
    return { ...def, binding, model: findLibraryModel(binding) }
  }),
)

const rerankRow = computed(() => purposeRows.value.find((row) => row.token === 'rerank') ?? null)

/** 当前绑定指向已停用的渠道/模型时的明确原因（空串 = 未停用/未知）。 */
function bindingDisabledReason(row: PurposeRow): string {
  const binding = row.binding
  if (!binding) return ''
  const slash = binding.indexOf('/')
  const provider = slash > 0 ? binding.slice(0, slash) : (row.model?.provider ?? '')
  const providerRow = providers.value.find((item) => providerId(item) === provider)
  if (providerRow && providerRow.enabled === false) {
    return `当前选的渠道「${modelRefLabel(provider)}」已停用，这项功能暂时不可用；请到「渠道管理」重新启用该渠道，或改选其他模型。`
  }
  const model = row.model ?? findLibraryModel(binding)
  if (model && model.enabled === false) {
    return `当前选的模型「${modelRefLabel(binding)}」已停用，这项功能暂时不可用；请到「渠道管理」重新启用该模型，或改选其他模型。`
  }
  return ''
}

const disabledBindingReasons = computed<Record<string, string>>(() => {
  const out: Record<string, string> = {}
  for (const row of purposeRows.value) {
    const reason = bindingDisabledReason(row)
    if (reason) out[row.token] = reason
  }
  return out
})
/** 当前重排绑定不在「重排」分类（典型：旧配置里绑了聊天模型）。 */
const rerankWrongCategory = computed(() => {
  const row = rerankRow.value
  return Boolean(row?.binding && row.model && row.model.category !== '重排')
})
const rerankMissingModel = computed(() => {
  const row = rerankRow.value
  return Boolean(row?.binding && !row.model)
})
const rerankAvailability = computed<Record<string, unknown> | null>(() => {
  const raw = roleAvailability.value.rerank
  return raw && typeof raw === 'object' && !Array.isArray(raw)
    ? (raw as Record<string, unknown>)
    : null
})
const rerankRefreshKey = ref(0)
const rerankSelectRef = ref<{ open?: () => Promise<void> } | null>(null)

function setRerankSelect(el: unknown): void {
  rerankSelectRef.value = (el as { open?: () => Promise<void> } | null) ?? null
}
function openRerankSelect(): void {
  void rerankSelectRef.value?.open?.()
}
/** 页头刷新：角色绑定与重排状态一起重读（两者共同决定重排是否生效）。 */
function refreshAll(): void {
  void loadRoles()
  rerankRefreshKey.value += 1
}

function apiBody(error: unknown): Record<string, unknown> | null {
  const body = (error as { body?: unknown } | null)?.body
  return body && typeof body === 'object' && !Array.isArray(body)
    ? (body as Record<string, unknown>)
    : null
}

/** 保存被拒时的可读原因：重排优先解释分类错误；其余用错误体里的 detail
 *  （契约 {"error": "<code>", "detail": "<中文>"}）兜底，再回落到 ApiError.message。 */
function bindErrorText(token: string, error: unknown): string {
  const message = error instanceof Error ? error.message : String(error)
  const body = apiBody(error)
  const code = typeof body?.error === 'string' ? body.error : ''
  const detail = typeof body?.detail === 'string' ? body.detail : ''
  if (token !== 'rerank') return detail || message
  const category = typeof body?.category === 'string'
    ? body.category
    : typeof body?.model_category === 'string' ? body.model_category : ''
  if (code === 'wrong_category' || category) {
    const current = category ? `这个模型的类型是「${category}」，` : ''
    return `没有保存：${current}重排只能选类型为「重排」的模型。请把模型类型改为「重排」后重试，或改选其他重排模型。`
  }
  if (code === 'unbound') {
    return '没有保存：请先选一个类型为「重排」的模型。'
  }
  return detail || message
}

function modelTitle(row: PurposeRow): string {
  return row.model?.model ?? ''
}
function modelProvider(row: PurposeRow): string {
  return row.model?.provider ?? ''
}
function modelPrice(row: PurposeRow): string {
  if (!row.model) return ''
  const channel = providers.value.find((item) => providerId(item) === row.model?.provider)
  return modelPriceSummary(row.model.price, providerBilling(channel))
}
function modelIn(row: PurposeRow): string {
  return row.model?.input_modalities.join(' + ') ?? ''
}
function modelOut(row: PurposeRow): string {
  return row.model?.output_modalities.join(' + ') ?? ''
}
function modelHealthText(row: PurposeRow): string {
  return row.model ? healthText(row.model.health) : ''
}

function markOk(token: string): void {
  ok.value = { ...ok.value, [token]: true }
  const previous = okTimers.get(token)
  if (previous) clearTimeout(previous)
  okTimers.set(token, setTimeout(() => {
    ok.value = { ...ok.value, [token]: false }
    okTimers.delete(token)
  }, 1800))
}

async function bind(token: string, value: string): Promise<void> {
  if (busy.value) return
  busy.value = token
  errors.value = { ...errors.value, [token]: '' }
  ok.value = { ...ok.value, [token]: false }
  try {
    await persistRole(token, value)
    if (token === 'rerank') rerankRefreshKey.value += 1
    markOk(token)
  } catch (error) {
    errors.value = {
      ...errors.value,
      [token]: bindErrorText(token, error),
    }
  } finally {
    busy.value = ''
  }
}

onUnmounted(() => {
  for (const timer of okTimers.values()) clearTimeout(timer)
  okTimers.clear()
})
</script>

<template>
  <div ref="rootEl" class="mm-panel" data-testid="model-purposes-panel">
    <div class="mm-head">
      <div>
        <h2 class="mm-title">用途配置</h2>
        <p class="mm-sub">为每个功能选择使用的模型：先选渠道，再选模型；选好后会显示它支持的内容和价格。</p>
      </div>
      <div class="mm-head-actions">
        <button type="button" class="mm-btn mm-btn--ghost" :disabled="rolesLoading" @click="refreshAll">
          {{ rolesLoading ? '刷新中…' : '刷新' }}
        </button>
      </div>
    </div>

    <div v-if="rolesError" class="mm-banner mm-banner--err" role="alert">
      {{ rolesError }}
      <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="loadRoles">重试</button>
    </div>
    <div v-if="!library.length" class="mm-banner mm-banner--info">
      还没有可绑定的模型，暂时无法设置用途。请先到渠道管理拉取或添加模型，再回到这里选择。
      <button type="button" class="mm-link" @click="emit('open-channels')">去渠道管理添加 →</button>
    </div>

    <div class="mm-subhead">各功能使用的模型</div>
    <div class="mm-purpose-list">
      <template v-for="row in purposeRows" :key="row.token">
        <article
          class="mm-card mm-purpose"
          :class="{ 'is-hero': row.token === 'chat', 'is-focus': focusRole === row.token }"
          :data-role="row.token"
        >
          <div class="mm-purpose-top">
            <span class="mm-p-icon" aria-hidden="true">{{ row.icon }}</span>
            <div class="mm-p-main">
              <div class="mm-p-name">
                {{ row.name }}
                <span v-if="row.token === 'vision'" class="mm-tag is-vision">发图前置</span>
              </div>
              <div class="mm-p-desc">{{ row.desc }}</div>
            </div>
            <div class="mm-p-side">
              <RoleModelSelect
                :ref="row.token === 'rerank' ? setRerankSelect : undefined"
                :token="row.token"
                :label="row.name"
                :model-value="row.binding"
                :groups="row.token === 'rerank' ? rerankLibraryGroups : libraryGroups"
                :disabled="busy === row.token"
                :empty-hint="row.token === 'rerank'
                  ? '渠道里还没有类型为「重排」的模型——先去渠道管理加入，并把类型标为「重排」'
                  : undefined"
                @choose="bind(row.token, $event)"
                @add="emit('open-channels')"
              />
            </div>
          </div>

          <div v-if="row.model" class="mm-summary">
            <span class="mm-summary-name">{{ modelTitle(row) }}</span>
            <span class="mm-modality">
              <span class="mm-mod">{{ modelIn(row) }}</span>
              <span class="mm-arrow" aria-hidden="true">→</span>
              <span class="mm-mod">{{ modelOut(row) }}</span>
            </span>
            <span class="mm-summary-price">{{ modelPrice(row) }}</span>
            <span class="mm-summary-src">{{ modelProvider(row) }}</span>
          </div>
          <div v-else-if="row.binding" class="mm-summary-empty">
            当前选中的模型 <span class="mm-mono">{{ modelRefLabel(row.binding) }}</span> 不在渠道模型列表。请先到渠道管理添加该模型后重新选择，或直接改选其他已有模型；重新保存前保留原来的选择。
            <button type="button" class="mm-link" @click="emit('open-channels')">去渠道管理</button>
          </div>
          <div v-else class="mm-summary-empty">
            还没有选择模型——点右侧下拉，先选渠道再选模型；可选项来自渠道管理里已添加的模型。
          </div>

          <div
            v-if="row.token === 'rerank' && rerankWrongCategory"
            class="mm-banner mm-banner--warn"
            role="alert"
            data-testid="rerank-wrong-category"
          >
            当前绑定的模型不是重排模型，重排不会生效。它现在的类型是「{{ row.model?.category }}」；请重新选择一个类型为「重排」的模型。系统不会自动改动你的选择。
            <div class="mm-banner-actions">
              <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="openRerankSelect">重新选择</button>
            </div>
          </div>
          <div
            v-else-if="row.token === 'rerank' && rerankMissingModel"
            class="mm-banner mm-banner--warn"
            role="alert"
            data-testid="rerank-missing-model"
          >
            当前绑定的模型不在渠道模型列表，重排不会生效。请重新选择一个类型为「重排」的模型；系统不会自动改动你的选择。
            <div class="mm-banner-actions">
              <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="openRerankSelect">重新选择</button>
            </div>
          </div>
          <div
            v-if="row.token === 'rerank' && !rerankLibraryGroups.length"
            class="mm-banner mm-banner--info"
            data-testid="rerank-no-models"
          >
            重排下拉只接受类型为「重排」的模型，现在渠道里还没有这一类。请到渠道管理添加重排模型，并把它在模型编辑里的类型标为「重排」。
            <button type="button" class="mm-link" @click="emit('open-channels')">去渠道管理 →</button>
          </div>

          <div
            v-if="disabledBindingReasons[row.token]"
            class="mm-banner mm-banner--warn"
            role="alert"
            :data-testid="`purpose-disabled-alert-${row.token}`"
          >
            {{ disabledBindingReasons[row.token] }}
            <div class="mm-banner-actions">
              <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="emit('open-channels')">
                去渠道管理
              </button>
            </div>
          </div>

          <div
            v-if="row.model?.health && row.model.health.status !== 'ok'"
            class="mm-banner mm-banner--err"
            role="alert"
            data-testid="purpose-health-alert"
          >
            该模型当前不可用：{{ modelHealthText(row) }}
          </div>

          <div class="mm-p-status">
            <span v-if="busy === row.token" class="mm-hint">正在保存…</span>
            <span v-else-if="ok[row.token]" class="mm-ok">✓ 已保存</span>
            <span v-else class="mm-hint">{{ row.binding ? `当前：${modelRefLabel(row.binding)}` : '还没选' }}</span>
          </div>
          <div
            v-if="errors[row.token]"
            class="mm-banner mm-banner--err"
            role="alert"
            data-testid="role-save-error"
          >
            {{ errors[row.token] }}
          </div>
        </article>

        <RerankStatusCard
          v-if="row.token === 'rerank'"
          :binding="row.binding"
          :availability="rerankAvailability"
          :refresh-key="rerankRefreshKey"
          :show-rechoose="!rerankWrongCategory && !rerankMissingModel"
          @rechoose="openRerankSelect"
        />
      </template>
    </div>

    <div class="mm-subhead">语音配置</div>
    <SpeechServiceCard />

    <div class="mm-subhead">生图配置</div>
    <ImageServiceCard />

    <div class="mm-subhead">向量空间</div>
    <EmbeddingSpacesCard />
  </div>
</template>
