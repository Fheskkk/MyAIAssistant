<script setup lang="ts">
/**
 * IntentionsView（intentions）——「安排」只读页。
 *
 * AI 在对话里排好的待办、日程与目标，这里只查看：没有新建、编辑、完成、取消
 * 或删除入口，也不发任何写请求；唯一数据来源是 GET /intentions/overview。
 * 三区分法、排序、时区与截断全部由服务端决定，客户端只负责展示。
 *
 * 刷新策略：进入页面、点「刷新」、窗口重新聚焦 / 页面从后台回到前台时各拉一次；
 * 不轮询、不订阅推送。每次请求带代次与连接代次，旧响应不会覆盖新响应，卸载后
 * 不再写状态；切换后端（连接代次变化）时先清空旧后端数据再重新读取，响应结构
 * 异常由接口层抛错并进入失败态。
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import {
  INTENTIONS_OVERVIEW_LIMIT,
  getIntentionsOverview,
  type IntentionItem,
  type IntentionOverview,
  type IntentionSectionKey,
} from '../api/intentions'
import { connectionEpoch } from '../stores/connectionEpoch'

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

const overview = ref<IntentionOverview | null>(null)
const loading = ref(true)
const loaded = ref(false)
const failed = ref(false)
const errorText = ref('')
const doneExpanded = ref(false)

let generation = 0
let alive = true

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
const updatedLabel = computed(() => formatClock(overview.value?.generated_at))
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

/** 服务端 generated_at 已是北京时间 ISO 串，这里只截取 HH:MM，不做时区换算。 */
function formatClock(value: string | undefined): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(value ?? '')
  return match ? `${match[4]}:${match[5]}` : ''
}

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
  return item.fired ? 'badge-purple' : 'badge-accent'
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
  const epoch = connectionEpoch.value
  loading.value = true
  try {
    const data = await getIntentionsOverview()
    // 竞态：只认最后一次请求；换连接后旧后端响应作废；卸载后不再写状态。
    if (!alive || gen !== generation || epoch !== connectionEpoch.value) return
    overview.value = data
    loaded.value = true
    failed.value = false
    errorText.value = ''
  } catch (error) {
    if (!alive || gen !== generation || epoch !== connectionEpoch.value) return
    failed.value = true
    errorText.value = error instanceof Error ? error.message : String(error ?? '未知错误')
  } finally {
    if (alive && gen === generation) loading.value = false
  }
}

/** 窗口重新获得焦点：页面处于打开状态时刷新一次。 */
function onWindowFocus(): void {
  if (alive) void load()
}

/** 页面从后台回到前台：仅在可见时刷新一次。 */
function onVisibilityChange(): void {
  if (!alive) return
  if (document.visibilityState === 'visible') void load()
}

function toggleDone(): void {
  doneExpanded.value = !doneExpanded.value
}

onMounted(() => {
  window.addEventListener('focus', onWindowFocus)
  document.addEventListener('visibilitychange', onVisibilityChange)
  void load()
})

onUnmounted(() => {
  alive = false
  generation += 1
  window.removeEventListener('focus', onWindowFocus)
  document.removeEventListener('visibilitychange', onVisibilityChange)
})

watch(connectionEpoch, () => {
  if (!alive) return
  // 换后端：先丢弃旧后端的在途响应与已显示内容，再按新连接重新读取。
  generation += 1
  overview.value = null
  loaded.value = false
  failed.value = false
  errorText.value = ''
  doneExpanded.value = false
  loading.value = true
  void load()
})
</script>

<template>
  <main class="intentions-page" data-testid="intentions-page">
    <div class="page-header">
      <div class="page-header-copy">
        <div class="page-title">安排</div>
        <div class="page-desc">AI 排好的待办与日程，你只查看；要改就在对话里说。</div>
      </div>
      <div class="page-header-actions">
        <span v-if="updatedLabel" class="intentions-updated" data-testid="intentions-updated">
          {{ updatedLabel }} 更新
        </span>
        <button
          type="button"
          class="btn-sm"
          data-testid="intentions-refresh"
          :disabled="loading"
          @click="load"
        >{{ loading ? '刷新中…' : '刷新' }}</button>
      </div>
    </div>

    <div class="intentions-body">
      <div v-if="failed" class="page-state" data-testid="intentions-error" role="alert">
        <strong>安排读取失败，请确认后端可达后重试。</strong>
        <span v-if="errorText" class="intentions-error-detail">{{ errorText }}</span>
        <div class="page-state-actions">
          <button
            type="button"
            class="btn-sm"
            data-testid="intentions-retry"
            :disabled="loading"
            @click="load"
          >{{ loading ? '重试中…' : '重试' }}</button>
        </div>
      </div>

      <div v-else-if="loading && !loaded" class="intentions-loading" data-testid="intentions-loading">
        <div class="loading-skeleton" aria-hidden="true">
          <div class="loading-skeleton-line"></div>
          <div class="loading-skeleton-line"></div>
          <div class="loading-skeleton-line"></div>
        </div>
        <span>正在读取安排…</span>
      </div>

      <div v-else-if="isEmpty" class="page-state" data-testid="intentions-empty">
        <span>AI 还没有给你安排待办或日程。在对话里说一句就会出现在这里。</span>
        <div class="page-state-actions">
          <RouterLink to="/" class="btn-sm" data-testid="intentions-go-chat">去对话</RouterLink>
        </div>
      </div>

      <template v-else-if="overview">
        <section
          v-for="zone in zones"
          :key="zone.key"
          class="page-card intentions-section"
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
          <div v-else class="page-card-head">
            <span class="page-card-title">{{ zone.title }}</span>
          </div>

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
                  class="badge intention-status"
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
    </div>
  </main>
</template>

<style scoped>
.intentions-page {
  min-height: 100%;
  display: flex;
  flex-direction: column;
}
.intentions-updated {
  font-size: 12px;
  color: var(--text-dim);
  font-variant-numeric: tabular-nums;
}
.intentions-body {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 0 24px 24px;
}
.intentions-loading {
  display: flex;
  flex-direction: column;
  gap: 10px;
  font-size: 12.5px;
  color: var(--text-dim);
}
.intentions-error-detail {
  overflow-wrap: anywhere;
}
.intentions-section {
  display: flex;
  flex-direction: column;
}
.intention-list {
  list-style: none;
  margin: 0;
  padding: 0;
  display: flex;
  flex-direction: column;
}
.intention-row {
  display: grid;
  grid-template-columns: 4.5rem minmax(0, 1fr) auto auto;
  align-items: center;
  gap: 12px;
  padding: 8px 4px;
  border-top: 1px solid var(--border-dim);
}
.intention-row:first-child {
  border-top: 0;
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
  font-size: 12.5px;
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
  color: var(--text-body);
}
.intention-status {
  flex: none;
  white-space: nowrap;
}
.intention-status--done {
  background: var(--badge-ok-bg);
  border: 1px solid rgba(127, 206, 159, 0.32);
  color: var(--success);
}
.intention-status--cancelled {
  background: transparent;
  border: 1px solid var(--border);
  color: var(--text-dim);
}
.intention-source {
  font-size: 11.5px;
  color: var(--text-dim);
  white-space: nowrap;
}
.intentions-done-toggle {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
  padding: 0;
  border: 0;
  background: none;
  color: var(--text-body);
  font: inherit;
  font-size: 14px;
  font-weight: 600;
  text-align: left;
  cursor: pointer;
}
.intentions-done-toggle:focus-visible {
  outline: 2px solid var(--focus-outline);
  outline-offset: 2px;
  border-radius: var(--radius-sm);
}
.intentions-done-caret {
  color: var(--text-dim);
  font-size: 12px;
}
.intentions-section-empty,
.intentions-truncated {
  margin: 6px 0 0;
  font-size: 12px;
  color: var(--text-dim);
}
@media (max-width: 720px) {
  .intentions-body {
    padding: 0 16px 20px;
  }
  .intention-row {
    grid-template-columns: 3.5rem minmax(0, 1fr) auto;
    gap: 4px 8px;
  }
  .intention-source {
    grid-column: 1 / -1;
    white-space: normal;
  }
}
</style>
