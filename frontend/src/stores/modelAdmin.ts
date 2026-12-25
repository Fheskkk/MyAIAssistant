/**
 * stores/modelAdmin —— 模型设置（渠道管理 / 用途配置）共享数据面。
 *
 * 两个分区共用同一份渠道台账、渠道模型与角色绑定：进页拉取一次，分区切换零
 * 重复请求；写面（渠道/模型/角色）完成后由本 store 统一重载对应视图。
 *
 * 模型归属渠道（A10b）：模型名即调用参数名，不做展示名映射；标签（分类、输入/
 * 输出模态）+ 五档价格（输入/输出/缓存写入/缓存命中 5m/1h）随模型保存。
 * 拉取到的模型只是候选，必须经用户勾选后才加入渠道。
 */
import { computed, ref } from 'vue'
import { apiRequest } from '../api/client'
import { modelProviderCount } from './modelProviderCount'

export interface ModelHealth {
  status: 'ok' | 'error' | 'paused'
  model?: string
  provider?: string
  error_code?: string | null
  error_source?: string | null
  http_status?: number | null
  provider_code?: string | null
  message?: string | null
  request_id?: string | null
  retryable?: boolean
  consecutive_failures?: number
  last_failure_at?: string | null
  next_probe_at?: string | null
  last_success_at?: string | null
}

export interface ProviderHealth {
  status: 'ok' | 'error' | 'paused'
  errors: ModelHealth[]
}

export interface ModelProviderRow {
  /** 内部 ID（= name）：密钥键、模型 ref、健康键与向量空间身份都用它，创建后不可改。 */
  name: string
  /** 服务端加法字段：与 name 同值；旧服务端缺席时回落 name。 */
  id?: string
  /** 展示名：可中文、可改、可重名；旧服务端/旧配置缺席时回落 name。 */
  display_name: string
  base_url: string
  api_key_set: boolean
  api_key_masked?: string
  env_var?: string
  source?: string
  /** 启停（GET /config/providers 的 enabled；缺省 true，旧服务端缺席按 true）。 */
  enabled?: boolean
  /** 计费方式：api（按量，缺省）| plan（套餐，花费统计不计金额）。 */
  billing?: BillingMode
  health?: ProviderHealth
}
export interface RegistryVendor {
  id: string
  display: string
  base_url_shape?: string | null
  notes_measured?: string
}

/**
 * 渠道预设（GET /config/channel-presets；数据源 configs/channel_presets.yaml）。
 * 服务端平铺一个 `presets` 数组：按量 API 与 Claude/Code 套餐都是普通预设，
 * 顺序即展示顺序；只含事实字段，没有说明/推荐/套餐分区。
 */
export type ChannelModelStrategy = 'api' | 'manual' | 'none'

export interface ChannelPresetModelList {
  strategy: ChannelModelStrategy
  endpoint?: string
  confirmed: boolean
  models: string[]
}

export interface ChannelPreset {
  id: string
  label: string
  vendor: string
  base_url: string
  auth: string
  model_list: ChannelPresetModelList
}

/** 渠道内部 ID（旧服务端没有 id 字段时回落 name）。 */
export function providerId(row: ModelProviderRow): string {
  return row.id || row.name
}

/** 渠道计费方式（旧服务端/旧配置缺席按按量 api）。 */
export function providerBilling(row: ModelProviderRow | null | undefined): BillingMode {
  return row?.billing === 'plan' ? 'plan' : 'api'
}

/** 渠道展示名（旧服务端/旧配置没有 display_name 时回落内部 ID）。 */
export function providerDisplayName(row: ModelProviderRow): string {
  return (row.display_name || '').trim() || row.name
}

export const MODEL_CATEGORIES = ['文本', '视觉', '语音', '向量', '重排', '其他'] as const
export const INPUT_MODALITIES = ['文本', '图片', '音频', '视频'] as const
export const OUTPUT_MODALITIES = ['文本', '图片', '音频', '视频', '向量'] as const

export type PriceKey = 'input' | 'output' | 'cache_write' | 'cache_hit_5m' | 'cache_hit_1h'
export const PRICE_FIELDS: Array<{ key: PriceKey; label: string }> = [
  { key: 'input', label: '输入' },
  { key: 'output', label: '输出' },
  { key: 'cache_write', label: '缓存写入' },
  { key: 'cache_hit_5m', label: '命中 5m' },
  { key: 'cache_hit_1h', label: '命中 1h' },
]

export type PriceCurrency = 'CNY' | 'USD'
export const CURRENCIES: Array<{ key: PriceCurrency; label: string }> = [
  { key: 'CNY', label: '人民币' },
  { key: 'USD', label: '美元' },
]
export const CURRENCY_SYMBOL: Record<PriceCurrency, string> = { CNY: '¥', USD: '$' }

export type BillingMode = 'api' | 'plan'

export interface PriceFields {
  input: number | null
  output: number | null
  cache_write: number | null
  cache_hit_5m: number | null
  cache_hit_1h: number | null
}

export interface ModelPrice extends PriceFields {
  /** 币种（CNY 缺省；人民币与美元分开统计，不做换算）。 */
  currency: PriceCurrency
  /** 可选谷时价（DeepSeek 分时计价；缺键回退到标准价同键）。 */
  off_peak: PriceFields | null
}

/** 参考价查询响应（POST /config/models/lookup-prices）。 */
export interface PriceLookupEntry {
  currency?: string
  price?: Partial<PriceFields>
  off_peak?: Partial<PriceFields> | null
}
export interface PriceLookupResult {
  source?: string
  available?: boolean
  matched_provider?: string | null
  prices?: Record<string, PriceLookupEntry>
  missing?: string[]
  note?: string
}

export interface LibraryModel {
  ref: string
  provider: string
  model: string
  category: string
  input_modalities: string[]
  output_modalities: string[]
  price: ModelPrice
  /** 启停（GET /config/models 的 enabled；缺省 true，旧服务端缺席按 true）。 */
  enabled?: boolean
  health?: ModelHealth | null
}

export interface LibrarySavePayload {
  provider: string
  model: string
  category: string
  input_modalities: string[]
  output_modalities: string[]
  price: ModelPrice
  enabled?: boolean
}

/** 用途配置两级下拉的候选组（含启停信息：停用渠道整组不可选，停用模型置灰不可选）。 */
export interface RoleCandidateGroup {
  provider: string
  models: string[]
  /** 渠道已停用（整组不可选）。 */
  disabled?: boolean
  /** 该渠道下已停用的模型名（可选但仍展示，避免历史绑定从列表消失）。 */
  disabledModels?: string[]
}

export interface BalanceAttempt {
  endpoint: string
  status: number
  note?: string
}
export interface BalanceInfo {
  available: boolean
  balance?: number
  used?: number
  limit?: number
  granted?: number
  topped_up?: number
  currency?: string
  endpoint?: string
  source?: string
  unit?: string
  note?: string
  attempts?: BalanceAttempt[]
}

export const providers = ref<ModelProviderRow[]>([])
export const registryVendors = ref<RegistryVendor[]>([])
/** 渠道预设（自定义卡由界面固定排第一，不在接口里）。 */
export const channelPresets = ref<ChannelPreset[]>([])
export const channelPresetsReady = ref(false)
export const library = ref<LibraryModel[]>([])
export const roles = ref<Record<string, string>>({})
/** GET /config/roles 的 availability 段（目前含 rerank）：状态卡的后备来源，
 *  主来源仍是 GET /config/rerank；字段缺失一律按未知处理，不臆造。 */
export const roleAvailability = ref<Record<string, unknown>>({})

export const providersLoading = ref(false)
export const libraryLoading = ref(false)
export const rolesLoading = ref(false)
export const providersError = ref('')
export const libraryError = ref('')
export const rolesError = ref('')

export const balances = ref<Record<string, BalanceInfo>>({})
export const balanceBusy = ref('')

// 同一份数据的并发读取合并成一次请求（例如设置页壳的角标与模型页同时挂载）；
// 数据本身留在上面的 ref 里做会话内缓存，重新进入页面先显示旧数据再后台刷新。
let providersInFlight: Promise<void> | null = null
let libraryInFlight: Promise<void> | null = null
let rolesInFlight: Promise<void> | null = null

function errText(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

function asStringArray(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === 'string' && item.length > 0)
    : []
}

function asNumber(value: unknown): number | null {
  if (typeof value === 'number' && Number.isFinite(value)) return value
  return null
}

function normalizePriceFields(raw: unknown): PriceFields {
  const rec = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
  return {
    input: asNumber(rec.input),
    output: asNumber(rec.output),
    cache_write: asNumber(rec.cache_write),
    cache_hit_5m: asNumber(rec.cache_hit_5m),
    cache_hit_1h: asNumber(rec.cache_hit_1h),
  }
}

function normalizePrice(raw: unknown): ModelPrice {
  const rec = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
  const currency: PriceCurrency = rec.currency === 'USD' ? 'USD' : 'CNY'
  const rawOff = rec.off_peak
  const offFields = rawOff && typeof rawOff === 'object'
    ? normalizePriceFields(rawOff)
    : null
  return {
    ...normalizePriceFields(rec),
    currency,
    off_peak: offFields && hasAnyPriceField(offFields) ? offFields : null,
  }
}

/** 把任意形态的价格（含旧服务端/测试夹具）归一成完整 ModelPrice。 */
export function normalizeModelPrice(raw: unknown): ModelPrice {
  return normalizePrice(raw)
}

function normalizeModelHealth(raw: unknown): ModelHealth | null {
  if (!raw || typeof raw !== 'object') return null
  const rec = raw as Record<string, unknown>
  const status = rec.status === 'paused' || rec.status === 'error' ? rec.status : 'ok'
  const text = (value: unknown): string | null =>
    typeof value === 'string' && value ? value : null
  const number = (value: unknown): number | null =>
    typeof value === 'number' && Number.isFinite(value) ? value : null
  return {
    status,
    model: text(rec.model) ?? undefined,
    provider: text(rec.provider) ?? undefined,
    error_code: text(rec.error_code),
    error_source: text(rec.error_source),
    http_status: number(rec.http_status),
    provider_code: text(rec.provider_code),
    message: text(rec.message),
    request_id: text(rec.request_id),
    retryable: typeof rec.retryable === 'boolean' ? rec.retryable : undefined,
    consecutive_failures: number(rec.consecutive_failures) ?? undefined,
    last_failure_at: text(rec.last_failure_at),
    next_probe_at: text(rec.next_probe_at),
    last_success_at: text(rec.last_success_at),
  }
}

function normalizeProviderHealth(raw: unknown): ProviderHealth {
  const rec = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
  const rawErrors = Array.isArray(rec.errors) ? rec.errors : []
  const errors = rawErrors
    .map((item) => normalizeModelHealth(item))
    .filter((item): item is ModelHealth => item !== null)
  const status = rec.status === 'paused' || rec.status === 'error' ? rec.status : 'ok'
  return { status: errors.length ? status : 'ok', errors }
}

const HEALTH_LABELS: Record<string, string> = {
  insufficient_quota: '额度不足',
  authentication_failed: 'API Key 无效或未授权',
  permission_denied: '渠道权限不足',
  model_not_found: '模型不存在',
  endpoint_not_found: '接口地址不存在',
  rate_limited: '触发上游限流',
  upstream_unavailable: '上游服务不可用',
  upstream_server_error: '上游服务异常',
  upstream_timeout: '上游超时',
  upstream_http_error: '上游 HTTP 错误',
  request_invalid: '请求参数无效',
  context_length_exceeded: '上下文超长',
  connection_failed: '连接失败',
  invalid_upstream_response: '上游响应格式异常',
  internal_error: '内部错误',
  unknown_error: '未知错误',
}

/** 错误码 → 中文标签；未收录的码原样返回（界面据此改用兜底文案，把码放详情）。 */
export function errorCodeLabel(code?: string | null): string {
  const key = typeof code === 'string' ? code.trim() : ''
  if (!key) return ''
  return HEALTH_LABELS[key] ?? key
}

export function healthLabel(health?: ModelHealth | null): string {
  if (!health || health.status === 'ok') return ''
  return errorCodeLabel(health.error_code || 'unknown_error')
}

export function formatHealthTime(value?: string | null): string {
  if (!value) return ''
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleString('zh-CN', { hour12: false })
}

/** 渠道/模型卡片统一提示文案（零技术细节的短句 + 错误码）。 */
export function healthText(health?: ModelHealth | null): string {
  if (!health || health.status === 'ok') return ''
  const label = healthLabel(health)
  const code = health.error_code ? `（${health.error_code}）` : ''
  // 已知错误码用中文标签即可；未知码才回显上游短消息，避免英文长句干扰。
  const known = health.error_code ? Boolean(HEALTH_LABELS[health.error_code]) : false
  const message = !known && health.message ? `：${health.message}` : ''
  const retry = health.next_probe_at
    ? `；预计 ${formatHealthTime(health.next_probe_at)} 恢复探测`
    : health.status === 'paused' ? '；系统将在下次触发时恢复探测' : ''
  return `${label}${code}${message}${retry}`
}

function normalizeLibraryModel(raw: unknown): LibraryModel | null {
  if (!raw || typeof raw !== 'object') return null
  const rec = raw as Record<string, unknown>
  if (typeof rec.ref !== 'string' || !rec.ref) return null
  const slash = rec.ref.indexOf('/')
  if (slash <= 0 || slash === rec.ref.length - 1) return null
  const provider = typeof rec.provider === 'string' && rec.provider
    ? rec.provider
    : rec.ref.slice(0, slash)
  const model = typeof rec.model === 'string' && rec.model
    ? rec.model
    : rec.ref.slice(slash + 1)
  return {
    ref: rec.ref,
    provider,
    model,
    category: typeof rec.category === 'string' && rec.category ? rec.category : '其他',
    input_modalities: asStringArray(rec.input_modalities),
    output_modalities: asStringArray(rec.output_modalities),
    price: normalizePrice(rec.price),
    enabled: typeof rec.enabled === 'boolean' ? rec.enabled : true,
    health: normalizeModelHealth(rec.health),
  }
}

export function emptyPriceFields(): PriceFields {
  return { input: null, output: null, cache_write: null, cache_hit_5m: null, cache_hit_1h: null }
}

export function emptyPrice(currency: PriceCurrency = 'CNY'): ModelPrice {
  return { ...emptyPriceFields(), currency, off_peak: null }
}

export function hasAnyPriceField(fields: PriceFields | null | undefined): boolean {
  if (!fields) return false
  return PRICE_FIELDS.some(({ key }) => fields[key] !== null && fields[key] !== undefined)
}

/** 价格输入框的清洗：只保留数字和一个小数点，边输边改时（如 0.02）原文不被改写。 */
export function sanitizePriceText(raw: string): string {
  const cleaned = raw.replace(/[^\d.]/g, '')
  const dot = cleaned.indexOf('.')
  if (dot === -1) return cleaned
  return cleaned.slice(0, dot + 1) + cleaned.slice(dot + 1).replace(/\./g, '')
}

/** 把价格输入框里的文字转成数字；空或只有小数点视为未填（null）。 */
export function parsePriceText(raw: string): number | null {
  if (raw === '' || raw === '.') return null
  const parsed = Number(raw)
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : null
}

/** 把参考价响应里的一项转成完整 ModelPrice（币种缺省人民币，谷时价缺省 null）。 */
export function priceFromReference(entry: PriceLookupEntry): ModelPrice {
  const fields = normalizePriceFields(entry.price)
  const offFields = entry.off_peak ? normalizePriceFields(entry.off_peak) : null
  return {
    ...fields,
    currency: entry.currency === 'USD' ? 'USD' : 'CNY',
    off_peak: offFields && hasAnyPriceField(offFields) ? offFields : null,
  }
}

/** 按渠道地址查询 models.dev 公开参考价（只读；失败/未匹配返回 available=false 或空表）。 */
export async function lookupModelPrices(
  provider: string,
  models: string[],
): Promise<PriceLookupResult> {
  if (!provider || !models.length) return { prices: {}, missing: [...models] }
  const result = await apiRequest<PriceLookupResult>(
    'POST', 'config/models/lookup-prices', { provider, models })
  return result ?? { prices: {}, missing: [...models] }
}

/** 按模型名猜测分类（拉取清单的预填值，用户可改）。 */
export function guessCategory(name: string): string {
  const lower = name.toLowerCase()
  if (/(tts|asr|voice|audio|speech|paraformer|sensevoice|whisper|cosyvoice)/.test(lower)) return '语音'
  if (/(rerank|reranker|cross-encoder)/.test(lower)) return '重排'
  if (/(embed|bge|m3|vector)/.test(lower)) return '向量'
  if (/(vl|vision|image|omni|ocr|visual)/.test(lower)) return '视觉'
  return '文本'
}

/** 分类对应的默认输入/输出模态（用户可改）。 */
export function defaultModalities(category: string): { input: string[]; output: string[] } {
  if (category === '语音') return { input: ['音频'], output: ['文本'] }
  if (category === '向量') return { input: ['文本'], output: ['向量'] }
  if (category === '视觉') return { input: ['文本', '图片'], output: ['文本'] }
  return { input: ['文本'], output: ['文本'] }
}

async function runLoadProviders(): Promise<void> {
  providersLoading.value = true
  providersError.value = ''
  try {
    const data = await apiRequest<unknown>('GET', 'config/providers')
    const rows: ModelProviderRow[] = []
    const rawProviders = (data as { providers?: unknown } | null)?.providers
    if (Array.isArray(rawProviders)) {
      for (const raw of rawProviders) {
        if (!raw || typeof raw !== 'object') continue
        const item = raw as Record<string, unknown>
        if (typeof item.name !== 'string' || !item.name) continue
        const id = typeof item.id === 'string' && item.id ? item.id : item.name
        const displayName = typeof item.display_name === 'string' && item.display_name.trim()
          ? item.display_name.trim()
          : item.name
        rows.push({
          name: item.name,
          id,
          display_name: displayName,
          base_url: typeof item.base_url === 'string' ? item.base_url : '',
          api_key_set: item.api_key_set === true,
          api_key_masked: typeof item.api_key_masked === 'string' ? item.api_key_masked : undefined,
          env_var: typeof item.env_var === 'string' ? item.env_var : undefined,
          source: typeof item.source === 'string' ? item.source : undefined,
          enabled: typeof item.enabled === 'boolean' ? item.enabled : true,
          health: normalizeProviderHealth(item.health),
        })
      }
    }
    providers.value = rows
    modelProviderCount.value = rows.length

    const vendors: RegistryVendor[] = []
    const rawVendors = (data as { registry_vendors?: unknown } | null)?.registry_vendors
    if (Array.isArray(rawVendors)) {
      for (const raw of rawVendors) {
        if (!raw || typeof raw !== 'object') continue
        const item = raw as Record<string, unknown>
        if (typeof item.id !== 'string' || !item.id) continue
        vendors.push({
          id: item.id,
          display: typeof item.display === 'string' ? item.display : item.id,
          base_url_shape: typeof item.base_url_shape === 'string' ? item.base_url_shape : null,
          notes_measured: typeof item.notes_measured === 'string' ? item.notes_measured : undefined,
        })
      }
    }
    registryVendors.value = vendors
  } catch (error) {
    // 失败时保留 providers 里的旧数据（不清空已显示的列表），只给出错误提示。
    providersError.value = errText(error)
  } finally {
    providersLoading.value = false
    providersInFlight = null
  }
}

export function loadProviders(): Promise<void> {
  if (!providersInFlight) providersInFlight = runLoadProviders()
  return providersInFlight
}

function normalizeModelList(raw: unknown): ChannelPresetModelList {
  const rec = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
  // 未知策略按 none 处理：宁可让用户手填模型名，也不对未核实的接口盲试拉取。
  const strategy: ChannelModelStrategy = rec.strategy === 'api'
    ? 'api'
    : rec.strategy === 'manual' ? 'manual' : 'none'
  const endpoint = typeof rec.endpoint === 'string' && rec.endpoint ? rec.endpoint : undefined
  return {
    strategy,
    endpoint,
    confirmed: rec.confirmed === true,
    models: asStringArray(rec.models),
  }
}

/**
 * 渠道预设（GET /config/channel-presets）：读不到就保持空表，界面退回服务商
 * 注册表——填表引导缺席不是错误，不打断添加渠道。
 */
export async function loadChannelPresets(): Promise<void> {
  try {
    const data = await apiRequest<unknown>('GET', 'config/channel-presets')
    const presets: ChannelPreset[] = []
    const rawPresets = (data as { presets?: unknown } | null)?.presets
    if (Array.isArray(rawPresets)) {
      for (const raw of rawPresets) {
        if (!raw || typeof raw !== 'object') continue
        const item = raw as Record<string, unknown>
        if (typeof item.id !== 'string' || !item.id) continue
        if (typeof item.base_url !== 'string' || !item.base_url) continue
        presets.push({
          id: item.id,
          label: typeof item.label === 'string' && item.label ? item.label : item.id,
          vendor: typeof item.vendor === 'string' ? item.vendor : '',
          base_url: item.base_url,
          auth: typeof item.auth === 'string' ? item.auth : 'bearer',
          model_list: normalizeModelList(item.model_list),
        })
      }
    }
    channelPresets.value = presets
  } catch {
    // 旧服务端没有该端点（404/503）或网络失败：空表，界面退回注册表厂商。
    channelPresets.value = []
  } finally {
    channelPresetsReady.value = true
  }
}

async function runLoadLibrary(): Promise<void> {
  libraryLoading.value = true
  libraryError.value = ''
  try {
    const data = await apiRequest<unknown>('GET', 'config/models')
    const raw = (data as { models?: unknown } | null)?.models
    const rows: LibraryModel[] = []
    if (Array.isArray(raw)) {
      for (const item of raw) {
        const model = normalizeLibraryModel(item)
        if (model) rows.push(model)
      }
    }
    library.value = rows
  } catch (error) {
    libraryError.value = errText(error)
  } finally {
    libraryLoading.value = false
    libraryInFlight = null
  }
}

export function loadLibrary(): Promise<void> {
  if (!libraryInFlight) libraryInFlight = runLoadLibrary()
  return libraryInFlight
}

async function runLoadRoles(): Promise<void> {
  rolesLoading.value = true
  rolesError.value = ''
  try {
    const data = await apiRequest<unknown>('GET', 'config/roles')
    const map: Record<string, string> = {}
    const raw = (data as { roles?: unknown } | null)?.roles
    if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
      for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
        if (typeof value === 'string') map[key] = value
      }
    }
    roles.value = map
    const availability = (data as { availability?: unknown } | null)?.availability
    roleAvailability.value = availability && typeof availability === 'object' && !Array.isArray(availability)
      ? { ...(availability as Record<string, unknown>) }
      : {}
  } catch (error) {
    rolesError.value = errText(error)
  } finally {
    rolesLoading.value = false
    rolesInFlight = null
  }
}

export function loadRoles(): Promise<void> {
  if (!rolesInFlight) rolesInFlight = runLoadRoles()
  return rolesInFlight
}

export async function saveRole(token: string, refValue: string): Promise<void> {
  await apiRequest('PUT', `config/roles/${encodeURIComponent(token)}`, { model: refValue })
  roles.value = { ...roles.value, [token]: refValue }
}

export async function saveLibraryModel(payload: LibrarySavePayload, ref?: string): Promise<void> {
  const body: Record<string, unknown> = { ...payload }
  if (ref) body.ref = ref
  await apiRequest('PUT', 'config/models', body)
  await loadLibrary()
}

/** 批量入库（拉取模型勾选后确认）：逐条 PUT，全部完成后统一重载一次。 */
export async function saveLibraryModels(payloads: LibrarySavePayload[]): Promise<void> {
  for (const payload of payloads) {
    await apiRequest('PUT', 'config/models', payload)
  }
  await loadLibrary()
}

export async function deleteLibraryModel(ref: string): Promise<void> {
  await apiRequest('DELETE', `config/models?ref=${encodeURIComponent(ref)}`)
  await loadLibrary()
}

/** 渠道启停（PUT /config/providers/{name} {enabled}）：成功后才重载；失败保留旧状态。 */
export async function saveProviderEnabled(name: string, enabled: boolean): Promise<void> {
  await apiRequest('PUT', `config/providers/${encodeURIComponent(name)}`, { enabled })
  await loadProviders()
}

/** 模型启停（PUT /config/models 整条 upsert，带齐标签/价格避免被覆盖；手工条目
 *  缺模态时回落到分类默认模态，避免服务端 400）：成功后才重载。 */
export async function saveModelEnabled(model: LibraryModel, enabled: boolean): Promise<void> {
  const defaults = defaultModalities(model.category)
  await apiRequest('PUT', 'config/models', {
    provider: model.provider,
    model: model.model,
    category: model.category,
    input_modalities: model.input_modalities.length ? model.input_modalities : defaults.input,
    output_modalities: model.output_modalities.length ? model.output_modalities : defaults.output,
    price: model.price,
    enabled,
  })
  await loadLibrary()
}

export async function fetchBalance(name: string): Promise<void> {
  if (balanceBusy.value) return
  balanceBusy.value = name
  try {
    const data = await apiRequest<BalanceInfo>(
      'GET',
      `config/providers/${encodeURIComponent(name)}/balance`,
    )
    balances.value = { ...balances.value, [name]: data }
  } catch (error) {
    balances.value = {
      ...balances.value,
      [name]: { available: false, note: errText(error) },
    }
  } finally {
    balanceBusy.value = ''
  }
}

export function providerOf(ref: string): string {
  return ref.split('/')[0] ?? ''
}

export function findLibraryModel(ref: string): LibraryModel | null {
  return library.value.find((model) => model.ref === ref) ?? null
}

export function libraryCountOf(provider: string): number {
  return library.value.filter((model) => model.provider === provider).length
}

/** 用途中文名（渠道详情标签、删除保护、下拉共用一份，避免各处漂移）。 */
export const ROLE_LABELS: Record<string, string> = {
  chat: '主对话',
  soul_refine: '灵魂提炼',
  soul_review: '灵魂复核',
  compress: '压缩',
  injection_guard: '守卫',
  task_runner: '任务执行',
  vision: '识图',
  embedding: 'embedding',
  rerank: '重排',
}

export function roleLabel(token: string): string {
  return ROLE_LABELS[token] ?? token
}

/** 绑定到该模型的用途 token（删除保护用；顺序按 ROLE_LABELS 声明序）。 */
export function rolesBoundTo(ref: string): string[] {
  if (!ref) return []
  const bound = Object.entries(roles.value)
    .filter(([, value]) => value === ref)
    .map(([token]) => token)
  const order = Object.keys(ROLE_LABELS)
  return bound.sort((a, b) => {
    const ai = order.indexOf(a)
    const bi = order.indexOf(b)
    return (ai < 0 ? order.length : ai) - (bi < 0 ? order.length : bi)
  })
}

/** 某个渠道下已入库的模型。 */
export function modelsOfProvider(provider: string): LibraryModel[] {
  return library.value.filter((model) => model.provider === provider)
}

/**
 * 对话类模型：输出含文本，且不是语音/向量/重排专用模型。
 * 顶栏切换只列这一类，避免把 embedding、TTS 之类绑到主对话。
 */
export function isChatCapable(model: LibraryModel): boolean {
  if (model.output_modalities && model.output_modalities.length) {
    if (!model.output_modalities.includes('文本')) return false
  }
  if (model.category === '语音' || model.category === '向量' || model.category === '重排') return false
  return true
}

/**
 * 渠道不可用原因（顶栏整组置灰与设置页展示共用）：渠道已停用 > 密钥未设 >
 * 运行期健康为 error/paused；空串 = 可用。
 */
export function channelUnavailableReason(row: ModelProviderRow | undefined): string {
  if (!row) return ''
  if (row.enabled === false) return '渠道已停用'
  if (!row.api_key_set) return '密钥未设'
  const status = row.health?.status
  if (status === 'error' || status === 'paused') return '渠道异常'
  return ''
}

function groupByProvider(models: LibraryModel[]): RoleCandidateGroup[] {
  const providerRows = new Map(providers.value.map((row) => [providerId(row), row]))
  const grouped = new Map<string, RoleCandidateGroup>()
  for (const model of models) {
    let group = grouped.get(model.provider)
    if (!group) {
      const row = providerRows.get(model.provider)
      group = {
        provider: model.provider,
        models: [],
        disabled: row ? row.enabled === false : false,
        disabledModels: [],
      }
      grouped.set(model.provider, group)
    }
    group.models.push(model.model)
    if (model.enabled === false) group.disabledModels!.push(model.model)
  }
  return [...grouped.values()]
}

/** 渠道模型按渠道分组（用途配置两级下拉的候选组，含启停信息）。 */
export const libraryGroups = computed(() => groupByProvider(library.value))

/** 重排用途专用候选：只含模型库里分类为「重排」的模型（后端同样只接受这一类）。 */
export const rerankLibraryGroups = computed(() =>
  groupByProvider(library.value.filter((model) => model.category === '重排')),
)

export function formatPrice(value: number | null | undefined): string {
  return value === null || value === undefined ? '—' : String(value)
}

export function priceUnit(price: ModelPrice): string {
  return price.currency === 'USD' ? '$/百万tok' : '元/百万tok'
}

export function priceSummary(price: ModelPrice): string {
  const suffix = price.off_peak ? ' · 含谷时价' : ''
  return `输入 ${formatPrice(price.input)} · 输出 ${formatPrice(price.output)} · 命中5m ${formatPrice(price.cache_hit_5m)} ${priceUnit(price)}${suffix}`
}

/** 列表里的价格摘要：套餐渠道不展示价格，明确写「套餐 · 不计费」。 */
export function modelPriceSummary(price: ModelPrice, billing: BillingMode): string {
  return billing === 'plan' ? '套餐 · 不计费' : priceSummary(price)
}
