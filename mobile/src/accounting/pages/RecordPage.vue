<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import type { AccountingTransaction, AccountingType } from '../../api/accounting'
import { getTransaction } from '../../api/accounting'
import { categories, removeTransaction, saveTransaction } from '../../stores/accounting'
import {
  appendAmount, dayLabel, evalAmountMinor, formatMinor, hasOperator,
  minorToInput, todayIso,
} from '../format'
import { recordRecentCategory, resolveDefaultCategory } from '../categories'
import LedgerSegTabs from '../components/LedgerSegTabs.vue'
import CategoryGrid from '../components/CategoryGrid.vue'
import RecordKeypad from '../components/RecordKeypad.vue'
import DatePickerDialog from '../components/DatePickerDialog.vue'
import { readRecentCategoryIds } from '../categories'

const props = defineProps<{ recordId?: string | null }>()
const emit = defineEmits<{
  close: []
  saved: [date: string, isCreate: boolean]
}>()

const type = ref<AccountingType>('EXPENSE')
const amountInput = ref('')
const categoryId = ref('')
const date = ref(todayIso())
const note = ref('')
const editing = ref<AccountingTransaction | null>(null)
const loading = ref(!!props.recordId)
const errorText = ref('')
const showDatePicker = ref(false)
const recentIds = ref<string[]>([])
const categoryTouched = ref(false)
const savingNow = ref(false)
const resultMinor = computed(() => evalAmountMinor(amountInput.value))
const currentCategory = computed(() => categories.value.find((cat) => cat.id === categoryId.value))

function syncCategory(): void {
  categoryId.value = resolveDefaultCategory(
    categories.value, type.value, recentIds.value,
    categoryTouched.value ? categoryId.value : null,
  )
}

syncCategory()

async function loadRecent(): Promise<void> {
  recentIds.value = await readRecentCategoryIds(type.value)
  if (!categoryTouched.value) syncCategory()
}

onMounted(async () => {
  await loadRecent()
  if (props.recordId) {
    try {
      const txn = await getTransaction(props.recordId)
      editing.value = txn
      type.value = txn.type
      amountInput.value = minorToInput(txn.amount_minor)
      categoryId.value = txn.category_id
      date.value = txn.date
      note.value = txn.note
      categoryTouched.value = true
    } catch (e) {
      errorText.value = e instanceof Error ? e.message : String(e)
    } finally {
      loading.value = false
    }
  } else {
    syncCategory()
  }
})

watch(type, async () => {
  categoryTouched.value = false
  categoryId.value = ''
  await loadRecent()
})

watch(categories, () => {
  if (!categoryTouched.value && !editing.value) syncCategory()
}, { deep: true })

function switchType(index: number): void {
  type.value = index === 0 ? 'EXPENSE' : 'INCOME'
}

function onKey(key: string): void {
  amountInput.value = appendAmount(amountInput.value, key)
  errorText.value = ''
}

async function save(): Promise<void> {
  if (savingNow.value) return
  const minor = resultMinor.value
  if (minor === null || !categoryId.value) {
    errorText.value = '算式不完整 / 结果 ≤ 0 / 未选分类'
    return
  }
  savingNow.value = true
  try {
    const saved = await saveTransaction({
      type: type.value,
      amount: formatMinor(minor),
      category_id: categoryId.value,
      date: date.value,
      note: note.value.trim(),
    }, editing.value?.id)
    if (!saved) {
      errorText.value = '保存失败，请检查网络或分类是否有效'
      return
    }
    await recordRecentCategory(type.value, categoryId.value)
    emit('saved', date.value, !editing.value)
  } finally {
    savingNow.value = false
  }
}

async function remove(): Promise<void> {
  if (!editing.value) return
  if (!window.confirm('删除这笔记录？')) return
  if (await removeTransaction(editing.value.id)) emit('close')
  else errorText.value = '删除失败，请稍后重试'
}

function pickDate(next: string): void {
  date.value = next
  showDatePicker.value = false
}
</script>

<template>
  <section class="record-page">
    <header class="record-head">
      <button class="l-icon-btn" aria-label="关闭" @click="emit('close')">×</button>
      <strong style="flex:1;font-size:17px">{{ editing ? '编辑记录' : '记一笔' }}</strong>
      <button v-if="editing" class="l-icon-btn l-danger" aria-label="删除" @click="remove">🗑</button>
    </header>

    <div style="padding:0 16px">
      <LedgerSegTabs :options="['支出', '收入']" :selected="type === 'EXPENSE' ? 0 : 1" filled @select="switchType" />
    </div>

    <div class="amount-row">
      <span class="current-cat">{{ currentCategory ? `${currentCategory.emoji} ${currentCategory.name}` : '选分类' }}</span>
      <div style="flex:1" />
      <div class="amount-box" :class="{ income: type === 'INCOME' }">
        <template v-if="hasOperator(amountInput)">
          <strong class="expression">{{ amountInput }}</strong>
          <small v-if="resultMinor !== null">= {{ formatMinor(resultMinor, { symbol: true }) }}</small>
        </template>
        <template v-else>
          <span class="currency">¥</span>
          <strong>{{ amountInput || '0' }}</strong>
        </template>
      </div>
    </div>
    <p v-if="errorText" class="l-error" style="padding:0 20px 4px">{{ errorText }}</p>

    <div class="date-note-row">
      <button class="date-btn" @click="showDatePicker = true">{{ dayLabel(date).split(' · ').slice(-1)[0] }}</button>
      <input v-model="note" maxlength="200" placeholder="备注（选填，最多 200 字）" aria-label="备注" />
    </div>

    <div v-if="loading" class="l-empty">加载中…</div>
    <CategoryGrid v-else :categories="categories" :type="type" :selected-id="categoryId" @select="categoryId = $event; categoryTouched = true; errorText = ''" />
    <RecordKeypad @key="onKey" @backspace="amountInput = amountInput.slice(0, -1)" @clear="amountInput = ''" @save="save" />

    <DatePickerDialog
      v-if="showDatePicker" :date="date"
      @close="showDatePicker = false" @select="pickDate"
    />
  </section>
</template>

<style scoped>
.record-page {
  position: absolute; inset: 0; z-index: 20; display: flex; flex-direction: column;
  background: var(--l-bg); color: var(--l-ink); padding-top: var(--safe-top);
}
.record-head { display: flex; align-items: center; padding: 4px 12px 4px 4px; }
.amount-row { display: flex; align-items: center; padding: 10px 20px; min-height: 70px; }
.current-cat {
  padding: 7px 12px; border-radius: 18px; font-size: 13px; font-weight: 500;
  background: var(--l-primary-container); color: var(--l-on-primary-container);
  max-width: 42%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.amount-box { display: flex; align-items: flex-end; justify-content: flex-end; min-width: 0; }
.amount-box .currency { color: var(--l-sub); font-size: 17px; padding-bottom: 5px; margin-right: 4px; }
.amount-box > strong { font-size: 34px; line-height: 1.15; max-width: 52vw; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.amount-box.income > strong, .amount-box.income .expression { color: var(--l-income); }
.amount-box .expression { font-size: 25px; }
.amount-box small { color: var(--l-primary); font-size: 13px; font-weight: 600; margin-left: 8px; }
.date-note-row { display: flex; gap: 8px; padding: 4px 16px; }
.date-btn {
  flex: none; min-height: 44px; padding: 0 12px; border-radius: 10px;
  border: 1px solid var(--l-line); color: var(--l-sub); font-size: 12.5px;
}
.date-note-row input { flex: 1; min-width: 0; min-height: 44px; font-size: 13px; }
</style>
