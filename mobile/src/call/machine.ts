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
    onNotice?: (message: string, soft: boolean) => void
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
  interrupt(): Promise<void>
  dispose(): void
}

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
      !isCurrent(run) || starting || rearming || !replyOpen || !replyDone ||
      pendingAudio > 0 || dependencies.player.isPlaying()
    ) return
    // 有音频的轮次由播放队列自然排空触发续听；无音频或播放彻底失败时，
    // done 且没有任何待播内容，可直接恢复聆听。
    void rearm(run)
  }

  async function rearm(run: number): Promise<void> {
    if (rearming || !isCurrent(run) || !replyDone) return
    rearming = true
    try {
      await sessionStop
      if (!isCurrent(run)) return
      resetTurn()
      const ok = await session?.start()
      if (!ok || !isCurrent(run)) {
        if (isCurrent(run)) fail('麦克风重新启动失败，通话已结束')
        return
      }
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
        onNotice: (message, soft) => {
          if (!isCurrent(run)) return
          if (soft) {
            if (starting) return
            // 没听清说话声：服务端已丢弃本段（无 AI 回复），温和提示后立即恢复聆听
            notice.value = message
            replyOpen = true
            replyDone = true
            pendingAudio = 0
            rearming = false
            void rearm(run)
            return
          }
          // 密钥错/超时/额度/被拒等真实故障：结束通话并显示具体原因，不无限重试
          fail(message)
        },
      })
      downlink.connect()
      const ok = await session.start()
      if (!ok || !isCurrent(run)) {
        if (isCurrent(run)) fail('无法启动麦克风或语音连接')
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
    if (active && replyOpen && replyDone) maybeRearm(generation)
  })

  return { state, userText, assistantText, error, notice, interrupted, start, stop, interrupt, dispose }
}
