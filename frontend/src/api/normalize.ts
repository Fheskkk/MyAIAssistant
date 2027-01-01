/**
 * api/normalize ——当前后端契约响应归一。
 *
 * GET /history 统一返回 {messages:[...]} 信封（单时间线全局分页）；
 * 归一层仍容忍裸数组，仅用于测试桩，生产路径不再产生该形状；
 * GET /history/voice 返回 {messages:{...}}；
 * GET /config 返回 {roles:{chat}, providers:string[]} 等当前字段。
 *
 * GET /history 时间线另含安排通知卡片条目（role="system"、content=""、
 * intention_notice 对象，来自已落账的 intention_created / intention_cancelled
 * 事件）：归一层解析到 intentionNotice，供消息流按时间顺序渲染。
 */
import { parseIntentionNotice } from '../chat/intentionNotice'
import type { IntentionNoticeEvent } from '../ws/stream'

export interface HistoryMessage {
  event_id?: string
  ts?: string
  role?: string
  content?: string
  channel?: string
  model?: string
  proactive?: boolean
  /**安排变更通知卡片（时间线历史条目）：存在时按卡片渲染，不进普通气泡。 */
  intentionNotice?: IntentionNoticeEvent
  /**移动端幂等键（POST /chat 重试去重）：条件透传，非空 string 才注入；
   *  历史与本地乐观条按此配对升级（跨端同步合并面）。 */
  client_message_id?: string
  /**语音消息携带的资产引用（ast_ 前缀）——占位条回听面；零 assets
   *  消息该键缺席（后端条件透传，前端同口径：空数组不注入）。 */
  assets?: string[]
  /**资产种类（"image" = 图片消息）——条件透传：非空 string 才注入，缺省零新键
   *  （缺省走语音占位条）。 */
  asset_kind?: string
  /**未完成回复标记：assistant 消息被停止/中断且已展示文字
   *  非空时按原样落账；仅为 true 时才出现，条件透传同 client_message_id 口径。 */
  incomplete?: boolean
  /**失败提示标记：模型调用失败后落账的 assistant 提示消息（后面某一轮
   *  失败、前面几轮已展示过文字时，紧跟在 incomplete 回复之后）；仅为 true 时才出现，
   *  条件透传同 incomplete 口径。 */
  execution_failed?: boolean
}

/** 语音回放资产引用（GET /history/voice 与 WS audio 帧的裸形态归一）。 */
export interface VoiceAssetRef {
  assetId: string
  format: string
  speechId?: string
  seq?: number
}

export interface ConfigView {
  chat: string
  providers: string[]
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isNonNegInt(value: unknown): value is number {
  return typeof value === 'number' && Number.isInteger(value) && value >= 0
}

/** 历史裸数组与全局历史 {messages:[...]} 信封共用消息归一。 */
export function normalizeMessageList(data: unknown): HistoryMessage[] {
  const list: unknown[] = Array.isArray(data)
    ? data
    : isRecord(data) && Array.isArray(data.messages)
      ? data.messages
      : []
  const items: HistoryMessage[] = []
  for (const raw of list) {
    if (!isRecord(raw)) continue
    if (raw.role === 'system') {
      // 安排通知卡片条目（旧服务端没有；畸形条目忽略，不当成普通消息）
      const notice = parseIntentionNotice(raw.intention_notice)
      if (!notice) continue
      const card: HistoryMessage = {
        role: 'system',
        content: '',
        ts: typeof raw.ts === 'string' ? raw.ts : undefined,
        proactive: false,
        intentionNotice: notice,
      }
      if (typeof raw.event_id === 'string' && raw.event_id) card.event_id = raw.event_id
      items.push(card)
      continue
    }
    const rawAssets = Array.isArray(raw.assets)
      ? raw.assets.filter((a): a is string => typeof a === 'string' && a.length > 0)
      : []
    const item: HistoryMessage = {
      ts: typeof raw.ts === 'string' ? raw.ts : undefined,
      role: typeof raw.role === 'string' ? raw.role : undefined,
      content: typeof raw.content === 'string' ? raw.content : '',
      channel: typeof raw.channel === 'string' ? raw.channel : undefined,
      model: typeof raw.model === 'string' ? raw.model : undefined,
      proactive: raw.proactive === true,
      // assets 仅在非空时注入（零 assets 消息渲染面零新键）
      assets: rawAssets.length ? rawAssets : undefined,
    }
    // event_id 条件透传（语音资产映射的关联键；wire 冻结视图既有字段）
    if (typeof raw.event_id === 'string' && raw.event_id) item.event_id = raw.event_id
    // client_message_id 条件透传（跨端同步合并键；非空 string 才注入）
    if (typeof raw.client_message_id === 'string' && raw.client_message_id) {
      item.client_message_id = raw.client_message_id
    }
    // asset_kind 条件透传（非空 string → 原值；非 string/缺席不注入键）
    if (typeof raw.asset_kind === 'string' && raw.asset_kind) item.asset_kind = raw.asset_kind
    // incomplete 条件透传（仅为 true 才注入，与后端 message_view 的可选键口径一致）
    if (raw.incomplete === true) item.incomplete = true
    // execution_failed 条件透传（口径同 incomplete：仅为 true 才注入）
    if (raw.execution_failed === true) item.execution_failed = true
    items.push(item)
  }
  return items
}

/** GET /history/voice：{messages:{<message_id>: [media_asset…]}} → 前端映射。
 *  asset_id 必须 ast_ 前缀，非法条目跳过；组内按 seq 升序。 */
export function normalizeVoiceAssetMap(data: unknown): Record<string, VoiceAssetRef[]> {
  const out: Record<string, VoiceAssetRef[]> = {}
  const rawMap = isRecord(data) && isRecord(data.messages) ? data.messages : {}
  for (const [messageId, list] of Object.entries(rawMap)) {
    if (!messageId || !Array.isArray(list)) continue
    const assets: VoiceAssetRef[] = []
    for (const item of list) {
      if (!isRecord(item)) continue
      const assetId = typeof item.asset_id === 'string' ? item.asset_id : ''
      if (!assetId.startsWith('ast_')) continue
      const asset: VoiceAssetRef = {
        assetId,
        format: typeof item.format === 'string' && item.format ? item.format : 'wav',
      }
      if (typeof item.group_id === 'string' && item.group_id) asset.speechId = item.group_id
      if (isNonNegInt(item.seq)) asset.seq = item.seq
      assets.push(asset)
    }
    if (assets.length) out[messageId] = assets.sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0))
  }
  return out
}

/** GET /config：读取当前 roles.chat 与 providers 字符串清单。 */
export function normalizeConfig(data: unknown): ConfigView {
  let chat = ''
  const providers: string[] = []
  if (isRecord(data)) {
    const roles: unknown = data.roles
    if (isRecord(roles) && typeof roles.chat === 'string') chat = roles.chat
    if (Array.isArray(data.providers)) {
      for (const item of data.providers) {
        if (typeof item === 'string' && item) providers.push(item)
      }
    }
  }
  return { chat, providers }
}
