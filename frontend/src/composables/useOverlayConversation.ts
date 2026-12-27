/**
 * useOverlayConversation ——形象窗口连续语音主互动编排面（接口契约：
 * start() / stop() / state: Ref<'idle'|'listening'|'thinking'|'speaking'>）。
 *
 * 保活约定：用户未主动结束、也未发生硬故障（密钥/未配置渠道/麦克风权限或设备/
 * 服务端令牌无效/资产存储未就绪）时，连续会话一直保持——
 * - 纯沉默期由本地 VAD 门控（useVoiceSession continuous），不开上行、不触发识别；
 * - 「没听清」（asr_empty）与软故障（超时/网络/限流/未接受音频等）只提示原因并回到聆听，
 *   不重发已丢弃的旧音频；上行建连失败/占线用退避重试继续收音；
 * - 窗口隐藏（document.hidden）只闭麦暂停收音、保留会话与下行，恢复可见自动续听；
 * - 用户手动结束、组件卸载或客户端退出（pagehide/beforeunload）走 cancel 丢弃当前未收尾段，
 *   绝不把半截音频提交给 AI。
 */
import { ref, watch, type Ref } from 'vue'
import { useVoiceSession, type VadParamsInput, type VoiceSession } from './useVoiceSession'
import { StreamConnection, type StreamHandlers } from '../ws/stream'
import { notifyOverlayConversationChanged } from '../overlay/conversation-bridge'
import {
  clearCompanionAiExpressions,
  notifyCompanionAvatarAction,
  notifyCompanionEmotion,
  setCompanionEmotion,
  setCompanionState,
} from '../stores/companion'
import {
  attachQueueEnvelope,
  clearAudioQueue,
  enqueuePcm,
  isPlaying,
  markSpeechDone,
  onPlaybackIdle,
} from '../stores/voice'
import { apiRequest } from '../api/client'
import { closeReasonText } from '../audio/voiceErrors'

export type OverlayConversationState = 'idle' | 'listening' | 'thinking' | 'speaking'

export interface OverlayConversation {
  /** 手动唤起连续会话；in-flight 重复调用忽略 */
  start(): Promise<void>
  /** 结束整个连续会话（幂等）；取消当前未收尾段，不触发 AI */
  stop(): void
  /** 会话四态（驱动形象待机动画与当轮气泡） */
  state: Ref<OverlayConversationState>
  /** start 在途标志（点击防抖观测面） */
  starting: Ref<boolean>
  /** 当轮用户识别文本（asr_partial 更新；自动 rearm 成功后清空） */
  userText: Ref<string>
  /** 当轮 AI 回复文本（chunk 累积；自动 rearm 成功后清空） */
  assistantText: Ref<string>
  /** 最近一次语音失败/播报提示原因（用户可读的精确说明；手动新开或手动结束可清除） */
  notice: Ref<string>
  /** 卸载/客户端退出：结束连续会话、取消当前段并释放全部监听与连接 */
  dispose(): void
}

/** 可自动恢复的软故障白名单（其余故障码含未知码默认停止并展示原因，避免无限重试硬故障） */
const SOFT_RETRY_CODES = new Set([
  'asr_timeout',
  'asr_unreachable',
  'asr_failed',
  'asr_rejected',
  'asr_quota_or_rate',
  'uplink_busy',
  'mic_busy',
  'server_unreachable',
  'voice_ws_unreachable',
])

const RETRY_MIN_MS = 1000
const RETRY_MAX_MS = 15000
const STUCK_RECHECK_MS = 10000

export function useOverlayConversation(): OverlayConversation {
  const state = ref<OverlayConversationState>('idle')
  const starting = ref(false)
  const userText = ref('')
  const assistantText = ref('')
  const notice = ref('')
  /** 手动 stop 标志：区分「再点击收尾」（回 idle）与「VAD ended」（回 thinking） */
  let manualStop = false
  /** 连续会话进行中（手动 start 建立 ↔ 用户结束/硬故障 stop/dispose） */
  let active = false
  /** 窗口隐藏闭麦暂停中：会话保留，不自动重开收音 */
  let pausedHidden = false
  let downlink: StreamConnection | null = null
  let disposed = false
  /** 每次手动 start/stop 都换代；旧下行及迟到 start 结果不得跨代生效 */
  let generation = 0
  /** rearm 守卫归属于发起代；旧代 finally 不得清除新代守卫 */
  let rearmInFlight: number | null = null
  /** 手动 stop/cancel 的完整异步尾部；下一次公共 start 建新会话前必须等待 */
  let voiceStopCompletion: Promise<void> = Promise.resolve()
  /** 当前回合的回复投递与音频配对状态 */
  let replyDone = false
  let pendingAudioBinary = 0
  let retryTimer: ReturnType<typeof setTimeout> | null = null
  let retryDelayMs = RETRY_MIN_MS
  let stuckTimer: ReturnType<typeof setTimeout> | null = null
  let vadParams: VadParamsInput | undefined
  let recentStartFailureCode = ''
  let voiceSession: VoiceSession | null = null
  let unwatchVoiceSession: (() => void) | null = null

  function driveCompanion(s: 'idle' | 'thinking' | 'speaking'): void {
    try {
      setCompanionState(s)
    } catch {
      /* 联动静默（形象增强面永不连坐语音主干） */
    }
  }

  function isActiveGeneration(gen: number): boolean {
    return active && !disposed && generation === gen
  }

  function clearRetryTimer(): void {
    if (retryTimer !== null) {
      clearTimeout(retryTimer)
      retryTimer = null
    }
  }

  function clearStuckTimer(): void {
    if (stuckTimer !== null) {
      clearTimeout(stuckTimer)
      stuckTimer = null
    }
  }

  function resetTurn(): void {
    replyDone = false
    pendingAudioBinary = 0
    clearStuckTimer()
  }

  function armStuckRecheck(gen: number): void {
    clearStuckTimer()
    stuckTimer = setTimeout(() => {
      stuckTimer = null
      if (!isActiveGeneration(gen) || !replyDone || pausedHidden) return
      // 音频已不在播仍卡在 done 后未续听（如丢失回调/计数泄漏）：清掉悬挂计数再判一次
      if (!isPlaying()) {
        pendingAudioBinary = 0
        maybeRearm(gen)
      }
    }, STUCK_RECHECK_MS)
  }

  /** 首 chunk/audio_chunk → speaking（自 listening/thinking 升级，不回退） */
  function markSpeaking(): void {
    if (state.value === 'thinking' || state.value === 'listening') {
      state.value = 'speaking'
      driveCompanion('speaking')
    }
  }

  function neutralizeEmotion(): void {
    try {
      setCompanionEmotion(null)
    } catch {
      /* 联动静默 */
    }
  }

  function downlinkHandlers(gen: number): StreamHandlers {
    return {
      onDelta: (delta) => {
        if (!isActiveGeneration(gen) || replyDone || rearmInFlight === gen) return
        assistantText.value += delta
        markSpeaking()
      },
      onDone: () => {
        // listening 中的 done 只可能是上一轮迟到重复帧；新一轮不得被它再次收尾
        if (!isActiveGeneration(gen) || starting.value || state.value === 'listening' || replyDone || rearmInFlight === gen) return
        replyDone = true
        neutralizeEmotion()
        notifyOverlayConversationChanged({ kind: 'assistant' })
        maybeRearm(gen)
        armStuckRecheck(gen)
      },
      onEmotion: (event) => {
        if (!isActiveGeneration(gen)) return
        try {
          notifyCompanionEmotion(event.label)
        } catch {
          /* 联动静默 */
        }
      },
      onAvatarAction: (event) => {
        if (!isActiveGeneration(gen)) return
        try {
          notifyCompanionAvatarAction(event)
        } catch {
          /* 联动静默 */
        }
      },
      onUserActivity: () => {
        // 语音插话打断：只清 AI 设的表情（用户手点的保留）
        if (!isActiveGeneration(gen)) return
        try {
          clearCompanionAiExpressions()
        } catch {
          /* 联动静默 */
        }
      },
      onAsrPartial: (event) => {
        if (!isActiveGeneration(gen) || replyDone || rearmInFlight === gen) return
        userText.value = event.text
      },
      onUserMessage: (event) => {
        if (!isActiveGeneration(gen) || manualStop) return
        userText.value = event.content
        notifyOverlayConversationChanged({ kind: 'user' })
      },
      onAsrDiscarded: () => {
        // 自动收尾的空回合被服务端丢弃：无回复可等，立即恢复收音（连续对话不中断）
        if (!isActiveGeneration(gen) || manualStop || pausedHidden || rearmInFlight === gen) return
        resetTurn()
        replyDone = true
        userText.value = ''
        assistantText.value = ''
        maybeRearm(gen)
      },
      onAudioChunk: () => {
        if (!isActiveGeneration(gen) || replyDone || rearmInFlight === gen) return
        pendingAudioBinary += 1
        markSpeaking()
      },
      onAudioBinary: (header, bytes) => {
        if (!isActiveGeneration(gen) || rearmInFlight === gen || pendingAudioBinary === 0) return
        pendingAudioBinary -= 1
        markSpeaking()
        enqueuePcm(header, bytes)
        maybeRearm(gen)
      },
      onAudioDone: (event) => {
        if (isActiveGeneration(gen)) markSpeechDone(event.speechId, event.seq)
      },
      onSpeechNotice: (event) => {
        if (!isActiveGeneration(gen)) return
        // TTS 播报失败是非致命提示：文字回复继续显示，不中断连续会话、不刷屏（服务端每轮至多一条）
        if (event.kind === 'tts') notice.value = event.message
      },
    }
  }

  function openDownlink(gen: number): void {
    closeDownlink()
    attachQueueEnvelope()
    downlink = new StreamConnection(downlinkHandlers(gen), { capture: false, clientKind: 'pc-overlay' })
    downlink.connect()
  }

  function closeDownlink(): void {
    downlink?.dispose()
    downlink = null
  }

  /** 读取 params.asr 的 VAD 参数（1.5s 上限；旧服务端无 params.asr 或失败时回退前端默认） */
  async function loadVadParams(): Promise<VadParamsInput | undefined> {
    let timer: ReturnType<typeof setTimeout> | null = null
    try {
      const timeout = new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error('vad params timeout')), 1500)
      })
      const data = await Promise.race([apiRequest<unknown>('GET', 'config/speech/params'), timeout])
      const asr = (data as { params?: { asr?: unknown } } | null)?.params?.asr
      if (!asr || typeof asr !== 'object') return undefined
      const rec = asr as Record<string, unknown>
      const num = (v: unknown): number | undefined =>
        typeof v === 'number' && Number.isFinite(v) ? v : undefined
      return {
        thresholdDb: num(rec.vad_threshold_db),
        silenceMs: num(rec.vad_silence_ms),
        minSpeechMs: num(rec.vad_min_speech_ms),
      }
    } catch {
      return undefined
    } finally {
      if (timer !== null) clearTimeout(timer)
    }
  }

  /** 启动即预检 ASR 绑定与密钥是否已填（只读既有接口）：缺失立即硬停止报原因；接口不可读时不拦截 */
  async function preflightAsrConfig(gen: number): Promise<void> {
    try {
      const [rolesData, providersData] = await Promise.all([
        apiRequest<unknown>('GET', 'config/speech/roles'),
        apiRequest<unknown>('GET', 'config/speech/providers'),
      ])
      if (!isActiveGeneration(gen)) return
      const roles = (rolesData as { roles?: unknown } | null)?.roles
      const asrRef = roles && typeof roles === 'object'
        ? String((roles as Record<string, unknown>).asr || '').trim() : ''
      if (!asrRef) {
        notice.value = closeReasonText('asr_not_configured').message
        stop()
        return
      }
      const providerName = asrRef.split('/')[0] || ''
      const list = (providersData as { providers?: unknown } | null)?.providers
      if (Array.isArray(list)) {
        const provider = list.find((item) => item && typeof item === 'object'
          && (item as { name?: unknown }).name === providerName) as { api_key_set?: unknown } | undefined
        if (provider && provider.api_key_set === false) {
          notice.value = closeReasonText('asr_key_missing').message
          stop()
        }
      }
    } catch {
      /* 预检接口不可达（旧服务端/瞬时网络）时不阻断，交给实际上行结果判定 */
    }
  }

  /** 软故障退避重试收音：不结束会话；重复调用在同一退避窗口内幂等 */
  function scheduleRetry(gen: number): void {
    if (!isActiveGeneration(gen) || retryTimer !== null || manualStop) return
    resetTurn()
    userText.value = ''
    assistantText.value = ''
    state.value = 'listening'
    const delay = retryDelayMs
    retryDelayMs = Math.min(RETRY_MAX_MS, retryDelayMs * 2)
    retryTimer = setTimeout(() => {
      retryTimer = null
      if (!isActiveGeneration(gen) || manualStop) return
      if (!pausedHidden) void rearm(gen)
    }, delay)
  }

  function createVoiceSession(gen: number): VoiceSession {
    unwatchVoiceSession?.()
    const session = useVoiceSession({
      vad: 'client',
      continuous: true,
      discardOnAsrFailure: true,
      vadParams: vadParams,
      onSpeechStarted: () => {
        // 用户真正开口说明链路可用：退避窗口恢复初始值
        retryDelayMs = RETRY_MIN_MS
      },
      onError: (info) => {
        if (generation !== gen || voiceSession !== session || disposed || manualStop) return
        recentStartFailureCode = info.code
        notice.value = info.message
        if (!active) return
        if (info.code === 'asr_empty') {
          // 没听清说话声：不是故障，恢复收音（不触发 AI、不落事件）
          resetTurn()
          replyDone = true
          userText.value = ''
          assistantText.value = ''
          if (!pausedHidden) void rearm(gen)
          return
        }
        if (!SOFT_RETRY_CODES.has(info.code)) {
          // 硬故障或未登记的故障码：停止连续收音并保留原因提示供查看
          stop()
          return
        }
        if (info.phase === 'asr') {
          // 识别软故障（超时/网络/限流/未接受等）：旧录音已被服务端丢弃，直接重听等下一句，不重发旧音频
          resetTurn()
          replyDone = true
          userText.value = ''
          assistantText.value = ''
          if (!pausedHidden) void rearm(gen)
          return
        }
        // phase === 'start' 软失败（上行建连失败/占线/麦克风暂被占用）：退避重连，不结束会话
        scheduleRetry(gen)
      },
      onFinal: () => {
        if (manualStop || !active || disposed || generation !== gen || voiceSession !== session) return
        state.value = 'thinking'
        driveCompanion('thinking')
      },
    })
    voiceSession = session

    // 采集生命周期镜像：recording → listening；无 final 的异常夭折回 idle 且未收到任何
    // 错误/final 回调时按软失败退避重连（不静默结束连续会话）。
    unwatchVoiceSession = watch(session.state, (s) => {
      if (generation !== gen || voiceSession !== session) return
      if (s === 'recording') {
        if (state.value === 'idle' && active) state.value = 'listening'
        return
      }
      if (s === 'idle' && state.value === 'listening' && !pausedHidden) {
        void Promise.resolve().then(() => {
          if (generation === gen && active && !pausedHidden && state.value === 'listening'
            && session.state.value === 'idle' && !rearmInFlight && retryTimer === null) {
            scheduleRetry(gen)
          }
        })
      }
    })
    return session
  }

  const unsubscribePlaybackIdle = onPlaybackIdle(() => {
    maybeRearm(generation)
  })

  /** 回复 done + 配对二进制全交付 + Web Audio 自然空闲，三路齐备且未隐藏闭麦才续听 */
  function maybeRearm(gen: number): void {
    const session = voiceSession
    if (
      !isActiveGeneration(gen) ||
      starting.value ||
      pausedHidden ||
      rearmInFlight === gen ||
      !replyDone ||
      pendingAudioBinary > 0 ||
      isPlaying() ||
      !session ||
      session.state.value !== 'idle'
    ) {
      return
    }
    void rearm(gen)
  }

  /** 自动轮替只重启上行/采集；公共 start() 与 StreamConnection 均不参与 */
  async function rearm(gen: number): Promise<void> {
    if (rearmInFlight === gen || !isActiveGeneration(gen) || pausedHidden) return
    const session = voiceSession
    if (!session) {
      stop()
      return
    }
    rearmInFlight = gen
    try {
      clearRetryTimer()
      if (session.state.value !== 'idle') await session.cancel()
      if (!isActiveGeneration(gen) || voiceSession !== session || pausedHidden) return
      const ok = await session.start()
      if (!isActiveGeneration(gen) || voiceSession !== session || pausedHidden) {
        // 只清理本次调用所属实例；隐藏/换代不改新代状态
        if (ok) void session.cancel()
        return
      }
      if (!ok) {
        if (!notice.value) notice.value = '语音连接重新启动失败，正在自动重试（可手动结束）。'
        scheduleRetry(gen)
        return
      }
      retryDelayMs = RETRY_MIN_MS
      resetTurn()
      userText.value = ''
      assistantText.value = ''
      state.value = 'listening'
      driveCompanion('idle')
    } finally {
      if (rearmInFlight === gen) rearmInFlight = null
    }
  }

  async function start(): Promise<void> {
    if (starting.value || active || state.value !== 'idle' || disposed) return
    const gen = ++generation
    starting.value = true
    manualStop = false
    pausedHidden = typeof document !== 'undefined' && document.hidden
    clearRetryTimer()
    retryDelayMs = RETRY_MIN_MS
    try {
      await voiceStopCompletion
      if (disposed || generation !== gen) return
      userText.value = ''
      assistantText.value = ''
      notice.value = ''
      resetTurn()
      recentStartFailureCode = ''
      vadParams = await loadVadParams()
      if (disposed || generation !== gen) return
      const session = createVoiceSession(gen)
      openDownlink(gen)
      active = true
      if (pausedHidden) {
        // 在隐藏态启动：会话保持，等恢复可见再开收音
        state.value = 'listening'
        void preflightAsrConfig(gen)
        return
      }
      const ok = await session.start()
      if (!isActiveGeneration(gen) || voiceSession !== session) {
        if (ok) void session.cancel()
        return
      }
      if (!ok) {
        // 首轮失败按硬/软分流：硬故障收尾回 idle；软故障保持会话退避重试
        if (!SOFT_RETRY_CODES.has(recentStartFailureCode)) {
          active = false
          state.value = 'idle'
          if (!notice.value) notice.value = '语音启动失败，请检查麦克风与服务端语音识别配置。'
          session.dispose()
          closeDownlink()
          clearAudioQueue()
          return
        }
        scheduleRetry(gen)
      } else {
        state.value = 'listening'
      }
      void preflightAsrConfig(gen)
    } finally {
      starting.value = false
    }
  }

  function stop(): void {
    if (
      state.value === 'idle' &&
      !active &&
      !starting.value &&
      rearmInFlight !== generation &&
      (voiceSession?.state.value ?? 'idle') === 'idle' &&
      retryTimer === null
    ) {
      return
    }
    generation += 1
    manualStop = true
    active = false
    pausedHidden = false
    clearRetryTimer()
    clearStuckTimer()
    resetTurn()
    state.value = 'idle'
    driveCompanion('idle')
    const session = voiceSession
    unwatchVoiceSession?.()
    unwatchVoiceSession = null
    // 主动结束/客户端退出：取消并丢弃当前未收尾段，绝不把半截音频提交给 AI
    voiceStopCompletion = session ? session.cancel() : Promise.resolve()
    session?.dispose()
    closeDownlink()
    clearAudioQueue()
  }

  function onVisibilityChange(): void {
    if (typeof document === 'undefined') return
    if (document.hidden) {
      if (pausedHidden || !active || disposed) return
      pausedHidden = true
      clearRetryTimer()
      if (voiceSession && voiceSession.state.value !== 'idle') {
        // 隐藏期间闭麦：丢弃未说完的半句，会话与下行保留
        void voiceSession.cancel()
      }
      return
    }
    if (!pausedHidden) return
    pausedHidden = false
    if (!active || disposed || manualStop) return
    maybeRearm(generation)
    if (voiceSession?.state.value === 'idle' && !isPlaying() && rearmInFlight !== generation) {
      void rearm(generation)
    }
  }

  function onPageExit(): void {
    // 客户端退出/页面卸载：必须结束语音并丢弃当前未说完的音频（保留 dispose 做幂等资源清理）
    stop()
  }

  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibilityChange)
  }
  if (typeof window !== 'undefined') {
    window.addEventListener('pagehide', onPageExit)
    window.addEventListener('beforeunload', onPageExit)
  }

  function dispose(): void {
    if (disposed) return
    stop()
    disposed = true
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
    if (typeof window !== 'undefined') {
      window.removeEventListener('pagehide', onPageExit)
      window.removeEventListener('beforeunload', onPageExit)
    }
    unsubscribePlaybackIdle()
    unwatchVoiceSession?.()
    unwatchVoiceSession = null
    voiceSession?.dispose()
    closeDownlink()
  }

  return { start, stop, state, starting, userText, assistantText, notice, dispose }
}
