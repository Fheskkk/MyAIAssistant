/**
 * api/notes ——「AI 的笔记」只读消费面（只有两个 GET）。
 *
 * - `GET notes/tree`：整棵目录树 + 全量统计（空文档区 = 200 空树，不是错误）；
 * - `GET notes/file?path=`：单文件元信息 + 全文。路径用 query 参数，客户端只
 *   `encodeURIComponent` 一次，服务端只解码一次。
 * 写面不存在：新建/编辑/删除/恢复/上传都没有客户端入口。
 */
import { ApiError, apiRequest } from './client'

export interface NotesTreeFile {
  type: 'file'
  name: string
  path: string
  size: number
  mtime: string
}

export interface NotesTreeDir {
  type: 'dir'
  name: string
  path: string
  children: NotesTreeNode[]
}

export type NotesTreeNode = NotesTreeDir | NotesTreeFile

export interface NotesTreeCounts {
  files: number
  dirs: number
  bytes: number
}

export interface NotesTree {
  root: string
  generated_at: string
  counts: NotesTreeCounts
  truncated: boolean
  children: NotesTreeNode[]
}

export interface NoteFile {
  path: string
  name: string
  size: number
  /** 北京时间 ISO 8601（+08:00）；客户端只格式化，不做时区换算。 */
  mtime: string
  sha256: string
  encoding: string
  content: string
  truncated: boolean
}

/** notes_* 稳定错误码 → 用户能读懂并知道下一步的说明。 */
const NOTES_ERROR_TEXT: Record<string, string> = {
  notes_unavailable: '笔记区暂时不可用——请稍后重试；若持续出现，请让服务器管理员检查笔记目录',
  notes_not_found: '这篇笔记已经不存在了——可能刚被删掉或改名，刷新目录即可',
  notes_invalid_path: '笔记路径不合法——请刷新目录后重新选择',
  notes_unsupported_type: '这里只支持 Markdown 文件（.md），这个条目无法预览',
  notes_too_large: '这篇笔记超过大小上限，暂时无法预览',
}

export function fetchNotesTree(): Promise<NotesTree> {
  return apiRequest<NotesTree>('GET', 'notes/tree')
}

/** 单篇正文；`path` 是相对笔记区的 POSIX 路径（无前导 /），只编码一次。 */
export function fetchNote(path: string): Promise<NoteFile> {
  return apiRequest<NoteFile>('GET', `notes/file?path=${encodeURIComponent(path)}`)
}

/** 错误 → 可展示文案：优先按 notes_* 码给动作提示，其次用后端中文说明。 */
export function notesErrorDetail(error: unknown): string {
  if (error instanceof ApiError) {
    const code = typeof error.body?.error === 'string' ? error.body.error : ''
    const mapped = NOTES_ERROR_TEXT[code]
    if (mapped) return mapped
    if (typeof error.detail === 'string' && error.detail.trim()) return error.detail
    return error.message
  }
  if (error instanceof Error) return error.message
  return String(error ?? '未知错误')
}
