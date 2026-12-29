<script setup lang="ts">
/**
 * SoulView（soul）——灵魂文件只读视图。
 *
 * 身份、价值观与关系文本按段落展示；注入概览、文件状态与演化历史都来自 /soul。
 * 这里不提供编辑、撤销或重跑：改名在外观设置，灵魂文本只由自动演化低频更新。
 */
import { computed, onMounted, ref } from 'vue'
import { apiRequest } from '../api/client'
import ErrorBanner from '../components/ErrorBanner.vue'

type Locator = { version: string; start: number; end: number; text_hash: string; coordinate_system: string }
type Paragraph = { target: Locator; content: string; lineage: string; added_refs: unknown[]; inherited_refs: unknown[] }
type SoulFile = { key: string; file: string; path: string; content: string; version: string; chars: number; capacity: number; paragraphs: Paragraph[] }
type RenderFileStat = { file: string; chars: number; capacity: number }
type Names = { ai_name: string; user_name: string; revision: number; state: string }
type Render = {
  state: string
  rendered_hash: string | null
  file_versions: Record<string, string>
  files: RenderFileStat[]
  total_chars: number
  read_errors: unknown[]
  names: Names | null
  observation?: string
}
type History = { version: string; file: string; request_id: string; actor: string; trigger: string; reason: string[] | string; body_state: string; diff: string | null; source_refs: unknown[] }

const files = ref<SoulFile[]>([])
const names = ref<Names | null>(null)
const error = ref('')
const notice = ref('')
const busy = ref(false)
const loading = ref(true)
const render = ref<Render | null>(null)
const injection = ref<Render | null>(null)
const fileStates = ref<Record<string, { state: string; error: string | null }>>({})
const history = ref<History[]>([])
const historyCursor = ref<string | null>(null)
const showHistory = ref(false)

const placeholderAi = '{{ai_name}}'
const placeholderUser = '{{user_name}}'
const paragraphCount = computed(() =>
  files.value.reduce((total, file) => total + file.paragraphs.length, 0))

async function fetchSoul(): Promise<void> {
  const data = await apiRequest<{ files: SoulFile[]; render: Render; last_injection: Render | null; file_states: typeof fileStates.value; names: Names }>('GET', 'soul')
  files.value = Array.isArray(data.files) ? data.files : []
  render.value = data.render ?? null
  injection.value = data.last_injection ?? null
  fileStates.value = data.file_states ?? {}
  names.value = data.names ?? null
  const page = await apiRequest<{ items: History[]; next_cursor: string | null }>('GET', 'soul/history')
  history.value = Array.isArray(page.items) ? page.items : []
  historyCursor.value = page.next_cursor ?? null
}

/** 首次进入/刷新/失败重试共用；失败保留旧内容，只显示错误与重试。 */
async function loadAll(): Promise<void> {
  if (busy.value) return
  busy.value = true
  loading.value = true
  error.value = ''
  notice.value = ''
  try {
    await fetchSoul()
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
    loading.value = false
  }
}

async function moreHistory(): Promise<void> {
  if (busy.value || !historyCursor.value) return
  busy.value = true
  error.value = ''
  try {
    const page = await apiRequest<{ items: History[]; next_cursor: string | null }>(
      'GET', `soul/history?cursor=${encodeURIComponent(historyCursor.value)}`)
    history.value.push(...(page.items ?? []))
    historyCursor.value = page.next_cursor ?? null
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}

function reasonText(item: History): string {
  return Array.isArray(item.reason) ? item.reason.join('；') : (item.reason ?? '')
}

function fileState(key: string): string {
  return fileStates.value[key]?.state || '状态不可用'
}

const LINEAGE_LABELS: Record<string, string> = {
  known: '来源已记录',
  mixed: '部分来源不明',
  unknown: '来源不明',
}

function lineageText(value: string): string {
  return LINEAGE_LABELS[value] ?? (value || '状态不可用')
}

onMounted(() => { void loadAll() })
</script>

<template>
  <main class="soul-page" data-testid="soul-page">
    <div class="page-header">
      <div class="page-header-copy">
        <div class="page-title">灵魂</div>
        <div class="page-desc">
          身份、价值观与关系 · 只读查看。改名在「设置 → 外观」中进行，灵魂文本只由自动演化低频更新。
        </div>
      </div>
      <div class="page-header-actions">
        <button type="button" class="btn-sm" :disabled="busy" @click="loadAll">
          {{ busy ? '刷新中…' : '刷新' }}
        </button>
        <button
          type="button"
          class="btn-sm"
          :class="{ 'is-active': showHistory }"
          :aria-expanded="showHistory"
          @click="showHistory = !showHistory"
        >演化历史</button>
      </div>
    </div>

    <div class="soul-body">
      <div v-if="error" class="page-error-row" role="group" aria-label="灵魂读取失败">
        <ErrorBanner :message="error" />
        <button type="button" class="btn-sm" :disabled="busy" @click="loadAll">
          {{ busy ? '重试中…' : '重试' }}
        </button>
      </div>
      <p v-if="notice" class="soul-notice" role="status">{{ notice }}</p>

      <div v-if="loading && !render" class="loading-skeleton" data-testid="soul-loading" aria-hidden="true">
        <div class="loading-skeleton-bar"></div>
        <div class="loading-skeleton-line"></div>
        <div class="loading-skeleton-line"></div>
      </div>

      <div v-else-if="!render && !error" class="page-state" data-testid="soul-empty">
        <strong>还没有可读的灵魂文件</strong>
        <span>系统初始化后，这里会出现身份、价值观与关系文本。</span>
        <div class="page-state-actions">
          <button type="button" class="btn-sm" :disabled="busy" @click="loadAll">重新读取</button>
        </div>
      </div>

      <template v-else-if="render">
        <section class="page-card" data-testid="soul-overview">
          <div class="page-card-head">
            <h2 class="page-card-title">注入概览</h2>
            <span class="badge" :class="render.state === 'ok' ? 'badge-accent' : 'badge-warn'">
              {{ render.state === 'ok' ? '渲染正常' : `渲染状态：${render.state || '状态不可用'}` }}
            </span>
          </div>
          <div class="soul-kpis">
            <div class="soul-kpi">
              <span class="soul-kpi-value">{{ render.total_chars }}</span>
              <span class="soul-kpi-label">总字数</span>
            </div>
            <div class="soul-kpi">
              <span class="soul-kpi-value">{{ render.files.length }}</span>
              <span class="soul-kpi-label">文件</span>
            </div>
            <div class="soul-kpi">
              <span class="soul-kpi-value">{{ paragraphCount }}</span>
              <span class="soul-kpi-label">段落</span>
            </div>
          </div>
          <ul class="soul-file-stats">
            <li v-for="stat in render.files" :key="stat.file">
              <span>{{ stat.file }}</span>
              <span class="soul-stat-track" aria-hidden="true">
                <span :style="{ width: `${Math.min(100, stat.capacity ? (stat.chars / stat.capacity) * 100 : 0)}%` }"></span>
              </span>
              <span class="soul-stat-num">{{ stat.chars }} / {{ stat.capacity }} 字</span>
            </li>
          </ul>
          <p class="soul-names">
            当前名称：AI「{{ render.names?.ai_name ?? names?.ai_name ?? '状态不可用' }}」 ·
            用户「{{ render.names?.user_name ?? names?.user_name ?? '状态不可用' }}」
          </p>
          <p class="soul-hint">
            {{ injection
              ? `最近实际渲染：${injection.state} · 总字数 ${injection.total_chars}。`
              : '尚无本进程实际注入报告；以上为最近一次预览渲染。' }}
          </p>
          <details v-if="render.read_errors.length" class="soul-details">
            <summary>读取异常详情（{{ render.read_errors.length }}）</summary>
            <pre>{{ JSON.stringify({ read_errors: render.read_errors, file_states: fileStates }, null, 2) }}</pre>
          </details>
        </section>

        <p class="soul-hint soul-placeholder-hint">
          占位符 <code v-text="placeholderAi"></code> / <code v-text="placeholderUser"></code>
          会在实际注入时替换为当前名称，下方正文按存档原样显示。
        </p>

        <section
          v-for="file in files"
          :key="file.file"
          class="page-card soul-file-card"
          :data-testid="`soul-file-${file.key}`"
        >
          <div class="page-card-head">
            <h2 class="page-card-title">{{ file.file }}</h2>
            <span class="page-card-meta">{{ file.paragraphs.length }} 段 · {{ file.chars }} / {{ file.capacity }} 字</span>
          </div>
          <div class="soul-file-meta">
            <code>{{ file.path }}</code>
            <span class="badge" :class="fileState(file.key) === 'readable' ? 'badge-accent' : 'badge-warn'">
              {{ fileState(file.key) }}
            </span>
          </div>
          <div v-if="file.paragraphs.length" class="soul-paragraphs">
            <article v-for="paragraph in file.paragraphs" :key="paragraph.target.start" class="soul-paragraph">
              <pre>{{ paragraph.content || '空文件插入锚' }}</pre>
              <p class="soul-lineage">来源：{{ lineageText(paragraph.lineage) }}</p>
              <details class="soul-details">
                <summary>来源引用</summary>
                <pre>{{ JSON.stringify({ added: paragraph.added_refs, inherited: paragraph.inherited_refs }, null, 2) }}</pre>
              </details>
            </article>
          </div>
          <p v-else class="page-state page-state--plain">这个文件暂无段落。</p>
        </section>

        <div v-if="!files.length" class="page-state">
          <strong>还没有灵魂正文</strong>
          <span>渲染概览可读，但文件列表为空；稍后刷新再试。</span>
        </div>
      </template>

      <section v-if="showHistory" class="page-card soul-history" data-testid="soul-history">
        <div class="page-card-head">
          <h2 class="page-card-title">演化历史</h2>
          <span class="page-card-meta">只读展示，这里不提供编辑或撤销操作</span>
        </div>
        <p v-if="!history.length" class="page-state page-state--plain">尚无受控版本历史；不倒推旧正文。</p>
        <article v-for="item in history" :key="item.version" class="soul-history-item">
          <h3>{{ item.file }} · {{ item.actor }} / {{ item.trigger }}</h3>
          <p>{{ reasonText(item) }}</p>
          <p class="soul-history-state">正文状态：{{ item.body_state }}</p>
          <pre v-if="item.diff !== null" class="soul-diff">{{ item.diff }}</pre>
          <details class="soul-details">
            <summary>来源</summary>
            <pre>{{ JSON.stringify(item.source_refs, null, 2) }}</pre>
          </details>
        </article>
        <div v-if="historyCursor" class="soul-history-more">
          <button type="button" class="btn-sm" :disabled="busy" @click="moreHistory">
            {{ busy ? '加载中…' : '更多历史' }}
          </button>
        </div>
      </section>
    </div>
  </main>
</template>

<style scoped>
.soul-page { min-height: 100%; }
.soul-body {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding: 0 24px 28px;
  max-width: 1180px;
}
.page-error-row { display: flex; align-items: flex-start; gap: 8px; }
.page-error-row :deep(.error-banner), .page-error-row > :first-child { flex: 1; min-width: 0; }
.soul-notice {
  margin: 0;
  padding: 8px 12px;
  border: 1px solid var(--accent-dim);
  border-radius: var(--radius-sm);
  color: var(--text-body);
  font-size: 12.5px;
}
.is-active { border-color: var(--accent); color: var(--chip-accent-text); background: var(--chip-accent-bg); }
.soul-kpis {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
  margin-bottom: 12px;
}
.soul-kpi {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 10px 12px;
  border: 1px solid var(--border-soft);
  border-radius: var(--radius-sm);
  background: var(--hover-wash);
}
.soul-kpi-value { font-size: 20px; font-weight: 700; color: var(--text-bright); font-family: var(--font-mono); }
.soul-kpi-label { font-size: 11.5px; color: var(--text-dim); }
.soul-file-stats { list-style: none; margin: 0 0 10px; padding: 0; display: flex; flex-direction: column; gap: 7px; }
.soul-file-stats li { display: grid; grid-template-columns: minmax(0, 1fr) minmax(60px, 2fr) auto; align-items: center; gap: 10px; font-size: 12px; color: var(--text); }
.soul-stat-track { height: 5px; border-radius: 999px; background: var(--bg-1); overflow: hidden; }
.soul-stat-track > span { display: block; height: 100%; border-radius: 999px; background: var(--accent); }
.soul-stat-num { color: var(--text-dim); font-family: var(--font-mono); font-size: 11.5px; }
.soul-names { margin: 4px 0; font-size: 12.5px; color: var(--text); }
.soul-hint { margin: 6px 0 0; color: var(--text-dim); font-size: 12px; line-height: 1.6; }
.soul-placeholder-hint { padding: 0 2px; }
.soul-placeholder-hint code { color: var(--text-body); background: var(--code-bg); border-radius: 4px; padding: 1px 5px; }
.soul-details { margin-top: 6px; font-size: 12px; color: var(--text-dim); }
.soul-details summary { cursor: pointer; }
.soul-details pre { margin: 6px 0 0; padding: 8px 10px; border-radius: var(--radius-sm); background: var(--code-bg); color: var(--code-text); overflow: auto; max-height: 320px; }
.soul-file-meta { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; font-size: 11.5px; color: var(--text-dim); }
.soul-file-meta code { color: var(--text); overflow-wrap: anywhere; }
.soul-paragraphs { max-height: 560px; overflow-y: auto; padding-right: 4px; }
.soul-paragraph { padding: 10px 0; border-top: 1px solid var(--border-dim); }
.soul-paragraph:first-child { border-top: 0; padding-top: 0; }
.soul-paragraph pre {
  margin: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  font: inherit;
  font-size: 13px;
  color: var(--text-body);
  line-height: 1.7;
}
.soul-lineage { margin: 6px 0 0; font-size: 11.5px; color: var(--text-dim); }
.soul-history-item { padding: 10px 0; border-top: 1px solid var(--border-dim); }
.soul-history-item:first-of-type { border-top: 0; }
.soul-history-item h3 { margin: 0 0 4px; font-size: 13px; color: var(--text-body); }
.soul-history-item p { margin: 4px 0; font-size: 12.5px; color: var(--text); }
.soul-history-state { color: var(--text-dim) !important; font-size: 11.5px !important; }
.soul-diff {
  margin: 6px 0 0;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  background: var(--code-bg);
  color: var(--code-text);
  font-size: 11.5px;
  white-space: pre-wrap;
  overflow: auto;
  max-height: 240px;
}
.soul-history-more { display: flex; justify-content: center; padding-top: 10px; }
@media (max-width: 900px) {
  .soul-body { padding: 0 16px 20px; }
  .soul-kpis { grid-template-columns: repeat(3, 1fr); }
}
@media (max-width: 600px) {
  .soul-kpis { grid-template-columns: 1fr; }
  .soul-file-stats li { grid-template-columns: minmax(0, 1fr) auto; }
  .soul-stat-track { display: none; }
}
</style>
