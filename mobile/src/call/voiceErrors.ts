/** 安卓端语音失败原因分类与文案（只给手机用户看得懂、办得到的指引，不指向手机没有的语音渠道设置页）。 */
import { ApiError, apiRequest } from '../api/client'

export interface MobileVoiceError {
  code: string
  message: string
}

export const ASR_DISCARD_CODES = new Set([
  'asr_auth_failed',
  'asr_quota_or_rate',
  'asr_timeout',
  'asr_rejected',
  'asr_unreachable',
  'asr_failed',
  'asr_empty',
])

const DISCARD_TEXT: Record<string, string> = {
  asr_auth_failed: '语音识别失败：识别渠道的 API Key 无效或没有权限，请在电脑端语音服务里检查密钥',
  asr_quota_or_rate: '语音识别失败：识别额度不足、欠费或请求太频繁，请稍后再试',
  asr_timeout: '语音识别超时了，请检查网络后再试',
  asr_rejected: '语音识别服务没有接受这段音频（音频格式或内容受限）',
  asr_unreachable: '语音识别失败：服务端连不上识别服务，请检查服务端网络',
  asr_failed: '语音识别失败，请稍后再试',
  asr_empty: '没有听清说话声，请靠近手机再说一次',
}

const CLOSE_REASON_TEXT: Record<string, string> = {
  asr_not_configured: '服务端尚未配置语音识别模型，请在电脑端「设置 → 模型设置 → 语音服务」里绑定语音识别',
  asr_key_missing: '语音识别 API Key 未设置，请在电脑端的「语音服务」设置里填写识别渠道密钥',
  asr_config_invalid: '语音识别渠道配置无效，请在电脑端的「语音服务」设置里检查地址与模型名',
  asset_store_missing: '服务端存储未就绪，暂时无法接收语音，请检查服务端状态',
  uplink_busy: '另一处正在进行语音对话，请先结束那边的语音后再试',
  uplink_frame_invalid: '语音数据格式不被服务端接受，请确认手机端与服务端版本一致',
  uplink_frame_too_large: '语音数据帧过长，请确认手机端与服务端版本一致',
  unauthorized: '访问令牌无效或已过期，请在设置里更新访问令牌',
  ...DISCARD_TEXT,
}

export function closeFailureInfo(code: number, reasonCode: string): MobileVoiceError {
  const key = (reasonCode || '').trim()
  if (key && CLOSE_REASON_TEXT[key]) return { code: key, message: CLOSE_REASON_TEXT[key] }
  if (code === 1013) {
    return { code: key || 'asr_not_configured', message: CLOSE_REASON_TEXT.asr_not_configured }
  }
  if (code === 1008) {
    return { code: key || 'uplink_busy', message: CLOSE_REASON_TEXT.uplink_busy }
  }
  if (code === 1003 || code === 1009) {
    return { code: key || 'uplink_frame_invalid', message: CLOSE_REASON_TEXT.uplink_frame_invalid }
  }
  return { code: key || 'voice_rejected', message: '语音连接被服务端拒绝，请重试或检查服务端语音设置' }
}

export function discardInfo(code: string, serverMessage?: string): MobileVoiceError {
  return {
    code,
    message: (serverMessage && serverMessage.trim()) || CLOSE_REASON_TEXT[code] || '语音识别失败，请稍后再试',
  }
}

export function micFailureMessage(err: unknown): MobileVoiceError {
  const name = String((err as { name?: unknown } | null)?.name || '')
  if (name === 'NotAllowedError' || name === 'SecurityError') {
    return { code: 'mic_permission_denied', message: '麦克风权限被拒绝，请在系统设置里允许本应用使用麦克风后重试' }
  }
  if (name === 'NotFoundError' || name === 'OverconstrainedError') {
    return { code: 'mic_not_found', message: '没有检测到可用的麦克风，请检查手机麦克风或耳机连接' }
  }
  if (name === 'NotReadableError' || name === 'TrackStartError') {
    return { code: 'mic_busy', message: '麦克风正被其他应用占用，请关闭占用麦克风的应用后重试' }
  }
  return { code: 'mic_failed', message: '麦克风启动失败，请检查麦克风权限和设备状态后重试' }
}

/** 握手失败后的 HTTP 探活（4 秒超时）：分清「令牌错」与「服务器连不上」与「仅实时通道不通」。 */
export async function probeHttpConnectFailure(): Promise<MobileVoiceError> {
  try {
    await apiRequest('GET', 'config/setup-status', undefined, { timeoutMs: 4000 })
    return {
      code: 'voice_ws_unreachable',
      message: '实时语音连接未能建立（服务器可以访问），请检查网络后重试',
    }
  } catch (err) {
    if (err instanceof ApiError) {
      if (err.kind === 'auth') {
        return { code: 'unauthorized', message: '访问令牌无效或已过期，请在设置里更新访问令牌' }
      }
      if (err.kind === 'server-config') {
        return { code: 'token_not_configured', message: '服务端未配置访问令牌，请联系管理服务端的人检查服务端 .env' }
      }
    }
    return { code: 'server_unreachable', message: '连不上服务器，请检查服务器地址和网络连接' }
  }
}
