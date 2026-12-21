/**
 * api/notes ——AI 笔记（AI 自己维护的 Markdown 文档）的只读接口层。
 *
 * 只有两条 GET，契约见 `.agent/docs/notes/design/ai-workspace.md` §5：
 * - `GET /notes/tree`：整棵目录树 + 全量统计（空文档区 = 200 空树，不是 404）；
 * - `GET /notes/file?path=`：单文件元信息 + 完整正文（≤ 256 KiB，不截断）。
 *
 * 路径只编码一次：`encodeURIComponent(相对路径)` 直接拼进 query，
 * 中文、空格、`（）`、斜杠都交给它；服务端只解码一次，不做 base64 或 ID 化。
 *
 * 没有任何写接口：客户端不新建、不编辑、不删除、不恢复、不上传（服务端也只有两个 GET）。
 *
 * 错误按服务端稳定码分类（`notes_*`），界面按分类分支，不解析中文文案：
 * notes_unavailable / notes_not_found / notes_invalid_path /
 * notes_unsupported_type / notes_too_large；另有 auth（401）与 network（不可达）。
 */
import { apiRequest } from './client'
import type { NoteTreeEntry, NoteTreeFile } from '../core/notesTree'

/** tree 响应的全量统计（与 truncated 无关的真实口径）。 */
export interface NotesCounts {
  files: number
  dirs: number
  bytes: number
}

export interface NotesTree {
  root: string
  generated_at: string | null
  counts: NotesCounts
  /** 条目数超上限的服务端防御位；正常配额下恒 false。 */
  truncated: boolean
  children: NoteTreeEntry[]
}

/** 单篇笔记（只读预览的数据面）。 */
export interface NotesNote {
  path: string
  name: string
  size: number | null
  mtime: string | null
  sha256: string
  encoding: string
  content: string
  /** 服务端截断位；P0 恒 false，仅作未来兼容。 */
  truncated: boolean
}

export type NotesFailure =
  | 'unavailable'
  | 'not_found'
  | 'invalid_path'
  | 'unsupported_type'
  | 'too_large'
  | 'auth'
  | 'network'
  | 'unknown'

export const NOTES_FAILURE_TEXT: Record<NotesFailure, string> = {
  unavailable: '笔记区暂时不可用，稍后重试。',
  not_found: '这篇笔记已经不存在了。',
  invalid_path: '笔记路径不合法，请刷新目录后再试。',
  unsupported_type: '只支持 Markdown 文件。',
  too_large: '这篇笔记超过大小上限，暂时打不开。',
  auth: '访问令牌无效或缺失，请到设置更新令牌。',
  network: '连不上服务器，请检查服务器地址与网络。',
  unknown: '读取笔记失败，请稍后重试。',
}

export class NotesApiError extends Error {
  readonly kind: NotesFailure
  readonly status: number
  readonly code: string
  /** 服务端 detail（一句中文）；缺失为空串。 */
  readonly detail: string

  constructor(kind: NotesFailure, status: number, code: string, detail: string) {
    super(detail || NOTES_FAILURE_TEXT[kind])
    this.name = 'NotesApiError'
    this.kind = kind
    this.status = status
    this.code = code
    this.detail = detail
  }
}

function numberField(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function textField(value: unknown): string | null {
  return typeof value === 'string' && value.trim() ? value.trim() : null
}

function field(error: unknown, key: string): unknown {
  if (!error || typeof error !== 'object') return undefined
  return (error as Record<string, unknown>)[key]
}

/** 任意请求错误 → 笔记面分类（也认 `ApiError` 的 status/code/kind 字段）。 */
export function notesFailure(error: unknown): NotesFailure {
  if (error instanceof NotesApiError) return error.kind
  if (field(error, 'kind') === 'auth' || field(error, 'status') === 401) return 'auth'
  if (field(error, 'kind') === 'network' || field(error, 'status') === 0) return 'network'
  const code = field(error, 'code')
  if (typeof code === 'string') {
    switch (code) {
      case 'notes_unavailable': return 'unavailable'
      case 'notes_not_found': return 'not_found'
      case 'notes_invalid_path': return 'invalid_path'
      case 'notes_unsupported_type': return 'unsupported_type'
      case 'notes_too_large': return 'too_large'
      /* 令牌/模型配置类 503 不是笔记区故障，保留原始提示 */
      case 'token_not_configured':
      case 'model_not_configured': return 'unknown'
      default: break
    }
  }
  switch (field(error, 'status')) {
    case 400: return 'invalid_path'
    case 401: return 'auth'
    case 404: return 'not_found'
    case 413: return 'too_large'
    case 415: return 'unsupported_type'
    case 503: return 'unavailable'
    default: return 'unknown'
  }
}

/**
 * 给用户看的错误说明：优先后端 detail（一句中文），其次分类默认文案，
 * 最后才退回原始 message；不留空文案。
 */
export function notesFailureDetail(error: unknown): string {
  if (error instanceof NotesApiError) {
    return error.detail || NOTES_FAILURE_TEXT[error.kind]
  }
  const detail = field(error, 'detail')
  if (typeof detail === 'string' && detail.trim()) return detail.trim()
  const kind = notesFailure(error)
  const message = field(error, 'message')
  const text = typeof message === 'string' ? message.trim() : ''
  // 网络错误与未知错误保留原始 message：前者含服务地址（最有用），后者是唯一线索。
  if (text && (kind === 'network' || kind === 'unknown')) return text
  return NOTES_FAILURE_TEXT[kind]
}

/** 统一包装：保留分类与原始 detail，界面按 kind 分支。 */
function asNotesError(error: unknown): NotesApiError {
  if (error instanceof NotesApiError) return error
  const status = numberField(field(error, 'status')) ?? 0
  const code = typeof field(error, 'code') === 'string' ? field(error, 'code') as string : ''
  return new NotesApiError(notesFailure(error), status, code, notesFailureDetail(error))
}

/** 相对 POSIX 路径归一：去前导 `/`、去 NUL；空 = 非法。 */
function relativePath(value: unknown): string {
  if (typeof value !== 'string') return ''
  return value.replace(/\u0000/g, '').replace(/^\/+/, '').trim()
}

function normalizeEntry(value: unknown, depth: number): NoteTreeEntry | null {
  if (!value || typeof value !== 'object' || depth > 12) return null
  const row = value as Record<string, unknown>
  const path = relativePath(row.path)
  if (!path) return null
  const name = textField(row.name) ?? path.split('/').pop() ?? path
  if (row.type === 'dir') {
    const children = Array.isArray(row.children)
      ? row.children
        .map((child) => normalizeEntry(child, depth + 1))
        .filter((child): child is NoteTreeEntry => child !== null)
      : []
    return { type: 'dir', name, path, children }
  }
  if (row.type === 'file') {
    const file: NoteTreeFile = {
      type: 'file',
      name,
      path,
      size: numberField(row.size),
      mtime: textField(row.mtime),
    }
    return file
  }
  return null
}

/** 整棵目录树；空文档区按 200 空树返回（空态是正常状态，不是错误）。 */
export async function fetchNotesTree(): Promise<NotesTree> {
  let raw: Record<string, unknown>
  try {
    raw = await apiRequest<Record<string, unknown>>('GET', 'notes/tree')
  } catch (error) {
    throw asNotesError(error)
  }
  const counts = raw?.counts && typeof raw.counts === 'object'
    ? raw.counts as Record<string, unknown>
    : {}
  const children = Array.isArray(raw?.children)
    ? raw.children
      .map((child) => normalizeEntry(child, 0))
      .filter((child): child is NoteTreeEntry => child !== null)
    : []
  return {
    root: textField(raw?.root) ?? 'notes',
    generated_at: textField(raw?.generated_at),
    counts: {
      files: numberField(counts.files) ?? 0,
      dirs: numberField(counts.dirs) ?? 0,
      bytes: numberField(counts.bytes) ?? 0,
    },
    truncated: raw?.truncated === true,
    children,
  }
}

/** 单篇笔记正文；path 为树里的相对路径（客户端只编码一次）。 */
export async function fetchNote(path: string): Promise<NotesNote> {
  const rel = relativePath(path)
  if (!rel) {
    throw new NotesApiError('invalid_path', 0, 'notes_invalid_path', NOTES_FAILURE_TEXT.invalid_path)
  }
  let raw: Record<string, unknown>
  try {
    raw = await apiRequest<Record<string, unknown>>(
      'GET',
      `notes/file?path=${encodeURIComponent(rel)}`,
    )
  } catch (error) {
    throw asNotesError(error)
  }
  if (typeof raw?.content !== 'string') {
    // 缺正文属于协议不符：宁可报错也不假装「这篇是空的」。
    throw new NotesApiError('unknown', 0, '', '服务端返回的笔记缺少正文')
  }
  return {
    path: relativePath(raw.path) || rel,
    name: textField(raw.name) ?? rel.split('/').pop() ?? rel,
    size: numberField(raw.size),
    mtime: textField(raw.mtime),
    sha256: typeof raw.sha256 === 'string' ? raw.sha256 : '',
    encoding: typeof raw.encoding === 'string' ? raw.encoding : 'utf-8',
    content: raw.content,
    truncated: raw.truncated === true,
  }
}
