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
  INPUT_MODALITIES,
  MODEL_CATEGORIES,
  OUTPUT_MODALITIES,
  PRICE_FIELDS,
  defaultModalities,
  emptyPrice,
  guessCategory,
  library,
  loadProviders,
  providersLoading,
  registryVendors,
  saveLibraryModels,
  type ModelPrice,
  type ModelProviderRow,
  type PriceKey,
  type RegistryVendor,
} from '../../stores/modelAdmin'

const props = defineProps<{ provider?: ModelProviderRow | null }>()
const emit = defineEmits<{ close: []; saved: [] }>()

const cache: ChannelModelsCache = useChannelModelsCache()
const existing = props.provider ?? null
const isNew = !existing
const step = ref<1 | 2 | 3>(isNew ? 1 : 2)
const activeName = ref(existing?.name ?? '')

// 常用服务商快捷按钮：只取后端注册表里带 Base URL 的厂商，注册表取不到时没有预设。
const vendorPresets = computed(() => registryVendors.value.filter((vendor) => vendor.base_url_shape))

// ── 步骤 1：连接 ──
const formName = ref('')
const formBaseUrl = ref('')
const formApiKey = ref('')
const showKey = ref(false)
const formBusy = ref(false)
const formError = ref('')

function applyVendor(vendor: RegistryVendor): void {
  if (!vendor.base_url_shape) return
  formName.value = vendor.id
  formBaseUrl.value = vendor.base_url_shape
  formError.value = ''
}

function errText(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function validateNewChannel(): boolean {
  formError.value = ''
  const name = formName.value.trim()
  if (!/^[a-z0-9_]+$/.test(name)) {
    formError.value = '渠道名仅支持小写字母、数字与下划线（^[a-z0-9_]+$）。'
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
    await apiRequest('POST', 'config/providers', {
      name,
      base_url: formBaseUrl.value.trim(),
      api_key: formApiKey.value.trim(),
    })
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
  step.value = 2
  await pull()
}

async function saveOnly(): Promise<void> {
  if (formBusy.value) return
  if (await createChannel()) emit('saved')
}

// ── 步骤 2：选择模型 ──
const fetchState = ref<'idle' | 'loading' | 'ok' | 'error'>('idle')
const fetchError = ref('')
const pulled = ref<string[]>([])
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
    pulled.value = []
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

function makeDraft(name: string): Draft {
  const category = guessCategory(name)
  const defaults = defaultModalities(category)
  return {
    model: name,
    category,
    inputs: [...defaults.input],
    outputs: [...defaults.output],
    price: emptyPrice(),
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

function gotoStep3(): void {
  if (!selected.value.size) return
  const previous = new Map(drafts.value.map((draft) => [draft.model, draft]))
  drafts.value = [...selected.value].map((name) => previous.get(name) ?? makeDraft(name))
  step.value = 3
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
  if (!isNew) void pull()
})
onUnmounted(() => document.removeEventListener('keydown', onKeydown))
</script>

<template>
  <div class="mm-modal-layer">
    <div class="mm-scrim" @click="close"></div>
    <div class="mm-modal mm-modal--wide" role="dialog" aria-modal="true" aria-label="拉取模型">
      <div class="mm-modal-head">
        <span class="mm-modal-glyph" aria-hidden="true">⛁</span>
        <span class="mm-modal-title">{{ isNew ? '添加渠道' : `拉取模型 · ${existing?.name}` }}</span>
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
        <div class="mm-field">
          <label class="mm-label">渠道名称</label>
          <input v-model="formName" class="mm-input" placeholder="如 siliconflow（留空不可，渠道名创建后锁定）" autocomplete="off" />
          <div class="mm-hint">^[a-z0-9_]+$ · 小写字母 / 数字 / 下划线</div>
        </div>
        <div class="mm-field">
          <label class="mm-label">Base URL<em>*</em></label>
          <input v-model="formBaseUrl" class="mm-input mm-input--mono" placeholder="https://api.example.com/v1" autocomplete="off" spellcheck="false" />
          <div class="mm-vendor-row">
            <span class="mm-hint">常用服务商：</span>
            <button
              v-for="vendor in vendorPresets"
              :key="vendor.id"
              type="button"
              class="mm-chip mm-chip--tiny"
              @click="applyVendor(vendor)"
            >{{ vendor.display }}</button>
            <span v-if="!vendorPresets.length && !providersLoading" class="mm-hint" data-testid="vendor-presets-empty">厂商清单暂时取不到，请检查后端配置；也可以直接手动填写 Base URL。</span>
          </div>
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
            />
            <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="showKey = !showKey">
              {{ showKey ? '隐藏' : '显示' }}
            </button>
          </div>
          <div class="mm-hint">密钥仅存本机环境配置，界面不回显完整值。</div>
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
              <span class="mm-hint">渠道已保存；也可以直接手动添加模型。</span>
            </div>
          </div>
        </div>
        <div v-else-if="fetchState === 'ok'" class="mm-banner mm-banner--ok">
          连接成功，拉取到 {{ pulled.length }} 个模型。请勾选要加入该渠道的模型。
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
            {{ allModels.length ? '没有匹配的模型。' : '没有拉取到模型——可重试，或在上方手动补一个。' }}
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

        <div class="mm-hint" style="margin-top: 8px">
          仅勾选的模型会加入该渠道；未勾选的保持离线，下次可再次拉取。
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
        <div class="mm-banner mm-banner--info">
          补全类型、模态与价格（元 / 百万 tokens）。留空的字段在渠道模型里显示为「—」，不会被视为 0。
        </div>
        <div class="mm-batch-row">
          <span class="mm-hint">批量设置类型：</span>
          <select class="mm-input mm-input--select mm-input--small" :value="batchCategory" aria-label="批量类型" @change="onBatchCategory">
            <option v-for="item in MODEL_CATEGORIES" :key="item" :value="item">{{ item }}</option>
          </select>
          <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="applyBatchCategory">套用到全部</button>
        </div>

        <div class="mm-confirm-scroll">
          <div class="mm-confirm-table">
            <div class="mm-confirm-head">
              <span>模型</span>
              <span>类型</span>
              <span>输入模态</span>
              <span>输出模态</span>
              <span v-for="field in PRICE_FIELDS" :key="field.key" class="mm-price">{{ field.label }}</span>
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
              <input
                v-for="field in PRICE_FIELDS"
                :key="field.key"
                class="mm-input mm-input--price"
                type="number"
                min="0"
                step="0.1"
                placeholder="—"
                :value="draft.price[field.key] ?? ''"
                @input="onDraftPrice(draft, field.key, $event)"
              />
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
