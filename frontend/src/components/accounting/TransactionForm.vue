<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  type AccountingCategory, type AccountingTransaction, type AccountingType,
  createTransaction, updateTransaction,
} from '../../api/accounting'
import { todayIso } from '../../accounting/format'

const props = defineProps<{
  categories: AccountingCategory[]
  transaction?: AccountingTransaction | null
  defaultType: AccountingType
}>()
const emit = defineEmits<{ saved: []; close: [] }>()

const type = ref<AccountingType>(props.transaction?.type ?? props.defaultType)
const amount = ref(props.transaction?.amount ?? '')
const date = ref(props.transaction?.date ?? todayIso())
const note = ref(props.transaction?.note ?? '')
const categoryId = ref(props.transaction?.category_id ?? '')
const saving = ref(false)
const error = ref('')
const amountTouched = ref(false)

/** 与后端一致：必须大于 0、最多两位小数、不超过 999,999,999.99 元。 */
const MAX_AMOUNT = 999999999.99
const amountError = computed(() => {
  const text = amount.value.trim()
  if (!text) return '请输入金额'
  if (!/^\d+(\.\d{1,2})?$/.test(text)) return '金额只能填数字，最多两位小数（如 25.80）'
  const value = Number(text)
  if (!Number.isFinite(value) || value <= 0) return '金额必须大于 0'
  if (value > MAX_AMOUNT) return '单笔金额不能超过 999,999,999.99 元'
  return ''
})
const canSave = computed(() => !amountError.value && !saving.value)

const leaves = computed(() => props.categories.filter(
  (c) => c.type === type.value && c.parent_id && !c.is_deleted))
const groups = computed(() => props.categories.filter(
  (c) => c.type === type.value && !c.parent_id && !c.is_deleted))
const selectedValid = computed(() => leaves.value.some((c) => c.id === categoryId.value))

function changeType(next: AccountingType): void {
  type.value = next
  categoryId.value = ''
  error.value = ''
}

async function save(): Promise<void> {
  error.value = ''
  if (!/^\d{4}-\d{2}-\d{2}$/.test(date.value)) {
    error.value = '请选择业务日期'
    return
  }
  if (!selectedValid.value) {
    error.value = '请选择二级分类'
    return
  }
  if (amountError.value) {
    amountTouched.value = true
    error.value = amountError.value
    return
  }
  saving.value = true
  try {
    const input = {
      type: type.value, amount: amount.value.trim(), category_id: categoryId.value,
      date: date.value, note: note.value.trim(),
    }
    if (props.transaction) await updateTransaction(props.transaction.id, input)
    else await createTransaction(input)
    emit('saved')
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <section class="modal-content accounting-form" role="dialog" aria-modal="true" aria-label="记一笔">
    <header class="form-head">
      <h2>{{ transaction ? '编辑账目' : '记一笔' }}</h2>
      <button type="button" class="icon-close" aria-label="关闭" @click="emit('close')">×</button>
    </header>

    <div class="type-switch" role="group" aria-label="收支类型">
      <button type="button" :class="{ active: type === 'EXPENSE' }" @click="changeType('EXPENSE')">支出</button>
      <button type="button" :class="{ active: type === 'INCOME' }" @click="changeType('INCOME')">收入</button>
    </div>

    <label class="field">
      <span>金额（元）</span>
      <input
        v-model="amount"
        inputmode="decimal"
        autocomplete="off"
        placeholder="0.00"
        aria-label="金额（元）"
        @input="amountTouched = true"
        @blur="amountTouched = true"
      />
    </label>
    <p v-if="(amountTouched || amount.trim()) && amountError" class="field-hint" role="alert">{{ amountError }}</p>
    <label class="field">
      <span>日期</span>
      <input v-model="date" type="date" aria-label="业务日期" />
    </label>
    <label class="field">
      <span>分类</span>
      <select v-model="categoryId" aria-label="二级分类">
        <option value="" disabled>请选择分类</option>
        <optgroup v-for="group in groups" :key="group.id" :label="`${group.emoji} ${group.name}`">
          <option v-for="leaf in leaves.filter((c) => c.parent_id === group.id)" :key="leaf.id" :value="leaf.id">
            {{ leaf.emoji }} {{ leaf.name }}
          </option>
        </optgroup>
      </select>
    </label>
    <label class="field">
      <span>备注</span>
      <input v-model="note" maxlength="200" placeholder="可选，最多 200 字" aria-label="备注" />
    </label>

    <p v-if="error" class="form-error" role="alert">{{ error }}</p>
    <footer class="form-actions">
      <button type="button" class="btn-sm" @click="emit('close')">取消</button>
      <button type="button" class="btn-sm btn-primary" :disabled="!canSave" @click="save">
        {{ saving ? '保存中…' : '保存' }}
      </button>
    </footer>
  </section>
</template>

<style scoped>
.accounting-form { width: min(30rem, calc(100vw - 2rem)); padding: 1.2rem; }
.form-head { display: flex; align-items: center; justify-content: space-between; }
.form-head h2 { margin: 0; font-size: 1.1rem; color: var(--text-hi); }
.icon-close { font-size: 1.5rem; color: var(--text-dim); width: 2rem; height: 2rem; }
.type-switch { display: grid; grid-template-columns: 1fr 1fr; gap: 0.4rem; margin: 1rem 0; }
.type-switch button { padding: 0.55rem; border: 1px solid var(--border); border-radius: 0.5rem; color: var(--text); }
.type-switch button.active { border-color: var(--accent); background: var(--chip-accent-bg); color: var(--text-hi); }
.field { display: grid; gap: 0.35rem; margin-bottom: 0.8rem; font-size: 0.78rem; color: var(--text-dim); }
.field input, .field select { width: 100%; background: var(--bg-1); color: var(--text-body); border: 1px solid var(--border); border-radius: 0.5rem; padding: 0.62rem 0.7rem; }
.form-error { color: var(--danger, #e0555a); font-size: 0.8rem; }
.field-hint { margin: -0.4rem 0 0.7rem; color: var(--danger, #e0555a); font-size: 0.75rem; }
.form-actions { display: flex; justify-content: flex-end; gap: 0.6rem; margin-top: 1rem; }
.btn-primary { border-color: var(--accent); background: var(--chip-accent-bg); color: var(--text-hi); }
</style>
