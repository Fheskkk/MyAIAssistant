<script setup lang="ts">
import { computed } from 'vue'
import type { AccountingCategory, AccountingType } from '../../api/accounting'
import { categoryGroups, leafCategories, readRecentCategoryIds } from '../categories'
import { onMounted, ref, watch } from 'vue'

const props = defineProps<{
  categories: AccountingCategory[]
  type: AccountingType
  selectedId: string
}>()
const emit = defineEmits<{ select: [id: string] }>()

const recentIds = ref<string[]>([])
const groups = computed(() => categoryGroups(props.categories, props.type))
const leaves = computed(() => leafCategories(props.categories, props.type))
const recent = computed(() => recentIds.value
  .map((id) => leaves.value.find((cat) => cat.id === id))
  .filter((cat): cat is AccountingCategory => !!cat).slice(0, 8))

async function loadRecent(): Promise<void> {
  recentIds.value = await readRecentCategoryIds(props.type)
}

onMounted(loadRecent)
watch(() => props.type, loadRecent)
</script>

<template>
  <div class="category-scroll l-scroll" style="padding:0 14px 8px">
    <template v-if="recent.length">
      <strong class="group-title">最近使用</strong>
      <div class="cat-row">
        <button
          v-for="cat in recent" :key="cat.id" class="cat-item"
          :class="{ selected: selectedId === cat.id }" @click="emit('select', cat.id)"
        >
          <span class="cat-emoji">{{ cat.emoji }}</span>
          <span>{{ cat.name }}</span>
        </button>
      </div>
    </template>
    <section v-for="group in groups" :key="group.parent.id">
      <strong class="group-title">{{ group.parent.emoji }} {{ group.parent.name }}</strong>
      <div class="cat-row">
        <button
          v-for="cat in group.children" :key="cat.id" class="cat-item"
          :class="{ selected: selectedId === cat.id }" @click="emit('select', cat.id)"
        >
          <span class="cat-emoji">{{ cat.emoji }}</span>
          <span>{{ cat.name }}</span>
        </button>
      </div>
    </section>
  </div>
</template>

<style scoped>
.group-title { display: block; font-size: 13px; font-weight: 600; margin: 8px 0 4px; }
.cat-row { display: grid; grid-template-columns: repeat(4, 1fr); gap: 4px; }
.cat-item {
  min-width: 0; display: flex; flex-direction: column; align-items: center;
  gap: 3px; padding: 6px 2px; border-radius: 14px; color: var(--l-sub);
  font-size: 12px;
}
.cat-item.selected { background: var(--l-primary-container); color: var(--l-on-primary-container); font-weight: 600; }
.cat-emoji {
  width: 46px; height: 46px; display: grid; place-items: center;
  border-radius: 50%; background: var(--l-surface); font-size: 21px;
  border: 2px solid transparent;
}
.cat-item.selected .cat-emoji { border-color: var(--l-primary); }
.cat-item > span:last-child { max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
