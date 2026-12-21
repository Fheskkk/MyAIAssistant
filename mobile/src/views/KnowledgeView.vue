<script setup lang="ts">
/**
 * 安卓「我的 → 知识库」页（覆盖层，只读）。
 *
 * 只做可见性：列出服务端 `GET /knowledge/libraries?include=index` 返回的库，
 * 展示名称、说明（两行截断）、AI 是否可读、资料数与更新时间。不提供建库、
 * 删库、选库或修改说明；这些在电脑端完成，页面上明确写出。
 *
 * 降级口径：旧服务端没有 `description` 时显示「说明未填写」；没有 `ai_access`
 * 时显示「状态未知」；没有 `index` / `updated_at` 时省略资料数与更新时间。
 * 读取失败给可重试提示，不白屏，也不用 0 或空列表冒充。
 */
import { computed, onMounted, ref } from 'vue'

import {
  listKnowledgeLibraries,
  type KnowledgeLibraryRow,
} from '../api/knowledge'

const emit = defineEmits<{ (event: 'close'): void }>()

const libraries = ref<KnowledgeLibraryRow[]>([])
const loading = ref(true)
const failed = ref(false)

function formatDate(value: string | null): string | null {
  if (!value) return null
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return null
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
}

function aiLabel(value: boolean | null): string {
  if (value === null) return '状态未知'
  return value ? 'AI 可读' : 'AI 不可读'
}

function aiClass(value: boolean | null): string {
  if (value === null) return 'unknown'
  return value ? 'on' : 'off'
}

const countText = computed(() => `共 ${libraries.value.length} 个知识库`)

async function refresh(): Promise<void> {
  loading.value = true
  failed.value = false
  try {
    const catalog = await listKnowledgeLibraries()
    libraries.value = catalog.libraries
  } catch {
    libraries.value = []
    failed.value = true
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  void refresh()
})
</script>

<template>
  <div class="knowledge-shell" role="dialog" aria-label="知识库" data-testid="knowledge-page">
    <header class="knowledge-header">
      <button class="icon-btn" type="button" aria-label="返回" @click="emit('close')">←</button>
      <span class="knowledge-title">知识库</span>
      <button
        class="knowledge-refresh"
        type="button"
        data-testid="knowledge-refresh"
        :disabled="loading"
        @click="refresh"
      >{{ loading ? '刷新中…' : '刷新' }}</button>
    </header>

    <main class="knowledge-body">
      <p class="knowledge-desc">
        只读查看知识库目录；建库、改说明和 AI 开关请在电脑端。
      </p>

      <div v-if="loading" class="knowledge-loading" data-testid="knowledge-loading">
        正在读取知识库…
      </div>
      <div v-else-if="failed" class="knowledge-failure" data-testid="knowledge-load-failure">
        <span>知识库目录读取失败，请确认后端可达后重试。</span>
        <button type="button" :disabled="loading" @click="refresh">重试</button>
      </div>
      <p v-else-if="!libraries.length" class="knowledge-empty" data-testid="knowledge-empty">
        服务端还没有知识库。建库与导入请在电脑端完成。
      </p>
      <template v-else>
        <p class="knowledge-count" data-testid="knowledge-count">{{ countText }}</p>
        <ul class="library-list">
          <li
            v-for="library in libraries"
            :key="library.library_id"
            class="library-card"
            data-testid="knowledge-library-item"
          >
            <div class="library-head">
              <span class="library-name" :title="library.name">{{ library.name }}</span>
              <span
                class="ai-state"
                :class="aiClass(library.ai_access)"
                data-testid="knowledge-ai-state"
              >{{ aiLabel(library.ai_access) }}</span>
            </div>
            <p
              class="library-description"
              :class="{ muted: !library.description }"
              :title="library.description || undefined"
              data-testid="knowledge-description"
            >{{ library.description || '说明未填写' }}</p>
            <p
              v-if="library.documents !== null || formatDate(library.updated_at)"
              class="library-meta"
              data-testid="knowledge-meta"
            >
              <span v-if="library.documents !== null">{{ library.documents.toLocaleString('zh-CN') }} 件资料</span>
              <span v-if="formatDate(library.updated_at)">更新 {{ formatDate(library.updated_at) }}</span>
            </p>
          </li>
        </ul>
      </template>

      <p class="knowledge-note">
        手机端只读：不建库、不删库、不改说明、不选库；这些操作都在电脑端。
      </p>
    </main>
  </div>
</template>

<style scoped>
.knowledge-shell {
  position: fixed;
  inset: 0;
  /* 与记忆页同族；低于图库/设置（75），高于底部页签（60）。 */
  z-index: 74;
  display: flex;
  flex-direction: column;
  padding-top: var(--safe-top);
  background:
    radial-gradient(110% 46% at 100% 0%, rgba(236, 127, 107, 0.10), transparent 62%),
    linear-gradient(180deg, var(--plum-deep), var(--bg));
}

.knowledge-header {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border);
}

.knowledge-title {
  flex: 1;
  font-size: 17px;
  font-weight: 600;
}

.knowledge-refresh {
  padding: 6px 12px;
  border-radius: 9px;
  border: 1px solid var(--border);
  color: var(--text-dim);
  font-size: 12.5px;
}

.knowledge-refresh:disabled {
  opacity: 0.5;
}

.knowledge-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 12px 12px calc(20px + var(--safe-bottom));
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.knowledge-desc {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-dim);
}

.knowledge-loading,
.knowledge-empty {
  margin: 0;
  padding: 22px 12px;
  text-align: center;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--text-dim);
  border: 1px dashed var(--border);
  border-radius: 12px;
}

.knowledge-failure {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 12px;
  border-radius: 10px;
  border: 1px solid rgba(232, 189, 133, 0.32);
  background: rgba(232, 189, 133, 0.10);
  color: var(--warn);
  font-size: 12px;
}

.knowledge-failure button {
  flex: none;
  padding: 3px 10px;
  border-radius: 8px;
  border: 1px solid var(--border);
  color: var(--text);
  font-size: 11.5px;
}

.knowledge-count {
  margin: 0;
  font-size: 11px;
  color: var(--text-faint);
}

.library-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.library-card {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid var(--border);
  background: var(--panel);
}

.library-head {
  display: flex;
  align-items: center;
  gap: 8px;
}

.library-name {
  flex: 1;
  min-width: 0;
  font-size: 14px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ai-state {
  flex: none;
  padding: 1px 8px;
  border-radius: 99px;
  border: 1px solid var(--border);
  font-size: 10.5px;
  color: var(--text-dim);
}

.ai-state.on {
  border-color: rgba(127, 206, 159, 0.4);
  color: var(--ok);
}

.ai-state.off {
  border-color: rgba(240, 129, 150, 0.42);
  color: var(--danger);
}

.ai-state.unknown {
  border-style: dashed;
  color: var(--text-faint);
}

.library-description {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
  margin: 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--text-dim);
  overflow-wrap: anywhere;
}

.library-description.muted {
  color: var(--text-faint);
}

.library-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 10px;
  margin: 0;
  font-size: 10.5px;
  color: var(--text-faint);
}

.knowledge-note {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.6;
  color: var(--text-faint);
}
</style>
