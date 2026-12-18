<script setup lang="ts">
/**
 * 模型库面板：全部已入库模型（模型名 = 调用参数名）+ 标签（类型/模态）与
 * 五档价格。支持搜索、类型/渠道筛选、自定义添加、编辑与删除。
 */
import { computed, ref, watch } from 'vue'
import ModelEditorModal from './ModelEditorModal.vue'
import {
  MODEL_CATEGORIES,
  PRICE_FIELDS,
  deleteLibraryModel,
  formatPrice,
  library,
  libraryError,
  libraryLoading,
  loadLibrary,
  providers,
  roles,
  type LibraryModel,
} from '../../stores/modelAdmin'

const props = defineProps<{ providerFilter?: string }>()

const query = ref('')
const category = ref('全部')
const provider = ref(props.providerFilter ?? '')
const editorOpen = ref(false)
const editing = ref<LibraryModel | null>(null)

watch(
  () => props.providerFilter,
  (value) => {
    provider.value = value ?? ''
  },
)

const filtered = computed(() => {
  const q = query.value.trim().toLowerCase()
  return library.value.filter((model) => {
    if (category.value !== '全部' && model.category !== category.value) return false
    if (provider.value && model.provider !== provider.value) return false
    if (q && !model.model.toLowerCase().includes(q) && !model.provider.toLowerCase().includes(q)) return false
    return true
  })
})

const deleteTarget = ref<LibraryModel | null>(null)
const deleteBusy = ref(false)
const deleteError = ref('')

const boundRoles = computed(() => {
  const target = deleteTarget.value?.ref
  if (!target) return []
  return Object.entries(roles.value)
    .filter(([, refValue]) => refValue === target)
    .map(([token]) => token)
})

function categoryClass(value: string): string {
  if (value === '视觉') return 'is-vision'
  if (value === '语音') return 'is-voice'
  if (value === '向量') return 'is-vector'
  if (value === '文本') return 'is-text'
  return 'is-other'
}

function openAdd(): void {
  editing.value = null
  editorOpen.value = true
}

function openEdit(model: LibraryModel): void {
  editing.value = model
  editorOpen.value = true
}

function onSaved(): void {
  editorOpen.value = false
  editing.value = null
}

function askDelete(model: LibraryModel): void {
  deleteTarget.value = model
  deleteError.value = ''
}

function cancelDelete(): void {
  if (!deleteBusy.value) deleteTarget.value = null
  deleteError.value = ''
}

async function confirmDelete(): Promise<void> {
  if (deleteBusy.value || !deleteTarget.value) return
  deleteBusy.value = true
  deleteError.value = ''
  try {
    await deleteLibraryModel(deleteTarget.value.ref)
    deleteTarget.value = null
  } catch (error) {
    deleteError.value = error instanceof Error ? error.message : String(error)
  } finally {
    deleteBusy.value = false
  }
}

function clearFilters(): void {
  query.value = ''
  category.value = '全部'
  provider.value = ''
}
</script>

<template>
  <div class="mm-panel" data-testid="model-library-panel">
    <div class="mm-head">
      <div>
        <h2 class="mm-title">模型库</h2>
        <p class="mm-sub">全部已添加模型。展示名即调用参数名，二者不做映射；标签与价格落本机配置。</p>
      </div>
      <div class="mm-head-actions">
        <button type="button" class="mm-btn mm-btn--ghost" :disabled="libraryLoading" @click="loadLibrary">
          {{ libraryLoading ? '刷新中…' : '刷新' }}
        </button>
        <button type="button" class="mm-btn mm-btn--primary" data-testid="library-add" @click="openAdd">
          ＋ 自定义模型
        </button>
      </div>
    </div>

    <div class="mm-card mm-toolbar">
      <label class="mm-search">
        <span aria-hidden="true">⌕</span>
        <input v-model="query" placeholder="搜索模型名或渠道…" autocomplete="off" />
      </label>
      <div class="mm-chips">
        <button
          type="button"
          class="mm-chip mm-chip--filter"
          :aria-pressed="category === '全部'"
          @click="category = '全部'"
        >全部</button>
        <button
          v-for="item in MODEL_CATEGORIES"
          :key="item"
          type="button"
          class="mm-chip mm-chip--filter"
          :aria-pressed="category === item"
          @click="category = item"
        >{{ item }}</button>
      </div>
      <select v-model="provider" class="mm-input mm-input--select mm-channel-filter" aria-label="按渠道筛选">
        <option value="">全部渠道</option>
        <option v-for="item in providers" :key="item.name" :value="item.name">{{ item.name }}</option>
      </select>
    </div>

    <div v-if="libraryError" class="mm-banner mm-banner--err" role="alert">{{ libraryError }}</div>

    <div class="mm-table-wrap" data-testid="model-library-table">
      <div v-if="!filtered.length" class="mm-empty">
        <div class="mm-empty-icon" aria-hidden="true">▤</div>
        <div class="mm-empty-title">{{ library.length ? '没有匹配的模型' : '模型库还是空的' }}</div>
        <div class="mm-empty-sub">
          {{ library.length
            ? '换个关键词或分类，也可以清除筛选。'
            : '去「渠道管理」拉取模型并勾选入库，或直接自定义添加。' }}
        </div>
        <button v-if="library.length" type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="clearFilters">清除筛选</button>
      </div>
      <table v-else class="mm-table">
        <thead>
          <tr>
            <th>模型</th>
            <th>模态</th>
            <th>类型</th>
            <th v-for="field in PRICE_FIELDS" :key="field.key" class="mm-price">{{ field.label }}</th>
            <th class="mm-actions-col">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="model in filtered" :key="model.ref">
            <td class="mm-model-cell">
              <span class="mm-model-name" :title="model.ref">{{ model.model }}</span>
              <span class="mm-model-src">{{ model.provider }}</span>
            </td>
            <td>
              <span class="mm-modality">
                <span class="mm-mod">{{ model.input_modalities.join(' + ') || '—' }}</span>
                <span class="mm-arrow" aria-hidden="true">→</span>
                <span class="mm-mod">{{ model.output_modalities.join(' + ') || '—' }}</span>
              </span>
            </td>
            <td><span class="mm-tag" :class="categoryClass(model.category)">{{ model.category }}</span></td>
            <td v-for="field in PRICE_FIELDS" :key="field.key" class="mm-price" :class="{ empty: model.price[field.key] === null }">
              {{ formatPrice(model.price[field.key]) }}
            </td>
            <td>
              <div class="mm-row-actions">
                <button type="button" class="mm-icon-btn" title="编辑" aria-label="编辑模型" @click="openEdit(model)">✎</button>
                <button type="button" class="mm-icon-btn is-danger" title="删除" aria-label="删除模型" @click="askDelete(model)">🗑</button>
              </div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <div class="mm-table-foot">
      共 {{ filtered.length }} / {{ library.length }} 个模型 · 价格单位：元 / 百万 tokens · 「—」表示未定价
    </div>

    <ModelEditorModal
      v-if="editorOpen"
      :key="editing?.ref ?? 'new'"
      :model="editing"
      :default-provider="provider"
      @close="editorOpen = false"
      @saved="onSaved"
    />

    <div v-if="deleteTarget" class="mm-modal-layer">
      <div class="mm-scrim" @click="cancelDelete"></div>
      <div class="mm-modal mm-modal--sm" role="dialog" aria-modal="true" aria-label="删除模型">
        <div class="mm-modal-head">
          <span class="mm-modal-glyph is-danger" aria-hidden="true">!</span>
          <span class="mm-modal-title">删除模型</span>
          <button type="button" class="mm-icon-btn mm-modal-x" aria-label="关闭" @click="cancelDelete">✕</button>
        </div>
        <p class="mm-modal-text">
          确定从模型库删除 <span class="mm-mono">{{ deleteTarget.ref }}</span>？仅移除标签与价格元数据，不会删除渠道或模型本身。
        </p>
        <div v-if="boundRoles.length" class="mm-banner mm-banner--warn">
          该模型仍被用途配置引用：{{ boundRoles.join(' · ') }}——删除后用途绑定会显示为「不在模型库」，需要重新选择库内模型。
        </div>
        <div v-if="deleteError" class="mm-banner mm-banner--err" role="alert">{{ deleteError }}</div>
        <div class="mm-modal-foot">
          <button type="button" class="mm-btn mm-btn--ghost" :disabled="deleteBusy" @click="cancelDelete">取消</button>
          <button type="button" class="mm-btn mm-btn--danger" :disabled="deleteBusy" @click="confirmDelete">
            {{ deleteBusy ? '删除中…' : '确认删除' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
