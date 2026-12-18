/**
 * stores/voice ——语音自动播放设置（前端契约）。
 *
 * 「语音自动播放」：默认开，设置面 UI 开关驱动；关闭 =
 * audio 帧只渲染播放条不自动调 play()。存储面 = localStorage（本机偏好，
 * 非后端权威态——后端零配置端点消费此设置）；存储不可用（隐私模式等）时
 * 内存态兜底，默认值不受污染。
 *
 * 增补：唇形包络链——Audio 播放期 AnalyserNode 时域采样
 * → RMS 归一化 0..1 → stores/companion → runtime.setMouth（descriptor.params.
 * mouth_open 映射在 runtime 缝内）。播放是主、唇形是增强：AudioContext 创建失败/
 * 缺席 → 链路静默缺席，播放本身不受影响；零播放零创建（惰性——attach 只在播放
 * 发起处调用）；同一时刻只挂一个包络源（后播接管前者归位）；唇形链零 setState
 * （与状态机正交；store 缝天然承载 availability 门控）。
 */
import { ref } from 'vue'
import { authHeaders, currentApiBase, joinUrl } from '../api/client'
import { setCompanionMouth } from './companion'
import { connectionEpoch } from './connectionEpoch'

const STORAGE_KEY = 'assistant_voice_autoplay'

function load(): boolean {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (raw === null) return true // 默认开
    return raw === '1'
  } catch {
    return true
  }
}

export const voiceAutoplay = ref<boolean>(load())

export function setVoiceAutoplay(enabled: boolean): void {
  voiceAutoplay.value = enabled
  try {
    localStorage.setItem(STORAGE_KEY, enabled ? '1' : '0')
  } catch {
    /* 存储不可用：内存态生效即可（本会话内开关仍有效） */
  }
}

/**语音消息占位条回听（点击显式拉流 GET /assets/{ast_id}——preload none
 *  语义：挂载不预取，点击才拉流）。拉流成功经 object URL 播放；拉流/播放失败
 *  静默（占位条照常渲染，不报错；「没听清」类对话语义不在本面）。
 *  播放发起处挂载唇形包络链（「播放时惰性创建」——失败静默缺席，
 *  播放不受影响）；播放失败（play 拒绝）→ 唇形归位断开（播放失败支）。 */
export async function playVoiceAsset(assetId: string): Promise<void> {
  if (!assetId) return
  const epoch = connectionEpoch.value
  try {
    const url = joinUrl(currentApiBase(), `assets/${encodeURIComponent(assetId)}`)
    const response = await fetch(url, { headers: authHeaders() })
    // 切换档案后旧后端音频迟到返回 → 不创建播放器。
    if (epoch !== connectionEpoch.value || !response.ok) return
    const blob = await response.blob()
    if (epoch !== connectionEpoch.value) return
    const audio = new Audio(URL.createObjectURL(blob))
    attachVoiceEnvelope(audio)
    void Promise.resolve(audio.play()).catch(() => {
      /* 自动播放策略拦截：播放面静默降级 */
      detachVoiceEnvelope(audio)
    })
  } catch {
    /* 拉流失败静默：占位条照常渲染 */
  }
}

// ── 历史语音回放（整组多句顺序播放；与流式队列互不共享状态）──

let activeReplay: HTMLAudioElement | null = null
let replayEpoch = 0
let replayFinish: (() => void) | null = null

function stopActiveReplay(): void {
  replayEpoch += 1
  const finish = replayFinish
  replayFinish = null
  const audio = activeReplay
  activeReplay = null
  if (audio) {
    try {
      audio.pause()
    } catch {
      /* 已结束/未开始——静默 */
    }
  }
  if (finish) {
    finish()
    return
  }
  if (audio) {
    detachVoiceEnvelope(audio)
    if (audio.src.startsWith('blob:')) URL.revokeObjectURL(audio.src)
  }
}

/** 一组语音资产按序播放（历史回放组/composer 回放按钮共用）：
 *  新回放抢占旧回放；任一拉流失败跳过该句，不连坐后续句与页面。 */
export async function playVoiceAssets(assetIds: string[]): Promise<void> {
  const ids = (Array.isArray(assetIds) ? assetIds : [])
    .filter((id): id is string => typeof id === 'string' && !!id)
  if (!ids.length) return
  stopActiveReplay()
  const epoch = replayEpoch
  const profileEpoch = connectionEpoch.value
  const stale = (): boolean =>
    epoch !== replayEpoch || profileEpoch !== connectionEpoch.value
  for (const assetId of ids) {
    if (stale()) return
    const url = joinUrl(currentApiBase(), `assets/${encodeURIComponent(assetId)}`)
    let objectUrl = ''
    try {
      const response = await fetch(url, { headers: authHeaders() })
      if (!response.ok) continue
      const blob = await response.blob()
      objectUrl = URL.createObjectURL(blob)
    } catch {
      continue
    }
    if (stale()) {
      URL.revokeObjectURL(objectUrl)
      return
    }
    const audio = new Audio(objectUrl)
    activeReplay = audio
    attachVoiceEnvelope(audio)
    await new Promise<void>((resolve) => {
      let settled = false
      const finish = (): void => {
        if (settled) return
        settled = true
        if (replayFinish === finish) replayFinish = null
        if (activeReplay === audio) activeReplay = null
        detachVoiceEnvelope(audio)
        URL.revokeObjectURL(objectUrl)
        resolve()
      }
      replayFinish = finish
      audio.addEventListener('ended', finish, { once: true })
      audio.addEventListener('error', finish, { once: true })
      try {
        Promise.resolve(audio.play()).catch(finish)
      } catch {
        finish()
      }
    })
  }
}

// ── 唇形包络链（零新依赖——AnalyserNode 为 Web 平台 API）──

/** 包络链记录（MediaElementSource → AnalyserNode 接线对，按活动语音单份持有） */
interface VoiceEnvelopeChain {
  source: MediaElementAudioSourceNode
  analyser: AnalyserNode
}

/** 全局复用的 AudioContext（「全局复用一个」——惰性单例，永不急切创建） */
let sharedAudioContext: AudioContext | null = null
/** 当前包络源（同一时刻只有一个——后播接管前者归位） */
let activeEnvelope: VoiceEnvelopeChain | null = null
let activeEnvelopeEl: HTMLMediaElement | null = null
let envelopeRemovers: Array<() => void> = []
let envelopeRafId = 0
let envelopeBuffer: Float32Array<ArrayBuffer> | null = null
/** RMS → 嘴型增益（归一化曲线/手感为经验值，待演示校准） */
const MOUTH_ENVELOPE_GAIN = 1.4

function resolveAudioContextCtor(): (new () => AudioContext) | null {
  const host = window as unknown as { AudioContext?: unknown; webkitAudioContext?: unknown }
  const candidate = host.AudioContext ?? host.webkitAudioContext
  return typeof candidate === 'function' ? (candidate as new () => AudioContext) : null
}

function stopEnvelopeSampling(): void {
  if (envelopeRafId) {
    try {
      cancelAnimationFrame(envelopeRafId)
    } catch {
      /* 替身环境容忍 */
    }
    envelopeRafId = 0
  }
}

/** 释放当前包络链：停采样 + 摘监听 + 断开（AnalyserNode/source 双节点）+
 *  setMouth(0) 归位（「暂停/播完/播放失败 → setMouth(0) 归位 + 断开」）。
 *：全程零 setState——唇形链与状态机正交。幂等。 */
function releaseActiveEnvelope(): void {
  stopEnvelopeSampling()
  for (const remove of envelopeRemovers) {
    try {
      remove()
    } catch {
      /* 监听移除失败静默 */
    }
  }
  envelopeRemovers = []
  const chain = activeEnvelope
  activeEnvelope = null
  activeEnvelopeEl = null
  if (chain) {
    try {
      chain.analyser.disconnect()
    } catch {
      /* 断开失败静默 */
    }
    try {
      chain.source.disconnect()
    } catch {
      /* 同上 */
    }
  }
  try {
    setCompanionMouth(0)
  } catch {
    /* 归位静默（runtime 缺席/params.mouth_open 缺键由 store 缝吞） */
  }
}

/** 播放失败/结束归位（detach 缝）：el 已被后播接管或链已释放 → 零操作
 *  （防旧元素的迟到失败事件误杀后播的包络链）。 */
export function detachVoiceEnvelope(el?: HTMLMediaElement): void {
  if (el && activeEnvelopeEl !== el) return
  releaseActiveEnvelope()
}

/** 单帧采样：时域数据 → RMS 包络 → 归一化 0..1 → setCompanionMouth
 *  （descriptor.params.mouth_open 映射在 runtime.setMouth 缝内——缺席静默跳过）。 */
function sampleEnvelopeFrame(): void {
  const chain = activeEnvelope
  if (!chain) return
  try {
    const size = chain.analyser.fftSize
    if (!envelopeBuffer || envelopeBuffer.length !== size) {
      envelopeBuffer = new Float32Array(size)
    }
    chain.analyser.getFloatTimeDomainData(envelopeBuffer)
    let sum = 0
    for (let i = 0; i < envelopeBuffer.length; i++) {
      sum += envelopeBuffer[i] * envelopeBuffer[i]
    }
    const rms = Math.sqrt(sum / envelopeBuffer.length)
    const mouth = Math.min(1, Math.max(0, rms * MOUTH_ENVELOPE_GAIN))
    setCompanionMouth(mouth)
  } catch {
    /* 单帧采样失败静默——下一帧自愈 */
  }
}

/** 唇形采样循环（rAF 自驱——原意挂既有 30fps 渲染循环，但该循环本体
 * 在 runtime 内部、无法从外部驱动，故改为 voice 侧 rAF 自驱，
 *  只在播放期存活、归位即停）。 */
function startEnvelopeSampling(): void {
  stopEnvelopeSampling()
  if (typeof requestAnimationFrame !== 'function') return
  const tick = (now: number): void => {
    void now
    envelopeRafId = 0
    if (!activeEnvelope) return
    sampleEnvelopeFrame()
    if (activeEnvelope) envelopeRafId = requestAnimationFrame(tick)
  }
  envelopeRafId = requestAnimationFrame(tick)
}

/**
 * 播放发起处挂载包络链（「Audio 元素接入 AudioContext + AnalyserNode
 * （播放时惰性创建，全局复用一个 AudioContext）」）：AudioContext 全局单例惰性
 * 创建 + MediaElementSource → Analyser → destination 接线 + ended/pause 归位监听。
 * 后播接管：先释放既有链（前者归位）。AudioContext 创建失败（策略拦截）→ 整链
 * 静默缺席，调用面（播放本身）不受影响（「播放是主，唇形是增强」）。
 */
export function attachVoiceEnvelope(el: HTMLMediaElement): void {
  releaseActiveEnvelope()
  try {
    if (!sharedAudioContext) {
      const Ctor = resolveAudioContextCtor()
      if (!Ctor) return
      sharedAudioContext = new Ctor()
      void Promise.resolve(sharedAudioContext.resume?.()).catch(() => {
        /* resume 被策略拦截静默——唇形缺席，播放不受影响 */
      })
    }
    const source = sharedAudioContext.createMediaElementSource(el)
    const analyser = sharedAudioContext.createAnalyser()
    analyser.fftSize = 2048
    source.connect(analyser)
    analyser.connect(sharedAudioContext.destination)
    activeEnvelope = { source, analyser }
    activeEnvelopeEl = el
    const onRelease = (): void => detachVoiceEnvelope(el)
    el.addEventListener('ended', onRelease)
    el.addEventListener('pause', onRelease)
    envelopeRemovers = [
      () => el.removeEventListener('ended', onRelease),
      () => el.removeEventListener('pause', onRelease),
    ]
    startEnvelopeSampling()
  } catch {
    /* AudioContext 创建/接线失败 → 唇形静默缺席（零横幅零噪声，播放不受影响） */
    activeEnvelope = null
    activeEnvelopeEl = null
    envelopeRemovers = []
    stopEnvelopeSampling()
  }
}

// ── 流式音频队列（零新依赖——Web Audio 平台 API）──
//
// audio_chunk 二进制（裸 PCM16 LE）→ createBuffer(1, n, sampleRate) → BufferSource
// .start(nextChunkTime) 连续排程：队列空闲时首块留 FIRST_CHUNK_GAP_S 播，其后
// nextChunkTime += duration 无缝衔接（跨句同样）。<audio> 元素只服务留档回放。
// AudioContext 与唇形链共用惰性单例；suspended（自动播放拦截）→ audioBlocked 可见
// 标志 + resume()，running 后清除（不静默）。

/** 首块起播留白（params.tts.first_chunk_gap_ms 出厂 30——前端硬编码同值） */
const FIRST_CHUNK_GAP_S = 0.03
/** 已流式播放过的 (speechId, seq) 记账上限（留档 audio 帧据此免重复自动播放） */
const STREAMED_KEYS_MAX = 256

export interface PcmChunkHeader {
  speechId: string
  seq: number
  sampleRate: number
  channels?: number
  encoding?: string
  /** 服务端会话内代次；旧代次块在取消确认后丢弃 */
  generation?: number
}

/** AudioContext 处于 suspended（浏览器自动播放策略拦截）→ true，恢复后 false */
export const audioBlocked = ref<boolean>(false)

let queueOutput: GainNode | null = null
let queueAnalyser: AnalyserNode | null = null
let queueEnvelopeWanted = false
let queueRafId = 0
let queueBuffer: Float32Array<ArrayBuffer> | null = null
let nextChunkTime = 0
let resumePending = false
/** 奇数字节块的余字节：只为同一 speechId#seq 携带到下一块拼接对齐，换句即丢 */
let pcmCarry: { key: string; byte: number } | null = null
const scheduledSources = new Set<AudioBufferSourceNode>()
const playbackIdleListeners = new Set<() => void>()
const droppedSpeechIds = new Set<string>()
const streamedKeys: string[] = []
/** 最近一块排程所属的 speechId（打断帧携带的「当前在播轮」） */
let lastScheduledSpeechId: string | null = null
/**最近一次打断的 speechId（其后同 id 的 audio_chunk 丢弃） */
let interruptedSpeechId: string | null = null
/** 最近一句 audio_done 的 (speechId, seq)——下一句在排空后到达即 underrun */
let lastDoneKey: string | null = null

/** 播放队列本地指标：首音延迟 / 句间空隙 / underrun（不记录正文） */
export interface PlaybackMetrics {
  chunks: number
  sentences: number
  underruns: number
  firstAudioMs: number | null
  lastGapMs: number | null
}

const EMPTY_PLAYBACK_METRICS: PlaybackMetrics = {
  chunks: 0,
  sentences: 0,
  underruns: 0,
  firstAudioMs: null,
  lastGapMs: null,
}

export const playbackMetrics = ref<PlaybackMetrics>({ ...EMPTY_PLAYBACK_METRICS })

/** 插话取消指标：本地清场耗时、服务端确认等待、取消后丢弃的旧代次块数 */
export const interruptLatencyMs = ref<number | null>(null)
export const interruptAckMs = ref<number | null>(null)
export const lateAudioDropped = ref<number>(0)
/** 待服务端确认的打断（speechId；null = 无待确认）——确认前 UI 显示「打断中…」 */
export const interruptPending = ref<string | null>(null)
/** 服务端已确认取消的最大代次：其后 ≤ 该代次的音频块一律丢弃 */
export const interruptedGeneration = ref<number | null>(null)
let interruptStartedAt = 0

function nowMs(): number {
  return typeof performance !== 'undefined' && typeof performance.now === 'function'
    ? performance.now()
    : Date.now()
}

export function resetPlaybackMetrics(): void {
  playbackMetrics.value = { ...EMPTY_PLAYBACK_METRICS }
  interruptLatencyMs.value = null
  interruptAckMs.value = null
  lateAudioDropped.value = 0
  interruptPending.value = null
  interruptedGeneration.value = null
  interruptStartedAt = 0
}

function streamKey(speechId: string, seq: number): string {
  return `${speechId}#${seq}`
}

/** 某句是否已经走过流式播放（ChatView 据此让留档 audio 帧只挂回放条不自动播放） */
export function wasStreamed(speechId: string | undefined, seq: number | undefined): boolean {
  if (!speechId || typeof seq !== 'number') return false
  return streamedKeys.includes(streamKey(speechId, seq))
}

function ensureQueueContext(): AudioContext | null {
  try {
    if (!sharedAudioContext) {
      const Ctor = resolveAudioContextCtor()
      if (!Ctor) return null
      sharedAudioContext = new Ctor()
    }
    return sharedAudioContext
  } catch {
    return null
  }
}

/** suspended → 置可见标志并尝试 resume；running 后清除（不静默）。
 *  fromGesture：用户手势入口绕过 resumePending 守卫——无手势时的 resume() 可能永久挂起，
 *  守卫只节流非手势路径（入队），否则点击恢复永远发不出 resume */
function checkAutoplayBlocked(ctx: AudioContext, fromGesture = false): void {
  if (ctx.state !== 'suspended') {
    audioBlocked.value = false
    return
  }
  audioBlocked.value = true
  if (resumePending && !fromGesture) return
  resumePending = true
  try {
    void Promise.resolve(ctx.resume())
      .then(() => {
        if (ctx.state === 'running') audioBlocked.value = false
      })
      .catch(() => {
        /* 仍被拦截：标志保持，等待下一次用户手势后的入队重试 */
      })
      .finally(() => {
        resumePending = false
      })
  } catch {
    resumePending = false
  }
}

function ensureQueueOutput(ctx: AudioContext): AudioNode {
  if (!queueOutput) {
    queueOutput = ctx.createGain()
    queueOutput.connect(ctx.destination)
  }
  if (queueEnvelopeWanted && !queueAnalyser) {
    try {
      queueAnalyser = ctx.createAnalyser()
      queueAnalyser.fftSize = 2048
      queueOutput.connect(queueAnalyser)
    } catch {
      queueAnalyser = null // 唇形是增强面：接线失败静默缺席
    }
  }
  return queueOutput
}

function stopQueueSampling(): void {
  if (queueRafId) {
    try {
      cancelAnimationFrame(queueRafId)
    } catch {
      /* 替身环境容忍 */
    }
    queueRafId = 0
  }
}

function queueMouthZero(): void {
  try {
    setCompanionMouth(0)
  } catch {
    /* 归位静默 */
  }
}

function sampleQueueFrame(): void {
  const analyser = queueAnalyser
  if (!analyser) return
  try {
    const size = analyser.fftSize
    if (!queueBuffer || queueBuffer.length !== size) queueBuffer = new Float32Array(size)
    analyser.getFloatTimeDomainData(queueBuffer)
    let sum = 0
    for (let i = 0; i < queueBuffer.length; i++) sum += queueBuffer[i] * queueBuffer[i]
    const rms = Math.sqrt(sum / queueBuffer.length)
    setCompanionMouth(Math.min(1, Math.max(0, rms * MOUTH_ENVELOPE_GAIN)))
  } catch {
    /* 单帧采样失败静默——下一帧自愈 */
  }
}

/** 队列唇形采样（rAF 自驱，仅在有在播 source 时存活；全部结束即归零停泵） */
function startQueueSampling(): void {
  if (queueRafId || !queueAnalyser || typeof requestAnimationFrame !== 'function') return
  const tick = (): void => {
    queueRafId = 0
    if (!queueAnalyser || scheduledSources.size === 0) return
    sampleQueueFrame()
    queueRafId = requestAnimationFrame(tick)
  }
  queueRafId = requestAnimationFrame(tick)
}

function pcm16ToFloat32(pcm: ArrayBuffer): Float32Array<ArrayBuffer> {
  const samples = Math.floor(pcm.byteLength / 2)
  const view = new DataView(pcm, 0, samples * 2)
  const out = new Float32Array(samples)
  for (let i = 0; i < samples; i++) out[i] = view.getInt16(i * 2, true) / 32768
  return out
}

/** PCM16 两字节对齐：上一块的余字节前置拼接，本块奇数时末字节留待下一块 */
function alignPcm16(key: string, pcm: ArrayBuffer): ArrayBuffer {
  const carry = pcmCarry && pcmCarry.key === key ? pcmCarry.byte : null
  pcmCarry = null
  const src = new Uint8Array(pcm)
  const total = src.length + (carry === null ? 0 : 1)
  if (carry === null && total % 2 === 0) return pcm
  const merged = new Uint8Array(total)
  let offset = 0
  if (carry !== null) merged[offset++] = carry
  merged.set(src, offset)
  if (total % 2 === 1) {
    pcmCarry = { key, byte: merged[total - 1] }
    return merged.buffer.slice(0, total - 1)
  }
  return merged.buffer
}

/** 一块 PCM 入队排程：已清队的 speechId 迟到块丢弃；首块/队列欠载留 gap 播 */
export function enqueuePcm(header: PcmChunkHeader, pcm: ArrayBuffer): void {
  if (!header || !header.speechId) return
  if (header.generation !== undefined && interruptedGeneration.value !== null
    && header.generation <= interruptedGeneration.value) {
    lateAudioDropped.value += 1 // 已确认取消的旧代次块丢弃
    return
  }
  if (droppedSpeechIds.has(header.speechId)) {
    lateAudioDropped.value += 1
    return
  }
  if (header.speechId === interruptedSpeechId) {
    lateAudioDropped.value += 1 // ：打断轮的迟到块丢弃
    return
  }
  const ctx = ensureQueueContext()
  if (!ctx) return
  checkAutoplayBlocked(ctx)
  const floats = pcm16ToFloat32(alignPcm16(streamKey(header.speechId, header.seq), pcm))
  if (!floats.length || !(header.sampleRate > 0)) return
  try {
    const output = ensureQueueOutput(ctx)
    const buffer = ctx.createBuffer(1, floats.length, header.sampleRate)
    buffer.getChannelData(0).set(floats)
    const source = ctx.createBufferSource()
    source.buffer = buffer
    source.connect(output)
    const now = ctx.currentTime
    const emptyBefore = scheduledSources.size === 0
    const previousDone = header.seq > 0
      && lastDoneKey === streamKey(header.speechId, header.seq - 1)
    const priorEnd = nextChunkTime
    const startAt = nextChunkTime > now ? nextChunkTime : now + FIRST_CHUNK_GAP_S
    nextChunkTime = startAt + buffer.duration
    if (lastScheduledSpeechId !== header.speechId) {
      // 本轮首块：只记起播等待，不算 underrun
      playbackMetrics.value.firstAudioMs = Math.max(0, Math.round((startAt - now) * 1000))
    } else if (emptyBefore && previousDone) {
      // 上一句播完、队列已空，下一句才到达 → 真实可听空隙 / underrun
      playbackMetrics.value.underruns += 1
      playbackMetrics.value.lastGapMs = Math.max(0, Math.round((startAt - priorEnd) * 1000))
    }
    source.onended = () => {
      const drained = scheduledSources.delete(source) && scheduledSources.size === 0
      try {
        source.disconnect()
      } catch {
        /* 断开失败静默 */
      }
      if (drained) {
        stopQueueSampling()
        queueMouthZero()
        for (const listener of [...playbackIdleListeners]) {
          try {
            listener()
          } catch {
            /* 单个订阅失败不连坐播放队列及其他订阅 */
          }
        }
      }
    }
    source.start(startAt)
    // start 失败不得留下永不 ended 的幻影 source；真实 ended 异步派发，成功后再记账安全
    scheduledSources.add(source)
    lastScheduledSpeechId = header.speechId
    playbackMetrics.value.chunks += 1
    const key = streamKey(header.speechId, header.seq)
    if (!streamedKeys.includes(key)) {
      playbackMetrics.value.sentences += 1
      streamedKeys.push(key)
      if (streamedKeys.length > STREAMED_KEYS_MAX) streamedKeys.shift()
    }
    startQueueSampling()
  } catch {
    /* 单块排程失败静默——后续块照常（播放面不炸流） */
  }
}

/** 该句权威结束（audio_done）：排程本身已连续，无需动作；队列空闲时确保口型归零 */
export function markSpeechDone(speechId: string, seq: number): void {
  if (pcmCarry && pcmCarry.key === streamKey(speechId, seq)) pcmCarry = null // 句末残半样本丢弃
  lastDoneKey = streamKey(speechId, seq)
  if (scheduledSources.size === 0) {
    stopQueueSampling()
    queueMouthZero()
  }
}

/** 清队：stop 全部已排程 source，记下其 speechId 使迟到块被丢，排程游标复位 */
export function clearAudioQueue(): void {
  stopActiveReplay()
  for (const key of streamedKeys) {
    const speechId = key.slice(0, key.lastIndexOf('#'))
    if (speechId) droppedSpeechIds.add(speechId)
  }
  for (const source of scheduledSources) {
    try {
      source.onended = null
      source.stop()
    } catch {
      /* 已结束/未开始的 source 静默 */
    }
    try {
      source.disconnect()
    } catch {
      /* 同上 */
    }
  }
  scheduledSources.clear()
  nextChunkTime = 0
  pcmCarry = null
  lastDoneKey = null
  lastScheduledSpeechId = null
  interruptPending.value = null
  stopQueueSampling()
  queueMouthZero()
}

// ── 打断：VAD 开口 / 下行 user_activity → 清场 ──

/** 入站音频代次：每次打断 +1（消费方据此判定「打断之前排程的音频已作废」） */
export const incomingAudioEpoch = ref<number>(0)

/** 队列里是否有已排程且未结束的 source（「在播」判定——打断只在此时触发） */
export function isPlaying(): boolean {
  return scheduledSources.size > 0
}

/** 已排程 source 从非空自然排空时通知；强制清队不通知，订阅当下不补发。 */
export function onPlaybackIdle(listener: () => void): () => void {
  playbackIdleListeners.add(listener)
  return () => {
    playbackIdleListeners.delete(listener)
  }
}

/** 当前在播轮的 speechId（未在播 = null） */
export function currentSpeechId(): string | null {
  return scheduledSources.size > 0 ? lastScheduledSpeechId : null
}

/** 打断播放：epoch+1 → clearAudioQueue（全部 source stop）→ 记 interruptedSpeechId（其后同 id
 *  的 audio_chunk 丢弃，不同 id 的下一轮照常入队）。本地已打断同一轮且已无在播时，服务端
 *  回送的 user_activity 再次调用为零操作（epoch 不重复递增）。 */
export function interruptPlayback(speechId: string | null): void {
  if (speechId && speechId === interruptedSpeechId && scheduledSources.size === 0) return
  // 迟到的旧轮确认/重复回调：新代次已在播时不误杀（代次闸）
  if (speechId && speechId === interruptedSpeechId && currentSpeechId() !== speechId) return
  const started = nowMs()
  incomingAudioEpoch.value += 1
  clearAudioQueue()
  if (speechId) {
    interruptedSpeechId = speechId
    droppedSpeechIds.add(speechId)
    interruptPending.value = speechId
  }
  lastScheduledSpeechId = null
  interruptLatencyMs.value = Math.max(0, Math.round(nowMs() - started))
  interruptStartedAt = nowMs()
}

/** 切换连接档案时停止全部语音输出：清空流式队列/回放/在播 source，
 *  递增代次使旧档案迟到音频被丢弃；不影响新档案后续入队。 */
export function stopVoicePlayback(): void {
  interruptPlayback(null)
}

/** 服务端 user_activity（取消已接受）→ 清除待确认态并记住已取消代次；
 *  迟到确认不覆盖新一代。 */
export function confirmInterrupt(speechId?: string | null, generation?: number): void {
  const pending = interruptPending.value
  if (!pending) return
  if (speechId && speechId !== pending) return
  interruptPending.value = null
  if (typeof generation === 'number' && Number.isInteger(generation) && generation >= 0) {
    const current = interruptedGeneration.value
    interruptedGeneration.value = current === null ? generation : Math.max(current, generation)
  }
  if (interruptStartedAt) {
    interruptAckMs.value = Math.max(0, Math.round(nowMs() - interruptStartedAt))
    interruptStartedAt = 0
  }
}

/** 口型包络从队列输出节点取（AnalyserNode RMS × 1.4 → setCompanionMouth，
 *  与 attachVoiceEnvelope 同构； mouth 接缝零改动）。上下文未建时只登记意愿，
 *  首块入队时接线——零播放零创建（惰性口径）。 */
export function attachQueueEnvelope(): void {
  queueEnvelopeWanted = true
  if (sharedAudioContext && queueOutput) ensureQueueOutput(sharedAudioContext)
  if (scheduledSources.size > 0) startQueueSampling()
}

/** 用户手势恢复播放（提示条点击）：resume 成功即清除 audioBlocked */
export function resumeAudioPlayback(): void {
  const ctx = sharedAudioContext
  if (!ctx) {
    audioBlocked.value = false
    return
  }
  checkAutoplayBlocked(ctx, true)
}

// ── 实时 ASR 回显：asr_partial 下行帧 → 输入框回显 ──
// 回显只是增强面：final 不发帧（服务端落 user message 后走既有 chunk 流），因此
// 「该会话随后的 chunk 流到达」即回显清空点；切会话 / 卸载同样清空。

/** 当前识别中间结果（空串 = 无回显） */
export const asrPartial = ref<string>('')

export function setAsrPartial(text: string): void {
  asrPartial.value = text
}

export function clearAsrPartial(): void {
  if (asrPartial.value) asrPartial.value = ''
}
