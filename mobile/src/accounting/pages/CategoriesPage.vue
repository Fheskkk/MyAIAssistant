<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import type { AccountingCategory, AccountingType } from '../../api/accounting'
import {
  createCategory, deleteCategory, listCategories, moveCategory, updateCategory,
} from '../../api/accounting'
import { reloadAll, revision } from '../../stores/accounting'
import { categoryGroups } from '../categories'
import LedgerSegTabs from '../components/LedgerSegTabs.vue'
import EmojiBadge from '../components/EmojiBadge.vue'
import CategoryEditDialog from '../components/CategoryEditDialog.vue'

const emit = defineEmits<{ back: [] }>()
const type = ref<AccountingType>('EXPENSE')
const items = ref<AccountingCategory[]>([])
const loading = ref(true)
const busy = ref(false)
const errorText = ref('')
const expanded = ref<Record<string, boolean>>({})
const editing = ref<AccountingCategory | 'new-parent' | 'new-child' | null>(null)
const newParentId = ref<string | null>(null)

const groups = computed(() => categoryGroups(items.value, type.value, true))
const dialog = computed(() => {
  const value = editing.value
  if (!value) return null
  if (value === 'new-parent') {
    return { title: '新增一级分类', isParent: true, canDelete: false, count: 0 }
  }
  if (value === 'new-child') {
    return { title: '新增二级分类', isParent: false, canDelete: false, count: 0 }
  }
  const isParent = !value.parent_id
  const childIds = new Set(items.value.filter((cat) => cat.parent_id === value.id).map((cat) => cat.id))
  const count = items.value
    .filter((cat) => cat.id === value.id || childIds.has(cat.id))
    .reduce((sum, cat) => sum + (cat.record_count || 0), 0)
  return {
    title: `${isParent ? '编辑一级分类' : '编辑二级分类'}`,
    category: value, isParent, count,
    canDelete: !value.is_protected,
  }
})

async function load(): Promise<void> {
  loading.value = true
  try {
    const result = await listCategories(true)
    items.value = result.items
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

onMounted(load)

async function move(cat: AccountingCategory, direction: -1 | 1): Promise<void> {
  if (busy.value) return
  busy.value = true
  try {
    await moveCategory(cat.id, direction)
    await load()
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
    await load()
  } finally {
    busy.value = false
  }
}

async function save(name: string, emoji: string): Promise<void> {
  const value = editing.value
  if (!value) return
  busy.value = true
  errorText.value = ''
  try {
    if (value === 'new-parent') {
      await createCategory({ name, emoji, type: type.value, parent_id: null })
    } else if (value === 'new-child') {
      await createCategory({ name, emoji, type: type.value, parent_id: newParentId.value })
    } else {
      await updateCategory(value.id, { name, emoji })
    }
    editing.value = null
    revision.value += 1
    await Promise.all([load(), reloadAll()])
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}

async function remove(): Promise<void> {
  const value = editing.value
  if (!value || typeof value === 'string') return
  if (!window.confirm(`确认删除“${value.name}”？相关记录会转入同类型“其它”。`)) return
  busy.value = true
  try {
    await deleteCategory(value.id)
    editing.value = null
    revision.value += 1
    await Promise.all([load(), reloadAll()])
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}

function addChild(parent: AccountingCategory): void {
  newParentId.value = parent.id
  editing.value = 'new-child'
}
</script>

<template>
  <section class="l-page">
    <header class="l-subheader">
      <button class="l-icon-btn" aria-label="返回" @click="emit('back')">‹</button>
      <h1>分类管理</h1>
      <button class="l-icon-btn" aria-label="新增一级分类" @click="editing = 'new-parent'">＋</button>
    </header>
    <div style="padding:0 16px">
      <LedgerSegTabs
        :options="['支出', '收入']" :selected="type === 'EXPENSE' ? 0 : 1"
        @select="type = $event === 0 ? 'EXPENSE' : 'INCOME'"
      />
    </div>
    <p v-if="errorText" class="l-error">{{ errorText }}</p>
    <div class="l-scroll" style="padding-top:10px">
      <div v-if="loading" class="l-empty">加载中…</div>
      <article v-for="(group, parentIndex) in groups" :key="group.parent.id" class="l-card" style="padding:0">
        <div class="parent-row">
          <button class="parent-main" @click="editing = group.parent">
            <EmojiBadge :emoji="group.parent.emoji" :size="36" />
            <span style="flex:1;min-width:0">
              <strong style="display:block;font-size:15px">{{ group.parent.name }}</strong>
              <small class="l-muted" style="font-size:11px">
                {{ group.children.length }} 个二级分类 ·
                {{ (group.parent.record_count || 0) + group.children.reduce((n, c) => n + (c.record_count || 0), 0) }} 条记录
              </small>
            </span>
          </button>
          <button class="move-btn" :disabled="parentIndex === 0" aria-label="上移一级分类" @click="move(group.parent, -1)">↑</button>
          <button class="move-btn" :disabled="parentIndex === groups.length - 1" aria-label="下移一级分类" @click="move(group.parent, 1)">↓</button>
          <button class="move-btn" aria-label="新增二级分类" @click="addChild(group.parent)">＋</button>
          <button class="move-btn" :aria-label="expanded[group.parent.id] === false ? '展开' : '收起'" @click="expanded[group.parent.id] = expanded[group.parent.id] === false">
            {{ expanded[group.parent.id] === false ? '⌄' : '⌃' }}
          </button>
        </div>
        <div v-if="expanded[group.parent.id] !== false">
          <div v-for="(cat, childIndex) in group.children" :key="cat.id" class="child-row">
            <button class="child-main" @click="editing = cat">
              <EmojiBadge :emoji="cat.emoji" :size="30" />
              <span style="flex:1;text-align:left">{{ cat.name }}</span>
              <span class="l-muted" style="font-size:11px">{{ cat.record_count || 0 }} 条</span>
            </button>
            <button class="move-btn" :disabled="childIndex === 0" aria-label="上移二级分类" @click="move(cat, -1)">↑</button>
            <button class="move-btn" :disabled="childIndex === group.children.length - 1" aria-label="下移二级分类" @click="move(cat, 1)">↓</button>
          </div>
        </div>
      </article>
    </div>

    <CategoryEditDialog
      v-if="dialog" :title="dialog.title" :is-parent="dialog.isParent"
      :initial-name="dialog.category?.name" :initial-emoji="dialog.category?.emoji"
      :count="dialog.count" :can-delete="dialog.canDelete"
      @close="editing = null" @save="save" @delete="remove"
    />
  </section>
</template>

<style scoped>
.parent-row { display: flex; align-items: center; padding: 7px 6px 7px 14px; }
.parent-main { flex: 1; min-width: 0; display: flex; align-items: center; gap: 12px; text-align: left; }
.child-row { display: flex; align-items: center; padding: 5px 12px 5px 38px; }
.child-main { flex: 1; min-width: 0; display: flex; align-items: center; gap: 12px; font-size: 14px; }
.move-btn { width: 30px; height: 34px; color: var(--l-sub); font-size: 16px; }
.move-btn:disabled { opacity: 0.28; }
</style>
