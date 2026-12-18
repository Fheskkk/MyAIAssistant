/**
 * 形象页状态派生：只用现有通话/对话状态，不新增业务状态机。
 *
 * 六种状态（待机/聆听/思考/说话/被打断/失败）都来自既有事实：
 * - 失败：通话错误还在（机器 fail() 会把 state 收回 idle，error 保留到下次 start）；
 * - 说话/思考/聆听：通话状态机当前状态；
 * - 被打断：用户在通话中插话或点了「打断」，机器在下一轮回答开始前保持该标记；
 * - 文字对话进行中（无通话）也显示「思考」；
 * - 上一条回复因停止而「未完成」时显示「被打断」。
 */
import type { CallState } from '../call/machine'

export type AvatarMotion =
  | 'idle'
  | 'listening'
  | 'thinking'
  | 'speaking'
  | 'interrupted'
  | 'failed'

export interface AvatarSignals {
  callState: CallState
  callError: string
  callInterrupted: boolean
  chatRunning: boolean
  chatStreaming: boolean
  pendingIncomplete: boolean
}

export interface AvatarMotionText {
  label: string
  hint: string
}

export const AVATAR_MOTION_TEXT: Record<AvatarMotion, AvatarMotionText> = {
  idle: { label: '待机', hint: '点一下通话按钮，直接用语音聊' },
  listening: { label: '聆听中', hint: '说完停顿一下就会自动发送' },
  thinking: { label: '思考中', hint: '正在组织回答…' },
  speaking: { label: '说话中', hint: '想插话可以回到对话页点「打断」' },
  interrupted: { label: '被打断', hint: '已经停下了，你可以继续说' },
  failed: { label: '连接失败', hint: '语音服务没有连上，可以重试或检查语音配置' },
}

export function deriveAvatarMotion(signals: AvatarSignals): AvatarMotion {
  if (signals.callError && signals.callState === 'idle') return 'failed'
  if (signals.callState === 'speaking') return 'speaking'
  if (signals.callState === 'thinking') return 'thinking'
  if (signals.callInterrupted) return 'interrupted'
  if (signals.callState === 'connecting' || signals.callState === 'listening') return 'listening'
  if (signals.chatRunning || signals.chatStreaming) return 'thinking'
  if (signals.pendingIncomplete) return 'interrupted'
  return 'idle'
}
