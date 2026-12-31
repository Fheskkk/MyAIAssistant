/**
 * useImageUpload ——图片上传状态机 composable。
 *
 * 两条入口同汇一条上传流：图片钮（隐藏 file input 选择）与剪贴板粘贴（paste 事件
 * 含 image 项 → 接管；纯文本粘贴零干扰——不 preventDefault、零请求，回归基准）。
 * 粘贴板多图 v1 取首张。
 *
 * 状态：idle →（选图/粘贴）→ uploading →（200）→ idle ｜（非 2xx/网络失败/客户端
 * 拒收）→ error（错误条 + 重选/重贴即重试）。上传中禁重复（钮 disabled + 入口守卫）。
 *
 * 上传（audio 同形契约，手搓 multipart 字节体——useVoiceInput.buildMultipartBody
 * 复用，jsdom 环境面成因见 audio/blobCompat）：FormData `file`（原件字节 + 原 MIME）；
 * 单时间线不再提交 session_id、不再创建会话；200 → 响应体 server truth（content +
 * asset_id）交消费侧本地追加。上传失败前端零留存（不建 object URL、
 * 不入本地存储——字节只随请求发出）。
 *
 * 错误面：503 = vision 角色缺席 ∧ 对话模型无视觉（errorKind 'vision-absent'——消费侧
 * 渲染 /settings 链接）；400/413/415 = 原因直出 + 重试指引；客户端预检（非白名单类型 /
 * 超本地前置上限）零请求即错误条（后端上限可配置，413 应答文案为准）。
 */
import { ref } from 'vue'
import { authHeaders, currentApiBase, joinUrl, noteUnauthorized } from '../api/client'
import { registerProfileResetHandler } from '../stores/profileActivity'
import '../audio/blobCompat'
import { buildMultipartBody } from './useVoiceInput'

export type ImageUploadState = 'idle' | 'uploading' | 'error'
/** 错误条分型（消费侧按 vision-absent 渲染 /settings 链接） */
export type ImageErrorKind = 'none' | 'upload' | 'vision-absent'

export interface ImageUploadOptions {
  /** 200 响应体 server truth 本地追加（content 逐字；eventId 用于快照按 event_id 去重） */
  onAccepted: (content: string, assetId: string, eventId: string) => void | Promise<void>
}

/** 后端白名单同口径（_IMAGE_UPLOAD_EXTS：png/jpg/jpeg/webp/gif） */
const ACCEPTED_TYPES = ['image/png', 'image/jpeg', 'image/webp', 'image/gif'] as const
const EXT_BY_TYPE: Record<string, string> = {
  'image/png': 'png',
  'image/jpeg': 'jpg',
  'image/webp': 'webp',
  'image/gif': 'gif',
}
/** file input accept 属性值（图片钮选择面） */
export const IMAGE_ACCEPT = ACCEPTED_TYPES.join(',')
/** 上传上限：与服务端出厂默认 20 MiB 前置对齐（knowledge.image_max_bytes；服务端可配置，
 * 最终以 413 应答的文案为准） */
const MAX_IMAGE_BYTES = 20 * 1024 * 1024

/** multipart 文件名：剪贴板截图常无名/无后缀 → 按 MIME 补全；引号与换行剔除（头部安全） */
function uploadName(file: File): string {
  const raw = (file.name || '').replace(/["\r\n]/g, '').trim()
  const ext = EXT_BY_TYPE[file.type] ?? 'png'
  if (/\.(png|jpe?g|webp|gif)$/i.test(raw) && raw.lastIndexOf('.') > 0) return raw
  return `${raw || `image-${Date.now()}`}.${ext}`
}

/** 统一错误信封 `{error, detail}` 里给用户看的中文说明；只认 file_too_large（上限可配置，
 * 文案随数值变）；其他错误回落调用方默认文案。 */
async function serverErrorText(res: Response): Promise<string | null> {
  try {
    const data = (await res.json()) as { error?: unknown; detail?: unknown }
    if (data?.error === 'file_too_large' && typeof data.detail === 'string' && data.detail.trim()) {
      return `${data.detail}，请压缩后重试`
    }
  } catch {
    /* 非 JSON 错误体：用默认文案 */
  }
  return null
}

export function useImageUpload(opts: ImageUploadOptions) {
  const state = ref<ImageUploadState>('idle')
  const errorKind = ref<ImageErrorKind>('none')
  const errorText = ref('')
  let disposed = false
  let uploadSeq = 0
  let uploadAbort: AbortController | null = null

  /** 切换连接档案 → 作废在途图片上传（旧档案字节不写新档案会话）。 */
  function abortForProfileSwitch(): void {
    uploadSeq += 1
    uploadAbort?.abort()
    uploadAbort = null
    if (state.value === 'uploading') state.value = 'idle'
    errorKind.value = 'none'
    errorText.value = ''
  }

  const unregisterProfileReset = registerProfileResetHandler(abortForProfileSwitch)

  function fail(kind: ImageErrorKind, text: string): void {
    errorKind.value = kind
    errorText.value = text
    state.value = 'error'
  }

  /** 单图上传（入口守卫：上传中拒重复；客户端预检拒收零请求） */
  async function upload(file: File): Promise<void> {
    if (state.value === 'uploading') return
    if (!(ACCEPTED_TYPES as readonly string[]).includes(file.type)) {
      fail('upload', '图片格式不支持（仅 png/jpg/webp/gif），请重新选择图片')
      return
    }
    if (file.size > MAX_IMAGE_BYTES) {
      fail('upload', '图片超过上传上限 20MB，请压缩后重试')
      return
    }
    errorKind.value = 'none'
    errorText.value = ''
    state.value = 'uploading'
    const seq = ++uploadSeq
    const controller = new AbortController()
    uploadAbort = controller
    try {
      const bytes = new Uint8Array(await file.arrayBuffer())
      const { body, contentType } = buildMultipartBody(bytes, uploadName(file), file.type)
      const res = await fetch(joinUrl(currentApiBase(), 'images'), {
        method: 'POST',
        headers: authHeaders({ 'Content-Type': contentType }),
        body,
        signal: controller.signal,
      })
      if (disposed || seq !== uploadSeq || controller.signal.aborted) return
      noteUnauthorized(res)
      if (!res.ok) {
        if (res.status === 503) {
          fail(
            'vision-absent',
            '图片理解功能还没配置好：请到「设置 → 模型设置 → 用途配置」给「识图」选一个模型后重试',
          )
        } else {
          const text = await serverErrorText(res)
          fail('upload', text ?? '图片没有发送成功，请重新选择图片重试')
        }
        return
      }
      const data = (await res.json()) as { content?: unknown; asset_id?: unknown; event_id?: unknown }
      if (disposed || seq !== uploadSeq || controller.signal.aborted) return
      const assetId = typeof data?.asset_id === 'string' ? data.asset_id : ''
      const eventId = typeof data?.event_id === 'string' ? data.event_id : ''
      if (typeof data?.content === 'string' && assetId) await opts.onAccepted(data.content, assetId, eventId)
      state.value = 'idle'
    } catch {
      if (disposed || seq !== uploadSeq || controller.signal.aborted) return
      fail('upload', '图片没有发送成功，请检查网络后重试')
    } finally {
      if (uploadAbort === controller) uploadAbort = null
    }
  }

  /** 隐藏 file input change：取首个文件上传，并清空 value（同一文件可再选重试） */
  function onFileChange(event: Event): void {
    const input = event.target as HTMLInputElement | null
    const file = input?.files?.[0]
    if (file) void upload(file)
    if (input) {
      try {
        input.value = ''
      } catch {
        /* 只读 files 替身环境：清空失败无害 */
      }
    }
  }

  /** paste 接管判定：剪贴板含 image 项 → preventDefault + 首张上传；否则零动作 */
  function onPaste(event: ClipboardEvent): void {
    const items = Array.from(event.clipboardData?.items ?? [])
    const item = items.find((it) => it.kind === 'file' && it.type.startsWith('image/'))
    const file = item?.getAsFile()
    if (!file) return
    event.preventDefault()
    void upload(file)
  }

  function dispose(): void {
    disposed = true
    unregisterProfileReset()
    uploadAbort?.abort()
    uploadAbort = null
  }

  return { state, errorKind, errorText, upload, onFileChange, onPaste, dispose }
}
