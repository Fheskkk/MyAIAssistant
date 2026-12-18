<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { AccountingCategory, AccountingType } from '../../api/accounting'
import { categoryGroups, orphanLeaves } from '../categories'
import type { HomeFilter } from '../home'
import LedgerSegTabs from './LedgerSegTabs.vue'

const props = defineProps<{ categories: AccountingCategory[]; initial: HomeFilter }>()
const emit = defineEmits<{ close: []; apply: [filter: HomeFilter] }>()

const type = ref<AccountingType | ''>(props.initial.type)
const keyword = ref(props.initial.keyword)
const selected = ref<string[] | null>(
  props.initial.categoryIds ? [...props.initial.categoryIds] : null,
)
const groups = computed(() => type.value ? categoryGroups(props.categories, type.value) : [])
const orphans = computed(() => type.value ? orphanLeaves(props.categories, type.value) : [])

watch(type, () => { selected.value = null })

function setType(index: number): void {
  type.value = index === 1 ? 'EXPENSE' : index === 2 ? 'INCOME' : ''
}

function toggleCategory(id: string): void {
  const current = selected.value
  if (current === null) {
    selected.value = [id]
  } else if (current.includes(id)) {
    selected.value = current.length === 1 ? null : current.filter((item) => item !== id)
  } else {
    selected.value = [...current, id]
  }
}

function reset(): void {
  type.value = ''
  keyword.value = ''
  selected.value = null
}

function apply(): void {
  emit('apply', { type: type.value, keyword: keyword.value.trim(), categoryIds: selected.value })
}
</script>

<template>
  <div class="l-scrim" @click.self="emit('close')">
    <section class="l-sheet" role="dialog" aria-modal="true" aria-label="筛选">
      <h2 style="margin:0 0 4px;font-size:16px">筛选</h2>
      <span class="l-field-label" style="margin-top:14px">类型</span>
      <LedgerSegTabs
        :options="['全部', '支出', '收入']"
        :selected="type === 'EXPENSE' ? 1 : type === 'INCOME' ? 2 : 0"
        @select="setType"
      />
      <template v-if="type">
        <span class="l-field-label">分类</span>
        <div class="l-chip-row">
          <button class="l-chip" :class="{ active: selected === null }" @click="selected = null">全部</button>
        </div>
        <div v-for="group in groups" :key="group.parent.id" style="margin-top:10px">
          <strong style="display:block;font-size:12px;margin-bottom:6px">
            {{ group.parent.emoji }} {{ group.parent.name }}
          </strong>
          <div class="l-chip-row">
            <button
              v-for="cat in group.children" :key="cat.id" class="l-chip"
              :class="{ active: selected?.includes(cat.id) }"
              @click="toggleCategory(cat.id)"
            >{{ cat.emoji }} {{ cat.name }}</button>
          </div>
        </div>
        <div v-if="orphans.length" class="l-chip-row" style="margin-top:10px">
          <button
            v-for="cat in orphans" :key="cat.id" class="l-chip"
            :class="{ active: selected?.includes(cat.id) }"
            @click="toggleCategory(cat.id)"
          >{{ cat.emoji }} {{ cat.name }}</button>
        </div>
      </template>
      <input
        v-model="keyword" class="l-text-input" style="margin-top:14px"
        placeholder="搜索备注关键词" aria-label="搜索备注关键词"
      />
      <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:10px">
        <button class="l-text-btn" @click="reset">重置</button>
        <button class="l-primary-btn" @click="apply">应用</button>
      </div>
      <p class="l-faint" style="text-align:center;font-size:11px;margin:8px 0 0">
        筛选作用于全部历史记录
      </p>
    </section>
  </div>
</template>
