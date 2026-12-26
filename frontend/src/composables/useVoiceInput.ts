/**
 * useVoiceInput ——语音输入状态机 composable。
 *
 * 状态机：idle →（点麦克风）→ recording →（再点 / 浮层停止 / 60s 满 / 流中断）→
 * uploading → 200 回 idle ｜ 非 2xx/网络失败 → error（浮层错误条，重录重试动线）；
 * recording →（Esc / 取消钮 / 卸载）→ 丢弃零上传回 idle。
 *
 * 采集缝（测试按用例换装全局替身）：
 * - navigator.mediaDevices / AudioContext 一律运行时从全局取（不缓存模块级副本）；
 * - AudioContext 以 { sampleRate: 16000 } 构造——16kHz 进场由采集侧保证（编码器只
 *    透传采样率，不重采样）；声道 mono（1in/1out）；
 * - PCM 注入/采集载体 = ScriptProcessorNode，注册走 onaudioprocess 属性形态
 *   （替身双通道派发中，属性形态才携 inputBuffer——'audioprocess' Event 无载荷）；
 * - 时长计量/60s 上限 = setInterval tick + Date.now 差值（假时钟可驱动——禁
 *   performance.now / requestAnimationFrame 计时形态）。
 *
 * 上传（契约，multipart 原生 fetch——apiRequest 只发 JSON）：
 * 默认只带 file 分区（.wav，audio/wav）；opts.discardOnAsrFailure 开启时附可选表单
 * on_asr_failure=discard（不携带 session_id、不创建会话）。200 → content server truth
 * 交消费侧本地追加。录音原件前端零留存：编码后 PCM 即弃，blob 仅随请求发出，
 * 无 object URL、无本地存储持留。
 *
 * 错误面：麦克风失败按权限被拒 / 未找到设备 / 被占用分型显示行内错误条（浮层不现身）；
 * 上传非 2xx = 浮层错误条（discard 模式下服务端返回 asr_* / asset_store_missing 时直接
 * 展示真实原因 detail、不写「录音未送达」，配置类错误附 /settings 链接；未开 discard 时保留
 * 旧 503 措辞与 413/400「录音未送达」）。
 */
import { computed, ref, watch } from 'vue'
import { authHeaders, currentApiBase, joinUrl, noteUnauthorized } from '../api/client'
import { registerProfileResetHandler } from '../stores/profileActivity'
// File 读法补齐（jsdom 环境面——生产 compliant 引擎 no-op；上传解析侧依赖）
import '../audio/blobCompat'
import { encodeWav } from '../audio/wav'
import { ASR_CONFIG_CODES, classifyMicFailure } from '../audio/voiceErrors'

export type VoiceInputState = 'idle' | 'recording' | 'uploading' | 'error'
/** 浮层错误条分型（消费侧按 asr-absent 渲染 /settings 链接） */
export type VoiceErrorKind = 'none' | 'upload' | 'asr-absent'

export interface VoiceInputOptions {
  /** 200 响应体 server truth 本地追加（content 逐字；eventId 用于快照按 event_id 去重） */
  onTranscribed: (content: string, eventId: string) => void | Promise<void>
  /** 丢弃/取消后焦点回输入框（焦点约定同构） */
  onRefocus: () => void
  /** 显式开启 /audio on_asr_failure=discard：失败直接给原因，不塞 (语音)（默认 false 保持旧行为） */
  discardOnAsrFailure?: boolean
}

/** 采集目标采样率（固定 16kHz——AudioContext 构造参数即采集侧换算点） */
const TARGET_SAMPLE_RATE = 16000
/** 录音时长上限（后端 wav >60s 413 防线的前置对齐） */
const MAX_DURATION_MS = 60000
/** 时长走动 tick 间隔（setInterval 家族——假时钟可驱动） */
const TICK_MS = 250
/** ScriptProcessor 缓冲帧数（真实设备回放常规值；替身不敏感） */
const BUFFER_SIZE = 4096

/** 全局 AudioContext 构造器取用（webkit 前缀回退；测试替身经全局换装命中） */
function audioContextCtor(): typeof AudioContext | null {
  const g = globalThis as unknown as {
    AudioContext?: typeof AudioContext
    webkitAudioContext?: typeof AudioContext
  }
  return g.AudioContext ?? g.webkitAudioContext ?? null
}

/** 非 2xx 响应错误体读取：detail 供展示、error 为稳定码（程序分支用） */
export async function readErrorPayload(response: Response): Promise<{ detail: string; code: string }> {
  try {
    const data = (await response.json()) as { detail?: unknown; error?: unknown; message?: unknown }
    const code = typeof data?.error === 'string' ? data.error : ''
    for (const key of ['detail', 'error', 'message'] as const) {
      const value = data?.[key]
      if (typeof value === 'string' && value) return { detail: value, code }
    }
    return { detail: '', code }
  } catch {
    return { detail: '', code: '' }
  }
}

/** 非 2xx 响应错误 detail 提取（detail/error/message 三键——client.readErrorDetail 同口径） */
export async function readErrorDetail(response: Response): Promise<string> {
  return (await readErrorPayload(response)).detail
}

/** 手搓 multipart/form-data 请求体（字节级 RFC 7578 形态）：
 *  仅 `file` 分区（文件名 + MIME）；单时间线不再携带 session_id 文本分区。
 *  不用 FormData 直传：jsdom 环境的 FormData/File 面缺陷（缺
 *  arrayBuffer/stream 读法）会使 undici extractBody 悬死、multipart 解析断言失败
 *  ——字节体 + 显式 Content-Type 是双域通行的等价 wire 形态（后端 FastAPI 与
 *  测试桩 request.formData() 均按标准 multipart 解析，零形态差）。 */
export function buildMultipartBody(
  wavBytes: Uint8Array<ArrayBuffer>,
  filename: string,
  fileType = 'audio/wav', // 图片上传复用（useImageUpload 传图片 MIME）
  extraFields?: Record<string, string>,
): { body: Uint8Array<ArrayBuffer>; contentType: string } {
  const boundary = `----lz63wav${Math.random().toString(36).slice(2, 10)}${Date.now().toString(36)}`
  const encoder = new TextEncoder()
  const fileHead =
    encoder.encode(
      `--${boundary}\r\nContent-Disposition: form-data; name="file"; filename="${filename}"\r\nContent-Type: ${fileType}\r\n\r\n`,
    )
  const fileTail = encoder.encode(`\r\n--${boundary}--\r\n`)
  const entries = Object.entries(extraFields ?? {}).filter(([k]) => k && k !== 'file')
  if (!entries.length) {
    const parts = [fileHead, wavBytes, fileTail]
    const total = parts.reduce((sum, p) => sum + p.length, 0)
    const body = new Uint8Array(total)
    let offset = 0
    for (const part of parts) {
      body.set(part, offset)
      offset += part.length
    }
    return { body, contentType: `multipart/form-data; boundary=${boundary}` }
  }
  const parts: Uint8Array[] = [fileHead, wavBytes, encoder.encode('\r\n')]
  for (const [key, value] of entries) {
    parts.push(encoder.encode(`--${boundary}\r\nContent-Disposition: form-data; name="${key}"\r\n\r\n${value}\r\n`))
  }
  parts.push(encoder.encode(`--${boundary}--\r\n`))
  const total = parts.reduce((sum, p) => sum + p.length, 0)
  const body = new Uint8Array(total)
  let offset = 0
  for (const part of parts) {
    body.set(part, offset)
    offset += part.length
  }
  return { body, contentType: `multipart/form-data; boundary=${boundary}` }
}

export function useVoiceInput(opts: VoiceInputOptions) {
  const state = ref<VoiceInputState>('idle')
  /** 录音已进行秒数（mm:ss 显示源；tick 驱动） */
  const elapsedSec = ref(0)
  /** 权限被拒行内错误条（浮层不现身；麦克风启动失败同位提示） */
  const inlineError = ref('')
  /** 浮层错误条文案与分型（upload / asr-absent） */
  const errorKind = ref<VoiceErrorKind>('none')
  const errorText = ref('')
  /** 60s 上限自动停止提示（文案「已达 60s 上限，自动发送转写」） */
  const autoStopped = ref(false)
  /** 流中断提示（停止 + 上传已采集同路径 + 中断提示） */
  const interrupted = ref(false)

  /** mediaDevices 缺席（非 secure context 等）→ 降级面：钮置灰 + title，不炸页面 */
  const mediaSupported = computed(() => {
    const devices = (navigator as Navigator | undefined)?.mediaDevices
    return !!devices && typeof devices.getUserMedia === 'function'
  })
  const degraded = computed(() => !mediaSupported.value)

  /** 浮层在场面：recording（时长+停止+取消）/ uploading（转写中+提示）/ error（错误条） */
  const overlayVisible = computed(() => state.value !== 'idle')
  /** 浮层 DOM 恒在闩（观测面）：首次进入录音态起浮层节点
   *  常驻（退位走 hidden/aria-hidden 视觉显隐，textContent 面保持稳定——Esc/
   *  取消前后「渲染面零变化」断言依赖此形态）；权限被拒/置灰降级（从未进过录音
   *  态）浮层节点不出现——断 overlayEl 为 null 的前置面 */
  const overlayMounted = ref(false)
  /** 浮层内容面（idle = 冻结上一非空闲态——隐藏节点内容与快照一致零漂移） */
  const overlayFace = ref<'recording' | 'uploading' | 'error'>('recording')
  watch(state, (s) => {
    if (s === 'recording') {
      overlayMounted.value = true
      overlayFace.value = 'recording'
    } else if (s === 'uploading') {
      overlayFace.value = 'uploading'
    } else if (s === 'error') {
      overlayFace.value = 'error'
    }
  })
  /** mm:ss 时长（60s 上限内分钟位恒 00/01） */
  const elapsedLabel = computed(() => {
    const total = elapsedSec.value
    const mm = String(Math.floor(total / 60)).padStart(2, '0')
    const ss = String(total % 60).padStart(2, '0')
    return `${mm}:${ss}`
  })

  // ── 采集会话私有面（非响应式——状态面只经 ref 出场）──
  let stream: MediaStream | null = null
  let audioCtx: AudioContext | null = null
  let sourceNode: MediaStreamAudioSourceNode | null = null
  let processorNode: ScriptProcessorNode | null = null
  let tickTimer: ReturnType<typeof setInterval> | null = null
  let startedAt = 0
  let pcmChunks: Float32Array[] = []
  let pcmFrames = 0
  /** 卸载代际（dispose 后在途上传续延全部作废——零半成品落态） */
  let disposed = false
  /** 上传代际（dispose/换代作废旧续延） */
  let uploadSeq = 0
  let uploadAbort: AbortController | null = null

  /** 切换连接档案 → 作废在途语音上传（不落新档案会话）。 */
  function abortForProfileSwitch(): void {
    uploadSeq += 1
    uploadAbort?.abort()
    uploadAbort = null
    if (state.value === 'uploading') state.value = 'idle'
  }

  const unregisterProfileReset = registerProfileResetHandler(abortForProfileSwitch)

  function onAudioProcess(ev: AudioProcessingEvent): void {
    if (state.value !== 'recording') return
    // 采集侧保证 16kHz/mono 进场；编码器只透传采样率
    const data = ev.inputBuffer.getChannelData(0)
    const copy = new Float32Array(data.length)
    copy.set(data)
    pcmChunks.push(copy)
    pcmFrames += copy.length
  }

  function onTick(): void {
    if (state.value !== 'recording') return
    const elapsed = Date.now() - startedAt
    elapsedSec.value = Math.floor(elapsed / 1000)
    if (elapsed >= MAX_DURATION_MS) {
      // 60s 上限前置：自动停止并进入上传（浮层提示由 autoStopped 承载）
      autoStopped.value = true
      stopAndSend()
    }
  }

  /** 流中断（设备拔走等）：track 'ended' + stream 'inactive' 双载体同路径——
   *  停止 + 上传已采集部分 + 中断提示（二度触发由状态守卫吸收） */
  function onInterrupted(): void {
    if (state.value !== 'recording') return
    interrupted.value = true
    stopAndSend()
  }

  function wireInterruptListeners(media: MediaStream): void {
    for (const track of media.getTracks()) track.addEventListener('ended', onInterrupted)
    media.addEventListener('inactive', onInterrupted)
  }

  /** 释放媒体流轨道（停止/取消/自动停/中断/卸载五路径共用） */
  function releaseStream(media: MediaStream | null): void {
    if (!media) return
    for (const track of media.getTracks()) {
      try {
        track.stop()
      } catch {
        /* 释放失败静默 */
      }
    }
  }

  /** 采集面拆线（定时器/节点/轨道/上下文），不动 PCM 与状态面 */
  function teardownCapture(): void {
    if (tickTimer !== null) {
      clearInterval(tickTimer)
      tickTimer = null
    }
    if (processorNode) {
      processorNode.onaudioprocess = null
      try {
        processorNode.disconnect()
      } catch {
        /* 拆线失败静默 */
      }
      processorNode = null
    }
    if (sourceNode) {
      try {
        sourceNode.disconnect()
      } catch {
        /* 拆线失败静默 */
      }
      sourceNode = null
    }
    releaseStream(stream)
    stream = null
    if (audioCtx) {
      const ctx = audioCtx
      audioCtx = null
      void ctx.close().catch(() => {
        /* 关闭失败静默（采集面已拆线） */
      })
    }
  }

  function resetTransient(): void {
    pcmChunks = []
    pcmFrames = 0
    elapsedSec.value = 0
    autoStopped.value = false
    interrupted.value = false
  }

  /** 点按开始 → 权限请求 → 录音态（idle / error[重试] 入口；recording/uploading 拒重复） */
  async function start(): Promise<void> {
    if (disposed) return
    if (state.value === 'recording' || state.value === 'uploading') return
    inlineError.value = ''
    errorKind.value = 'none'
    errorText.value = ''
    resetTransient()
    const devices = navigator.mediaDevices
    if (!devices || typeof devices.getUserMedia !== 'function') return // 降级面兜底（钮已置灰）
    const Ctor = audioContextCtor()
    if (!Ctor) {
      inlineError.value = '当前环境不支持音频采集，无法录音'
      return
    }
    try {
      const media = await devices.getUserMedia({ audio: true })
      if (disposed) {
        releaseStream(media)
        return
      }
      stream = media
      const ctx = new Ctor({ sampleRate: TARGET_SAMPLE_RATE })
      audioCtx = ctx
      const src = ctx.createMediaStreamSource(media)
      sourceNode = src
      const proc = ctx.createScriptProcessor(BUFFER_SIZE, 1, 1)
      processorNode = proc
      proc.onaudioprocess = onAudioProcess
      src.connect(proc)
      proc.connect(ctx.destination)
      startedAt = Date.now()
      tickTimer = setInterval(onTick, TICK_MS)
      wireInterruptListeners(media)
      state.value = 'recording'
    } catch (e) {
      // 按真实异常名分型（权限被拒 / 找不到设备 / 被占用），勿把所有失败都说成权限或泛称
      inlineError.value = classifyMicFailure(e).message
      state.value = 'idle'
    }
  }

  /** 停止采集 → 编码 → 上传（再点麦克风 / 浮层停止钮 / 60s 满 / 流中断四路径共用） */
  function stopAndSend(): void {
    if (state.value !== 'recording') return
    teardownCapture()
    state.value = 'uploading'
    void upload()
  }

  /** 上传：multipart file(.wav) 仅文件分区；200 零特判（响应体不插消息） */
  async function upload(): Promise<void> {
    const seq = ++uploadSeq
    const controller = new AbortController()
    uploadAbort = controller
    const pcm = new Float32Array(pcmFrames)
    let offset = 0
    for (const chunk of pcmChunks) {
      pcm.set(chunk, offset)
      offset += chunk.length
    }
    pcmChunks = [] // 编码入请求体后 PCM 即弃——录音原件前端零留存
    const wav = new Uint8Array(await encodeWav(pcm, TARGET_SAMPLE_RATE).arrayBuffer())
    if (disposed || seq !== uploadSeq || controller.signal.aborted) return
    const { body, contentType } = buildMultipartBody(
      wav,
      `voice-${Date.now()}.wav`,
      'audio/wav',
      opts.discardOnAsrFailure ? { on_asr_failure: 'discard' } : undefined,
    )
    try {
      const res = await fetch(joinUrl(currentApiBase(), 'audio'), {
        method: 'POST',
        headers: authHeaders({ 'Content-Type': contentType }),
        body,
        signal: controller.signal,
      })
      if (disposed || seq !== uploadSeq || controller.signal.aborted) return // 卸载/换代——在途续延作废
      noteUnauthorized(res)
      if (!res.ok) {
        const { detail, code } = await readErrorPayload(res)
        if (opts.discardOnAsrFailure && (code.startsWith('asr_') || code === 'asset_store_missing')) {
          // 新模式下服务端已明确丢弃失败录音并给出真实原因：如实展示，不再说「录音未送达」
          errorKind.value = ASR_CONFIG_CODES.has(code) ? 'asr-absent' : 'upload'
          errorText.value = detail || '语音识别失败，请稍后重试'
        } else if (res.status === 503) {
          // 503 = asr 未装配：措辞指路设置页绑定 asr 渠道（链接由消费侧渲染）
          errorKind.value = 'asr-absent'
          errorText.value = detail
            ? `语音转写服务未装配：请到设置页绑定 asr 渠道后重试（${detail}）`
            : '语音转写服务未装配：请到设置页绑定 asr 渠道后重试'
        } else {
          errorKind.value = 'upload'
          errorText.value = `录音未送达：${detail || `HTTP ${res.status}`}，请重新录音重试`
        }
        state.value = 'error'
        return
      }
      const data = (await res.json()) as { content?: unknown; event_id?: unknown }
      if (disposed || seq !== uploadSeq || controller.signal.aborted) return
      // 200 响应体 server truth 本地追加——content 逐字交消费侧上屏
      // （零臆造零改写；transcribed=false 时后端回 "(语音)" 占位即原样直出）。
      const eventId = typeof data?.event_id === 'string' ? data.event_id : ''
      if (typeof data?.content === 'string') await opts.onTranscribed(data.content, eventId)
      resetTransient()
      state.value = 'idle'
    } catch {
      if (disposed || seq !== uploadSeq || controller.signal.aborted) return
      errorKind.value = 'upload'
      errorText.value = '录音未送达：网络错误，请确认服务可达后重新录音'
      state.value = 'error'
    } finally {
      if (uploadAbort === controller) uploadAbort = null
    }
  }

  /** 麦克风钮点击（composer 唯一入口）：降级零动作；录音中 = 停止上传；
   *  上传中禁重复；error = 重录重试 */
  function onMicClick(): void {
    if (degraded.value) return
    if (state.value === 'recording') {
      stopAndSend()
      return
    }
    if (state.value === 'uploading') return
    void start()
  }

  /** 丢弃当前录音：零上传零落账回空闲态 + 焦点回输入框（Esc / 取消钮共用）。
   *  时长读数冻结不清零（浮层隐藏节点内容与丢弃前快照逐字一致——
   *  「渲染面零变化」观测面）；PCM 即弃 */
  function cancel(): void {
    if (state.value !== 'recording') return
    teardownCapture()
    pcmChunks = []
    pcmFrames = 0
    autoStopped.value = false
    interrupted.value = false
    inlineError.value = ''
    errorKind.value = 'none'
    errorText.value = ''
    state.value = 'idle'
    opts.onRefocus()
  }

  /** 卸载清理（切路由等）：录音丢弃零半成品上传；在途上传续延作废 */
  function dispose(): void {
    disposed = true
    uploadSeq += 1
    uploadAbort?.abort()
    uploadAbort = null
    unregisterProfileReset()
    if (state.value === 'recording') {
      teardownCapture()
      resetTransient()
      state.value = 'idle'
    }
  }

  return {
    state,
    elapsedLabel,
    overlayVisible,
    overlayMounted,
    overlayFace,
    degraded,
    inlineError,
    errorKind,
    errorText,
    autoStopped,
    interrupted,
    onMicClick,
    stopAndSend,
    cancel,
    dispose,
  }
}

export type VoiceInput = ReturnType<typeof useVoiceInput>
