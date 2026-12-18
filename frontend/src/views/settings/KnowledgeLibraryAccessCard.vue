<script setup lang="ts">
/**
 * 知识库 AI 访问授权卡：GET/PUT /knowledge/access，
 * 乐观并发用 expected_revision。state=pending 或 unavailable 时后端的 ai_access
 * 一律 false 且写入被拒，本卡据此禁用开关并给出说明，不让用户误以为切换已生效。
 * 两种状态的处理办法不同，说明也分开写：
 * - pending：首次初始化还没有完成，后端在进程内自己重试，用户稍候即可；
 * - unavailable：授权记录损坏或形状不合法（后端不会重试，要用户手动修复后端的
 *   state/library_access.json），或库目录暂时读不到（暂时性，稍后恢复）。
 */
import { onMounted, ref } from 'vue'
import { apiRequest, ApiError } from '../../api/client'
import ErrorBanner from '../../components/ErrorBanner.vue'

const PENDING_TEXT = '授权记录尚未初始化：首次初始化还没有完成，后端会自动重试，请稍候再试。'
  + '在此之前所有知识库均不可被 AI 访问。'
const UNAVAILABLE_TEXT = '授权记录暂不可读，所有知识库均不可被 AI 访问。'
  + '记录文件（后端的 state/library_access.json）损坏或格式不合法时，后端不会自动重试，'
  + '需要先修复这个文件，再重新打开本页；只是库目录暂时读不到时，稍后重新打开本页即可。'

interface AccessLibrary {
  library_id: string
  name: string
  ai_access: boolean
}

interface AccessView {
  state: 'ready' | 'pending' | 'unavailable'
  revision: number
  libraries: AccessLibrary[]
}

const view = ref<AccessView | null>(null)
const loading = ref(false)
const errorText = ref('')
const noticeText = ref('')
const togglingId = ref('')

const writable = (): boolean => view.value?.state === 'ready'

async function reload(): Promise<void> {
  loading.value = true
  try {
    view.value = await apiRequest<AccessView>('GET', 'knowledge/access')
  } catch (e) {
    view.value = null
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

async function toggle(library: AccessLibrary): Promise<void> {
  if (!view.value || !writable() || togglingId.value) return
  togglingId.value = library.library_id
  errorText.value = ''
  noticeText.value = ''
  const next = !library.ai_access
  const expectedRevision = view.value.revision
  try {
    view.value = await apiRequest<AccessView>(
      'PUT',
      `knowledge/access/${encodeURIComponent(library.library_id)}`,
      { ai_access: next, expected_revision: expectedRevision },
    )
  } catch (e) {
    if (e instanceof ApiError && e.status === 409) {
      await reload()
      noticeText.value = '授权状态已被其他地方修改，请确认后重试。'
    } else if (e instanceof ApiError && e.status === 404) {
      await reload()
    } else if (e instanceof ApiError && e.status === 400) {
      // invalid_content：请求体形状不对（页面状态过旧时才会出现），刷新后重试即可
      errorText.value = '请求格式有误，请刷新后重试。'
    } else if (e instanceof ApiError && e.status === 503) {
      // library_access_unavailable：授权记录不可读或锁等待超时，后端拒绝覆盖
      errorText.value = '授权记录暂不可写，请稍后重试。'
    } else {
      errorText.value = e instanceof Error ? e.message : String(e)
    }
  } finally {
    togglingId.value = ''
  }
}

onMounted(() => {
  void reload()
})

defineExpose({ reload, toggle })
</script>

<template>
  <section class="knowledge-card" data-testid="knowledge-access-card">
    <div class="knowledge-head">
      <div>
        <div class="text-sm font-semibold text-slate-200">知识库 AI 访问授权</div>
        <div class="text-xs text-slate-500">
          仅已授权的知识库会被 AI 检索与引用；以后新增的知识库默认不授权，需要在这里手动开启。
        </div>
      </div>
    </div>

    <ErrorBanner :message="errorText" />
    <p v-if="noticeText" role="status" class="form-note">{{ noticeText }}</p>

    <div v-if="loading && !view" class="placeholder-hint">授权状态加载中…</div>
    <div v-else-if="view && view.state !== 'ready'" class="form-note" data-testid="knowledge-access-unready">
      {{ view.state === 'pending' ? PENDING_TEXT : UNAVAILABLE_TEXT }}
    </div>

    <div v-if="view" class="knowledge-list">
      <div
        v-for="library in view.libraries"
        :key="library.library_id"
        class="knowledge-row"
        :data-library-id="library.library_id"
      >
        <div class="knowledge-row-main">
          <div class="knowledge-name">{{ library.name }}</div>
          <div class="knowledge-meta">{{ library.ai_access ? '已授权' : '未授权' }}</div>
        </div>
        <button
          type="button"
          role="switch"
          class="switch"
          :class="{ on: library.ai_access }"
          :data-testid="`knowledge-access-toggle-${library.library_id}`"
          :aria-checked="library.ai_access ? 'true' : 'false'"
          :aria-label="`${library.ai_access ? '关闭' : '开启'}「${library.name}」的 AI 访问`"
          :disabled="!writable() || togglingId === library.library_id"
          @click="toggle(library)"
        ><span class="sr-only">{{ library.ai_access ? '已开启' : '已关闭' }}</span></button>
      </div>
    </div>
  </section>
</template>

<style scoped>
.knowledge-card {
  border: 1px solid var(--border-soft);
  border-radius: 8px;
  padding: 12px;
}
.knowledge-head {
  display: flex;
  justify-content: space-between;
  gap: 12px;
  align-items: flex-start;
  margin-bottom: 10px;
}
.knowledge-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.knowledge-row {
  border: 1px solid var(--border-soft);
  border-radius: 8px;
  padding: 10px;
  display: flex;
  gap: 10px;
  justify-content: space-between;
  align-items: center;
}
.knowledge-row-main {
  min-width: 0;
  flex: 1;
}
.knowledge-name {
  word-break: break-all;
}
.knowledge-meta {
  margin-top: 2px;
  font-size: 12px;
  color: var(--text-dim);
}
</style>
