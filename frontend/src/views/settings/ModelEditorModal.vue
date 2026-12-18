<script setup lang="ts">
/**
 * 模型编辑器（自定义添加 / 编辑标签与价格）。
 * 模型名 = 调用参数名：创建后不可改名（改名即新模型），编辑态渠道与模型名锁定。
 */
import { onMounted, onUnmounted, ref } from 'vue'
import {
  INPUT_MODALITIES,
  MODEL_CATEGORIES,
  OUTPUT_MODALITIES,
  PRICE_FIELDS,
  defaultModalities,
  emptyPrice,
  library,
  providers,
  saveLibraryModel,
  type LibraryModel,
  type ModelPrice,
  type PriceKey,
} from '../../stores/modelAdmin'

const props = defineProps<{
  model?: LibraryModel | null
  defaultProvider?: string
}>()
const emit = defineEmits<{ close: []; saved: [] }>()

const editing = props.model ?? null
const provider = ref(editing?.provider ?? props.defaultProvider ?? providers.value[0]?.name ?? '')
const modelName = ref(editing?.model ?? '')
const category = ref(editing?.category ?? '文本')
const inputs = ref<string[]>([...(editing?.input_modalities?.length ? editing.input_modalities : defaultModalities(category.value).input)])
const outputs = ref<string[]>([...(editing?.output_modalities?.length ? editing.output_modalities : defaultModalities(category.value).output)])
const price = ref<ModelPrice>(editing ? { ...editing.price } : emptyPrice())
const saving = ref(false)
const error = ref('')

function close(): void {
  if (!saving.value) emit('close')
}

function onCategoryChange(): void {
  if (editing) return
  const defaults = defaultModalities(category.value)
  inputs.value = [...defaults.input]
  outputs.value = [...defaults.output]
}

function toggleModality(side: 'input' | 'output', value: string): void {
  const current = side === 'input' ? inputs.value : outputs.value
  const next = current.includes(value)
    ? current.filter((item) => item !== value)
    : [...current, value]
  if (side === 'input') inputs.value = next
  else outputs.value = next
}

function onPriceInput(key: PriceKey, event: Event): void {
  const raw = (event.target as HTMLInputElement).value
  const parsed = raw === '' ? null : Number(raw)
  price.value = {
    ...price.value,
    [key]: parsed !== null && Number.isFinite(parsed) && parsed >= 0 ? parsed : null,
  }
}

async function save(): Promise<void> {
  if (saving.value) return
  error.value = ''
  const name = modelName.value.trim()
  if (!provider.value) {
    error.value = '请选择所属渠道；没有渠道时先去「渠道管理」添加。'
    return
  }
  if (!name) {
    error.value = '请填写模型名（它同时是调用参数名）。'
    return
  }
  if (!inputs.value.length || !outputs.value.length) {
    error.value = '请至少选择一种输入模态和一种输出模态。'
    return
  }
  const refValue = `${provider.value}/${name}`
  if (!editing && library.value.some((item) => item.ref === refValue)) {
    error.value = `模型库中已存在 ${refValue}，直接编辑它即可。`
    return
  }
  saving.value = true
  try {
    await saveLibraryModel(
      {
        provider: provider.value,
        model: name,
        category: category.value,
        input_modalities: inputs.value,
        output_modalities: outputs.value,
        price: { ...price.value },
      },
      editing?.ref,
    )
    emit('saved')
  } catch (err) {
    error.value = err instanceof Error ? err.message : String(err)
  } finally {
    saving.value = false
  }
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') close()
}
onMounted(() => document.addEventListener('keydown', onKeydown))
onUnmounted(() => document.removeEventListener('keydown', onKeydown))
</script>

<template>
  <div class="mm-modal-layer">
    <div class="mm-scrim" @click="close"></div>
    <div class="mm-modal mm-modal--md" role="dialog" aria-modal="true" aria-label="模型编辑器">
      <div class="mm-modal-head">
        <span class="mm-modal-glyph" aria-hidden="true">✦</span>
        <span class="mm-modal-title">{{ editing ? '编辑模型' : '自定义模型' }}</span>
        <button type="button" class="mm-icon-btn mm-modal-x" aria-label="关闭" @click="close">✕</button>
      </div>

      <div class="mm-form-grid">
        <div class="mm-field">
          <label class="mm-label">所属渠道<em>*</em></label>
          <select v-model="provider" class="mm-input" :disabled="!!editing">
            <option value="" disabled>选择渠道…</option>
            <option v-for="item in providers" :key="item.name" :value="item.name">{{ item.name }}</option>
          </select>
        </div>
        <div class="mm-field">
          <label class="mm-label">模型名（调用参数名）<em>*</em></label>
          <input
            v-model="modelName"
            class="mm-input mm-input--mono"
            :disabled="!!editing"
            placeholder="如 qwen3-vl-plus"
            autocomplete="off"
            spellcheck="false"
          />
        </div>
      </div>
      <div class="mm-hint" style="margin-top: -8px">
        模型名即调用参数名，展示与调用同名、不做映射{{ editing ? '；创建后不可改名' : '' }}。
      </div>

      <div class="mm-field" style="margin-top: 14px">
        <label class="mm-label">模型类型</label>
        <div class="mm-chips">
          <button
            v-for="item in MODEL_CATEGORIES"
            :key="item"
            type="button"
            class="mm-chip"
            :aria-pressed="category === item"
            @click="category = item; onCategoryChange()"
          >{{ item }}</button>
        </div>
      </div>

      <div class="mm-field">
        <label class="mm-label">输入模态<em>*</em></label>
        <div class="mm-chips">
          <button
            v-for="item in INPUT_MODALITIES"
            :key="item"
            type="button"
            class="mm-chip"
            :aria-pressed="inputs.includes(item)"
            @click="toggleModality('input', item)"
          >{{ item }}</button>
        </div>
      </div>

      <div class="mm-field">
        <label class="mm-label">输出模态<em>*</em></label>
        <div class="mm-chips">
          <button
            v-for="item in OUTPUT_MODALITIES"
            :key="item"
            type="button"
            class="mm-chip"
            :aria-pressed="outputs.includes(item)"
            @click="toggleModality('output', item)"
          >{{ item }}</button>
        </div>
      </div>

      <div class="mm-form-sec">
        <div class="mm-form-sec-title">价格 · 元 / 百万 tokens（留空显示 —，不视为 0）</div>
        <div class="mm-price-grid">
          <div v-for="field in PRICE_FIELDS" :key="field.key">
            <label class="mm-price-label">{{ field.label }}</label>
            <input
              class="mm-input mm-input--price"
              type="number"
              min="0"
              step="0.1"
              placeholder="—"
              :value="price[field.key] ?? ''"
              @input="onPriceInput(field.key, $event)"
            />
          </div>
        </div>
      </div>

      <div v-if="error" class="mm-banner mm-banner--err" role="alert">{{ error }}</div>

      <div class="mm-modal-foot">
        <button type="button" class="mm-btn mm-btn--ghost" :disabled="saving" @click="close">取消</button>
        <button type="button" class="mm-btn mm-btn--primary" :disabled="saving" @click="save">
          {{ saving ? '保存中…' : '保存模型' }}
        </button>
      </div>
    </div>
  </div>
</template>
