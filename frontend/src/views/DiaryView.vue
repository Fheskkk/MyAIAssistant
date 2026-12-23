<script setup lang="ts">
/**
 * DiaryView（diary）——内置日记知识库（Spec 5）。
 *
 * 一侧月历（点击某天打开/新建当天日记），另一侧即时渲染 Markdown 编辑器 + 保存 + 导入。
 * 原文按日划分，日期即身份；保存只写原文（AI 阅读在后台进行，不在保存时）。
 * ai_status 只读展示后端账本派生状态（AI 是否已读过该版本），用户不参与 AI 内部演化审批。
 * 所有事实从 API 重读，不做浏览器缓存；Markdown 由结构化文档模型渲染，不使用原始 HTML。
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import {
  type DiaryCalendarEntry,
  type DiaryEntry,
  getCalendar,
  getDiary,
  saveDiary,
} from '../api/diary'
import DiaryMarkdownEditor from '../components/DiaryMarkdownEditor.vue'
import ErrorBanner from '../components/ErrorBanner.vue'
import { connectionEpoch } from '../stores/connectionEpoch'
import {
  acknowledgeDiaryImport,
  diaryImport,
  retryFailedDiaryImport,
  startDiaryImport,
} from '../stores/diaryImport'

interface DayCell {
  date: string
  day: number
  inMonth: boolean
  isToday: boolean
}

const WEEKDAYS = ['日', '一', '二', '三', '四', '五', '六']

function pad(n: number): string {
  return String(n).padStart(2, '0')
}
function fmt(d: Date): string {
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}
function monthRange(year: number, month: number): { start: string; end: string } {
  return { start: fmt(new Date(year, month, 1)), end: fmt(new Date(year, month + 1, 0)) }
}
function buildGrid(year: number, month: number): DayCell[] {
  const first = new Date(year, month, 1)
  const offset = first.getDay()
  const todayStr = fmt(new Date())
  const cells: DayCell[] = []
  for (let i = 0; i < 42; i++) {
    const d = new Date(year, month, 1 - offset + i)
    cells.push({
      date: fmt(d),
      day: d.getDate(),
      inMonth: d.getMonth() === month,
      isToday: fmt(d) === todayStr,
    })
  }
  return cells
}

const now = new Date()
const viewYear = ref(now.getFullYear())
const viewMonth = ref(now.getMonth())
const selectedDay = ref(fmt(now))
const entry = ref<DiaryEntry | null>(null)
const draft = ref('')
const loadingDay = ref(false)
const loadingCalendar = ref(false)
const saving = ref(false)
const errorText = ref('')
const noticeText = ref('')
const calMap = ref<Record<string, DiaryCalendarEntry>>({})
const fileInput = ref<HTMLInputElement | null>(null)

const monthPicker = computed({
  get: () => `${viewYear.value}-${pad(viewMonth.value + 1)}`,
  set: (value: string) => {
    const match = /^(\d{4})-(\d{2})$/.exec(value)
    if (!match) return
    const year = Number(match[1])
    const month = Number(match[2]) - 1
    if (month < 0 || month > 11) return
    viewYear.value = year
    viewMonth.value = month
    void loadCalendar()
  },
})
const importPercent = computed(() =>
  diaryImport.total > 0 ? Math.round((diaryImport.completed / diaryImport.total) * 100) : 0)
const cells = computed(() => buildGrid(viewYear.value, viewMonth.value))
const dirty = computed(() =>
  entry.value ? draft.value !== entry.value.markdown : draft.value.length > 0)
const selectedStatus = computed(() => entry.value?.ai_status ?? 'absent')
const hasEntry = (date: string): boolean => Boolean(calMap.value[date])

const STATUS_LABEL: Record<string, string> = {
  absent: '新建', unread: 'AI 未读', read: 'AI 已读',
  pending_reread: '待重读', failed: '处理失败',
}
const STATUS_CLASS: Record<string, string> = {
  absent: 'badge-purple', unread: 'badge-purple', read: 'badge-accent',
  pending_reread: 'badge-warn', failed: 'badge-warn',
}
function statusLabel(s: string): string {
  return STATUS_LABEL[s] ?? s
}
function statusClass(s: string): string {
  return STATUS_CLASS[s] ?? 'badge-purple'
}

async function loadCalendar(): Promise<void> {
  const { start, end } = monthRange(viewYear.value, viewMonth.value)
  loadingCalendar.value = true
  try {
    const entries = await getCalendar(start, end)
    const map: Record<string, DiaryCalendarEntry> = {}
    for (const e of entries) map[e.date] = e
    calMap.value = map
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    loadingCalendar.value = false
  }
}

async function loadDay(day: string): Promise<void> {
  loadingDay.value = true
  errorText.value = ''
  try {
    const loaded = await getDiary(day)
    entry.value = loaded
    draft.value = loaded.markdown
  } catch (e) {
    entry.value = null
    draft.value = ''
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    loadingDay.value = false
  }
}

async function selectDay(cell: DayCell): Promise<void> {
  selectedDay.value = cell.date
  noticeText.value = ''
  if (!cell.inMonth) {
    const d = new Date(cell.date)
    viewYear.value = d.getFullYear()
    viewMonth.value = d.getMonth()
    await loadCalendar()
  }
  await loadDay(cell.date)
}

function shiftMonth(delta: number): void {
  const d = new Date(viewYear.value, viewMonth.value + delta, 1)
  viewYear.value = d.getFullYear()
  viewMonth.value = d.getMonth()
  void loadCalendar()
}

async function goToday(): Promise<void> {
  const today = new Date()
  const day = fmt(today)
  viewYear.value = today.getFullYear()
  viewMonth.value = today.getMonth()
  selectedDay.value = day
  noticeText.value = ''
  await loadCalendar()
  await loadDay(day)
}

async function save(): Promise<void> {
  if (saving.value || !dirty.value) return
  saving.value = true
  errorText.value = ''
  noticeText.value = ''
  try {
    const submitted = draft.value
    const result = await saveDiary(selectedDay.value, submitted)
    const markdown = typeof result.markdown === 'string' ? result.markdown : submitted
    entry.value = {
      ...result,
      exists: true,
      markdown,
      version: result.version ?? null,
      updated_at: result.updated_at ?? null,
    }
    draft.value = markdown
    calMap.value = {
      ...calMap.value,
      [result.date]: {
        date: result.date, version: result.version ?? '',
        ai_status: result.ai_status, chars: markdown.length,
      },
    }
    if (result.index?.status === 'failed') {
      noticeText.value = '原文已保存；检索索引同步失败，系统将自动重试。'
    } else {
      noticeText.value = '已保存。'
    }
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    saving.value = false
  }
}

function triggerImport(): void {
  fileInput.value?.click()
}

async function onImportChange(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement | null
  const files = Array.from(input?.files ?? [])
  if (input) {
    try { input.value = '' } catch { /* jsdom 只读替身 */ }
  }
  if (files.length === 0 || diaryImport.running) return
  errorText.value = ''
  noticeText.value = ''
  await startDiaryImport(files)
}

/** 重试上一轮因服务不可用/网络错误而失败的文件。 */
async function retryFailed(): Promise<void> {
  if (diaryImport.running || diaryImport.retryPending === 0) return
  errorText.value = ''
  await retryFailedDiaryImport()
}

async function reloadAll(): Promise<void> {
  await loadCalendar()
  await loadDay(selectedDay.value)
}

/** 展示上次导入结果（消费后清空待展示标记）；跨页面完成时由重新挂载补展示。 */
function applyImportNotices(): void {
  const succeeded = diaryImport.succeeded
  const unchanged = diaryImport.unchanged
  const failed = diaryImport.failed
  const failures = [...diaryImport.failures]
  const latest = diaryImport.lastImportedDate
  acknowledgeDiaryImport()
  if (failures.length > 0) {
    errorText.value = `部分文件导入失败：${failures.join('；')}`
  }
  const parts: string[] = []
  if (succeeded > 0) parts.push(`成功 ${succeeded} 个`)
  if (unchanged > 0) parts.push(`跳过 ${unchanged} 个（内容未变化）`)
  if (failed > 0) parts.push(`失败 ${failed} 个`)
  if (parts.length === 0) return
  if (succeeded === 1 && unchanged === 0 && failed === 0 && latest) {
    noticeText.value = `已保存 ${latest}；检索索引和 AI 阅读将在后台进行。`
  } else if (succeeded > 1 && unchanged === 0 && failed === 0) {
    noticeText.value = `已保存 ${succeeded} 个文件；检索索引和 AI 阅读将在后台进行。`
  } else {
    noticeText.value = `导入完成：${parts.join('，')}。新保存内容的检索索引与 AI 阅读在后台进行。`
  }
}

/** 导入结束：刷新日历并定位到最后导入日，再展示成功/失败摘要。 */
async function onImportFinished(): Promise<void> {
  if (diaryImport.succeeded > 0) {
    await loadCalendar()
    const latest = diaryImport.lastImportedDate
    if (latest) {
      const d = new Date(latest)
      viewYear.value = d.getFullYear()
      viewMonth.value = d.getMonth()
      selectedDay.value = latest
      await loadDay(latest)
    }
  }
  applyImportNotices()
}

/** Ctrl+S（macOS 为 Cmd+S）保存当前日记；没有改动时也拦下浏览器默认的“保存页面”。 */
function onKeydown(event: KeyboardEvent): void {
  if (!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey) return
  if (event.key.toLowerCase() !== 's') return
  event.preventDefault()
  void save()
}

let alive = true
onUnmounted(() => {
  alive = false
  window.removeEventListener('keydown', onKeydown)
})

onMounted(async () => {
  window.addEventListener('keydown', onKeydown)
  // 导入在别的页面完成：挂载时直接定位到最后导入日并补展示结果。
  if (!diaryImport.running && diaryImport.finishedAt && diaryImport.lastImportedDate) {
    const d = new Date(diaryImport.lastImportedDate)
    viewYear.value = d.getFullYear()
    viewMonth.value = d.getMonth()
    selectedDay.value = diaryImport.lastImportedDate
  }
  await reloadAll()
  if (!diaryImport.running && diaryImport.finishedAt) applyImportNotices()
})
watch(connectionEpoch, () => { void reloadAll() })
watch(() => diaryImport.finishedAt, (stamp) => {
  if (!stamp || diaryImport.running || !alive) return
  void onImportFinished()
})
</script>

<template>
  <div class="diary-page">
    <div class="page-header">
      <div class="page-header-copy">
        <div class="page-title">日记</div>
        <div class="page-desc">
          按日记录的 Markdown 日记。点击日历中的一天打开或新建当天日记；保存后 AI 会在空闲时段自动阅读。
        </div>
        <div class="import-rule">
          导入文件名须为 <code>YYYY-MM-DD.md</code>（也支持 <code>.markdown</code> / <code>.txt</code>），
          例如 <code>2025-01-28.md</code>；不支持月度合订或其他名称。同日期、同正文重复导入会自动跳过。
          导入只等待原文保存，检索索引与 AI 阅读在后台进行。
        </div>
      </div>
      <div class="page-header-actions">
        <button type="button" class="btn-sm" :disabled="diaryImport.running" @click="triggerImport">
          {{ diaryImport.running ? `导入中 ${diaryImport.completed}/${diaryImport.total}` : '导入日记' }}
        </button>
        <button type="button" class="btn-sm" @click="goToday">今天</button>
      </div>
    </div>

    <div class="px-6 py-4">
      <div v-if="errorText" class="page-error-row mb-3">
        <ErrorBanner :message="errorText" />
        <button type="button" class="btn-sm" :disabled="loadingDay || loadingCalendar" @click="reloadAll">
          {{ loadingDay || loadingCalendar ? '重试中…' : '重试' }}
        </button>
      </div>
      <div v-if="noticeText || diaryImport.retryPending > 0" class="diary-notice mb-3">
        <span v-if="noticeText">{{ noticeText }}</span>
        <button
          v-if="diaryImport.retryPending > 0 && !diaryImport.running"
          type="button"
          class="btn-sm diary-retry"
          :disabled="diaryImport.running"
          @click="retryFailed"
        >
          重试失败项（{{ diaryImport.retryPending }}）
        </button>
      </div>

      <div class="diary-layout">
        <!-- 日面板 -->
        <section class="diary-editor page-card" aria-label="日记编辑">
          <div class="editor-head">
            <div class="editor-date">
              {{ selectedDay }}
              <span class="badge" :class="statusClass(selectedStatus)">{{ statusLabel(selectedStatus) }}</span>
            </div>
            <div class="editor-actions">
              <button
                type="button"
                class="btn-sm btn-save"
                title="保存（Ctrl+S）"
                :disabled="saving || !dirty"
                @click="save"
              >
                {{ saving ? '保存中…' : '保存' }}
              </button>
              <input
                ref="fileInput"
                type="file"
                accept=".md,.markdown,.txt"
                multiple
                class="hidden-input"
                aria-label="导入日记文件（可多选）"
                @change="onImportChange"
              />
            </div>
          </div>

          <div
            v-if="diaryImport.running"
            class="import-progress"
            role="progressbar"
            aria-label="日记导入进度"
            aria-valuemin="0"
            :aria-valuemax="diaryImport.total"
            :aria-valuenow="diaryImport.completed"
          >
            <div class="import-progress-head">
              <span>
                正在导入 {{ diaryImport.completed }} / {{ diaryImport.total }}（{{ importPercent }}%）
              </span>
              <span v-if="diaryImport.unchanged > 0 || diaryImport.failed > 0" class="import-counts">
                <span v-if="diaryImport.unchanged > 0">跳过 {{ diaryImport.unchanged }}</span>
                <span v-if="diaryImport.failed > 0" class="import-failed">
                  失败 {{ diaryImport.failed }}
                </span>
              </span>
            </div>
            <div class="import-track">
              <div class="import-fill" :style="{ width: `${importPercent}%` }"></div>
            </div>
            <div v-if="diaryImport.currentFile" class="import-file">
              {{ diaryImport.currentFile }}
            </div>
          </div>

          <div v-if="loadingDay" class="loading-skeleton" data-testid="diary-loading" aria-hidden="true">
            <div class="loading-skeleton-line"></div>
            <div class="loading-skeleton-line"></div>
            <div class="loading-skeleton-line"></div>
          </div>
          <template v-else>
            <p v-if="!entry?.exists && !errorText" class="diary-empty-hint">
              这一天还没有日记。直接写点什么，保存后 AI 会在空闲时段阅读。
            </p>
            <DiaryMarkdownEditor v-model="draft" />
          </template>

          <div class="editor-foot">
            <span v-if="dirty" class="foot-dirty">有未保存修改</span>
            <span v-else-if="entry?.exists" class="foot-saved">已保存</span>
            <span v-else class="foot-saved">新日记（尚未保存）</span>
          </div>
        </section>

        <!-- 月历 -->
        <section class="diary-calendar page-card" aria-label="日记日历">
          <div class="cal-head">
            <button type="button" class="btn-sm" aria-label="上一月" @click="shiftMonth(-1)">‹</button>
            <input
              v-model="monthPicker"
              type="month"
              class="cal-month-picker"
              aria-label="选择年份和月份"
            />
            <button type="button" class="btn-sm" aria-label="下一月" @click="shiftMonth(1)">›</button>
          </div>
          <div class="cal-weekdays">
            <span v-for="w in WEEKDAYS" :key="w">{{ w }}</span>
          </div>
          <div v-if="loadingCalendar && !Object.keys(calMap).length" class="loading-skeleton" data-testid="calendar-loading" aria-hidden="true">
            <div class="loading-skeleton-bar"></div>
            <div class="loading-skeleton-line"></div>
            <div class="loading-skeleton-line"></div>
          </div>
          <div v-else class="cal-grid" role="grid">
            <button
              v-for="cell in cells"
              :key="cell.date"
              type="button"
              role="gridcell"
              class="cal-cell"
              :class="{
                'other-month': !cell.inMonth,
                today: cell.isToday,
                selected: cell.date === selectedDay,
                'has-entry': hasEntry(cell.date),
              }"
              :aria-current="cell.date === selectedDay ? 'date' : undefined"
              :aria-label="`${cell.date}${hasEntry(cell.date) ? '，有日记' : ''}`"
              @click="selectDay(cell)"
            >
              <span class="cal-num">{{ cell.day }}</span>
              <span
                v-if="hasEntry(cell.date)"
                class="cal-dot"
                :class="`dot-${calMap[cell.date].ai_status}`"
                aria-hidden="true"
              ></span>
            </button>
          </div>
          <div v-if="!loadingCalendar || Object.keys(calMap).length" class="cal-legend">
            <span><i class="cal-dot dot-read"></i>已读</span>
            <span><i class="cal-dot dot-pending_reread"></i>待重读</span>
            <span><i class="cal-dot dot-unread"></i>未读</span>
          </div>
        </section>
      </div>
    </div>
  </div>
</template>

<style scoped>
.import-rule {
  margin: 0.35rem 0 0.75rem;
  color: var(--text-dim);
  font-size: 0.78rem;
  line-height: 1.6;
  max-width: 78ch;
}
.import-rule code {
  color: var(--text-body);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
.diary-layout {
  display: flex;
  gap: 1rem;
  align-items: flex-start;
}
.page-error-row { display: flex; align-items: flex-start; gap: 8px; }
.page-error-row :deep(.error-banner), .page-error-row > :first-child { flex: 1; min-width: 0; }
.diary-empty-hint {
  margin: 0 0 8px;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: var(--hover-wash);
  color: var(--text-dim);
  font-size: 12.5px;
}
.diary-calendar {
  width: 19rem;
  flex-shrink: 0;
}
.diary-editor {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.cal-head {
  display: flex;
  align-items: center;
  gap: 0.4rem;
  margin-bottom: 0.6rem;
}
.cal-month-picker {
  flex: 1;
  min-width: 0;
  background: var(--bg-1);
  color: var(--text-body);
  border: 1px solid var(--border);
  border-radius: 0.45rem;
  padding: 0.42rem 0.55rem;
  font: inherit;
}
.cal-weekdays {
  display: grid;
  grid-template-columns: repeat(7, 1fr);
  text-align: center;
  font-size: 0.72rem;
  color: var(--text-dim);
  margin-bottom: 0.25rem;
}
.cal-grid {
  display: grid;
  grid-template-columns: repeat(7, 1fr);
  gap: 2px;
}
.cal-cell {
  position: relative;
  aspect-ratio: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: 0.4rem;
  border: 1px solid transparent;
  background: transparent;
  color: var(--text);
  cursor: pointer;
  font-size: 0.82rem;
}
.cal-cell:hover {
  background: var(--hover-wash, rgba(183, 156, 255, 0.1));
}
.cal-cell.other-month {
  color: var(--text-dim);
  opacity: 0.5;
}
.cal-cell.today {
  border-color: var(--accent-dim);
}
.cal-cell.selected {
  background: var(--chip-accent-bg);
  border-color: var(--accent);
  color: var(--text-hi);
  font-weight: 600;
}
.cal-num {
  line-height: 1;
}
.cal-dot {
  position: absolute;
  bottom: 4px;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--text-dim);
}
.dot-read { background: var(--accent); }
.dot-pending_reread { background: var(--warn, #e0a458); }
.dot-failed { background: var(--warn, #e0a458); }
.dot-unread { background: var(--text-dim); }
.cal-legend {
  display: flex;
  gap: 0.8rem;
  margin-top: 0.7rem;
  font-size: 0.7rem;
  color: var(--text-dim);
}
.cal-legend span {
  display: inline-flex;
  align-items: center;
  gap: 0.3rem;
}
.cal-legend .cal-dot {
  position: static;
}
.editor-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.6rem;
  flex-wrap: wrap;
  margin-bottom: 0.6rem;
}
.editor-date {
  display: flex;
  align-items: center;
  gap: 0.5rem;
  font-weight: 600;
  color: var(--text-hi);
}
.editor-actions {
  display: flex;
  align-items: center;
  gap: 0.5rem;
}
.btn-save {
  background: var(--chip-accent-bg);
  border-color: var(--accent);
  color: var(--text-hi);
}
.btn-save:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}
.hidden-input {
  display: none;
}
.import-progress {
  margin-bottom: 0.6rem;
  font-size: 0.78rem;
  color: var(--text-dim);
}
.import-progress-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 0.6rem;
  margin-bottom: 0.3rem;
}
.import-counts {
  display: inline-flex;
  gap: 0.5rem;
}
.import-failed {
  color: var(--warn, #e0a458);
}
.import-track {
  height: 6px;
  border-radius: 999px;
  background: var(--bg-3);
  overflow: hidden;
}
.import-fill {
  height: 100%;
  border-radius: 999px;
  background: var(--accent);
  transition: width 0.2s ease;
}
.import-file {
  margin-top: 0.25rem;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
/* 加载骨架保持编辑区最小高度，避免加载完页面跳动 */
.diary-editor .loading-skeleton { min-height: clamp(20rem, 46vh, 36rem); }
.editor-foot {
  margin-top: 0.5rem;
  font-size: 0.75rem;
  color: var(--text-dim);
}
.foot-dirty { color: var(--warn, #e0a458); }
.diary-notice {
  font-size: 0.8rem;
  color: var(--text-dim);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.5rem;
}
.diary-retry { flex: none; }
@media (max-width: 900px) {
  .diary-layout { flex-direction: column; }
  .diary-calendar { width: 100%; }
}
</style>