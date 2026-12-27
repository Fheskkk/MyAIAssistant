/** 连续通话编排：聆听 → 思考 → 播报 → 再聆听；所有异步回调按代次失效。 */

import { ref, type Ref } from 'vue'
import type { StreamHandlers } from '../ws/stream'
import type { PcmPlayer } from './player'
import type { CallSession } from './session'

export type CallState = 'idle' | 'connecting' | 'listening' | 'thinking' | 'speaking'
export type CallSnapshot = {
  state: CallState
  userText: string
  assistantText: string
  error: string
}

export interface CallDependencies {
  createSession: (options: {
    onPartial: (text: string) => void
    onFinal: () => void
    onIgnored: () => void
    onFailure: (message: string) => void
    onNotice?: (message: string, soft: boolean, code?: string) => void
  }) => CallSession
  createDownlink: (handlers: StreamHandlers) => {
    connect(): void
    dispose(): void
    sendText(text: string): boolean
  }
  player: PcmPlayer
  onError: (message: string) => void
  onSnapshot?: (snapshot: CallSnapshot) => void
  refreshConversation: () => void
}

export interface CallMachine {
  state: Ref<CallState>
  userText: Ref<string>
  assistantText: Ref<string>
  error: Ref<string>
  /** 非致命语音提示（如「没听清」重听提示、语音播报失败原因；不影响通话继续） */
  notice: Ref<string>
  /** 本轮回答被用户插话/打断过；下一轮回答开始说话时清除（形象页状态用）。 */
  interrupted: Ref<boolean>
  start(): Promise<void>
  stop(): void
  /** 后台/不可见时闭麦保活（true），回到前台恢复收音（false）；不结束通话 */
  setMicPaused(paused: boolean): void
  interrupt(): Promise<void>
  dispose(): void
}

/** 可自动恢复的软故障白名单（其余含未带 code 的旧式故障通知默认停止并展示原因） */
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
const RETRY_MAX_MS = 10000

export function createCallMachine(dependencies: CallDependencies): CallMachine {
  const state = ref<CallState>('idle')
  const userText = ref('')
  const assistantText = ref('')
  const error = ref('')
  const notice = ref('')
  const interrupted = ref(false)
  let session: CallSession | null = null
  let downlink: ReturnType<CallDependencies['createDownlink']> | null = null
  let active = false
  let generation = 0
  let starting = false
  let rearming = false
  let sessionStop: Promise<void> = Promise.resolve()
  let replyOpen = false
  let replyDone = false
  let pendingAudio = 0
  let refreshTimer: ReturnType<typeof setTimeout> | null = null
  let micPaused = false
  let retryTimer: ReturnType<typeof setTimeout> | null = null
  let retryDelayMs = RETRY_MIN_MS

  function publish(): void {
    dependencies.onSnapshot?.({
      state: state.value,
      userText: userText.value,
      assistantText: assistantText.value,
      error: error.value,
    })
  }

  function setState(next: CallState): void {
    // 新一轮回答开始出声，就不再显示「被打断」。
    if (next === 'speaking') interrupted.value = false
    state.value = next
    publish()
  }

  function isCurrent(run: number): boolean {
    return active && generation === run
  }

  function scheduleHistoryRefresh(): void {
    if (refreshTimer !== null) clearTimeout(refreshTimer)
    refreshTimer = setTimeout(() => {
      refreshTimer = null
      dependencies.refreshConversation()
    }, 350)
  }

  function clearRetryTimer(): void {
    if (retryTimer !== null) {
      clearTimeout(retryTimer)
      retryTimer = null
    }
  }

  function resetTurn(): void {
    replyOpen = false
    replyDone = false
    pendingAudio = 0
    userText.value = ''
    assistantText.value = ''
    publish()
  }

  function maybeRearm(run: number): void {
    if (
      !isCurrent(run) || starting || rearming || micPaused || !replyOpen || !replyDone ||
      pendingAudio > 0 || dependencies.player.isPlaying()
    ) return
    // 有音频的轮次由播放队列自然排空触发续听；无音频或播放彻底失败时，
    // done 且没有任何待播内容，可直接恢复聆听。
    void rearm(run)
  }

  function scheduleRearmRetry(run: number): void {
    if (!isCurrent(run) || retryTimer !== null) return
    replyOpen = true
    replyDone = true
    pendingAudio = 0
    if (state.value !== 'listening') setState('listening')
    const delay = retryDelayMs
    retryDelayMs = Math.min(RETRY_MAX_MS, retryDelayMs * 2)
    retryTimer = setTimeout(() => {
      retryTimer = null
      if (!isCurrent(run) || micPaused) return
      rearming = false
      void rearm(run)
    }, delay)
  }

  async function rearm(run: number): Promise<void> {
    if (rearming || !isCurrent(run) || !replyDone || micPaused) return
    rearming = true
    try {
      clearRetryTimer()
      await sessionStop
      if (!isCurrent(run) || micPaused) return
      if (session && session.state.value !== 'idle') {
        sessionStop = session.stop('cancel') ?? Promise.resolve()
        await sessionStop
      }
      if (!isCurrent(run) || micPaused) return
      resetTurn()
      const ok = await session?.start()
      if (!ok || !isCurrent(run) || micPaused) {
        // 已收到显式软码并排入重试（retryTimer 已登记）时交软重试处理；未带码失败保持原停止语义
        if (isCurrent(run) && !micPaused && retryTimer === null) {
          fail('麦克风重新启动失败，通话已结束')
        }
        return
      }
      retryDelayMs = RETRY_MIN_MS
      setState('listening')
    } finally {
      rearming = false
    }
  }

  function markSpeaking(run: number): void {
    if (!isCurrent(run) || !replyOpen) return
    if (state.value === 'thinking' || state.value === 'listening') setState('speaking')
  }

  function handlers(run: number): StreamHandlers {
    return {
      onAsrPartial: (event) => {
        if (!isCurrent(run) || replyDone) return
        userText.value = event.text
        publish()
      },
      onUserMessage: (event) => {
        if (!isCurrent(run)) return
        userText.value = event.content
        scheduleHistoryRefresh()
      },
      onAsrDiscarded: () => {
        // 仅当前等待中的空回合有效；新回答开始后，旧上行的迟到通知必须忽略。
        if (!isCurrent(run) || !replyOpen || replyDone) return
        replyOpen = true
        replyDone = true
        pendingAudio = 0
        userText.value = ''
        assistantText.value = ''
        rearming = false
        void rearm(run)
      },
      onDelta: (delta) => {
        if (!isCurrent(run) || !replyOpen || replyDone) return
        assistantText.value += delta
        markSpeaking(run)
      },
      onAudioChunk: () => {
        if (!isCurrent(run) || !replyOpen || replyDone) return
        pendingAudio += 1
        notice.value = ''
        markSpeaking(run)
      },
      onAudioBinary: (header, bytes) => {
        if (!isCurrent(run) || !replyOpen || pendingAudio === 0) return
        pendingAudio -= 1
        dependencies.player.enqueue(header, bytes)
        markSpeaking(run)
        maybeRearm(run)
      },
      onAudioDone: (event) => dependencies.player.markDone(event),
      onAudio: (event) => {
        if (!isCurrent(run) || !replyOpen || replyDone) return
        if (event.speechId && event.seq !== undefined && dependencies.player.wasStreamed(event.speechId, event.seq)) return
        dependencies.player.enqueueAsset(event.assetId)
        markSpeaking(run)
      },
      onUserActivity: (event) => {
        // 本地打断已把本轮标记结束；迟到的确认不得停掉随后新轮的音频。
        if (!isCurrent(run) || !replyOpen || replyDone) return
        interrupted.value = true
        dependencies.player.interrupt(event.interruptedSpeechId, event.generation)
      },
      onDone: () => {
        if (!isCurrent(run) || !replyOpen || state.value === 'listening' || replyDone) return
        replyDone = true
        scheduleHistoryRefresh()
        maybeRearm(run)
      },
      onRunState: (event) => {
        if (!isCurrent(run) || !replyOpen || replyDone) return
        if (event.state === 'cancelled' || event.state === 'failed') {
          replyDone = true
          scheduleHistoryRefresh()
          maybeRearm(run)
        }
      },
      onSpeechNotice: (event) => {
        if (!isCurrent(run) || event.kind !== 'tts') return
        notice.value = event.message
      },
    }
  }

  function fail(message: string): void {
    error.value = message
    dependencies.onError(message)
    stop()
  }

  async function start(): Promise<void> {
    if (starting || active) return
    starting = true
    error.value = ''
    notice.value = ''
    interrupted.value = false
    clearRetryTimer()
    retryDelayMs = RETRY_MIN_MS
    micPaused = false
    const run = ++generation
    setState('connecting')
    dependencies.player.unlock()
    try {
      // 挂断后立即重拨：先等旧 cancel/采集释放，避免全局第二条上行被 1008 拒绝。
      await sessionStop
      if (run !== generation) return
      active = true
      downlink = dependencies.createDownlink(handlers(run))
      dependencies.player.resetCall()
      session = dependencies.createSession({
        onPartial: (text) => {
          if (isCurrent(run)) {
            notice.value = ''
            userText.value = text
            publish()
          }
        },
        onFinal: () => {
          if (!isCurrent(run)) return
          replyOpen = true
          replyDone = false
          pendingAudio = 0
          setState('thinking')
        },
        onIgnored: () => {
          if (!isCurrent(run)) return
          replyOpen = true
          replyDone = true
          rearming = false
          void rearm(run)
        },
        onFailure: (message) => {
          if (isCurrent(run)) fail(message)
        },
        onNotice: (message, soft, code) => {
          if (!isCurrent(run)) return
          if (soft) {
            if (starting) return
            // 没听清说话声：服务端已丢弃本段（无 AI 回复），温和提示后恢复聆听
            retryDelayMs = RETRY_MIN_MS
            notice.value = message
            replyOpen = true
            replyDone = true
            pendingAudio = 0
            rearming = false
            void rearm(run)
            return
          }
          if (!code || !SOFT_RETRY_CODES.has(code)) {
            // 硬故障或未登记的故障：停止通话并显示具体原因
            fail(message)
            return
          }
          // 软故障（超时/网络/限流/占线等）：提示原因并自动恢复聆听，不挂断、不重发旧音频
          notice.value = message
          scheduleRearmRetry(run)
        },
      })
      downlink.connect()
      const ok = await session.start()
      if (!ok || !isCurrent(run)) {
        if (isCurrent(run) && retryTimer === null) {
          fail('无法启动麦克风或语音连接')
        }
        return
      }
      setState('listening')
    } catch (caught) {
      if (run === generation) {
        const message = caught instanceof Error && caught.message
          ? caught.message
          : '无法建立通话，请检查服务器和麦克风权限'
        fail(message)
      }
    } finally {
      starting = false
    }
  }

  function stop(): void {
    clearRetryTimer()
    micPaused = false
    if (!active && state.value === 'idle') return
    generation += 1
    active = false
    starting = false
    rearming = false
    if (refreshTimer !== null) {
      clearTimeout(refreshTimer)
      refreshTimer = null
    }
    const oldSession = session
    session = null
    if (downlink) {
      const speechId = dependencies.player.currentSpeechId()
      downlink.sendText(JSON.stringify(
        speechId ? { type: 'interrupt', speech_id: speechId } : { type: 'interrupt' },
      ))
    }
    sessionStop = oldSession?.stop('cancel') ?? Promise.resolve()
    oldSession?.dispose()
    downlink?.dispose()
    downlink = null
    dependencies.player.stop()
    resetTurn()
    interrupted.value = false
    notice.value = ''
    setState('idle')
  }

  async function interrupt(): Promise<void> {
    if (!active) return
    interrupted.value = true
    const speechId = dependencies.player.currentSpeechId()
    dependencies.player.interrupt(speechId)
    downlink?.sendText(JSON.stringify(speechId ? { type: 'interrupt', speech_id: speechId } : { type: 'interrupt' }))
    replyDone = true
    pendingAudio = 0
    scheduleHistoryRefresh()
    if (replyOpen) await rearm(generation)
  }

  function dispose(): void {
    stop()
  }

  dependencies.player.onIdle(() => {
    if (active && !micPaused && replyOpen && replyDone) maybeRearm(generation)
  })

  function setMicPaused(paused: boolean): void {
    if (micPaused === paused) return
    micPaused = paused
    if (paused) {
      clearRetryTimer()
      if (session && session.state.value !== 'idle') {
        sessionStop = session.stop('cancel') ?? Promise.resolve()
      }
      return
    }
    if (!active) return
    if (dependencies.player.isPlaying() || state.value === 'speaking') {
      maybeRearm(generation)
      return
    }
    if (session?.state.value === 'idle' && !rearming) {
      replyOpen = true
      replyDone = true
      void rearm(generation)
    } else {
      maybeRearm(generation)
    }
  }

  return {
    state, userText, assistantText, error, notice, interrupted,
    start, stop, setMicPaused, interrupt, dispose,
  }
}
