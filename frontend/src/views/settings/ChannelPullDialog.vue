<script setup lang="ts">
/**
 * 渠道拉取模型向导：连接 → 勾选模型 → 补全标签与价格 → 入库。
 *
 * - 新增渠道：步骤 1 保存渠道（POST /config/providers），随后拉取模型；
 *   拉取失败不影响渠道保存，可继续手动补模型。
 * - 已有渠道：直接从步骤 2 开始（GET /config/providers/{name}/models）。
 * - 拉取到的模型只是候选；只有被勾选的模型（步骤 3 确认）才加入该渠道。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { apiRequest } from '../../api/client'
import {
  fetchChannelModels,
  useChannelModelsCache,
  type ChannelModelsCache,
} from '../../stores/modelChannels'
import {
  CURRENCIES,
  INPUT_MODALITIES,
  MODEL_CATEGORIES,
  OUTPUT_MODALITIES,
  PRICE_FIELDS,
  channelPresets,
  channelPresetsReady,
  defaultModalities,
  emptyPrice,
  guessCategory,
  hasAnyPriceField,
  library,
  loadChannelPresets,
  loadProviders,
  lookupModelPrices,
  priceFromReference,
  providerBilling,
  providerDisplayName,
  providerId,
  providers,
  registryVendors,
  saveLibraryModels,
  type BillingMode,
  type ChannelPresetModelList,
  type ModelPrice,
  type ModelProviderRow,
  type PriceKey,
} from '../../stores/modelAdmin'

const props = defineProps<{ provider?: ModelProviderRow | null }>()
const emit = defineEmits<{ close: []; saved: [] }>()

const cache: ChannelModelsCache = useChannelModelsCache()
const existing = props.provider ?? null
const isNew = !existing
const step = ref<1 | 2 | 3>(isNew ? 1 : 2)
const activeName = ref(existing ? providerId(existing) : '')

interface PresetCard {
  key: string
  display: string
  baseUrl: string
  /** null = 来源不明（自定义/旧服务端注册表），按老行为试拉一次。 */
  modelList: ChannelPresetModelList | null
  kind: 'custom' | 'preset' | 'vendor'
}

const CUSTOM_CARD: PresetCard = {
  key: 'custom',
  display: '自定义',
  baseUrl: '',
  modelList: null,
  kind: 'custom',
}

/**
 * 预设卡：自定义固定第一，随后按服务端返回顺序平铺
 * （Kimi API、Kimi Code、DeepSeek API、Qwen API、Qwen Coding、GLM API、GLM Coding）。
 * 套餐与按量 API 是并列的普通预设，不做等级/推荐区分。
 * 旧服务端没有预设接口时退回服务商注册表；两者都取不到时只剩自定义卡。
 */
const presetCards = computed<PresetCard[]>(() => {
  const cards: PresetCard[] = [{ ...CUSTOM_CARD }]
  if (channelPresets.value.length) {
    for (const preset of channelPresets.value) {
      cards.push({
        key: preset.id,
        display: preset.label,
        baseUrl: preset.base_url,
        modelList: preset.model_list,
        kind: 'preset',
      })
    }
    return cards
  }
  // 预设接口还没落定时不先渲染注册表卡片，避免加载完又整体换一版。
  if (!channelPresetsReady.value) return cards
  for (const vendor of registryVendors.value) {
    if (!vendor.base_url_shape) continue
    cards.push({
      key: vendor.id,
      display: vendor.display || vendor.id,
      baseUrl: vendor.base_url_shape,
      modelList: null,
      kind: 'vendor',
    })
  }
  return cards
})

const selectedKey = ref('custom')
/** 建完渠道后的模型选择方式：strategy=api 才自动拉取，manual/none 只给候选 + 手填。 */
const modelSource = ref<ChannelPresetModelList | null>(null)

// ── 步骤 1：连接 ──
const formName = ref('')
const formDisplayName = ref('')
const formBaseUrl = ref('')
const formApiKey = ref('')
const formBilling = ref<BillingMode>('api')
const showKey = ref(false)
const formBusy = ref(false)
const formError = ref('')

/** 预设 label 带 Code/Coding 视为套餐（与 channel_presets.yaml 的 label 口径一致）。 */
function defaultBillingFor(label: string): BillingMode {
  return /code|coding/i.test(label) ? 'plan' : 'api'
}

/** 当前向导操作渠道的计费方式（新建看表单，已有看渠道行）。 */
const activeBilling = computed<BillingMode>(() => (
  existing ? providerBilling(existing) : formBilling.value
))

/** 内部 ID 已被占用时自动加序号（kimi → kimi_2），不用用户自己想名字。 */
function uniqueName(base: string): string {
  const used = new Set(providers.value.map((row) => providerId(row)))
  if (!used.has(base)) return base
  let index = 2
  while (used.has(`${base}_${index}`)) index += 1
  return `${base}_${index}`
}

function chooseCard(card: PresetCard): void {
  selectedKey.value = card.key
  modelSource.value = card.kind === 'custom' ? null : card.modelList
  formError.value = ''
  if (card.kind === 'custom') {
    formName.value = ''
    formDisplayName.value = ''
    formBaseUrl.value = ''
    formBilling.value = 'api'
    return
  }
  formName.value = uniqueName(card.key)
  formDisplayName.value = card.display
  formBaseUrl.value = card.baseUrl
  formBilling.value = defaultBillingFor(card.display)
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

function errText(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function validateNewChannel(): boolean {
  formError.value = ''
  const name = formName.value.trim()
  if (!/^[a-z0-9_]+$/.test(name)) {
    formError.value = '内部 ID 仅支持小写字母、数字与下划线（^[a-z0-9_]+$）。'
    return false
  }
  const display = cleanDisplayName(formDisplayName.value)
  if (display.error) {
    formError.value = display.error
    return false
  }
  if (!/^https?:\/\//.test(formBaseUrl.value.trim())) {
    formError.value = 'Base URL 需要以 http(s):// 开头。'
    return false
  }
  if (!formApiKey.value.trim()) {
    formError.value = 'API Key 不能为空。'
    return false
  }
  return true
}

async function createChannel(): Promise<boolean> {
  if (!validateNewChannel()) return false
  formBusy.value = true
  try {
    const name = formName.value.trim()
    const displayName = cleanDisplayName(formDisplayName.value).value ?? ''
    const body: Record<string, string> = {
      name,
      base_url: formBaseUrl.value.trim(),
      api_key: formApiKey.value.trim(),
      billing: formBilling.value,
    }
    // 显示名是纯展示字段：留空就不传，服务端回落内部 ID。
    if (displayName) body.display_name = displayName
    await apiRequest('POST', 'config/providers', body)
    activeName.value = name
    await loadProviders()
    return true
  } catch (error) {
    formError.value = errText(error)
    return false
  } finally {
    formBusy.value = false
  }
}

async function saveAndPull(): Promise<void> {
  if (formBusy.value) return
  if (!(await createChannel())) return
  const source = modelSource.value
  presetCandidates.value = source?.models ?? []
  pulled.value = [...presetCandidates.value]
  step.value = 2
  if (source && source.strategy !== 'api') {
    // manual/none（例如 endpoint=null）：不猜接口、不盲试拉取，直接给候选 + 手填。
    fetchState.value = 'manual'
    return
  }
  await pull()
}

async function saveOnly(): Promise<void> {
  if (formBusy.value) return
  if (await createChannel()) emit('saved')
}

// ── 步骤 2：选择模型 ──
const fetchState = ref<'idle' | 'loading' | 'ok' | 'error' | 'manual'>('idle')
const fetchError = ref('')
const pulled = ref<string[]>([])
/** 预设候选：manual/none 直接展示，拉取失败时兜底。 */
const presetCandidates = ref<string[]>([])
const customModels = ref<string[]>([])
const selected = ref<Set<string>>(new Set())
const pullQuery = ref('')
const customName = ref('')
const customError = ref('')

const inLibrary = computed(() => {
  const names = new Set<string>()
  for (const model of library.value) {
    if (model.provider === activeName.value) names.add(model.model)
  }
  return names
})

const allModels = computed(() => {
  const seen = new Set<string>()
  const names: string[] = []
  for (const name of [...pulled.value, ...customModels.value]) {
    if (seen.has(name)) continue
    seen.add(name)
    names.push(name)
  }
  return names
})

const visibleModels = computed(() => {
  const q = pullQuery.value.trim().toLowerCase()
  return allModels.value.filter((name) => !q || name.toLowerCase().includes(q))
})

const availableCount = computed(() => allModels.value.filter((name) => !inLibrary.value.has(name)).length)
const selectedCount = computed(() => selected.value.size)

async function pull(): Promise<void> {
  if (!activeName.value) return
  fetchState.value = 'loading'
  fetchError.value = ''
  await fetchChannelModels(cache, activeName.value, { refresh: true })
  const error = cache.errors[activeName.value] ?? ''
  if (error) {
    fetchState.value = 'error'
    fetchError.value = error
    // 拉取失败用预设候选兜底，仍保留手填入口。
    pulled.value = [...presetCandidates.value]
    return
  }
  pulled.value = [...(cache.models[activeName.value] ?? [])]
  fetchState.value = 'ok'
  const available = new Set([...pulled.value, ...customModels.value])
  selected.value = new Set([...selected.value].filter((name) => available.has(name)))
}

function toggleModel(name: string): void {
  if (inLibrary.value.has(name)) return
  const next = new Set(selected.value)
  if (next.has(name)) next.delete(name)
  else next.add(name)
  selected.value = next
}

function selectAll(): void {
  selected.value = new Set(allModels.value.filter((name) => !inLibrary.value.has(name)))
}

function selectNone(): void {
  selected.value = new Set()
}

function addCustom(): void {
  const name = customName.value.trim()
  customError.value = ''
  if (!name) {
    customError.value = '请输入模型名（调用参数名）。'
    return
  }
  if (allModels.value.includes(name)) {
    customError.value = '该模型已在清单中。'
    return
  }
  customModels.value = [...customModels.value, name]
  selected.value = new Set([...selected.value, name])
  customName.value = ''
}

// ── 步骤 3：标签与价格 ──
interface Draft {
  model: string
  category: string
  inputs: string[]
  outputs: string[]
  price: ModelPrice
}

const drafts = ref<Draft[]>([])
const batchCategory = ref('文本')
const saving = ref(false)
const saveError = ref('')
const priceLookupState = ref<'idle' | 'loading' | 'done'>('idle')
const priceLookupNote = ref('')

function makeDraft(name: string): Draft {
  const category = guessCategory(name)
  const defaults = defaultModalities(category)
  return {
    model: name,
    category,
    inputs: [...defaults.input],
    outputs: [...defaults.output],
    price: emptyPrice('CNY'),
  }
}

function draftPriceEmpty(draft: Draft): boolean {
  return !hasAnyPriceField(draft.price) && draft.price.currency === 'CNY'
}

async function fillReferencePrices(): Promise<void> {
  if (activeBilling.value === 'plan') return
  const unfilled = drafts.value.filter(draftPriceEmpty)
  if (!unfilled.length) return
  const models = unfilled.map((draft) => draft.model)
  if (!activeName.value || !models.length) return
  priceLookupState.value = 'loading'
  priceLookupNote.value = ''
  try {
    const result = await lookupModelPrices(activeName.value, models)
    let filled = 0
    for (const draft of unfilled) {
      const entry = result.prices?.[draft.model]
      if (!entry || !draftPriceEmpty(draft)) continue
      draft.price = priceFromReference(entry)
      filled += 1
    }
    if (result.available === false) {
      priceLookupNote.value = result.note || '参考价暂不可用，可手动填写。'
    } else if (filled > 0) {
      const rest = unfilled.length - filled
      priceLookupNote.value = `已从 ${result.source || 'models.dev'} 自动填入 ${filled} 个模型的参考价（美元标价，可修改）` +
        (rest > 0 ? `；其余 ${rest} 个未找到，可手动补全。` : '。')
    } else {
      priceLookupNote.value = '未找到这些模型的公开参考价，可手动填写。'
    }
  } catch (error) {
    priceLookupNote.value = `参考价获取失败：${errText(error)}（可手动填写）`
  } finally {
    priceLookupState.value = 'done'
  }
}

function setDraftCategory(draft: Draft, value: string): void {
  draft.category = value
  const defaults = defaultModalities(value)
  draft.inputs = [...defaults.input]
  draft.outputs = [...defaults.output]
}

function onCategorySelect(draft: Draft, event: Event): void {
  setDraftCategory(draft, (event.target as HTMLSelectElement).value)
}

function onBatchCategory(event: Event): void {
  batchCategory.value = (event.target as HTMLSelectElement).value
}

function applyBatchCategory(): void {
  for (const draft of drafts.value) setDraftCategory(draft, batchCategory.value)
}

function toggleDraftModality(draft: Draft, side: 'input' | 'output', value: string): void {
  const current = side === 'input' ? draft.inputs : draft.outputs
  const next = current.includes(value)
    ? current.filter((item) => item !== value)
    : [...current, value]
  if (side === 'input') draft.inputs = next
  else draft.outputs = next
}

function onDraftPrice(draft: Draft, key: PriceKey, event: Event): void {
  const raw = (event.target as HTMLInputElement).value
  const parsed = raw === '' ? null : Number(raw)
  draft.price = {
    ...draft.price,
    [key]: parsed !== null && Number.isFinite(parsed) && parsed >= 0 ? parsed : null,
  }
}

function onDraftCurrency(draft: Draft, event: Event): void {
  const currency = (event.target as HTMLSelectElement).value === 'USD' ? 'USD' : 'CNY'
  draft.price = { ...draft.price, currency }
}

function gotoStep3(): void {
  if (!selected.value.size) return
  const previous = new Map(drafts.value.map((draft) => [draft.model, draft]))
  drafts.value = [...selected.value].map((name) => previous.get(name) ?? makeDraft(name))
  step.value = 3
  priceLookupNote.value = ''
  priceLookupState.value = 'idle'
  if (activeBilling.value !== 'plan') void fillReferencePrices()
}

async function finish(): Promise<void> {
  if (saving.value) return
  saveError.value = ''
  const invalid = drafts.value.find((draft) => !draft.inputs.length || !draft.outputs.length)
  if (invalid) {
    saveError.value = `「${invalid.model}」至少需要选择一种输入模态和一种输出模态。`
    return
  }
  saving.value = true
  try {
    await saveLibraryModels(
      drafts.value.map((draft) => ({
        provider: activeName.value,
        model: draft.model,
        category: draft.category,
        input_modalities: draft.inputs,
        output_modalities: draft.outputs,
        price: { ...draft.price },
      })),
    )
    emit('saved')
  } catch (error) {
    saveError.value = errText(error)
  } finally {
    saving.value = false
  }
}

function close(): void {
  if (!formBusy.value && !saving.value) emit('close')
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') close()
}
onMounted(() => {
  document.addEventListener('keydown', onKeydown)
  if (isNew) void loadChannelPresets()
  else void pull()
})
onUnmounted(() => document.removeEventListener('keydown', onKeydown))
</script>

<template>
  <div class="mm-modal-layer">
    <div class="mm-scrim" @click="close"></div>
    <div class="mm-modal mm-modal--wide" role="dialog" aria-modal="true" aria-label="拉取模型">
      <div class="mm-modal-head">
        <span class="mm-modal-glyph" aria-hidden="true">⛁</span>
        <span class="mm-modal-title">{{ isNew ? '添加渠道' : `拉取模型 · ${existing ? providerDisplayName(existing) : ''}` }}</span>
        <button type="button" class="mm-icon-btn mm-modal-x" aria-label="关闭" @click="close">✕</button>
      </div>

      <div class="mm-steps">
        <div class="mm-step" :class="{ cur: step === 1, done: step > 1 }">
          <span class="no">{{ step > 1 ? '✓' : '1' }}</span>连接
        </div>
        <span class="mm-step-line"></span>
        <div class="mm-step" :class="{ cur: step === 2, done: step > 2 }">
          <span class="no">{{ step > 2 ? '✓' : '2' }}</span>选择模型
        </div>
        <span class="mm-step-line"></span>
        <div class="mm-step" :class="{ cur: step === 3 }">
          <span class="no">3</span>确认信息
        </div>
      </div>

      <!-- 步骤 1 · 连接 -->
      <div v-if="step === 1">
        <div class="mm-preset-grid" data-testid="channel-preset-grid">
          <button
            v-for="card in presetCards"
            :key="card.key"
            type="button"
            class="mm-preset-card"
            :class="{ 'is-active': selectedKey === card.key }"
            :data-testid="`channel-preset-${card.key}`"
            @click="chooseCard(card)"
          >
            <span class="mm-preset-name">{{ card.display }}</span>
            <span v-if="card.baseUrl" class="mm-preset-url" :title="card.baseUrl">{{ card.baseUrl }}</span>
          </button>
          <span
            v-if="presetCards.length <= 1 && channelPresetsReady"
            class="mm-hint"
            data-testid="vendor-presets-empty"
          >预设清单暂不可用</span>
        </div>

        <div class="mm-field">
          <label class="mm-label">内部 ID<em>*</em></label>
          <input
            v-model="formName"
            class="mm-input mm-input--mono"
            placeholder="如 siliconflow"
            autocomplete="off"
            data-testid="channel-form-id"
          />
        </div>
        <div class="mm-field">
          <label class="mm-label">显示名称</label>
          <input
            v-model="formDisplayName"
            class="mm-input"
            maxlength="40"
            placeholder="如 Kimi 主力"
            autocomplete="off"
            data-testid="channel-form-display-name"
          />
        </div>
        <div class="mm-field">
          <label class="mm-label">Base URL<em>*</em></label>
          <input
            v-model="formBaseUrl"
            class="mm-input mm-input--mono"
            placeholder="https://api.example.com/v1"
            autocomplete="off"
            spellcheck="false"
            data-testid="channel-form-base-url"
          />
        </div>
        <div class="mm-field">
          <label class="mm-label">API Key<em>*</em></label>
          <div class="mm-input-row">
            <input
              v-model="formApiKey"
              class="mm-input mm-input--mono"
              :type="showKey ? 'text' : 'password'"
              placeholder="sk-…"
              autocomplete="new-password"
              spellcheck="false"
              data-testid="channel-form-api-key"
            />
            <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="showKey = !showKey">
              {{ showKey ? '隐藏' : '显示' }}
            </button>
          </div>
        </div>
        <div class="mm-field">
          <label class="mm-label">计费方式</label>
          <div class="mm-chips" data-testid="channel-form-billing">
            <button
              type="button"
              class="mm-chip"
              :aria-pressed="formBilling === 'api'"
              data-testid="channel-billing-api"
              @click="formBilling = 'api'"
            >按量 API</button>
            <button
              type="button"
              class="mm-chip"
              :aria-pressed="formBilling === 'plan'"
              data-testid="channel-billing-plan"
              @click="formBilling = 'plan'"
            >套餐</button>
          </div>
          <div class="mm-hint">
            套餐渠道（如 Kimi Code、Qwen Coding、GLM Coding）不按 token 计价，只统计调用次数与 token，不算花费。
          </div>
        </div>

        <div v-if="formError" class="mm-banner mm-banner--err" role="alert">{{ formError }}</div>
        <div class="mm-modal-foot">
          <button type="button" class="mm-btn mm-btn--ghost" :disabled="formBusy" @click="saveOnly">仅保存渠道</button>
          <button type="button" class="mm-btn mm-btn--primary" :disabled="formBusy" @click="saveAndPull">
            {{ formBusy ? '连接中…' : '保存并拉取模型' }}
          </button>
        </div>
      </div>

      <!-- 步骤 2 · 选择模型 -->
      <div v-else-if="step === 2">
        <div v-if="fetchState === 'loading'" class="mm-banner mm-banner--info">
          正在连接渠道并拉取模型…
        </div>
        <div v-else-if="fetchState === 'error'" class="mm-banner mm-banner--err">
          <div>
            <div>拉取失败：{{ fetchError }}</div>
            <div class="mm-banner-actions">
              <button type="button" class="mm-btn mm-btn--danger mm-btn--sm" @click="pull">重试</button>
            </div>
          </div>
        </div>

        <div class="mm-pick-head">
          <label class="mm-search">
            <span aria-hidden="true">⌕</span>
            <input v-model="pullQuery" placeholder="搜索模型…" autocomplete="off" />
          </label>
          <button type="button" class="mm-chip mm-chip--filter" :aria-pressed="selectedCount > 0" @click="selectAll">
            全选可用（{{ availableCount }}）
          </button>
          <button type="button" class="mm-chip mm-chip--filter" @click="selectNone">清空</button>
          <span class="mm-pick-count">已选 {{ selectedCount }} / {{ allModels.length }}</span>
        </div>

        <div class="mm-custom-add">
          <input
            v-model="customName"
            class="mm-input mm-input--mono"
            placeholder="自定义模型名（调用参数名）"
            autocomplete="off"
            spellcheck="false"
            @keyup.enter="addCustom"
          />
          <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="addCustom">＋ 添加</button>
        </div>
        <div v-if="customError" class="mm-hint is-danger">{{ customError }}</div>

        <div class="mm-pick-list">
          <div v-if="fetchState === 'loading'" class="mm-empty mm-empty--compact">拉取中…</div>
          <div v-else-if="!visibleModels.length" class="mm-empty mm-empty--compact">
            {{ allModels.length ? '没有匹配的模型。' : '暂无模型' }}
          </div>
          <label
            v-for="name in visibleModels"
            :key="name"
            class="mm-pick-row"
            :class="{ 'is-locked': inLibrary.has(name) }"
          >
            <input
              type="checkbox"
              class="mm-check"
              :checked="selected.has(name)"
              :disabled="inLibrary.has(name)"
              @change="toggleModel(name)"
            />
            <span class="mm-pick-name" :title="name">{{ name }}</span>
            <span v-if="inLibrary.has(name)" class="mm-tag is-text">已在库</span>
            <span v-else class="mm-tag is-other">{{ guessCategory(name) }}</span>
          </label>
        </div>

        <div class="mm-modal-foot">
          <button type="button" class="mm-btn mm-btn--ghost" @click="close">取消</button>
          <button type="button" class="mm-btn mm-btn--primary" :disabled="!selectedCount" @click="gotoStep3">
            下一步 · 已选 {{ selectedCount }} 个
          </button>
        </div>
      </div>

      <!-- 步骤 3 · 确认信息 -->
      <div v-else>
        <div v-if="activeBilling === 'plan'" class="mm-banner mm-banner--info" data-testid="pull-plan-billing-note">
          该渠道计费方式为套餐：不填价格、不计算花费；添加后仍会统计调用次数与 token。
        </div>
        <template v-else>
          <div class="mm-banner mm-banner--info">
            补全类型、模态与价格（默认人民币，可切换美元；两币种分开统计、不换算）。留空显示「—」，不视为 0。
          </div>
          <div v-if="priceLookupState === 'loading'" class="mm-hint" data-testid="pull-price-lookup-loading">
            正在从 models.dev 获取参考价…
          </div>
          <div v-else-if="priceLookupNote" class="mm-hint" data-testid="pull-price-lookup-note">{{ priceLookupNote }}</div>
        </template>
        <div class="mm-batch-row">
          <span class="mm-hint">批量设置类型：</span>
          <select class="mm-input mm-input--select mm-input--small" :value="batchCategory" aria-label="批量类型" @change="onBatchCategory">
            <option v-for="item in MODEL_CATEGORIES" :key="item" :value="item">{{ item }}</option>
          </select>
          <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="applyBatchCategory">套用到全部</button>
        </div>

        <div class="mm-confirm-scroll">
          <div class="mm-confirm-table" :class="{ 'is-plan': activeBilling === 'plan' }">
            <div class="mm-confirm-head">
              <span>模型</span>
              <span>类型</span>
              <span>输入模态</span>
              <span>输出模态</span>
              <template v-if="activeBilling !== 'plan'">
                <span>币种</span>
                <span v-for="field in PRICE_FIELDS" :key="field.key" class="mm-price">{{ field.label }}</span>
              </template>
            </div>
            <div v-for="draft in drafts" :key="draft.model" class="mm-confirm-row">
              <span class="mm-confirm-name" :title="draft.model">{{ draft.model }}</span>
              <select class="mm-input mm-input--select mm-input--small" :value="draft.category" @change="onCategorySelect(draft, $event)">
                <option v-for="item in MODEL_CATEGORIES" :key="item" :value="item">{{ item }}</option>
              </select>
              <div class="mm-chips mm-chips--tight">
                <button
                  v-for="item in INPUT_MODALITIES"
                  :key="item"
                  type="button"
                  class="mm-chip mm-chip--tiny"
                  :aria-pressed="draft.inputs.includes(item)"
                  @click="toggleDraftModality(draft, 'input', item)"
                >{{ item }}</button>
              </div>
              <div class="mm-chips mm-chips--tight">
                <button
                  v-for="item in OUTPUT_MODALITIES"
                  :key="item"
                  type="button"
                  class="mm-chip mm-chip--tiny"
                  :aria-pressed="draft.outputs.includes(item)"
                  @click="toggleDraftModality(draft, 'output', item)"
                >{{ item }}</button>
              </div>
              <template v-if="activeBilling !== 'plan'">
                <select
                  class="mm-input mm-input--select mm-input--small"
                  :value="draft.price.currency"
                  :aria-label="`${draft.model} 币种`"
                  :data-testid="`draft-currency-${draft.model}`"
                  @change="onDraftCurrency(draft, $event)"
                >
                  <option v-for="item in CURRENCIES" :key="item.key" :value="item.key">{{ item.label }}</option>
                </select>
                <input
                  v-for="field in PRICE_FIELDS"
                  :key="field.key"
                  class="mm-input mm-input--price"
                  type="number"
                  min="0"
                  step="any"
                  placeholder="—"
                  :title="draft.price.off_peak ? '含谷时价（可在渠道模型里编辑）' : undefined"
                  :value="draft.price[field.key] ?? ''"
                  :data-testid="`draft-price-${draft.model}-${field.key}`"
                  @input="onDraftPrice(draft, field.key, $event)"
                />
              </template>
            </div>
          </div>
        </div>

        <div v-if="saveError" class="mm-banner mm-banner--err" role="alert">{{ saveError }}</div>
        <div class="mm-modal-foot">
          <button type="button" class="mm-btn mm-btn--ghost" :disabled="saving" @click="step = 2">上一步</button>
          <button type="button" class="mm-btn mm-btn--primary" :disabled="saving" @click="finish">
            {{ saving ? '写入中…' : `添加 ${drafts.length} 个模型` }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
