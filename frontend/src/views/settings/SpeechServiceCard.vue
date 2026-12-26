<script setup lang="ts">
/**
 * 语音服务卡（原「设置 · 语音」页并入用途配置）：
 * - 语音渠道台账（注册表内厂商可编辑/删除，注册表外只读异常态）；
 * - tts / asr 用途绑定（渠道 + 模型名）；
 * - 合成参数（voice / format / sample_rate）与试听。
 */
import { onMounted, onUnmounted, ref } from 'vue'
import {
  apiRequest,
  ApiError,
  authHeaders,
  currentApiBase,
  describeApiErrorCode,
  joinUrl,
  noteUnauthorized,
} from '../../api/client'
import { connectionEpoch } from '../../stores/connectionEpoch'
import { encodeWav } from '../../audio/wav'
import { classifyMicFailure } from '../../audio/voiceErrors'
import { buildMultipartBody } from '../../composables/useVoiceInput'

interface SpeechProviderRow {
  name: string
  vendor_ok: boolean
  base_url: string
  api_key_set: boolean
  env_var?: string
  source?: string
}

const providers = ref<SpeechProviderRow[]>([])
const availableVendors = ref<string[]>([])
const loading = ref(false)
const failed = ref(false)
const error = ref('')

const formOpen = ref(false)
const formMode = ref<'add' | 'edit'>('add')
const formVendor = ref('')
const formBaseUrl = ref('')
const formApiKey = ref('')
const formBusy = ref(false)
const formError = ref('')

const deleteTarget = ref('')
const deleteBusy = ref(false)
const deleteError = ref('')

const ttsProvider = ref('')
const ttsModel = ref('')
const asrProvider = ref('')
const asrModel = ref('')
const roleBusy = ref('')
const roleErrors = ref<Record<string, string>>({ tts: '', asr: '' })
const roleOk = ref<Record<string, boolean>>({ tts: false, asr: false })
const rolesLoaded = ref(false)

const paramsVoice = ref('')
const paramsFormat = ref('')
const paramsRate = ref('')
const paramsBusy = ref(false)
const paramsOk = ref(false)
const paramsError = ref('')
const paramsLoaded = ref(false)

const previewText = ref('')
const previewing = ref(false)
const previewUrl = ref('')
const previewError = ref('')

function errText(value: unknown): string {
  return value instanceof Error ? value.message : String(value)
}

function splitRef(value: string): { provider: string; model: string } {
  const slash = value.indexOf('/')
  if (slash <= 0) return { provider: '', model: value }
  return { provider: value.slice(0, slash), model: value.slice(slash + 1) }
}

async function loadProviders(): Promise<void> {
  loading.value = true
  failed.value = false
  error.value = ''
  try {
    const data = await apiRequest<unknown>('GET', 'config/speech/providers')
    const rows: SpeechProviderRow[] = []
    const raw = (data as { providers?: unknown } | null)?.providers
    if (Array.isArray(raw)) {
      for (const item of raw) {
        if (!item || typeof item !== 'object') continue
        const rec = item as Record<string, unknown>
        if (typeof rec.name !== 'string' || !rec.name) continue
        rows.push({
          name: rec.name,
          vendor_ok: rec.vendor_ok === true,
          base_url: typeof rec.base_url === 'string' ? rec.base_url : '',
          api_key_set: rec.api_key_set === true,
          env_var: typeof rec.env_var === 'string' ? rec.env_var : undefined,
          source: typeof rec.source === 'string' ? rec.source : undefined,
        })
      }
    }
    providers.value = rows
    const vendors = (data as { available_vendors?: unknown } | null)?.available_vendors
    availableVendors.value = Array.isArray(vendors)
      ? vendors.filter((item): item is string => typeof item === 'string' && item.length > 0)
      : []
  } catch (err) {
    failed.value = true
    error.value = errText(err)
  } finally {
    loading.value = false
  }
}

async function loadRoles(): Promise<void> {
  try {
    const data = await apiRequest<unknown>('GET', 'config/speech/roles')
    const map: Record<string, string> = {}
    const raw = (data as { roles?: unknown } | null)?.roles
    if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
      for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
        if (typeof value === 'string') map[key] = value
      }
    }
    const tts = splitRef(map.tts ?? '')
    const asr = splitRef(map.asr ?? '')
    ttsProvider.value = tts.provider
    ttsModel.value = tts.model
    asrProvider.value = asr.provider
    asrModel.value = asr.model
    roleErrors.value = { tts: '', asr: '' }
    rolesLoaded.value = true
  } catch (err) {
    roleErrors.value = { tts: errText(err), asr: '' }
  }
}

async function loadParams(): Promise<void> {
  try {
    const data = await apiRequest<unknown>('GET', 'config/speech/params')
    const tts = (data as { params?: { tts?: unknown } } | null)?.params?.tts
    const rec = tts && typeof tts === 'object' && !Array.isArray(tts) ? (tts as Record<string, unknown>) : {}
    paramsVoice.value = rec.voice === undefined ? '' : String(rec.voice)
    paramsFormat.value = rec.format === undefined ? '' : String(rec.format)
    paramsRate.value = rec.sample_rate === undefined ? '' : String(rec.sample_rate)
    paramsError.value = ''
    paramsLoaded.value = true
  } catch (err) {
    paramsError.value = errText(err)
  }
}

function openAdd(): void {
  formMode.value = 'add'
  formVendor.value = ''
  formBaseUrl.value = ''
  formApiKey.value = ''
  formError.value = ''
  formOpen.value = true
}

function openEdit(row: SpeechProviderRow): void {
  if (!row.vendor_ok) return
  formMode.value = 'edit'
  formVendor.value = row.name
  formBaseUrl.value = row.base_url
  formApiKey.value = ''
  formError.value = ''
  formOpen.value = true
}

async function submitForm(): Promise<void> {
  if (formBusy.value) return
  formError.value = ''
  const name = formVendor.value.trim()
  const baseUrl = formBaseUrl.value.trim()
  if (!name) {
    formError.value = '请选择厂商（注册表内键）。'
    return
  }
  if (!/^https?:\/\//.test(baseUrl)) {
    formError.value = 'base_url 需要以 http(s):// 开头。'
    return
  }
  formBusy.value = true
  try {
    if (formMode.value === 'add') {
      const body: Record<string, string> = { name, base_url: baseUrl }
      if (formApiKey.value.trim()) body.api_key = formApiKey.value.trim()
      await apiRequest('POST', 'config/speech/providers', body)
    } else {
      const body: Record<string, string> = { base_url: baseUrl }
      if (formApiKey.value.trim()) body.api_key = formApiKey.value.trim()
      await apiRequest('PUT', `config/speech/providers/${encodeURIComponent(name)}`, body)
    }
    formOpen.value = false
    await loadProviders()
  } catch (err) {
    formError.value = errText(err)
  } finally {
    formBusy.value = false
  }
}

async function confirmDelete(): Promise<void> {
  if (deleteBusy.value || !deleteTarget.value) return
  deleteBusy.value = true
  deleteError.value = ''
  try {
    await apiRequest('DELETE', `config/speech/providers/${encodeURIComponent(deleteTarget.value)}`)
    deleteTarget.value = ''
    await loadProviders()
  } catch (err) {
    deleteError.value = errText(err)
  } finally {
    deleteBusy.value = false
  }
}

async function saveRole(role: 'tts' | 'asr'): Promise<void> {
  if (roleBusy.value) return
  const provider = role === 'tts' ? ttsProvider.value : asrProvider.value
  const model = (role === 'tts' ? ttsModel.value : asrModel.value).trim()
  roleErrors.value = { ...roleErrors.value, [role]: '' }
  roleOk.value = { ...roleOk.value, [role]: false }
  if (!provider || !model) {
    roleErrors.value = { ...roleErrors.value, [role]: '请选择语音渠道并填写模型名。' }
    return
  }
  roleBusy.value = role
  try {
    await apiRequest('PUT', `config/speech/roles/${role}`, { model: `${provider}/${model}` })
    roleOk.value = { ...roleOk.value, [role]: true }
  } catch (err) {
    roleErrors.value = { ...roleErrors.value, [role]: errText(err) }
  } finally {
    roleBusy.value = ''
  }
}

async function saveParams(): Promise<void> {
  if (paramsBusy.value) return
  paramsBusy.value = true
  paramsError.value = ''
  paramsOk.value = false
  try {
    const body: Record<string, string | number> = {}
    if (paramsVoice.value.trim()) body.voice = paramsVoice.value.trim()
    if (paramsFormat.value.trim()) body.format = paramsFormat.value.trim()
    const rate = paramsRate.value.trim()
    if (rate) body.sample_rate = /^\d+$/.test(rate) ? Number(rate) : rate
    if (!Object.keys(body).length) {
      paramsError.value = '三项都为空时不会提交；要恢复默认请点「恢复默认」。'
      return
    }
    await apiRequest('PUT', 'config/speech/params', body)
    paramsOk.value = true
  } catch (err) {
    paramsError.value = errText(err)
  } finally {
    paramsBusy.value = false
  }
}

/** 恢复出厂默认（与后端 TtsParams 的默认值一致）：voice=longxiaochun /
 *  format=mp3 / sample_rate=22050，写回覆盖层后生效。 */
async function restoreDefaultParams(): Promise<void> {
  if (paramsBusy.value) return
  paramsBusy.value = true
  paramsError.value = ''
  paramsOk.value = false
  paramsVoice.value = 'longxiaochun'
  paramsFormat.value = 'mp3'
  paramsRate.value = '22050'
  try {
    await apiRequest('PUT', 'config/speech/params', {
      voice: 'longxiaochun',
      format: 'mp3',
      sample_rate: 22050,
    })
    paramsOk.value = true
  } catch (err) {
    paramsError.value = errText(err)
  } finally {
    paramsBusy.value = false
  }
}

function closePreview(): void {
  if (previewUrl.value) {
    try {
      URL.revokeObjectURL(previewUrl.value)
    } catch {
      /* 撤销失败容忍 */
    }
  }
  previewUrl.value = ''
}

async function previewTts(): Promise<void> {
  if (previewing.value) return
  const epoch = connectionEpoch.value
  previewing.value = true
  previewError.value = ''
  try {
    const response = await fetch(joinUrl(currentApiBase(), 'config/speech/tts/test'), {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ text: previewText.value.trim() || '这是默认试听短句' }),
    })
    if (epoch !== connectionEpoch.value) return
    noteUnauthorized(response)
    if (!response.ok) {
      let detail = ''
      try {
        const data = (await response.json()) as { detail?: unknown; error?: unknown; message?: unknown }
        for (const key of ['detail', 'error', 'message'] as const) {
          const value = data?.[key]
          if (typeof value === 'string' && value) {
            detail = describeApiErrorCode(value)
            break
          }
        }
      } catch {
        /* 非 JSON 错误体容忍 */
      }
      throw new ApiError('http', response.status, `试听失败（HTTP ${response.status}）${detail ? `：${detail}` : ''}`)
    }
    const blob = await response.blob()
    closePreview()
    previewUrl.value = URL.createObjectURL(blob)
  } catch (err) {
    previewError.value = errText(err)
  } finally {
    previewing.value = false
  }
}

// ── 识别测试（测当前 asr 绑定能否真实转写；服务端纯测试接口，零聊天落账零 AI 触发） ──

const asrRecording = ref(false)
const asrBusy = ref(false)
const asrElapsedSec = ref(0)
const asrResultText = ref('')
const asrEmptyMessage = ref('')
const asrError = ref('')

const ASR_TEST_SAMPLE_RATE = 16000
const ASR_TEST_MAX_MS = 10_000
const ASR_TEST_MAX_BYTES = 10 * 1024 * 1024

let asrStream: MediaStream | null = null
let asrAudioCtx: AudioContext | null = null
let asrSource: MediaStreamAudioSourceNode | null = null
let asrProcessor: ScriptProcessorNode | null = null
let asrPcmChunks: Float32Array[] = []
let asrStopTimer: ReturnType<typeof setTimeout> | null = null
let asrTickTimer: ReturnType<typeof setInterval> | null = null
let asrAbort: AbortController | null = null
let cardDisposed = false

function audioContextCtor(): typeof AudioContext | null {
  const g = globalThis as unknown as {
    AudioContext?: typeof AudioContext
    webkitAudioContext?: typeof AudioContext
  }
  return g.AudioContext ?? g.webkitAudioContext ?? null
}

function clearAsrTimers(): void {
  if (asrStopTimer !== null) {
    clearTimeout(asrStopTimer)
    asrStopTimer = null
  }
  if (asrTickTimer !== null) {
    clearInterval(asrTickTimer)
    asrTickTimer = null
  }
}

function teardownAsrCapture(): void {
  clearAsrTimers()
  if (asrProcessor) {
    asrProcessor.onaudioprocess = null
    try { asrProcessor.disconnect() } catch { /* 已断开 */ }
    asrProcessor = null
  }
  if (asrSource) {
    try { asrSource.disconnect() } catch { /* 已断开 */ }
    asrSource = null
  }
  if (asrStream) {
    for (const track of asrStream.getTracks()) {
      try { track.stop() } catch { /* 已停止 */ }
    }
    asrStream = null
  }
  if (asrAudioCtx) {
    const ctx = asrAudioCtx
    asrAudioCtx = null
    void ctx.close().catch(() => undefined)
  }
}

function resetAsrTestOutput(): void {
  asrResultText.value = ''
  asrEmptyMessage.value = ''
  asrError.value = ''
}

async function startAsrRecord(): Promise<void> {
  if (asrBusy.value || asrRecording.value) return
  resetAsrTestOutput()
  const md = navigator.mediaDevices
  if (!md || typeof md.getUserMedia !== 'function') {
    asrError.value = classifyMicFailure(null, { probeUnavailable: true }).message + ' 也可以改用「选择音频文件」测试。'
    return
  }
  const Ctor = audioContextCtor()
  if (!Ctor) {
    asrError.value = '当前环境不支持音频采集，可改用「选择音频文件」测试。'
    return
  }
  try {
    const media = await md.getUserMedia({ audio: true })
    if (cardDisposed) {
      for (const t of media.getTracks()) t.stop()
      return
    }
    asrStream = media
    const ctx = new Ctor({ sampleRate: ASR_TEST_SAMPLE_RATE })
    asrAudioCtx = ctx
    const src = ctx.createMediaStreamSource(media)
    asrSource = src
    const proc = ctx.createScriptProcessor(4096, 1, 1)
    asrProcessor = proc
    asrPcmChunks = []
    proc.onaudioprocess = (event: AudioProcessingEvent) => {
      const input = event.inputBuffer.getChannelData(0)
      asrPcmChunks.push(new Float32Array(input))
    }
    src.connect(proc)
    proc.connect(ctx.destination)
    asrElapsedSec.value = 0
    asrRecording.value = true
    const startedAt = Date.now()
    asrTickTimer = setInterval(() => {
      asrElapsedSec.value = Math.floor((Date.now() - startedAt) / 1000)
    }, 250)
    asrStopTimer = setTimeout(() => void stopAsrRecord(), ASR_TEST_MAX_MS)
  } catch (err) {
    teardownAsrCapture()
    asrRecording.value = false
    asrError.value = classifyMicFailure(err).message
  }
}

async function stopAsrRecord(): Promise<void> {
  if (!asrRecording.value) return
  asrRecording.value = false
  teardownAsrCapture()
  const total = asrPcmChunks.reduce((sum, chunk) => sum + chunk.length, 0)
  const pcm = new Float32Array(total)
  let offset = 0
  for (const chunk of asrPcmChunks) {
    pcm.set(chunk, offset)
    offset += chunk.length
  }
  asrPcmChunks = []
  if (total < ASR_TEST_SAMPLE_RATE / 10) {
    asrError.value = '录音太短（不足 0.1 秒），请正常说一句话再试。'
    return
  }
  const wav = new Uint8Array(await encodeWav(pcm, ASR_TEST_SAMPLE_RATE).arrayBuffer())
  await runAsrTest(wav, 'asr-test.wav')
}

function toggleAsrRecord(): void {
  if (asrRecording.value) {
    void stopAsrRecord()
  } else {
    void startAsrRecord()
  }
}

async function onAsrFileChange(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement | null
  const file = input?.files?.[0]
  if (input) input.value = ''
  if (!file || asrBusy.value || asrRecording.value) return
  resetAsrTestOutput()
  if (file.size > ASR_TEST_MAX_BYTES) {
    asrError.value = '测试音频超过 10 MiB 上限，请选择更短的音频文件。'
    return
  }
  const bytes = new Uint8Array(await file.arrayBuffer())
  await runAsrTest(bytes, file.name || 'test-audio.wav')
}

async function runAsrTest(bytes: Uint8Array<ArrayBuffer>, filename: string): Promise<void> {
  asrBusy.value = true
  resetAsrTestOutput()
  const controller = new AbortController()
  asrAbort = controller
  const timer = setTimeout(() => controller.abort(), 70_000)
  try {
    const safeName = (filename || 'asr-test.wav').replace(/["\r\n]/g, '_')
    const { body, contentType } = buildMultipartBody(bytes, safeName)
    const response = await fetch(joinUrl(currentApiBase(), 'config/speech/asr/test'), {
      method: 'POST',
      headers: authHeaders({ 'Content-Type': contentType }),
      body,
      signal: controller.signal,
    })
    noteUnauthorized(response)
    const data = (await response.json().catch(() => ({}))) as {
      text?: unknown
      message?: unknown
      detail?: unknown
      error?: unknown
    }
    if (cardDisposed) return
    if (response.ok) {
      if (typeof data.text === 'string' && data.text.trim()) {
        asrResultText.value = data.text
      } else {
        asrEmptyMessage.value = typeof data.message === 'string' && data.message
          ? data.message
          : '识别服务已连通，但没有听出有效说话声。'
      }
    } else {
      const detail = [data.detail, data.error].find((v): v is string => typeof v === 'string' && !!v)
      asrError.value = detail || `识别测试失败（HTTP ${response.status}）`
    }
  } catch (err) {
    console.warn('[speech-service] 识别测试请求失败', err)
    if (!cardDisposed) {
      asrError.value = controller.signal.aborted
        ? '识别测试等待超时：服务端超过 70 秒未返回结果，请检查网络或渠道状态。'
        : '识别测试请求未能送达：请检查网络连接或服务端是否可达。'
    }
  } finally {
    clearTimeout(timer)
    if (asrAbort === controller) asrAbort = null
    if (!cardDisposed) asrBusy.value = false
  }
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') {
    formOpen.value = false
    deleteTarget.value = ''
  }
}

onMounted(() => {
  document.addEventListener('keydown', onKeydown)
  void loadProviders()
  void loadRoles()
  void loadParams()
})
onUnmounted(() => {
  document.removeEventListener('keydown', onKeydown)
  cardDisposed = true
  teardownAsrCapture()
  asrAbort?.abort()
  closePreview()
})
</script>

<template>
  <section class="mm-card mm-speech-card" data-testid="speech-admin-panel">
    <div class="mm-sec-head">
      <div>
        <div class="mm-sec-title">语音服务<span class="mm-sec-sub">语音渠道 · tts/asr 用途 · 合成参数与试听</span></div>
      </div>
      <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" :disabled="loading" @click="loadProviders">刷新渠道</button>
    </div>

    <div v-if="loading" class="mm-hint">正在读取语音渠道…</div>
    <div v-else-if="failed" class="mm-banner mm-banner--err">
      语音渠道面板暂不可达：{{ error }}
      <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="loadProviders">重试</button>
    </div>
    <template v-else>
      <div v-if="providers.length" class="mm-speech-list">
        <div v-for="row in providers" :key="row.name" class="mm-speech-row">
          <span class="mm-speech-name">{{ row.name }}</span>
          <span class="mm-speech-url" :title="row.base_url">{{ row.base_url }}</span>
          <span class="mm-tag" :class="row.vendor_ok ? 'is-text' : 'is-warn'">{{ row.vendor_ok ? '注册表内' : '注册表外' }}</span>
          <span class="mm-status"><i class="mm-dot" :class="row.api_key_set ? 'is-ok' : 'is-warn'"></i>{{ row.api_key_set ? '密钥已设' : '密钥未设' }}</span>
          <div class="mm-row-actions">
            <button type="button" class="mm-icon-btn" title="编辑" :disabled="!row.vendor_ok" @click="openEdit(row)">✎</button>
            <button type="button" class="mm-icon-btn is-danger" title="删除" :disabled="!row.vendor_ok" @click="deleteTarget = row.name; deleteError = ''">🗑</button>
          </div>
        </div>
      </div>
      <div v-else class="mm-hint">还没有语音渠道——点击「添加语音渠道」从厂商注册表接入。</div>

      <div class="mm-speech-actions">
        <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="openAdd">＋ 添加语音渠道</button>
      </div>

      <div v-if="formOpen" class="mm-inline-form">
        <div class="mm-form-grid">
          <div class="mm-field">
            <label class="mm-label">厂商</label>
            <select v-model="formVendor" class="mm-input mm-input--select" :disabled="formMode === 'edit'">
              <option value="" disabled>选择厂商…</option>
              <option v-for="vendor in availableVendors" :key="vendor" :value="vendor">{{ vendor }}</option>
            </select>
          </div>
          <div class="mm-field">
            <label class="mm-label">Base URL</label>
            <input v-model="formBaseUrl" class="mm-input mm-input--mono" placeholder="https://…（DeepSeek 填 https://api.deepseek.com）" autocomplete="off" />
          </div>
        </div>
        <div class="mm-field">
          <label class="mm-label">API Key</label>
          <input v-model="formApiKey" class="mm-input mm-input--mono" type="password" placeholder="留空 = 保留旧密钥 / 本地端点可不填" autocomplete="new-password" />
        </div>
        <div v-if="formError" class="mm-banner mm-banner--err">{{ formError }}</div>
        <div class="mm-inline-foot">
          <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" :disabled="formBusy" @click="formOpen = false">取消</button>
          <button type="button" class="mm-btn mm-btn--primary mm-btn--sm" :disabled="formBusy" @click="submitForm">
            {{ formBusy ? '保存中…' : formMode === 'add' ? '添加渠道' : '保存修改' }}
          </button>
        </div>
      </div>

      <div v-if="deleteTarget" class="mm-banner mm-banner--warn">
        确认删除语音渠道 {{ deleteTarget }}？引用它的 tts/asr 绑定会一并失效。
        <div class="mm-banner-actions">
          <button type="button" class="mm-btn mm-btn--danger mm-btn--sm" :disabled="deleteBusy" @click="confirmDelete">
            {{ deleteBusy ? '删除中…' : '确认删除' }}
          </button>
          <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="deleteTarget = ''">取消</button>
        </div>
        <div v-if="deleteError" class="mm-hint is-danger">{{ deleteError }}</div>
      </div>

      <div class="mm-divider"></div>
      <div class="mm-form-sec-title">语音用途绑定</div>
      <div v-if="rolesLoaded" class="mm-speech-bind">
        <div class="mm-bind-row">
          <span class="mm-bind-label">语音合成 tts</span>
          <select v-model="ttsProvider" class="mm-input mm-input--select mm-input--small">
            <option value="">选择渠道…</option>
            <option v-for="row in providers" :key="row.name" :value="row.name">{{ row.name }}</option>
          </select>
          <input v-model="ttsModel" class="mm-input mm-input--mono mm-input--small" placeholder="模型名（百炼 cosyvoice-v1；DeepSeek stella/tide）" autocomplete="off" />
          <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" :disabled="roleBusy === 'tts'" @click="saveRole('tts')">保存</button>
          <span v-if="roleOk.tts" class="mm-ok">✓ 已保存</span>
        </div>
        <div v-if="roleErrors.tts" class="mm-hint is-danger">{{ roleErrors.tts }}</div>
        <div class="mm-bind-row">
          <span class="mm-bind-label">语音识别 asr</span>
          <select v-model="asrProvider" class="mm-input mm-input--select mm-input--small">
            <option value="">选择渠道…</option>
            <option v-for="row in providers" :key="row.name" :value="row.name">{{ row.name }}</option>
          </select>
          <input v-model="asrModel" class="mm-input mm-input--mono mm-input--small" placeholder="模型名（百炼 paraformer-v2；DeepSeek asr）" autocomplete="off" />
          <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" :disabled="roleBusy === 'asr'" @click="saveRole('asr')">保存</button>
          <span v-if="roleOk.asr" class="mm-ok">✓ 已保存</span>
        </div>
        <div v-if="roleErrors.asr" class="mm-hint is-danger">{{ roleErrors.asr }}</div>
      </div>

      <div class="mm-divider"></div>
      <div class="mm-form-sec-title">合成参数</div>
      <div v-if="paramsLoaded" class="mm-param-row">
        <input v-model="paramsVoice" class="mm-input mm-input--small" placeholder="voice 音色名" aria-label="voice" />
        <input v-model="paramsFormat" class="mm-input mm-input--small" placeholder="format 音频格式" aria-label="format" />
        <input v-model="paramsRate" class="mm-input mm-input--small" placeholder="sample_rate 采样率" aria-label="sample_rate" />
        <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" :disabled="paramsBusy" @click="saveParams">保存参数</button>
        <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" :disabled="paramsBusy" @click="restoreDefaultParams">恢复默认</button>
        <span v-if="paramsOk" class="mm-ok">✓ 已保存</span>
      </div>
      <div v-if="paramsLoaded" class="mm-hint">留空 = 保持原值；点「恢复默认」可还原为出厂音色、格式与采样率。</div>
      <div v-if="paramsError" class="mm-hint is-danger">{{ paramsError }}</div>

      <div class="mm-divider"></div>
      <div class="mm-form-sec-title">试听</div>
      <div class="mm-param-row">
        <input v-model="previewText" class="mm-input" placeholder="试听短句（留空用默认短句）" aria-label="试听短句" />
        <button type="button" class="mm-btn mm-btn--ghost" :disabled="previewing" @click="previewTts">
          {{ previewing ? '合成中…' : '试听' }}
        </button>
      </div>
      <div v-if="previewUrl" class="mm-audio-row">
        <audio :src="previewUrl" controls style="width: 100%"></audio>
        <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="closePreview">关闭</button>
      </div>
      <div v-if="previewError" class="mm-hint is-danger">{{ previewError }}</div>

      <div class="mm-divider"></div>
      <div class="mm-form-sec-title">识别测试<span class="mm-sec-sub">测当前 asr 绑定能否真实转写 · 不写入聊天记录、不触发 AI</span></div>
      <div class="mm-param-row" data-testid="asr-test-controls">
        <button
          type="button"
          class="mm-btn mm-btn--primary mm-btn--sm"
          data-testid="asr-test-record"
          :disabled="asrBusy"
          @click="toggleAsrRecord"
        >
          {{ asrRecording ? `停止并识别（已录 ${asrElapsedSec}s）` : asrBusy ? '识别中…' : '录一段测试（最长 10 秒）' }}
        </button>
        <label class="mm-btn mm-btn--ghost mm-btn--sm" :style="{ opacity: asrRecording || asrBusy ? '0.6' : '1' }">
          选择音频文件
          <input
            type="file"
            accept=".wav,.mp3,.m4a,.ogg,.opus,audio/wav,audio/mpeg,audio/ogg"
            data-testid="asr-test-file"
            style="display: none"
            :disabled="asrRecording || asrBusy"
            @change="onAsrFileChange"
          />
        </label>
      </div>
      <div v-if="asrBusy && !asrRecording" class="mm-hint" role="status">正在调用当前 asr 渠道识别，请稍候…</div>
      <div v-if="asrResultText" class="mm-ok" data-testid="asr-test-success">✓ 识别成功：{{ asrResultText }}</div>
      <div v-if="asrEmptyMessage" class="mm-hint" data-testid="asr-test-empty">{{ asrEmptyMessage }}</div>
      <div v-if="asrError" class="mm-banner mm-banner--err" data-testid="asr-test-error" role="alert">{{ asrError }}</div>
    </template>
  </section>
</template>
