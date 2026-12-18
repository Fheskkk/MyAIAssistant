<script setup lang="ts">
import { onMounted, ref } from 'vue'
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
const render = ref<Render | null>(null)
const injection = ref<Render | null>(null)
const fileStates = ref<Record<string, { state: string; error: string | null }>>({})
const history = ref<History[]>([])
const historyCursor = ref<string | null>(null)
const showHistory = ref(false)
async function run(fn: () => Promise<void>) {
  if (busy.value) return
  busy.value = true; error.value = ''; notice.value = ''
  try { await fn() } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  }
  finally { busy.value = false }
}
async function refresh() {
  const data = await apiRequest<{ files: SoulFile[]; render: Render; last_injection: Render | null; file_states: typeof fileStates.value; names: Names }>('GET', 'soul')
  files.value = data.files; render.value = data.render; injection.value = data.last_injection
  fileStates.value = data.file_states; names.value = data.names
  const page = await apiRequest<{ items: History[]; next_cursor: string | null }>('GET', 'soul/history')
  history.value = page.items; historyCursor.value = page.next_cursor
}
function reasonText(item: History) {
  return Array.isArray(item.reason) ? item.reason.join('；') : (item.reason ?? '')
}
async function moreHistory() {
  await run(async () => {
    if (!historyCursor.value) return
    const page = await apiRequest<{ items: History[]; next_cursor: string | null }>('GET', `soul/history?cursor=${encodeURIComponent(historyCursor.value)}`)
    history.value.push(...page.items); historyCursor.value = page.next_cursor
  })
}
const placeholderAi = '{{ai_name}}'
const placeholderUser = '{{user_name}}'
onMounted(() => { void run(refresh) })
</script>

<template>
  <main class="soul-admin">
    <header><h1>灵魂管理</h1><p>身份、价值观与关系 · 只读查看，改名在外观设置中进行；灵魂文本只由自动演化低频更新。</p><button :disabled="busy" @click="run(refresh)">刷新</button></header>
    <ErrorBanner :message="error" /><p role="status">{{ notice }}</p>
    <section v-if="render"><h2>注入概览</h2><p>渲染状态：{{ render.state }} · 总字数 {{ render.total_chars }}</p><ul><li v-for="stat in render.files" :key="stat.file">{{ stat.file }}：{{ stat.chars }} / {{ stat.capacity }} 字</li></ul><p>当前名称：AI「{{ render.names?.ai_name ?? names?.ai_name }}」 · 用户「{{ render.names?.user_name ?? names?.user_name }}」</p><p v-if="!injection">尚无本进程实际注入报告；以上为最近一次预览渲染。</p><p v-else>最近实际渲染：{{ injection.state }} · 总字数 {{ injection.total_chars }}。</p><details v-if="render.read_errors.length"><summary>读取异常详情</summary><pre>{{ JSON.stringify({ read_errors: render.read_errors, file_states: fileStates }, null, 2) }}</pre></details></section>
    <p class="hint">占位符 <code v-text="placeholderAi"></code> / <code v-text="placeholderUser"></code> 会在实际注入时替换为当前名称，下方正文按存档原样显示。</p>
    <section v-for="file in files" :key="file.file"><h2>{{ file.file }}</h2><p>{{ file.path }} · {{ fileStates[file.key]?.state }} · {{ file.chars }} / {{ file.capacity }} 字</p><article v-for="paragraph in file.paragraphs" :key="paragraph.target.start"><pre>{{ paragraph.content || '空文件插入锚' }}</pre><p>来源：{{ paragraph.lineage }}</p><details><summary>来源引用</summary><pre>{{ JSON.stringify({ added: paragraph.added_refs, inherited: paragraph.inherited_refs }, null, 2) }}</pre></details></article></section>
    <button @click="showHistory = !showHistory">演化历史</button>
    <section v-if="showHistory"><h2>演化历史</h2><p>只读展示，这里不提供编辑或撤销操作。</p><p v-if="!history.length">尚无受控版本历史；不倒推旧正文。</p><article v-for="item in history" :key="item.version"><h3>{{ item.file }} · {{ item.actor }} / {{ item.trigger }}</h3><p>{{ reasonText(item) }}</p><p>正文状态：{{ item.body_state }}</p><pre v-if="item.diff !== null">{{ item.diff }}</pre><details><summary>来源</summary><pre>{{ JSON.stringify(item.source_refs, null, 2) }}</pre></details></article><button v-if="historyCursor" :disabled="busy" @click="moreHistory">更多历史</button></section>
  </main>
</template>

<style scoped>
.soul-admin { max-width: 980px; padding: 24px; margin: auto; color: var(--text-body); }
section { margin: 24px 0; padding: 18px; border: 1px solid var(--select-border); border-radius: 12px; }
article { padding: 16px 0; border-top: 1px solid var(--select-border); }
h1 { font-size: 24px; } h2 { font-size: 18px; margin-bottom: 12px; } p { margin: 8px 0; }
p.hint { color: var(--text-muted, #8a8a8a); font-size: 13px; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; font: inherit; }
button { padding: 8px 12px; margin: 8px 8px 8px 0; border: 1px solid var(--select-border); border-radius: 6px; } button:disabled { opacity: .5; }
@media (max-width: 600px) { .soul-admin { padding: 16px; } section { padding: 12px; } }
</style>
