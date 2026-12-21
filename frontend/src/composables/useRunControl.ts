import { computed, ref } from 'vue'
import { connectionEpoch } from '../stores/connectionEpoch'

/** 运行阶段（前端只据真实事件推进；accepted ≠ stopped）。 */
export type RunPhase = 'idle' | 'running' | 'stopping' | 'cancelled' | 'completed' | 'failed'

export type StopRequest = (payload: { turn_ref: string }) => Promise<unknown>

/**
 * 运行停止状态机：
 * - stop(turnRef) 仅在 running 且持有 turn_ref 时发出请求，立即进入 stopping
 *   （按钮禁用、显示停止中）；单时间线下停止按 turn_ref 定位本轮，任一连接可停；
 * - HTTP accepted 后仍保持 stopping——真正终态只能由 run_state(cancelled) 确认；
 * - 请求失败回到 running，不显示「已停止」。
 */
export function useRunControl(requestStop: StopRequest) {
  const phase = ref<RunPhase>('idle')
  const turnRef = ref('')
  const stopError = ref('')
  /** 已收到终态的 turn_ref（防 run_state 早于 POST 响应造成「运行中」卡死） */
  const terminalTurns = new Map<string, RunPhase>()

  const active = computed(() => phase.value === 'running' || phase.value === 'stopping')

  function begin(refId = ''): void {
    turnRef.value = refId
    stopError.value = ''
    if (refId && terminalTurns.has(refId)) {
      phase.value = terminalTurns.get(refId)!
      return
    }
    phase.value = 'running'
  }

  function finish(state: string, refId = ''): void {
    let next: RunPhase | null = null
    if (state === 'cancelled') next = 'cancelled'
    else if (state === 'completed') next = 'completed'
    else if (state === 'failed') next = 'failed'
    if (!next) return
    const key = refId || turnRef.value
    if (key) terminalTurns.set(key, next)
    phase.value = next
  }

  async function stop(turnRefOverride = ''): Promise<boolean> {
    const ref = (turnRefOverride || turnRef.value || '').trim()
    if (phase.value !== 'running' || !ref) return false
    const payload: { turn_ref: string } = { turn_ref: ref }
    phase.value = 'stopping'
    stopError.value = ''
    const epoch = connectionEpoch.value
    try {
      await requestStop(payload)
      return true
    } catch (error) {
      // 切换档案后旧停止请求迟到失败，不得把新连接拉回 running。
      if (epoch !== connectionEpoch.value) return false
      phase.value = 'running'
      stopError.value = error instanceof Error ? error.message : String(error)
      return false
    }
  }

  function reset(): void {
    phase.value = 'idle'
    turnRef.value = ''
    stopError.value = ''
    terminalTurns.clear()
  }

  return { phase, turnRef, stopError, active, begin, finish, stop, reset }
}
