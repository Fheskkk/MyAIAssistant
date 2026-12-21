/**
 * api/client ——移动端后端访问层（Bearer 鉴权 + 错误分级 + 超时护栏）。
 *
 * 错误分级（UI 提示分叉依据）：
 * - auth（401）：令牌无效/缺失 → 引导去设置更新令牌；
 * - server-config（503 token_not_configured）：服务端未配置 ASSISTANT_API_TOKEN；
 * - model-config（503 model_not_configured）：服务端缺模型配置 → 只读提示，不自动重试；
 * - http（其余非 2xx）：展示后端 detail 文本（缺失时退回 error 码）；
 * - network（0）：不可达/超时/未配置地址。
 * 令牌只进 Authorization 头（HTTP）与 WS 查询参数，不进任何日志/文案。
 */
import { settings } from '../stores/settings'

export type ApiErrorKind = 'network' | 'http' | 'auth' | 'server-config' | 'model-config'

export class ApiError extends Error {
  readonly kind: ApiErrorKind
  readonly status: number
  /** 服务端稳定错误码（`{error}`），缺失为空串；界面按码分支时用。 */
  readonly code: string
  /** 服务端人类可读说明（`{detail}`）；缺失时退回错误码，不留空文案。 */
  readonly detail: string

  constructor(
    kind: ApiErrorKind,
    status: number,
    message: string,
    code = '',
    detail = '',
  ) {
    super(message)
    this.name = 'ApiError'
    this.kind = kind
    this.status = status
    this.code = code
    this.detail = detail
  }
}

const REQUEST_TIMEOUT_MS = 20000
const UPLOAD_TIMEOUT_MS = 60000
const ABSOLUTE_URL_RE = /^https?:\/\//i
const CLIENT_PLATFORM = 'android'

/** 所有请求都带客户端版本与平台，服务端据此做最低版本兼容判定。 */
function clientHeaders(): Record<string, string> {
  return {
    'X-Client-Version': __APP_VERSION__,
    'X-Client-Platform': CLIENT_PLATFORM,
  }
}

export function joinUrl(base: string, path: string): string {
  const normalized = (base ?? '').trim()
  if (!normalized) throw new ApiError('network', 0, '尚未配置服务器地址')
  if (!ABSOLUTE_URL_RE.test(normalized)) {
    throw new ApiError('network', 0, '服务器地址必须以 http:// 或 https:// 开头')
  }
  const rooted = normalized.endsWith('/') ? normalized : `${normalized}/`
  return new URL(path, rooted).href
}

/** WS 地址派生：http(s)→ws(s)，附 ?token=（后端 WS 认证走查询参数）。 */
export function wsUrlFor(base: string, token: string, sessionId: string): string {
  const url = joinUrl(base, `stream/${encodeURIComponent(sessionId)}`).replace(/^http/i, 'ws')
  if (!token) return url
  const withToken = new URL(url)
  withToken.searchParams.set('token', token)
  return withToken.href
}

/**
 * 读错误体：服务端统一为 `{error: 稳定错误码, detail: 一句中文}`。
 * code 取 error（界面按码分支）；text 取 detail（展示给用户），
 * detail 缺失时退回 error，避免空提示。
 */
async function readErrorDetail(response: Response): Promise<{ code: string; text: string }> {
  try {
    const data = (await response.json()) as { error?: unknown; detail?: unknown }
    const code = typeof data?.error === 'string' ? data.error : ''
    const detail = typeof data?.detail === 'string' ? data.detail : ''
    return { code, text: detail || code }
  } catch {
    /* 非 JSON 错误体 */
  }
  return { code: '', text: '' }
}

/** 非 2xx 统一分级（401/503 token_not_configured/其余 http）。 */
async function assertOk(response: Response): Promise<void> {
  if (response.status === 401) {
    const detail = await readErrorDetail(response)
    throw new ApiError(
      'auth',
      401,
      '访问令牌无效或缺失（401），请在设置中更新令牌',
      detail.code,
      detail.text,
    )
  }
  if (!response.ok) {
    const detail = await readErrorDetail(response)
    if (response.status === 503 && detail.code === 'token_not_configured') {
      throw new ApiError(
        'server-config',
        503,
        '服务端未配置访问令牌（ASSISTANT_API_TOKEN），请先在服务端 .env 配置',
        detail.code,
        detail.text,
      )
    }
    if (response.status === 503 && detail.code === 'model_not_configured') {
      throw new ApiError(
        'model-config',
        503,
        '服务端还缺模型配置，请在电脑端配置后再发送',
        detail.code,
        detail.text,
      )
    }
    throw new ApiError(
      'http',
      response.status,
      `请求失败（HTTP ${response.status}）${detail.text ? `：${detail.text}` : ''}`,
      detail.code,
      detail.text,
    )
  }
}

export interface RequestOptions {
  base?: string
  token?: string
  timeoutMs?: number
}

export async function apiRequest<T>(
  method: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE',
  path: string,
  body?: unknown,
  options?: RequestOptions,
): Promise<T> {
  const base = options?.base ?? settings.serverBase
  const token = (options?.token ?? settings.apiToken).trim()
  const url = joinUrl(base, path)
  const headers: Record<string, string> = clientHeaders()
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  if (token) headers.Authorization = `Bearer ${token}`

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), options?.timeoutMs ?? REQUEST_TIMEOUT_MS)
  let response: Response
  try {
    response = await fetch(url, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
    })
  } catch {
    throw new ApiError('network', 0, `无法连接服务（网络错误/超时）——请确认后端可达：${base}`)
  } finally {
    clearTimeout(timer)
  }

  await assertOk(response)
  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

/**
 * multipart 上传：Content-Type 交给 fetch 自动带 boundary；超时与错误分级同 apiRequest。
 * 图库导入（`POST .../images`）与资料上传共用。
 */
export async function apiUpload<T>(path: string, form: FormData): Promise<T> {
  const base = settings.serverBase
  const token = settings.apiToken.trim()
  const url = joinUrl(base, path)
  const headers = clientHeaders()
  if (token) headers.Authorization = `Bearer ${token}`

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), UPLOAD_TIMEOUT_MS)
  let response: Response
  try {
    response = await fetch(url, {
      method: 'POST',
      headers,
      body: form,
      signal: controller.signal,
    })
  } catch {
    throw new ApiError(
      'network', 0, `上传失败：无法连接服务（网络错误/超时）——请确认后端可达：${base}`)
  } finally {
    clearTimeout(timer)
  }
  await assertOk(response)
  return (await response.json()) as T
}

// ── 具体端点（对齐后端契约：见 README API 说明）──

export interface ConfigProbe {
  roles?: { chat?: string }
  provider?: string
}

/** 探活/验令牌：GET /config（桌面端同款最轻探针）。 */
export function probeConfig(base: string, token: string): Promise<ConfigProbe> {
  return apiRequest<ConfigProbe>('GET', 'config', undefined, { base, token, timeoutMs: 8000 })
}

/** 服务端模型配置状态：GET /config/setup-status（只读，不含密钥）。
 *  ready=null 表示未知（旧服务端/无法判定）——调用方不得据此阻塞聊天。 */
export interface SetupStatusPayload {
  schema_version?: unknown
  ready?: unknown
  summary?: unknown
  required_missing?: unknown
  missing?: unknown
  items?: unknown
  config?: unknown
  checked_at?: unknown
}

/** 模型配置状态：缺项、是否阻塞聊天都由调用方按 required/optional 判定。 */
export function getSetupStatus(): Promise<SetupStatusPayload> {
  return apiRequest<SetupStatusPayload>('GET', 'config/setup-status', undefined, {
    timeoutMs: 8000,
  })
}

/** 服务端持久身份：GET /identity → {server_id}。 */
export function probeIdentity(base: string, token: string): Promise<{ server_id?: string }> {
  return apiRequest<{ server_id?: string }>('GET', 'identity', undefined, {
    base,
    token,
    timeoutMs: 8000,
  })
}

/** 服务端版本面：GET /version → {version, min_pc_version?, min_android_version?}。 */
export interface ServerVersionPayload {
  version?: unknown
  min_pc_version?: unknown
  min_android_version?: unknown
}

export function getServerVersion(base?: string, token?: string): Promise<ServerVersionPayload> {
  return apiRequest<ServerVersionPayload>('GET', 'version', undefined, {
    ...(base !== undefined ? { base } : {}),
    ...(token !== undefined ? { token } : {}),
    timeoutMs: 8000,
  })
}

/** 统一历史信封：GET /history?limit=&before=&session_id=（新→旧）。
 *  next_before 为唯一游标；oldest_ts/oldest_id 仅兼容旧服务端。 */
export interface GlobalHistoryPage {
  messages?: unknown
  has_more?: boolean
  next_before?: string | null
  oldest_ts?: string | null
  oldest_id?: string | null
  /** 作用域内 message 总数（UI2 增量字段；旧服务端缺席） */
  total?: number
  /** 本页之上是否还有更新的消息（锚点页/翻页为 true） */
  has_newer?: boolean
}

/** 跨会话全局时间线：对话窗唯一历史来源（分页游标 = 上页 next_before）。
 *  before 为空时保留 before_ts/before_id 旧参数（兼容窗口）。 */
export function getGlobalHistory(
  limit: number,
  beforeTs = '',
  beforeId = '',
  before = '',
): Promise<GlobalHistoryPage> {
  let path = `history?limit=${limit}`
  if (before) {
    path += `&before=${encodeURIComponent(before)}`
  } else if (beforeTs) {
    path += `&before_ts=${encodeURIComponent(beforeTs)}&before_id=${encodeURIComponent(beforeId)}`
  }
  return apiRequest<GlobalHistoryPage>('GET', path)
}

/** 跳转锚点页：以 event_id 为页最新端取 limit 条（锚点及其更旧）。 */
export function getHistoryAtAnchor(anchor: string, limit = 50): Promise<GlobalHistoryPage> {
  return apiRequest<GlobalHistoryPage>(
    'GET',
    `history?limit=${limit}&anchor=${encodeURIComponent(anchor)}`,
  )
}

/** 消息查找命中（服务端覆盖全部历史；event_id 即跳转锚点）。 */
export interface HistorySearchHit {
  event_id: string
  ts: string
  session_id?: string
  role?: string
  excerpt: string
  before?: Array<{ event_id?: string; role?: string; content?: string }>
  after?: Array<{ event_id?: string; role?: string; content?: string }>
}

/** 消息查找：GET /history/search（q 必填；无命中 = 空 items，不是 404）。 */
export async function searchHistory(
  q: string,
  limit = 30,
): Promise<{ items: HistorySearchHit[]; total: number }> {
  const data = await apiRequest<{ items?: HistorySearchHit[]; total?: number }>(
    'GET',
    `history/search?limit=${limit}&q=${encodeURIComponent(q)}`,
  )
  const items = Array.isArray(data?.items) ? data.items : []
  return { items, total: typeof data?.total === 'number' ? data.total : items.length }
}

/** 分配会话 id：POST /session（零事件零入队；首条消息前固定 sid）。 */
export async function createSession(): Promise<string> {
  const data = await apiRequest<{ session_id?: string }>('POST', 'session')
  const sid = typeof data?.session_id === 'string' ? data.session_id : ''
  if (!sid) throw new ApiError('http', 201, '会话分配失败：响应缺 session_id')
  return sid
}

/** 单会话快照：统一走 GET /history?session_id=+limit（不再调用 /history/{sid}）。
 *  返回升序消息（API 降序反转；event_id 为合并键）。上限取服务端允许的最大页。 */
const SESSION_HISTORY_LIMIT = 200

export async function getHistoryRaw(sessionId: string): Promise<unknown> {
  const page = await apiRequest<GlobalHistoryPage>(
    'GET',
    `history?limit=${SESSION_HISTORY_LIMIT}&session_id=${encodeURIComponent(sessionId)}`,
  )
  const messages = Array.isArray(page?.messages) ? page.messages : []
  return { messages: messages.slice().reverse() }
}

export interface ChatConfirmReceipt {
  /** 与 WS confirm_result 的 proposal_id 同源；缺失时不改卡片。 */
  proposal_id?: string
  /** executed/rejected/expired/failed/unknown；未知取值按「无回执」处理。 */
  status?: string
  message?: string
}

export interface ChatSubmitResult {
  session_id?: string
  status?: string
  turn_ref?: string
  duplicate?: boolean
  degraded?: boolean
  /** 仅 interactive_action 确认提交携带：WS 断线时的终态兜底（契约 §2.5）。 */
  confirm?: ChatConfirmReceipt
}

/** 发送消息：POST /chat（先落盘后 202；client_message_id 幂等键）。 */
export function postChat(payload: {
  session_id: string
  text: string
  client_message_id: string
}): Promise<ChatSubmitResult> {
  return apiRequest<ChatSubmitResult>('POST', 'chat', payload)
}

/**
 * 高危操作确认：POST /chat 携 interactive_action（与文字消息同一端点）。
 * value 采用服务端确认流可解析的结构化载荷：{proposal_id, accepted}；
 * action_id 缺省时由服务端生成（此时无法配对，会退回普通交互路径）。
 */
export function postInteractiveAction(
  sessionId: string,
  actionId: string,
  accepted: boolean,
): Promise<ChatSubmitResult> {
  const value = actionId ? { proposal_id: actionId, accepted } : { accepted }
  return apiRequest<ChatSubmitResult>('POST', 'chat', {
    session_id: sessionId,
    interactive_action: {
      ...(actionId ? { action_id: actionId } : {}),
      payload: { value },
    },
  })
}

/** 图片上传结果：POST /images（multipart，字段名 file）。 */
export interface ImageUploadResult {
  session_id?: string
  event_id?: string
  content?: string
  asset_id?: string
  transcribed?: boolean
  degraded?: boolean
}

/** 图片入站：POST /images（multipart → 转写 → 落账 user message）。 */
export async function uploadImage(sessionId: string, file: File): Promise<ImageUploadResult> {
  const base = settings.serverBase
  const token = settings.apiToken.trim()
  const url = joinUrl(base, 'images')
  const form = new FormData()
  if (sessionId) form.append('session_id', sessionId)
  const fallbackName = file.type === 'image/png' ? 'image.png' : 'image.jpg'
  form.append('file', file, file.name || fallbackName)

  const headers = clientHeaders()
  if (token) headers.Authorization = `Bearer ${token}`

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), UPLOAD_TIMEOUT_MS)
  let response: Response
  try {
    response = await fetch(url, {
      method: 'POST',
      headers,
      body: form,
      signal: controller.signal,
    })
  } catch {
    throw new ApiError('network', 0, '图片上传失败：无法连接服务（网络错误/超时）')
  } finally {
    clearTimeout(timer)
  }
  await assertOk(response)
  return (await response.json()) as ImageUploadResult
}

/** 停止当前轮：POST /chat/stop（终态以 WS run_state 为准）。 */
export function stopChat(sessionId: string, turnRef?: string): Promise<{ status?: string }> {
  return apiRequest<{ status?: string }>('POST', 'chat/stop', {
    session_id: sessionId,
    ...(turnRef ? { turn_ref: turnRef } : {}),
  })
}
