/**
 * voiceErrors ——桌面端语音失败原因分类与可读文案（纯映射 + 一次轻量 HTTP 探活）。
 *
 * 程序分支只认稳定 code（契约 README §3）；中文文案仅用于展示。
 * 覆盖三类来源：
 * - 麦克风本地异常（getUserMedia 抛出的 DOMException name）；
 * - 服务端 /stream/audio 关闭码 + 关闭 reason 短码（code 数值保持旧契约）；
 * - 握手阶段失败（浏览器对 accept 前 close 只给 1006）：补发一次带 Bearer 头的
 *   HTTP GET config/setup-status 区分「令牌无效」与「服务器连不上」与「仅 WS 不通」。
 */
import { authHeaders, currentApiBase, joinUrl, noteUnauthorized } from '../api/client'

export interface VoiceErrorInfo {
  code: string
  message: string
}

export const ASR_CONFIG_CODES = new Set([
  'asr_not_configured',
  'asr_key_missing',
  'asr_config_invalid',
])

/** 开启 on_asr_failure=discard 后，服务端以这些 code 表示「本次录音已丢弃，不会有 AI 回复」。 */
export const ASR_DISCARD_CODES = new Set([
  'asr_auth_failed',
  'asr_quota_or_rate',
  'asr_timeout',
  'asr_rejected',
  'asr_unreachable',
  'asr_failed',
  'asr_empty',
])

const ASR_DISCARD_FALLBACK_TEXT: Record<string, string> = {
  asr_auth_failed: '语音识别失败：API Key 无效或没有权限，请检查语音识别渠道的密钥。',
  asr_quota_or_rate: '语音识别失败：额度不足、欠费或请求太频繁，请检查账户余额或稍后重试。',
  asr_timeout: '语音识别超时了，请检查网络后重试。',
  asr_rejected: '语音识别服务拒收了这段音频（可能是音频格式不支持或内容未通过审核）。',
  asr_unreachable: '语音识别失败：连不上语音识别服务，请检查网络或渠道地址。',
  asr_failed: '语音识别失败，请稍后重试或查看服务端日志。',
  asr_empty: '没有识别到说话声，请靠近麦克风、说清楚一点再试。',
}

const CLOSE_REASON_TEXT: Record<string, string> = {
  asr_not_configured: '尚未配置语音识别模型：请到「设置 → 模型设置 → 语音服务」绑定语音识别（asr）后重试。',
  asr_key_missing: '语音识别 API Key 未设置：请到「设置 → 模型设置 → 语音服务」为识别渠道填写密钥。',
  asr_config_invalid: '语音识别渠道配置无效：请到「设置 → 模型设置 → 语音服务」检查渠道地址、模型名或参数。',
  asset_store_missing: '服务端资产存储未就绪，暂时无法保存语音，请检查服务端运行状态。',
  uplink_busy: '另一处正在进行语音对话（如主窗口麦克风、悬浮窗或手机通话），请先结束那边的语音再试。',
  uplink_frame_invalid: '语音数据帧格式不被服务端接受，请确认桌面端与服务端版本匹配。',
  uplink_frame_too_large: '语音音频帧超过服务端长度限制，请确认桌面端与服务端版本匹配。',
  cancelled: '语音输入已取消。',
  ...ASR_DISCARD_FALLBACK_TEXT,
}

export function closeReasonText(reasonCode: string, closeCode?: number): VoiceErrorInfo {
  const code = String(reasonCode || '').trim()
  if (code && CLOSE_REASON_TEXT[code]) {
    return { code, message: CLOSE_REASON_TEXT[code] }
  }
  if (closeCode === 1013) {
    return { code: code || 'asr_not_configured', message: CLOSE_REASON_TEXT.asr_not_configured }
  }
  if (closeCode === 1008) {
    return { code: code || 'uplink_busy', message: CLOSE_REASON_TEXT.uplink_busy }
  }
  if (closeCode === 1003 || closeCode === 1009) {
    return { code: code || 'uplink_frame_invalid', message: CLOSE_REASON_TEXT.uplink_frame_invalid }
  }
  if (code) {
    return { code, message: `语音连接被服务端关闭（原因码：${code}）` }
  }
  return { code: 'voice_closed', message: '语音连接已关闭，请重新尝试。' }
}

export function discardFallbackText(code: string): string {
  return ASR_DISCARD_FALLBACK_TEXT[code] ?? CLOSE_REASON_TEXT[code] ?? ''
}

/** 把 getUserMedia / AudioContext 启动异常分类成具体原因，不再把「没插麦克风」说成「权限被拒」。 */
export function classifyMicFailure(err: unknown, opts?: { probeUnavailable?: boolean }): VoiceErrorInfo {
  if (opts?.probeUnavailable) {
    return { code: 'mic_unsupported', message: '当前环境不支持麦克风采集，无法使用语音。' }
  }
  const name = String((err as { name?: unknown } | null)?.name || '')
  if (name === 'NotAllowedError' || name === 'SecurityError') {
    return {
      code: 'mic_permission_denied',
      message: '麦克风权限被拒绝：请在系统设置中允许本应用使用麦克风后重试。',
    }
  }
  if (name === 'NotFoundError' || name === 'DevicesNotFoundError' || name === 'OverconstrainedError') {
    return { code: 'mic_not_found', message: '没有检测到可用的麦克风设备，请检查麦克风是否已连接。' }
  }
  if (name === 'NotReadableError' || name === 'TrackStartError') {
    return {
      code: 'mic_busy',
      message: '麦克风正被其他程序占用或无法读取，请关闭占用麦克风的程序后重试。',
    }
  }
  return { code: 'mic_failed', message: '麦克风启动失败，请检查麦克风设备后重试。' }
}

/** 握手失败后的轻量 HTTP 探活（4 秒上限）：区分令牌失效、服务端不可达、仅实时通道不通。 */
export async function probeVoiceHttpFailure(): Promise<VoiceErrorInfo> {
  let timer: ReturnType<typeof setTimeout> | null = null
  try {
    const controller = new AbortController()
    timer = setTimeout(() => controller.abort(), 4000)
    const res = await fetch(joinUrl(currentApiBase(), 'config/setup-status'), {
      method: 'GET',
      headers: authHeaders(),
      signal: controller.signal,
    })
    noteUnauthorized(res)
    if (res.status === 401 || res.status === 403) {
      return { code: 'unauthorized', message: '访问令牌无效或已过期：请在「设置 → 连接」里检查访问令牌。' }
    }
    if (res.status === 503) {
      try {
        const body = (await res.json()) as { error?: unknown }
        if (body?.error === 'token_not_configured') {
          return {
            code: 'token_not_configured',
            message: '服务端未配置访问令牌（ASSISTANT_API_TOKEN），请先在服务端 .env 中配置。',
          }
        }
      } catch {
        /* 非 JSON 503 按服务异常处理 */
      }
    }
    if (res.ok) {
      return {
        code: 'voice_ws_unreachable',
        message: '实时语音通道未能建立（服务器本身可以访问）：请检查网络代理或反向代理的 WebSocket 设置后重试。',
      }
    }
    return {
      code: 'server_unreachable',
      message: `服务器返回异常（HTTP ${res.status}），暂时无法建立语音连接，请检查服务端状态。`,
    }
  } catch {
    return { code: 'server_unreachable', message: '连不上服务器：请检查服务器地址、网络连接或服务是否已启动。' }
  } finally {
    if (timer !== null) clearTimeout(timer)
  }
}
