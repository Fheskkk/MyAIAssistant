/**
 * useOverlayConversation ——形象窗口连续语音主互动编排面（接口契约：
 * start() / stop() / state: Ref<'idle'|'listening'|'thinking'|'speaking'>）。
 *
 * 编排面零协议逻辑：上行帧面/采集/VAD/打断全在冻结面
 * useVoiceSession；下行帧面在冻结面 ws/stream 的 StreamConnection（chunk/done/
 * asr_partial/emotion/audio_chunk 全 JSON 明文族——零新协议）；播放队列在冻结面
 * stores/voice。本模块只编排：唤起 → 识别 → 回复 → 播放收尾 → 再收音 的态迁移。
 *
 * 动线：公共 start() = 复用主窗当前会话 id（会话桥；缺席才 POST /session 分配一次并
 * 共享）→ 开一条下行 → 首轮上行。后续回合仅复用同 sid 调 voiceSession.start()。
 * done 只记回复投递收尾；待配对音频二进制交付且已排程 source 自然排空后才 rearm。
 * 服务端 asr_discarded（自动收尾空回合）到达即清场直接 rearm（无回复可等）。
 * 任何态 stop()/hide/dispose → 代际失效 + idle + 停采集/上下行/播放。
 * 麦克风权限预探在视图层承载（被拒即不建会话、不起上行）。
 */
import { ref, watch, type Ref } from 'vue'
import { createSession } from '../api/client'
import { useVoiceSession, type VoiceSession } from './useVoiceSession'
import { StreamConnection, type StreamHandlers } from '../ws/stream'
import {
  notifyOverlayConversationChanged,
  publishCurrentSessionId,
  readCurrentSessionId,
} from '../overlay/conversation-bridge'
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

export type OverlayConversationState = 'idle' | 'listening' | 'thinking' | 'speaking'

export interface OverlayConversation {
  /** 手动唤起连续会话（仅此处 POST /session → 下行订阅 → 首轮上行）；in-flight 重复调用忽略 */
  start(): Promise<void>
  /** 结束整个连续会话；与窗口 hide 同一路径，幂等 */
  stop(): void
  /** 会话四态（驱动形象待机动画与当轮气泡） */
  state: Ref<OverlayConversationState>
  /** start 在途标志（点击防抖观测面） */
  starting: Ref<boolean>
  /** 当轮用户识别文本（asr_partial 更新；自动 rearm 成功后清空） */
  userText: Ref<string>
  /** 当轮 AI 回复文本（chunk 累积；自动 rearm 成功后清空） */
  assistantText: Ref<string>
  /** 卸载/关闭释放：停止整个连续会话、退订播放通知并摘除 hide 监听 */
  dispose(): void
}

export function useOverlayConversation(): OverlayConversation {
  const state = ref<OverlayConversationState>('idle')
  const starting = ref(false)
  const userText = ref('')
  const assistantText = ref('')
  /** 当前连续会话 id（内存持有——overlay 关闭即弃，零持久化） */
  const sessionId = ref<string | null>(null)
  /** 手动 stop 标志：区分「再点击收尾」（回 idle）与「VAD ended」（回 thinking） */
  let manualStop = false
  /** 连续会话进行中（手动 start 成功建下行 ↔ stop/rearm 失败） */
  let active = false
  let downlink: StreamConnection | null = null
  let disposed = false
  /** 每次手动 start/stop 都换代；旧下行及迟到 start 结果不得跨代生效 */
  let generation = 0
  /** rearm 守卫归属于发起代；旧代 finally 不得清除新代守卫 */
  let rearmInFlight: number | null = null
  /** 手动 stop 的完整异步尾部；下一次公共 start 建 session 前必须等待 */
  let voiceStopCompletion: Promise<void> = Promise.resolve()
  /** 当前回合的回复投递与音频配对状态 */
  let replyDone = false
  let pendingAudioBinary = 0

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

  function resetTurn(): void {
    replyDone = false
    pendingAudioBinary = 0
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
        notifyOverlayConversationChanged({ sessionId: sessionId.value ?? '', kind: 'assistant' })
        maybeRearm(gen)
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
        // 形象窗口自渲染：服务端 avatar_action 帧本窗自行消费（capability_id 查本地 descriptor）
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
        // 服务端 final 投影是权威文本（partial 可能残留）；同时通知主窗全局时间线失效
        userText.value = event.content
        notifyOverlayConversationChanged({ sessionId: sessionId.value ?? '', kind: 'user' })
      },
      onAsrDiscarded: () => {
        // 自动收尾的空回合被服务端丢弃：无回复可等，立即恢复收音（连续对话不中断）
        if (!isActiveGeneration(gen) || manualStop || rearmInFlight === gen) return
        resetTurn()
        replyDone = true
        userText.value = ''
        assistantText.value = ''
        maybeRearm(gen)
      },
      onAudioChunk: () => {
        if (!isActiveGeneration(gen) || replyDone || rearmInFlight === gen) return
        // header 与配对二进制可能隔着 Blob 异步解包及 done；计数汇合而非猜测时序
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
    }
  }

  function openDownlink(sid: string, gen: number): void {
    closeDownlink()
    attachQueueEnvelope()
    downlink = new StreamConnection(sid, downlinkHandlers(gen))
    downlink.connect()
  }

  function closeDownlink(): void {
    downlink?.dispose()
    downlink = null
  }

  /**
   * 每个公共 start 代持有独立 VoiceSession；同一连续会话内的 rearm 仍复用本代实例。
   * 旧 cap.start/waitOpen 续延只能读写旧实例，不能在新代建立后清理其 ws/capture/state。
   */
  let voiceSession: VoiceSession | null = null
  let unwatchVoiceSession: (() => void) | null = null

  function createVoiceSession(gen: number): VoiceSession {
    unwatchVoiceSession?.()
    const session = useVoiceSession({
      sessionId,
      vad: 'client',
      onFinal: () => {
        if (manualStop || !active || disposed || generation !== gen || voiceSession !== session) return
        // VAD ended → thinking；正常上行收尾不是连续会话结束
        state.value = 'thinking'
        driveCompanion('thinking')
      },
    })
    voiceSession = session

    // 采集/上行生命周期镜像：recording → listening；无 final 的失败收尾（失败码服务端
    // 关闭/采集夭折——onFinal 缺席面）→ 整个连续会话收尾。微任务后再读：onFinal（若有）
    // 已先落 thinking，仍 listening 才是真夭折。
    unwatchVoiceSession = watch(session.state, (s) => {
      if (generation !== gen || voiceSession !== session) return
      if (s === 'recording') {
        if (state.value === 'idle' && active) state.value = 'listening'
        return
      }
      if (s === 'idle' && state.value === 'listening') {
        void Promise.resolve().then(() => {
          if (generation === gen && active && state.value === 'listening') stop()
        })
      }
    })
    return session
  }

  const unsubscribePlaybackIdle = onPlaybackIdle(() => {
    maybeRearm(generation)
  })

  /** 回复 done + 配对二进制全交付 + Web Audio 自然空闲，三路齐备才允许一次 rearm */
  function maybeRearm(gen: number): void {
    const session = voiceSession
    if (
      !isActiveGeneration(gen) ||
      starting.value ||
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

  /** 自动轮替只重启上行/采集；公共 start()、POST /session、StreamConnection 均不参与 */
  async function rearm(gen: number): Promise<void> {
    if (rearmInFlight === gen) return
    const session = voiceSession
    if (!session) {
      stop()
      return
    }
    rearmInFlight = gen
    try {
      const ok = await session.start()
      if (!isActiveGeneration(gen) || voiceSession !== session) {
        // 只清理本次调用所属旧实例，并等待 cap.stop→ws close 的完整尾部
        if (ok) await session.stop()
        return
      }
      if (!ok) {
        stop()
        return
      }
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
    try {
      // 普通 recording stop 也会 await cap.stop 后才读 ws；新代建 session 前先等此尾部
      await voiceStopCompletion
      if (disposed || generation !== gen) return
      // 复用主窗当前会话（上下文连续）；主窗尚无当前会话才分配一个新 id 并共享
      let sid = readCurrentSessionId()
      if (!sid) {
        try {
          sid = await createSession()
        } catch {
          if (generation === gen) state.value = 'idle'
          return
        }
        if (disposed || generation !== gen) return
        publishCurrentSessionId(sid)
      }
      if (disposed || generation !== gen) return
      sessionId.value = sid
      userText.value = ''
      assistantText.value = ''
      resetTurn()
      const session = createVoiceSession(gen)
      openDownlink(sid, gen)
      active = true
      const ok = await session.start()
      if (!isActiveGeneration(gen) || voiceSession !== session) {
        if (ok) await session.stop()
        return
      }
      if (!ok) {
        // 首轮失败沿用 idle + 视图提示面，并关闭本次下行
        active = false
        state.value = 'idle'
        session.dispose()
        closeDownlink()
        clearAudioQueue()
        return
      }
      state.value = 'listening'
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
      (voiceSession?.state.value ?? 'idle') === 'idle'
    ) {
      return
    }
    // 先换代再停资源：其后任何迟到 done/binary/ended/start 完成都只能走旧代收尾
    generation += 1
    manualStop = true
    active = false
    resetTurn()
    state.value = 'idle'
    driveCompanion('idle')
    const session = voiceSession
    unwatchVoiceSession?.()
    unwatchVoiceSession = null
    // stop 内部在 cap.stop 之后才读取并关闭 ws，必须保留 Promise 供下次 start 等待
    voiceStopCompletion = session?.stop() ?? Promise.resolve()
    session?.dispose()
    closeDownlink()
    clearAudioQueue() // 强清不会发出自然播放空闲通知，因而不会反向触发 rearm
  }

  /** 窗口 hide → 同一路径收尾 */
  function onHidden(): void {
    if (typeof document !== 'undefined' && document.hidden) stop()
  }
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onHidden)
  }
  function removeHiddenListener(): void {
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onHidden)
    }
  }

  function dispose(): void {
    if (disposed) return
    stop()
    disposed = true
    unsubscribePlaybackIdle()
    unwatchVoiceSession?.()
    unwatchVoiceSession = null
    voiceSession?.dispose()
    closeDownlink()
    removeHiddenListener()
  }

  return { start, stop, state, starting, userText, assistantText, dispose }
}
