/**
 * api/client ——fetch 封装（非 2xx 抛 ApiError，驱动视图错误态）。
 *
 * - base 来源：createAssistantApp 的 DI 覆盖（测试缝）优先，否则当前连接档案
 *   的 `base_url`（桌面-only，无 env/同源回退）。
 * - 访问令牌来自连接档案的运行时缓存（安全存储水合）→ 统一附
 *   Authorization: Bearer；token 空 → 零该头。token 不进日志/错误文案。
 *   401 响应 → connectionState='auth-failed'（只置状态不清 token）+ 全局错误
 *   横幅提示令牌问题（不白屏不静默）。
 * - URL 一律显式绝对化后再 fetch（`base_url` 必须是 http(s)）；空 base 直接
 *   声明式失败，不隐式回落页面同源。
 * - 连接代次：请求开始捕获，响应落地前比对；切换档案后旧响应即使
 *   绕过 abort 迟到，也不交给调用方。
 * - WS URL 由同一 base 派生：http(s)→ws(s)。
 */
import { ensureConnectionProfiles, markConnectionAuthFailed } from '../stores/connection'
import { connectionEpoch } from '../stores/connectionEpoch'
import { AUTH_APP_ERROR, clearAuthAppError, reportAppError } from '../stores/app-error'
import { CLIENT_PLATFORM, CLIENT_VERSION } from '../clientMeta'
import { readStoredApiToken, resolveApiBase } from './base'

let apiBaseOverride: string | null = null

/** 应用工厂注入缝（测试/DI：opts.apiBase 覆盖当前档案；undefined = 回落档案）。 */
export function setApiBase(base: string | null | undefined): void {
  apiBaseOverride = typeof base === 'string' && base ? base : null
}

export function currentApiBase(): string {
  return apiBaseOverride ?? resolveApiBase()
}

const ABSOLUTE_URL_RE = /^https?:\/\//i

/** 连接档案 base（必须是 http(s) 绝对地址）与契约相对路径合并为可 fetch URL。
 *  空值/相对值/同源形态一律显式失败——桌面客户端不提供浏览器同源降级。 */
export function joinUrl(base: string, path: string): string {
  const normalized = typeof base === 'string' ? base.trim() : ''
  if (!normalized) {
    throw new Error('尚未配置连接档案：请先在设置中填写后端服务器地址')
  }
  if (!ABSOLUTE_URL_RE.test(normalized)) {
    throw new Error('后端服务器地址必须是 http:// 或 https:// 开头的绝对地址')
  }
  const rooted = normalized.endsWith('/') ? normalized : `${normalized}/`
  return new URL(path, rooted).href
}

/** WS 地址派生：http(s)→ws(s)，路径取 /stream/{sid} 形态。 */
export function toWsUrl(base: string, path: string): string {
  return joinUrl(base, path).replace(/^http/i, 'ws')
}

export class ApiError extends Error {
  readonly kind: 'http' | 'network'
  readonly status: number
  /** 结构化错误体（例如 soul capacity_exceeded 的 {file, before_chars, after_chars, capacity}）；多数错误没有此字段。 */
  readonly detail?: unknown
  /** 解析后的 JSON 错误应答体（仅当它是对象）。本项目后端的多数错误是扁平体
   *  {error, ...附加字段}，例如 invalid_name 的 field/reason、names_revision_conflict
   *  的 current_revision：附加字段只能从这里读；detail 仍只取应答里的 detail 键。 */
  readonly body?: Record<string, unknown>

  constructor(
    kind: 'http' | 'network',
    status: number,
    message: string,
    detail?: unknown,
    body?: Record<string, unknown>,
  ) {
    super(message)
    this.name = 'ApiError'
    this.kind = kind
    this.status = status
    this.detail = detail
    this.body = body
  }
}

async function readErrorBody(
  response: Response,
): Promise<{ text: string; detail: unknown; body?: Record<string, unknown> }> {
  try {
    const data = (await response.json()) as { detail?: unknown; error?: unknown; message?: unknown }
    const body = typeof data === 'object' && data !== null && !Array.isArray(data)
      ? (data as Record<string, unknown>)
      : undefined
    for (const key of ['detail', 'error', 'message'] as const) {
      const value = data?.[key]
      if (typeof value === 'string' && value) {
        return { text: describeApiErrorCode(value), detail: data?.detail, body }
      }
    }
    return { text: '', detail: data?.detail, body }
  } catch {
    return { text: '', detail: undefined }
  }
}

/** 后端常见错误码 → 用户能读懂的说明（含下一步动作）。
 *  错误体里的 code 不再原样抛给界面；未知码保留后端原文。 */
const ERROR_CODE_TEXT: Record<string, string> = {
  token_not_configured:
    '服务器还没有配置访问令牌，当前网络位置被拒绝——请让服务器管理员设置 ASSISTANT_API_TOKEN，或在服务器本机使用',
  unauthorized: '访问令牌无效或已被拒绝——请到「设置 · 连接」重新填写访问令牌',
  provider_admin_disabled:
    '模型渠道管理暂不可用（服务端未启用该管理组件）——请联系服务器管理员检查配置',
  speech_admin_disabled:
    '语音服务管理暂不可用（服务端未启用该管理组件）——请联系服务器管理员检查配置',
  sensitive_unavailable:
    '敏感内容服务暂不可用——请稍后重试；若持续出现，请联系服务器管理员检查服务配置',
  identity_unavailable: '服务器身份服务暂不可用——请稍后重试',
  mcp_disabled: 'MCP 服务暂不可用——请联系服务器管理员检查配置',
}

/** 错误码/错误文本 → 中文说明；未收录的文本原样返回（多为后端已写好的中文）。 */
export function describeApiErrorCode(text: string): string {
  const key = (text ?? '').trim()
  if (!key) return ''
  return ERROR_CODE_TEXT[key] ?? text
}

/**
 * 裸 fetch 统一请求头：extra 原样保留；token 非空追加 Authorization，
 * 并始终附客户端版本/平台（服务端可据此返回最低版本要求）。
 * token 空 → 不追加 Authorization；返回值恒含版本/平台两个头。
 */
export function authHeaders(
  extra?: Record<string, string>,
): Record<string, string> | undefined {
  const headers: Record<string, string> = { ...(extra ?? {}) }
  headers['X-Client-Version'] = CLIENT_VERSION
  headers['X-Client-Platform'] = CLIENT_PLATFORM
  const token = readStoredApiToken()
  if (token) headers.Authorization = `Bearer ${token}`
  return Object.keys(headers).length ? headers : undefined
}

/** 401 统一落点（apiRequest 与裸 fetch 共用）：置 auth-failed + 全局错误横幅。 */
export function noteUnauthorized(response: Response): boolean {
  if (response.status !== 401) return false
  markConnectionAuthFailed()
  reportAppError(AUTH_APP_ERROR)
  return true
}

/** 在途请求登记：切换连接档案时统一 abort，旧响应不再回填。 */
const inflightControllers = new Set<AbortController>()

/** 中止全部在途 apiRequest（幂等；不触碰用户自己传入的 signal）。 */
export function abortAllRequests(): void {
  for (const controller of inflightControllers) {
    try {
      controller.abort()
    } catch {
      /* 已中止/已结束——忽略 */
    }
  }
  inflightControllers.clear()
}

/** 在途 apiRequest 数量（测试/观测面）。 */
export function inflightRequestCount(): number {
  return inflightControllers.size
}

export interface ApiRequestOptions {
  /** 调用方取消信号（组件卸载/自定义竞态）；与档案切换的内部 abort 叠加。 */
  signal?: AbortSignal
}

export async function apiRequest<T>(
  method: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE',
  path: string,
  body?: unknown,
  options?: ApiRequestOptions,
): Promise<T> {
  // 确保档案/令牌已从安全存储水合（首次请求前完成水合）。
  await ensureConnectionProfiles()
  // 捕获连接代次；空 base 不隐式回落同源。
  const epoch = connectionEpoch.value
  let url: string
  try {
    url = joinUrl(currentApiBase(), path)
  } catch (error) {
    throw new ApiError(
      'network',
      0,
      error instanceof Error ? error.message : '尚未配置连接档案',
    )
  }
  // Bearer 携带（token 运行时读取——设置页保存后下次请求立即生效）；
  // token 空 → headers 保持原样（undefined 形态不动）。
  // FormData 由浏览器生成 multipart boundary，不能手动补 JSON Content-Type。
  const isFormData = typeof FormData !== 'undefined' && body instanceof FormData
  const headers = authHeaders(
    body !== undefined && !isFormData ? { 'Content-Type': 'application/json' } : undefined,
  )
  const controller = new AbortController()
  inflightControllers.add(controller)
  const externalSignal = options?.signal
  const forwardAbort = (): void => {
    try {
      controller.abort()
    } catch {
      /* 忽略 */
    }
  }
  if (externalSignal) {
    if (externalSignal.aborted) forwardAbort()
    else externalSignal.addEventListener('abort', forwardAbort, { once: true })
  }
  let response: Response
  try {
    response = await fetch(url, {
      method,
      headers,
      body: body === undefined ? undefined : (isFormData ? body as FormData : JSON.stringify(body)),
      signal: controller.signal,
    })
  } catch {
    if (controller.signal.aborted || epoch !== connectionEpoch.value) {
      throw new ApiError('network', 0, '请求已取消（连接已切换）')
    }
    throw new ApiError('network', 0, `无法连接服务（网络错误）——请确认后端可达：${url}`)
  } finally {
    inflightControllers.delete(controller)
    externalSignal?.removeEventListener('abort', forwardAbort)
  }
  // 即使 fetch 替身/宿主忽略 abort，迟到响应也不得回填新连接。
  if (epoch !== connectionEpoch.value) {
    throw new ApiError('network', 0, '请求已取消（连接已切换）')
  }
  noteUnauthorized(response)
  if (!response.ok) {
    const { text: detailText, detail, body: errorBody } = await readErrorBody(response)
    throw new ApiError(
      'http',
      response.status,
      `请求失败（HTTP ${response.status}）${detailText ? `：${detailText}` : ''}`,
      detail,
      errorBody,
    )
  }
  clearAuthAppError()
  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

/**：POST /session 只分配会话 id（后端零事件零入队）。
 *  无会话首发 = createSession → connectStream → 再 POST /chat|/audio（带 session_id），
 *  消除「入队先于 WS 握手」的首条帧丢失竞态。响应缺 session_id 视为失败。 */
export async function createSession(): Promise<string> {
  const data = await apiRequest<{ session_id?: unknown }>('POST', 'session')
  const sid = typeof data?.session_id === 'string' ? data.session_id : ''
  if (!sid) throw new ApiError('http', 201, '会话分配失败：响应缺 session_id')
  return sid
}

/** 后台任务公开视图（与后端 to_public_dict 对齐；无内部执行体名称）。 */
export interface BackgroundTaskDto {
  task_id: string
  session_id: string | null
  title: string
  state: 'queued' | 'running' | 'waiting_for_input' | 'succeeded' | 'failed' | 'cancelled'
  progress: string
  result_ref: string | null
  delivery_state: 'pending' | 'delivering' | 'delivered' | 'suppressed'
  error: string | null
  created_at: string
  updated_at: string
  started_at: string | null
  finished_at: string | null
}

/** GET /tasks：按会话过滤（缺省全部）。 */
export async function listTasks(sessionId?: string): Promise<BackgroundTaskDto[]> {
  const query = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ''
  const data = await apiRequest<{ tasks?: BackgroundTaskDto[] }>('GET', `tasks${query}`)
  return Array.isArray(data?.tasks) ? data.tasks : []
}

/** GET /tasks/{id}：单个任务真实状态。 */
export function getTask(taskId: string): Promise<BackgroundTaskDto> {
  return apiRequest<BackgroundTaskDto>('GET', `tasks/${encodeURIComponent(taskId)}`)
}

/** POST /tasks：任务接受事实提交后返回 202 与 task_id。 */
export function createTask(payload: {
  instruction: string
  title?: string
  session_id?: string | null
  idempotency_key?: string
  scope?: string
  output_format?: string
  acceptance?: string[]
  user_original?: string
}): Promise<{ task_id: string; session_id: string | null; state: string }> {
  return apiRequest('POST', 'tasks', payload)
}

/** POST /tasks/{id}/cancel：202 = 取消请求已被接受（真实终态以任务查询为准）。 */
export function cancelTask(taskId: string): Promise<{ task_id: string; state: string }> {
  return apiRequest('POST', `tasks/${encodeURIComponent(taskId)}/cancel`)
}
