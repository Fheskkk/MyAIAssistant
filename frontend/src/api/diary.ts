/**
 * api/diary ——内置日记知识库消费面（/diary 路由族）。
 *
 * 原文按日划分（YYYY-MM-DD），日期即身份、内容 sha256 即版本。读写经 apiRequest；
 * 导入走 multipart fetch（与知识资料上传同一 authHeaders/currentApiBase 口径）。
 * ai_status 由后端账本派生：absent/unread/read/pending_reread/failed；
 * read 表示灵魂演化已读过该版本。
 */
import {
  apiRequest,
  authHeaders,
  currentApiBase,
  joinUrl,
  noteUnauthorized,
} from './client'
import { connectionEpoch } from '../stores/connectionEpoch'

export type DiaryAiStatus = 'absent' | 'unread' | 'read' | 'pending_reread' | 'failed'

export const DIARY_FILENAME_RULE =
  '文件名必须是有效日期的 YYYY-MM-DD.md（也支持 .markdown/.txt），例如 2025-01-28.md；不支持月度合订、其他名称或路径'

const DAILY_FILENAME_RE = /^(\d{4})-(\d{2})-(\d{2})\.(?:md|markdown|txt)$/i

/** 校验导入文件名并返回日期；名称、扩展名或日历日期不合法时返回 null。 */
export function diaryDateFromFilename(filename: string): string | null {
  const match = DAILY_FILENAME_RE.exec(String(filename || ''))
  if (!match) return null
  const year = Number(match[1])
  const month = Number(match[2])
  const day = Number(match[3])
  if (year < 1 || month < 1 || month > 12 || day < 1) return null
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0)
  const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31]
  if (day > days[month - 1]) return null
  return `${match[1]}-${match[2]}-${match[3]}`
}

export interface DiaryEntry {
  date: string
  exists: boolean
  markdown: string
  version: string | null
  updated_at: string | null
  ai_status: DiaryAiStatus
}

export interface DiaryCalendarEntry {
  date: string
  version: string
  ai_status: DiaryAiStatus
  chars: number
}

export interface DiarySaveResult extends Omit<DiaryEntry, 'markdown'> {
  /** 保存接口通常只返回元数据；导入响应同样可能省略正文。 */
  markdown?: string
  /** false = 同日期同正文的重复导入（未重写原文/向量）。 */
  changed?: boolean
  index?: { status: string; error: string | null }
}

export function getDiary(day: string): Promise<DiaryEntry> {
  return apiRequest<DiaryEntry>('GET', `diary/${encodeURIComponent(day)}`)
}

export function saveDiary(day: string, markdown: string): Promise<DiarySaveResult> {
  return apiRequest<DiarySaveResult>('PUT', `diary/${encodeURIComponent(day)}`, { markdown })
}

export async function getCalendar(start: string, end: string): Promise<DiaryCalendarEntry[]> {
  const query = `?start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`
  const body = await apiRequest<{ entries?: DiaryCalendarEntry[] }>('GET', `diary/calendar${query}`)
  return Array.isArray(body?.entries) ? body.entries : []
}

export async function listDiary(): Promise<DiaryCalendarEntry[]> {
  const body = await apiRequest<{ entries?: DiaryCalendarEntry[] }>('GET', 'diary')
  return Array.isArray(body?.entries) ? body.entries : []
}

/** 导入失败：status=0 表示网络错误；5xx（含网关 502/503/504）可重试，4xx 不可重试。 */
export class DiaryImportError extends Error {
  readonly status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'DiaryImportError'
    this.status = status
  }
}

/** 服务短暂不可用或网络中断可重试；文件/日期不合法等 4xx 重试无意义。 */
export function isRetryableDiaryImportError(error: unknown): boolean {
  return error instanceof DiaryImportError && (error.status === 0 || error.status >= 500)
}

/** 导入单篇 Markdown（multipart）；返回后端结构化结果，失败抛错由调用方展示。 */
export async function importDiaryFile(file: File, date?: string): Promise<DiarySaveResult> {
  const epoch = connectionEpoch.value
  const form = new FormData()
  form.append('file', file, file.name)
  if (date) form.append('date', date)
  let response: Response
  try {
    response = await fetch(joinUrl(currentApiBase(), 'diary/import'), {
      method: 'POST',
      headers: authHeaders(),
      body: form,
    })
  } catch {
    if (epoch !== connectionEpoch.value) throw new Error('请求已取消（连接已切换）')
    throw new DiaryImportError('导入失败（网络错误）', 0)
  }
  if (epoch !== connectionEpoch.value) throw new Error('请求已取消（连接已切换）')
  noteUnauthorized(response)
  const body = (await response.json().catch(() => ({}))) as DiarySaveResult & { error?: string }
  if (!response.ok) {
    throw new DiaryImportError(
      body?.error || `导入失败（HTTP ${response.status}）`,
      response.status,
    )
  }
  return body
}
