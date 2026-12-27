<script setup lang="ts">
/**
 * 安卓「我的 → 安排」只读覆盖层。
 *
 * AI 在对话里排好的待办、日程与目标，这里只查看：没有新建、编辑、完成、取消或
 * 删除入口，也不发任何写请求；唯一数据来源是 GET /intentions/overview。
 * 三区分法、排序、时区与截断全部由服务端决定，客户端只负责展示。
 *
 * 刷新策略：打开覆盖层、点「刷新」、从后台回到前台（visibilitychange）时各拉一次；
 * 不轮询、不订阅推送。每次请求带代次，旧响应不会覆盖新响应，卸载后不再写状态。
 * 返回键（系统返回/Capacitor backButton）与返回箭头都关闭覆盖层，由 App.vue 恢复页签。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { App as CapacitorApp } from '@capacitor/app'
import type { PluginListenerHandle } from '@capacitor/core'

import {
  INTENTIONS_OVERVIEW_LIMIT,
  getIntentionsOverview,
  intentionsFailureText,
  type IntentionItem,
  type IntentionOverview,
  type IntentionSectionKey,
} from '../api/intentions'

interface ZoneView {
  key: IntentionSectionKey
  title: string
  items: IntentionItem[]
  truncated: boolean
  emptyText: string
}

const HORIZON_LABELS: Record<string, string> = {
  today: '今日',
  week: '本周',
  month: '本月目标',
  year: '今年目标',
}

const emit = defineEmits<{
  (event: 'close'): void
  (event: 'go-chat'): void
}>()

const overview = ref<IntentionOverview | null>(null)
const loading = ref(true)
const loaded = ref(false)
const failed = ref(false)
const errorText = ref('')
const doneExpanded = ref(false)

let generation = 0
let alive = true
let backHandle: PluginListenerHandle | null = null

const sections = computed(() => overview.value?.sections)
const truncated = computed(() => overview.value?.truncated)
const limit = computed(() => {
  const value = overview.value?.limit
  return typeof value === 'number' && value > 0 ? value : INTENTIONS_OVERVIEW_LIMIT
})
const doneTotal = computed(() => {
  const total = overview.value?.totals?.done
  return typeof total === 'number' ? total : (sections.value?.done.length ?? 0)
})
const isEmpty = computed(() => {
  const current = sections.value
  if (!current) return false
  return !current.today.length && !current.upcoming.length && !current.done.length
})
const zones = computed<ZoneView[]>(() => {
  const current = sections.value
  const cut = truncated.value
  return [
    {
      key: 'today',
      title: '今天',
      items: current?.today ?? [],
      truncated: Boolean(cut?.today),
      emptyText: '今天没有安排',
    },
    {
      key: 'upcoming',
      title: '接下来',
      items: current?.upcoming ?? [],
      truncated: Boolean(cut?.upcoming),
      emptyText: '接下来没有安排',
    },
    {
      key: 'done',
      title: '已完成',
      items: current?.done ?? [],
      truncated: Boolean(cut?.done),
      emptyText: '没有已完成条目',
    },
  ]
})

function dueParts(value: string | null): { date: string; time: string; ts: number } | null {
  if (!value) return null
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(value)
  const ts = Date.parse(value)
  if (!match || Number.isNaN(ts)) return null
  return { date: `${match[1]}-${match[2]}-${match[3]}`, time: `${match[4]}:${match[5]}`, ts }
}

/** 逾期 = 仍未完成且截止时间早于当前时刻；只看 open 条目。 */
function isOverdue(item: IntentionItem): boolean {
  if (item.status !== 'open') return false
  const due = dueParts(item.due_at)
  return due !== null && due.ts < Date.now()
}

/** 时间列：当天显示 HH:MM，其他日期显示 MM-DD，没有截止显示「—」，逾期显示「已过期」。 */
function timeLabel(item: IntentionItem): string {
  if (isOverdue(item)) return '已过期'
  const due = dueParts(item.due_at)
  if (!due) return '—'
  return due.date === overview.value?.today ? due.time : due.date.slice(5)
}

function statusLabel(item: IntentionItem): string {
  if (item.status === 'done') return '已完成'
  if (item.status === 'cancelled') return '已取消'
  return item.fired ? '已提醒' : '待办'
}

function statusClass(item: IntentionItem): string {
  if (item.status === 'done') return 'intention-status--done'
  if (item.status === 'cancelled') return 'intention-status--cancelled'
  return item.fired ? 'intention-status--fired' : 'intention-status--open'
}

/**
 * 来源列：计划层级 + 由已有字段派生的「重复」标记，不新增接口字段。
 * 定时 LLM 任务是独立于"安排"的实体（006-scheduled-task-decouple），不会
 * 出现在这个总览接口里，这里不再派生"定时任务"标记。
 */
function sourceLabel(item: IntentionItem): string {
  const parts: string[] = []
  const horizon = HORIZON_LABELS[item.horizon] ?? (item.horizon || '')
  if (horizon) parts.push(horizon)
  if (item.recur) parts.push('重复')
  return parts.join(' · ') || '—'
}

async function load(): Promise<void> {
  const gen = ++generation
  loading.value = true
  try {
    const data = await getIntentionsOverview()
    if (!alive || gen !== generation) return
    overview.value = data
    loaded.value = true
    failed.value = false
    errorText.value = ''
  } catch (error) {
    if (!alive || gen !== generation) return
    failed.value = true
    errorText.value = intentionsFailureText(error)
  } finally {
    if (alive && gen === generation) loading.value = false
  }
}

/** 从后台回到前台：覆盖层处于打开状态（已挂载）且页面可见时刷新一次。 */
function onVisibilityChange(): void {
  if (!alive) return
  if (document.visibilityState === 'visible') void load()
}

function toggleDone(): void {
  doneExpanded.value = !doneExpanded.value
}

function goChat(): void {
  emit('go-chat')
}

onMounted(() => {
  document.addEventListener('visibilitychange', onVisibilityChange)
  CapacitorApp.addListener('backButton', () => emit('close'))
    .then((handle) => {
      if (!alive) {
        void handle.remove()
        return
      }
      backHandle = handle
    })
    .catch(() => {
      /* 浏览器 dev 无原生返回键：界面上的返回按钮兜底 */
    })
  void load()
})

onUnmounted(() => {
  alive = false
  generation += 1
  document.removeEventListener('visibilitychange', onVisibilityChange)
  void backHandle?.remove()
  backHandle = null
})
</script>

<template>
  <div class="intentions-shell" role="dialog" aria-label="安排" data-testid="intentions-page">
    <header class="intentions-header">
      <button
        class="intentions-back"
        type="button"
        aria-label="返回"
        data-testid="intentions-back"
        @click="emit('close')"
      >←</button>
      <span class="intentions-title">安排</span>
      <button
        class="intentions-refresh"
        type="button"
        data-testid="intentions-refresh"
        :disabled="loading"
        @click="load"
      >{{ loading ? '刷新中…' : '刷新' }}</button>
    </header>

    <p class="intentions-desc">AI 排好的待办与日程，你只查看；要改就在对话里说。</p>

    <main class="intentions-body">
      <div
        v-if="failed"
        class="intentions-failure"
        data-testid="intentions-error"
        role="alert"
      >
        <span>安排读取失败，请确认后端可达后重试。</span>
        <span v-if="errorText" class="intentions-failure-detail">{{ errorText }}</span>
        <button type="button" data-testid="intentions-retry" :disabled="loading" @click="load">
          {{ loading ? '重试中…' : '重试' }}
        </button>
      </div>

      <div v-else-if="loading && !loaded" class="intentions-loading" data-testid="intentions-loading">
        正在读取安排…
      </div>

      <div v-else-if="isEmpty" class="intentions-empty" data-testid="intentions-empty">
        <span>AI 还没有给你安排待办或日程。在对话里说一句就会出现在这里。</span>
        <button type="button" data-testid="intentions-go-chat" @click="goChat">去对话</button>
      </div>

      <template v-else-if="overview">
        <section
          v-for="zone in zones"
          :key="zone.key"
          class="intentions-section"
          :data-testid="`intentions-section-${zone.key}`"
          :aria-label="zone.title"
        >
          <button
            v-if="zone.key === 'done'"
            type="button"
            class="intentions-done-toggle"
            data-testid="intentions-done-toggle"
            :aria-expanded="doneExpanded"
            @click="toggleDone"
          >
            <span>已完成（{{ doneTotal }}）</span>
            <span class="intentions-done-caret" aria-hidden="true">{{ doneExpanded ? '▾' : '▸' }}</span>
          </button>
          <h2 v-else class="intentions-section-title">{{ zone.title }}</h2>

          <template v-if="zone.key !== 'done' || doneExpanded">
            <ul v-if="zone.items.length" class="intention-list">
              <li
                v-for="item in zone.items"
                :key="item.id"
                class="intention-row"
                :class="{
                  'is-overdue': isOverdue(item),
                  'is-closed': item.status === 'done' || item.status === 'cancelled',
                }"
                data-testid="intention-row"
                :data-intention-id="item.id"
              >
                <span
                  class="intention-time"
                  data-testid="intention-time"
                  :title="item.due_text || undefined"
                >{{ timeLabel(item) }}</span>
                <span class="intention-title" data-testid="intention-title" :title="item.title">
                  {{ item.title }}
                </span>
                <span
                  class="intention-status"
                  :class="statusClass(item)"
                  data-testid="intention-status"
                >{{ statusLabel(item) }}</span>
                <span class="intention-source" data-testid="intention-source">{{ sourceLabel(item) }}</span>
              </li>
            </ul>
            <p v-else class="intentions-section-empty">{{ zone.emptyText }}</p>
            <p
              v-if="zone.truncated"
              class="intentions-truncated"
              :data-testid="`intentions-truncated-${zone.key}`"
            >仅显示最近 {{ limit }} 条</p>
          </template>
        </section>
      </template>
    </main>
  </div>
</template>

<style scoped>
.intentions-shell {
  position: fixed;
  inset: 0;
  /* 与记忆页（73）/知识库页/笔记页（74）同族；低于图库、设置（75），高于底部页签（60）。 */
  z-index: 74;
  display: flex;
  flex-direction: column;
  padding-top: var(--safe-top);
  background:
    radial-gradient(110% 46% at 100% 0%, rgba(236, 127, 107, 0.10), transparent 62%),
    linear-gradient(180deg, var(--plum-deep), var(--bg));
}

.intentions-header {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border);
}

.intentions-back {
  flex: none;
  width: 34px;
  height: 34px;
  border-radius: 10px;
  font-size: 18px;
  color: var(--text);
}

.intentions-back:active {
  background: rgba(240, 132, 107, 0.12);
}

.intentions-title {
  flex: 1;
  min-width: 0;
  font-size: 17px;
  font-weight: 600;
}

.intentions-refresh {
  flex: none;
  padding: 6px 12px;
  border-radius: 9px;
  border: 1px solid var(--border);
  color: var(--text-dim);
  font-size: 12.5px;
}

.intentions-refresh:disabled {
  opacity: 0.5;
}

.intentions-desc {
  margin: 0;
  padding: 8px 14px 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--text-dim);
}

.intentions-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  -webkit-overflow-scrolling: touch;
  padding: 10px 12px calc(20px + var(--safe-bottom));
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.intentions-loading,
.intentions-empty {
  margin: 0;
  padding: 22px 12px;
  text-align: center;
  font-size: 12.5px;
  line-height: 1.6;
  color: var(--text-dim);
  border: 1px dashed var(--border);
  border-radius: 12px;
}

.intentions-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 10px;
}

.intentions-empty button,
.intentions-failure button {
  padding: 5px 14px;
  border-radius: 9px;
  border: 1px solid var(--border);
  color: var(--text);
  font-size: 12px;
}

.intentions-failure {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
  padding: 12px 14px;
  border-radius: 12px;
  border: 1px solid rgba(232, 189, 133, 0.32);
  background: rgba(232, 189, 133, 0.10);
  color: var(--warn);
  font-size: 12px;
  line-height: 1.6;
}

.intentions-failure-detail {
  overflow-wrap: anywhere;
}

.intentions-section {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.intentions-section-title {
  margin: 0 2px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-faint);
}

.intention-list {
  list-style: none;
  margin: 0;
  padding: 0;
}

.intention-row {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: center;
  gap: 4px 8px;
  padding: 10px 12px;
  border-radius: 11px;
  border: 1px solid var(--border);
  background: var(--panel);
}

.intention-row + .intention-row {
  margin-top: 6px;
}

.intention-row.is-overdue {
  opacity: 0.62;
}

.intention-row.is-overdue .intention-time {
  color: var(--warn);
}

.intention-row.is-closed .intention-title {
  color: var(--text-dim);
}

.intention-time {
  font-size: 12px;
  color: var(--text-dim);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.intention-title {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 13.5px;
  color: var(--text);
}

.intention-status {
  flex: none;
  padding: 1px 8px;
  border-radius: 99px;
  border: 1px solid var(--border);
  font-size: 10.5px;
  color: var(--text-dim);
  white-space: nowrap;
}

.intention-status--open {
  border-color: rgba(227, 166, 192, 0.42);
  color: var(--accent);
}

.intention-status--fired {
  border-color: rgba(232, 189, 133, 0.42);
  color: var(--warn);
}

.intention-status--done {
  border-color: rgba(127, 206, 159, 0.42);
  color: var(--ok);
}

.intention-status--cancelled {
  border-style: dashed;
  color: var(--text-faint);
}

.intention-source {
  grid-column: 1 / -1;
  font-size: 11px;
  color: var(--text-faint);
  overflow-wrap: anywhere;
}

.intentions-done-toggle {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  padding: 9px 12px;
  border-radius: 11px;
  border: 1px solid var(--border);
  background: var(--panel);
  color: var(--text-dim);
  font-size: 12.5px;
  text-align: left;
}

.intentions-done-caret {
  color: var(--text-faint);
  font-size: 11px;
}

.intentions-section-empty,
.intentions-truncated {
  margin: 0;
  padding: 2px 4px;
  font-size: 11.5px;
  color: var(--text-faint);
}

@media (min-width: 560px) {
  .intention-row {
    grid-template-columns: auto minmax(0, 1fr) auto auto;
  }
  .intention-source {
    grid-column: auto;
    white-space: nowrap;
  }
}
</style>
