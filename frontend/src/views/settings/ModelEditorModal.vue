<script setup lang="ts">
/**
 * 模型编辑器（自定义添加 / 编辑标签与价格）。
 * 模型名 = 调用参数名：创建后不可改名（改名即新模型），编辑态渠道与模型名锁定。
 * 价格带币种（缺省人民币，可改美元，不换算；人民币与美元分开统计）与可选谷时价；
 * 添加模型时可从 models.dev 自动填入参考价（美元标价）；套餐渠道不显示价格。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import {
  CURRENCIES,
  INPUT_MODALITIES,
  MODEL_CATEGORIES,
  OUTPUT_MODALITIES,
  PRICE_FIELDS,
  defaultModalities,
  emptyPrice,
  emptyPriceFields,
  hasAnyPriceField,
  library,
  lookupModelPrices,
  normalizeModelPrice,
  parsePriceText,
  priceFromReference,
  sanitizePriceText,
  providerBilling,
  providerId,
  providerDisplayName,
  providers,
  saveLibraryModel,
  type BillingMode,
  type LibraryModel,
  type ModelPrice,
  type PriceCurrency,
  type PriceFields,
  type PriceKey,
} from '../../stores/modelAdmin'

const props = defineProps<{
  model?: LibraryModel | null
  defaultProvider?: string
}>()
const emit = defineEmits<{ close: []; saved: [] }>()

const editing = props.model ?? null
const provider = ref(editing?.provider ?? props.defaultProvider ?? (providers.value[0] ? providerId(providers.value[0]) : ''))
const modelName = ref(editing?.model ?? '')
const category = ref(editing?.category ?? '文本')
const inputs = ref<string[]>([...(editing?.input_modalities?.length ? editing.input_modalities : defaultModalities(category.value).input)])
const outputs = ref<string[]>([...(editing?.output_modalities?.length ? editing.output_modalities : defaultModalities(category.value).output)])
const price = ref<ModelPrice>(editing ? normalizeModelPrice(editing.price) : emptyPrice('CNY'))
const offPeak = ref<PriceFields>(price.value.off_peak ? { ...price.value.off_peak } : emptyPriceFields())
/** 价格框里正在输入的原文（保留「0.」这类中间态），没输过的格子为空。 */
const priceText = ref<Partial<Record<PriceKey, string>>>({})
const offPeakText = ref<Partial<Record<PriceKey, string>>>({})
const showOffPeak = ref(Boolean(price.value.off_peak))
const priceTouched = ref(false)
const autoFilledModel = ref('')
const lookupBusy = ref(false)
const lookupNote = ref('')
const saving = ref(false)
const error = ref('')

const billing = computed<BillingMode>(() => {
  const row = providers.value.find((item) => providerId(item) === provider.value)
  return providerBilling(row)
})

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

function readPriceInput(event: Event): string {
  const target = event.target as HTMLInputElement
  const raw = sanitizePriceText(target.value)
  if (target.value !== raw) target.value = raw
  return raw
}

function onPriceInput(key: PriceKey, event: Event): void {
  const raw = readPriceInput(event)
  priceText.value = { ...priceText.value, [key]: raw }
  price.value = { ...price.value, [key]: parsePriceText(raw) }
  priceTouched.value = true
}

function onOffPeakInput(key: PriceKey, event: Event): void {
  const raw = readPriceInput(event)
  offPeakText.value = { ...offPeakText.value, [key]: raw }
  offPeak.value = { ...offPeak.value, [key]: parsePriceText(raw) }
  priceTouched.value = true
}

/** 离开输入框时按数字归一显示（如「0.」显示为「0」、只输「.」清空）。 */
function onPriceBlur(key: PriceKey): void {
  if (!(key in priceText.value)) return
  const { [key]: _removed, ...rest } = priceText.value
  priceText.value = rest
}

function onOffPeakBlur(key: PriceKey): void {
  if (!(key in offPeakText.value)) return
  const { [key]: _removed, ...rest } = offPeakText.value
  offPeakText.value = rest
}

function onCurrency(currency: PriceCurrency): void {
  if (price.value.currency === currency) return
  price.value = { ...price.value, currency }
  priceTouched.value = true
}

function toggleOffPeak(): void {
  showOffPeak.value = !showOffPeak.value
  priceTouched.value = true
  if (!showOffPeak.value) {
    offPeak.value = emptyPriceFields()
    offPeakText.value = {}
  }
}

async function fetchReference(auto = false): Promise<void> {
  if (billing.value === 'plan' || lookupBusy.value) return
  const name = modelName.value.trim()
  if (!provider.value || !name) {
    if (!auto) lookupNote.value = '先填写渠道与模型名再获取参考价。'
    return
  }
  if (auto && (priceTouched.value || hasAnyPriceField(price.value))) return
  if (!auto && hasAnyPriceField(price.value)) {
    lookupNote.value = '已填写价格，未覆盖；如需参考价请先清空要改的格子。'
    return
  }
  lookupBusy.value = true
  lookupNote.value = ''
  try {
    const result = await lookupModelPrices(provider.value, [name])
    const entry = result.prices?.[name]
    if (entry) {
      price.value = priceFromReference(entry)
      offPeak.value = price.value.off_peak ? { ...price.value.off_peak } : emptyPriceFields()
      priceText.value = {}
      offPeakText.value = {}
      showOffPeak.value = Boolean(price.value.off_peak)
      autoFilledModel.value = auto ? name : ''
      const currencyLabel = price.value.currency === 'USD' ? '美元' : '人民币'
      lookupNote.value = `已填入参考价（${currencyLabel}），可修改。`
    } else if (result.available === false) {
      lookupNote.value = result.note || '参考价暂不可用，可手动填写。'
    } else if (!auto) {
      lookupNote.value = '没找到这个模型的公开参考价，可手动填写。'
    }
  } catch (err) {
    if (!auto) lookupNote.value = `获取参考价失败：${err instanceof Error ? err.message : String(err)}`
  } finally {
    lookupBusy.value = false
  }
}

function onModelBlur(): void {
  if (!editing && !hasAnyPriceField(price.value) && !priceTouched.value) {
    void fetchReference(true)
  }
}

/** 自动填入参考价后改了模型名：价格不再对应当前模型，自动清空（手改过的价格保留）。 */
function onModelInput(): void {
  if (editing || !autoFilledModel.value || priceTouched.value) return
  if (modelName.value.trim() === autoFilledModel.value) return
  price.value = emptyPrice('CNY')
  offPeak.value = emptyPriceFields()
  priceText.value = {}
  offPeakText.value = {}
  showOffPeak.value = false
  autoFilledModel.value = ''
  lookupNote.value = ''
}

function savedPrice(): ModelPrice {
  if (billing.value === 'plan') {
    return editing ? normalizeModelPrice(editing.price) : emptyPrice('CNY')
  }
  return {
    currency: price.value.currency,
    input: price.value.input,
    output: price.value.output,
    cache_write: price.value.cache_write,
    cache_hit_5m: price.value.cache_hit_5m,
    cache_hit_1h: price.value.cache_hit_1h,
    off_peak: showOffPeak.value && hasAnyPriceField(offPeak.value) ? { ...offPeak.value } : null,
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
    error.value = '请至少选择一种能输入的内容和一种能输出的内容。'
    return
  }
  const refValue = `${provider.value}/${name}`
  if (!editing && library.value.some((item) => item.ref === refValue)) {
    error.value = `该渠道里已存在 ${refValue}，直接编辑它即可。`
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
        price: savedPrice(),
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
            <option v-for="item in providers" :key="item.name" :value="providerId(item)">{{ providerDisplayName(item) }}</option>
          </select>
        </div>
        <div class="mm-field">
          <label class="mm-label">模型名<em>*</em></label>
          <input
            v-model="modelName"
            class="mm-input mm-input--mono"
            :disabled="!!editing"
            placeholder="如 qwen3-vl-plus"
            autocomplete="off"
            spellcheck="false"
            data-testid="model-editor-name"
            @input="onModelInput"
            @blur="onModelBlur"
          />
        </div>
      </div>
      <div class="mm-hint" style="margin-top: -8px">
        填写服务商提供的模型名称（如 qwen3-vl-plus）{{ editing ? '；添加后不能改名' : '' }}。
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
        <label class="mm-label">可输入<em>*</em></label>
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
        <label class="mm-label">可输出<em>*</em></label>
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

      <div v-if="billing === 'plan'" class="mm-form-sec" data-testid="model-plan-billing-note">
        <div class="mm-form-sec-title">价格</div>
        <div class="mm-hint">该渠道计费方式为套餐：不按用量计价，不计算花费；仍会记录调用次数和用量。</div>
      </div>

      <div v-else class="mm-form-sec">
        <div class="mm-form-sec-title">价格 · 每百万用量单位（留空显示 —，不视为 0）</div>
        <div class="mm-price-toolbar">
          <div class="mm-chips">
            <button
              v-for="item in CURRENCIES"
              :key="item.key"
              type="button"
              class="mm-chip"
              :aria-pressed="price.currency === item.key"
              :data-testid="`model-price-currency-${item.key}`"
              @click="onCurrency(item.key)"
            >{{ item.label }}</button>
          </div>
          <button
            type="button"
            class="mm-btn mm-btn--ghost mm-btn--sm"
            :disabled="lookupBusy"
            data-testid="model-price-lookup"
            @click="fetchReference(false)"
          >{{ lookupBusy ? '获取中…' : '获取参考价' }}</button>
        </div>
        <div class="mm-hint">
          币种只改单位，不换算数字；人民币与美元分开统计。参考价来自公开价目表（美元标价）。
        </div>
        <div v-if="lookupNote" class="mm-hint" data-testid="model-price-lookup-note">{{ lookupNote }}</div>
        <div class="mm-price-grid">
          <div v-for="field in PRICE_FIELDS" :key="field.key">
            <label class="mm-price-label">{{ field.label }}</label>
            <input
              class="mm-input mm-input--price"
              type="text"
              inputmode="decimal"
              placeholder="—"
              :value="priceText[field.key] ?? price[field.key] ?? ''"
              :data-testid="`model-price-${field.key}`"
              @input="onPriceInput(field.key, $event)"
              @blur="onPriceBlur(field.key)"
            />
          </div>
        </div>
        <button
          type="button"
          class="mm-link mm-offpeak-toggle"
          data-testid="model-offpeak-toggle"
          :aria-pressed="showOffPeak"
          @click="toggleOffPeak"
        >{{ showOffPeak ? '− 收起谷时价' : '＋ 添加谷时价（可选，DeepSeek 分时计价）' }}</button>
        <template v-if="showOffPeak">
          <div class="mm-hint">
            谷时价：DeepSeek 北京时间周一至周五 9:00–12:00、14:00–18:00 为峰时（中国法定节假日除外），其余为谷时；
            谷时未填的格子沿用标准价。
          </div>
          <div class="mm-price-grid">
            <div v-for="field in PRICE_FIELDS" :key="`off-${field.key}`">
              <label class="mm-price-label">{{ field.label }}（谷时）</label>
              <input
                class="mm-input mm-input--price"
                type="text"
                inputmode="decimal"
                placeholder="—"
                :value="offPeakText[field.key] ?? offPeak[field.key] ?? ''"
                :data-testid="`model-offpeak-${field.key}`"
                @input="onOffPeakInput(field.key, $event)"
                @blur="onOffPeakBlur(field.key)"
              />
            </div>
          </div>
        </template>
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
