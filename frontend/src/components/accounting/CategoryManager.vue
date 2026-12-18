<script setup lang="ts">
import { computed, ref } from 'vue'
import {
  type AccountingCategory, type AccountingType,
  createCategory, deleteCategory, updateCategory,
} from '../../api/accounting'

const props = defineProps<{ categories: AccountingCategory[] }>()
const emit = defineEmits<{ changed: []; close: [] }>()

const type = ref<AccountingType>('EXPENSE')
const parentId = ref('')
const name = ref('')
const emoji = ref('✨')
const editing = ref<AccountingCategory | null>(null)
const busy = ref(false)
const error = ref('')

const active = computed(() => props.categories.filter((c) => !c.is_deleted && c.type === type.value))
const groups = computed(() => active.value.filter((c) => !c.parent_id))
const leaves = computed(() => active.value.filter((c) => c.parent_id))

function resetForm(): void {
  editing.value = null
  name.value = ''
  emoji.value = '✨'
  parentId.value = ''
  error.value = ''
}

function edit(category: AccountingCategory): void {
  editing.value = category
  name.value = category.name
  emoji.value = category.emoji
  parentId.value = category.parent_id ?? ''
}

async function save(): Promise<void> {
  if (!name.value.trim()) {
    error.value = '请填写分类名称'
    return
  }
  busy.value = true
  error.value = ''
  try {
    if (editing.value) {
      await updateCategory(editing.value.id, { name: name.value.trim(), emoji: emoji.value.trim() })
    } else {
      await createCategory({
        name: name.value.trim(), emoji: emoji.value.trim() || '✨', type: type.value,
        parent_id: parentId.value || null,
      })
    }
    resetForm()
    emit('changed')
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}

async function remove(category: AccountingCategory): Promise<void> {
  if (!window.confirm(`删除分类“${category.name}”？相关记录会转入同类型的“其它”。`)) return
  busy.value = true
  try {
    await deleteCategory(category.id)
    if (editing.value?.id === category.id) resetForm()
    emit('changed')
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section class="modal-content category-manager" role="dialog" aria-modal="true" aria-label="分类管理">
    <header class="head">
      <h2>分类管理</h2>
      <button type="button" class="close" aria-label="关闭" @click="emit('close')">×</button>
    </header>
    <div class="tabs">
      <button type="button" :class="{ active: type === 'EXPENSE' }" @click="type = 'EXPENSE'; resetForm()">支出</button>
      <button type="button" :class="{ active: type === 'INCOME' }" @click="type = 'INCOME'; resetForm()">收入</button>
    </div>

    <div class="category-columns">
      <div v-for="group in groups" :key="group.id" class="group">
        <div class="group-head">
          <span>{{ group.emoji }} {{ group.name }}</span>
          <span class="row-actions">
            <button type="button" class="link" @click="edit(group)">改名</button>
            <button type="button" class="link danger" @click="remove(group)">删除</button>
          </span>
        </div>
        <div v-for="leaf in leaves.filter((c) => c.parent_id === group.id)" :key="leaf.id" class="leaf">
          <span>{{ leaf.emoji }} {{ leaf.name }}</span>
          <span class="row-actions">
            <button type="button" class="link" @click="edit(leaf)">改名</button>
            <button type="button" class="link danger" @click="remove(leaf)">删除</button>
          </span>
        </div>
      </div>
    </div>

    <form class="editor" @submit.prevent="save">
      <h3>{{ editing ? `编辑：${editing.name}` : '新增分类' }}</h3>
      <div class="form-grid">
        <label>图标<input v-model="emoji" maxlength="16" aria-label="分类图标" /></label>
        <label>名称<input v-model="name" maxlength="32" aria-label="分类名称" /></label>
        <label v-if="!editing">上级分类
          <select v-model="parentId" aria-label="上级分类">
            <option value="">作为一级分类</option>
            <option v-for="group in groups" :key="group.id" :value="group.id">{{ group.name }}</option>
          </select>
        </label>
      </div>
      <p v-if="error" class="error" role="alert">{{ error }}</p>
      <div class="actions">
        <button v-if="editing" type="button" class="btn-sm" @click="resetForm">取消编辑</button>
        <button type="submit" class="btn-sm btn-primary" :disabled="busy">{{ busy ? '处理中…' : '保存分类' }}</button>
      </div>
    </form>
  </section>
</template>

<style scoped>
.category-manager { width: min(46rem, calc(100vw - 2rem)); max-height: 86vh; overflow: auto; padding: 1.2rem; }
.head { display: flex; justify-content: space-between; align-items: center; }
.head h2 { margin: 0; font-size: 1.1rem; }
.close { font-size: 1.5rem; color: var(--text-dim); }
.tabs { display: flex; gap: .5rem; margin: 1rem 0; }
.tabs button { padding: .4rem 1rem; border: 1px solid var(--border); border-radius: .5rem; }
.tabs button.active { border-color: var(--accent); background: var(--chip-accent-bg); }
.category-columns { display: grid; grid-template-columns: repeat(auto-fill, minmax(18rem, 1fr)); gap: .7rem; }
.group { border: 1px solid var(--border); border-radius: .6rem; padding: .65rem; background: var(--bg-1); }
.group-head { display: flex; justify-content: space-between; font-weight: 600; color: var(--text-hi); margin-bottom: .35rem; }
.leaf { display: flex; justify-content: space-between; padding: .3rem 0 .3rem .8rem; font-size: .85rem; }
.row-actions { display: flex; gap: .45rem; }
.link { color: var(--text-dim); font-size: .75rem; }
.link.danger { color: var(--danger, #e0555a); }
.editor { margin-top: 1rem; border-top: 1px solid var(--border); padding-top: .8rem; }
.editor h3 { font-size: .9rem; }
.form-grid { display: grid; grid-template-columns: 6rem 1fr 1fr; gap: .6rem; }
.form-grid label { display: grid; gap: .3rem; font-size: .75rem; color: var(--text-dim); }
.form-grid input, .form-grid select { background: var(--bg-1); border: 1px solid var(--border); border-radius: .45rem; padding: .5rem; color: var(--text-body); }
.error { color: var(--danger, #e0555a); font-size: .8rem; }
.actions { display: flex; justify-content: flex-end; gap: .5rem; }
.btn-primary { border-color: var(--accent); background: var(--chip-accent-bg); }
@media (max-width: 640px) { .form-grid { grid-template-columns: 1fr 1fr; } }
</style>
