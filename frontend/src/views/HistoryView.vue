<script setup lang="ts">
/**
 * HistoryView（history/:sessionId）——GET /history/{sid} 全量回看。
 * role/channel/model/proactive 字段渲染（形态容忍面：徽标文案）；
 * 长历史（错误与边界）：分页切片（默认 100 条）+"加载更早"按钮，
 * 数百消息量级下首屏可控；虚拟滚动在更长历史时再议（notes 登记）。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { apiRequest } from '../api/client'
import { normalizeMessageList } from '../api/normalize'
import type { HistoryMessage } from '../api/normalize'
import ErrorBanner from '../components/ErrorBanner.vue'
import { playVoiceAsset } from '../stores/voice'
import { useAsyncResource } from '../stores/useAsyncResource'

const route = useRoute()
const PAGE_SIZE = 100
const visibleCount = ref(PAGE_SIZE)

const sessionId = computed(() => {
  const value = route.params.sessionId
  const sid = Array.isArray(value) ? value[0] : value
  return typeof sid === 'string' ? sid : ''
})

const { data, loading, error, load } = useAsyncResource<HistoryMessage[]>(() =>
  apiRequest<unknown>('GET', `history/${encodeURIComponent(sessionId.value)}`).then((raw) =>
    normalizeMessageList(raw),
  ),
)

const messages = computed(() => data.value ?? [])
const shown = computed(() => messages.value.slice(0, visibleCount.value))
const hasMore = computed(() => messages.value.length > visibleCount.value)

async function reload(): Promise<void> {
  visibleCount.value = PAGE_SIZE
  await load()
}

function formatTs(ts: string | undefined): string {
  return ts ? ts.replace('T', ' ').slice(0, 19) : ''
}

onMounted(reload)
watch(sessionId, reload)
</script>

<template>
  <section class="px-4 py-4">
    <header class="mb-3 flex items-baseline justify-between gap-2">
      <h1 class="text-base font-semibold text-slate-800">历史记录</h1>
      <span v-if="sessionId" class="truncate font-mono text-xs text-slate-500">{{ sessionId }}</span>
    </header>

    <div v-if="loading" class="py-10 text-center text-sm text-slate-400">加载中…</div>
    <template v-else>
      <ErrorBanner :message="error" />
      <div v-if="messages.length" data-testid="history-list" class="space-y-2">
        <div
          v-for="(m, index) in shown"
          :key="index"
          data-testid="history-message"
          class="rounded-xl bg-white px-3 py-2 text-sm shadow-sm"
        >
          <div class="mb-1 flex flex-wrap items-center gap-2 text-[11px] text-slate-500">
            <span class="rounded bg-slate-100 px-1.5 py-0.5 font-medium text-slate-700">{{ m.role ?? '未知' }}</span>
            <span v-if="m.channel" class="rounded bg-slate-100 px-1.5 py-0.5">{{ m.channel }}</span>
            <span v-if="m.model" class="rounded bg-slate-100 px-1.5 py-0.5">{{ m.model }}</span>
            <span v-if="m.proactive" class="rounded bg-amber-100 px-1.5 py-0.5 text-amber-700">主动</span>
            <span v-if="m.ts" class="ml-auto">{{ formatTs(m.ts) }}</span>
          </div>
          <p class="whitespace-pre-wrap break-words text-slate-800">{{ m.content }}</p>
          <!-- 语音占位条（消息携 assets → 点击经 GET /assets/{ast_id} 回听；
               assets 缺席 = 现状逐字不变） -->
          <button
            v-for="astId in m.assets || []"
            :key="astId"
            type="button"
            class="mt-1 rounded-full border border-teal-200/40 bg-teal-100/10 px-2.5 py-0.5 text-xs text-teal-700 hover:text-teal-900"
            data-testid="voice-clip"
            :data-asset-id="astId"
            :aria-label="`语音消息，点击回听（${astId}）`"
            @click="playVoiceAsset(astId)"
          >
            🎤 语音
          </button>
        </div>
        <button
          v-if="hasMore"
          type="button"
          class="w-full rounded-xl border border-slate-300 bg-white px-3 py-2 text-sm text-slate-600 hover:bg-slate-50"
          @click="visibleCount += PAGE_SIZE"
        >
          加载更早的消息（还有 {{ messages.length - visibleCount }} 条）
        </button>
      </div>
      <p v-else-if="!error" class="py-10 text-center text-sm text-slate-400">该会话暂无消息。</p>
    </template>
  </section>
</template>
