<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import type { AccountingTransaction } from '../../api/accounting'
import { listTransactions } from '../../api/accounting'
import { categories, revision } from '../../stores/accounting'
import { dayLabel, formatMinor } from '../format'
import EmojiBadge from '../components/EmojiBadge.vue'

const props = defineProps<{ date: string }>()
const emit = defineEmits<{ back: []; edit: [id: string] }>()
const rows = ref<AccountingTransaction[]>([])
const loading = ref(true)
const errorText = ref('')
const categoryById = computed(() => new Map(categories.value.map((cat) => [cat.id, cat])))
const expense = computed(() => rows.value.filter((txn) => txn.type === 'EXPENSE')
  .reduce((sum, txn) => sum + txn.amount_minor, 0))
const income = computed(() => rows.value.filter((txn) => txn.type === 'INCOME')
  .reduce((sum, txn) => sum + txn.amount_minor, 0))

let serial = 0

async function load(): Promise<void> {
  const requestId = ++serial
  loading.value = true
  errorText.value = ''
  try {
    const next: AccountingTransaction[] = []
    let page = 1
    while (true) {
      const result = await listTransactions(props.date, props.date, '', page)
      if (requestId !== serial) return
      next.push(...result.items)
      if (!result.has_more) break
      page += 1
    }
    rows.value = next
  } catch (e) {
    if (requestId === serial) errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    if (requestId === serial) loading.value = false
  }
}

onMounted(load)
watch(() => props.date, load)
watch(revision, load)
</script>

<template>
  <section class="l-page">
    <header class="l-subheader">
      <button class="l-icon-btn" aria-label="返回" @click="emit('back')">‹</button>
      <div>
        <h1>{{ dayLabel(date) }}</h1>
        <small class="sub">
          <template v-if="expense">支出 {{ formatMinor(expense, { grouped: true }) }}</template>
          <template v-if="expense && income"> · </template>
          <template v-if="income">收入 {{ formatMinor(income, { grouped: true }) }}</template>
          <template v-if="!expense && !income">无收支</template>
        </small>
      </div>
    </header>
    <p v-if="errorText" class="l-error">{{ errorText }}</p>
    <div class="l-scroll">
      <div v-if="loading" class="l-empty">加载中…</div>
      <div v-else-if="!rows.length" class="l-empty">当天没有记录</div>
      <article v-else class="l-card" style="padding:0">
        <button
          v-for="txn in rows" :key="txn.id"
          style="width:100%;display:flex;align-items:center;gap:12px;padding:9px 16px;text-align:left"
          @click="emit('edit', txn.id)"
        >
          <EmojiBadge :emoji="categoryById.get(txn.category_id)?.emoji || '✨'" />
          <span style="flex:1;min-width:0">
            <strong style="display:block;font-size:14px;font-weight:500">{{ txn.category_name }}</strong>
            <small v-if="txn.note" class="l-muted" style="font-size:11.5px">{{ txn.note }}</small>
          </span>
          <strong :class="txn.type === 'EXPENSE' ? '' : 'l-income'">
            {{ txn.type === 'EXPENSE' ? '-' : '+' }}¥{{ formatMinor(txn.amount_minor, { grouped: true }) }}
          </strong>
        </button>
      </article>
    </div>
  </section>
</template>
