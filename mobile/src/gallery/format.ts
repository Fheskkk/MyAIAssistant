/**
 * gallery/format ——图库界面的纯函数（校验、文案、错误码翻译、批量结果口径）。
 *
 * 放在这里而不是组件里，是为了让「全部失败 / 部分失败」这类会误导用户的分支
 * 能被单测直接锁住（`tests/gallery-format.test.ts`）。
 */
import type { BatchResult, GalleryItem, GalleryTagRef } from '../api/gallery'

/** 与服务端 `src/common/media.py` 同一句文案：音视频一律拦下，不静默入库。 */
export const UNSUPPORTED_MEDIA_TEXT = '暂不支持音视频，请先转成文字或图片'
export const IMAGE_ONLY_TEXT = '只支持图片（png / jpeg / webp / gif）'
export const MAX_IMAGE_BYTES = 10 * 1024 * 1024
export const MAX_IMAGE_TEXT = '图片超过 10MB 上限'

const IMAGE_EXTENSIONS = ['png', 'jpg', 'jpeg', 'webp', 'gif']
const MEDIA_EXTENSIONS = [
  'mp4', 'mov', 'm4v', 'mkv', 'avi', 'webm', '3gp',
  'mp3', 'wav', 'm4a', 'aac', 'ogg', 'flac', 'amr',
]

export interface FileLike {
  name?: string
  type?: string
  size?: number
}

function extensionOf(name: string): string {
  const index = name.lastIndexOf('.')
  return index >= 0 ? name.slice(index + 1).toLowerCase() : ''
}

/** 音视频判定：MIME 优先，扩展名兜底（系统选择器偶尔给空 MIME）。 */
export function isMediaFile(file: FileLike): boolean {
  const type = String(file.type || '').toLowerCase()
  if (type.startsWith('video/') || type.startsWith('audio/')) return true
  return MEDIA_EXTENSIONS.includes(extensionOf(String(file.name || '')))
}

export function isSupportedImage(file: FileLike): boolean {
  const type = String(file.type || '').toLowerCase()
  if (type.startsWith('image/')) return true
  return IMAGE_EXTENSIONS.includes(extensionOf(String(file.name || '')))
}

/** 入队前的便宜校验：返回空串 = 通过；否则是给用户看的原因。 */
export function validateImportFile(file: FileLike): string {
  if (isMediaFile(file)) return UNSUPPORTED_MEDIA_TEXT
  if (!isSupportedImage(file)) return IMAGE_ONLY_TEXT
  if (Number(file.size || 0) > MAX_IMAGE_BYTES) return MAX_IMAGE_TEXT
  return ''
}

/** 兼容服务端两种标签形状：`"海"` 与 `{tag_id, name}`。 */
export function tagNames(item: Pick<GalleryItem, 'tags'> | GalleryTagRef[]): string[] {
  const raw = Array.isArray(item) ? item : item?.tags
  if (!Array.isArray(raw)) return []
  const names: string[] = []
  for (const entry of raw) {
    const name = typeof entry === 'string' ? entry : String(entry?.name || '')
    const text = name.trim()
    if (text && !names.includes(text)) names.push(text)
  }
  return names
}

/** 条目标题：标题 → 文件名 → 备注首句 → doc_id 尾段。 */
export function itemLabel(item: GalleryItem): string {
  const title = String(item.title || '').trim()
  if (title) return title
  const filename = String(item.filename || '').trim()
  if (filename) return filename
  const note = String(item.note || '').trim()
  if (note) return note.length > 24 ? `${note.slice(0, 24)}…` : note
  return item.doc_id
}

export function formatBytes(bytes: number | null | undefined): string {
  const value = Number(bytes || 0)
  if (value <= 0) return '0 B'
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`
  return `${(value / 1024 / 1024 / 1024).toFixed(2)} GB`
}

export function formatDate(iso: string | null | undefined): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  const pad = (n: number): string => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} `
    + `${pad(date.getHours())}:${pad(date.getMinutes())}`
}

/** 最近删除剩余天数（向上取整，最少 0；无到期时刻返回 null）。 */
export function daysUntil(iso: string | null | undefined): number | null {
  if (!iso) return null
  const target = new Date(iso).getTime()
  if (Number.isNaN(target)) return null
  const diff = target - Date.now()
  return diff <= 0 ? 0 : Math.ceil(diff / 86400000)
}

const ERROR_TEXT: Record<string, string> = {
  item_not_found: '照片已不在（可能被其他设备删除或已过期清理）',
  invalid_album: '相册不存在，可能已被删除',
  invalid_tags: '标签不合法',
  invalid_name: '名称不能为空',
  invalid_query: '搜索关键词不能为空',
  invalid_filter: '筛选条件互相冲突，请清除筛选后重试',
  invalid_note: '备注太长（最多 2000 字）',
  library_type_mismatch: '这个库不收图片（不是图库）',
  library_not_found: '图库不存在',
  unsupported_media: UNSUPPORTED_MEDIA_TEXT,
  unsupported_media_type: '文件内容不是可识别的图片',
  file_too_large: MAX_IMAGE_TEXT,
  caption_empty: '画面描述为空或转写失败，请重试',
  vision_unavailable: '服务端未装配图片描述能力（vision），暂不能入库',
  album_exists: '相册名已存在',
  tag_exists: '标签名已存在',
  album_not_found: '相册不存在',
  tag_not_found: '标签不存在',
  asset_not_found: '原图已不在资产库',
  item_exists: '这张图已经在图库里了',
  confirm_required: '需要确认后才能执行',
  pg_failed: '服务端存储暂时不可用，请稍后再试',
}

/** 服务端错误码 → 用户能看懂的一句话；未知码原样展示（便于排查）。 */
export function describeErrorCode(code: string): string {
  const key = String(code || '').trim()
  if (!key) return '失败（服务端未给出原因）'
  return ERROR_TEXT[key] || key
}

export interface BatchOutcome {
  kind: 'ok' | 'partial' | 'failed'
  text: string
  failures: string[]
}

/**
 * 批量结果口径：
 * - 全部成功 → 一句成功；
 * - 部分成功 → 明确「成功 X、失败 Y」并逐条列出；
 * - 全部失败 → 不得显示为成功，单独一句话 + 逐条原因。
 */
export function formatBatchOutcome(
  result: BatchResult,
  nameOf: (docId: string) => string = (docId) => docId,
): BatchOutcome {
  const succeeded = Number(result.succeeded || 0)
  const failed = Array.isArray(result.failed) ? result.failed : []
  const failures = failed.map(
    (entry) => `${nameOf(entry.doc_id)}：${describeErrorCode(entry.error)}`)
  if (!failed.length && succeeded > 0) {
    return { kind: 'ok', text: `已处理 ${succeeded} 张`, failures }
  }
  if (succeeded > 0) {
    return {
      kind: 'partial',
      text: `批量完成：成功 ${succeeded} 张，失败 ${failed.length} 张`,
      failures,
    }
  }
  return {
    kind: 'failed',
    text: `这次没有一张处理成功（共 ${failed.length} 张）`,
    failures,
  }
}

/** 图库条目来源标签（只读展示）。 */
export function sourceLabel(source: string | null | undefined): string {
  switch (String(source || '')) {
    case 'album_import': return '相册导入'
    case 'chat_favorite': return '聊天收藏'
    case 'share': return '其他应用分享'
    case 'upload': return '上传'
    default: return String(source || '未知来源')
  }
}
