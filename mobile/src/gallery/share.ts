/**
 * gallery/share ——其他应用「分享图片到 MyAIAssistant」的桥。
 *
 * Android 侧：`GallerySharePlugin` 把 `ACTION_SEND` / `ACTION_SEND_MULTIPLE` 的
 * content:// 复制到应用缓存目录，只把路径交给 Web 层；这里再把路径读成 `File`，
 * 与相册/拍照共用同一条导入队列（不复制第二套业务逻辑）。
 *
 * Web/桌面 dev 下没有这个插件：所有方法静默返回空，界面不会因此报错。
 */
import { Capacitor, registerPlugin } from '@capacitor/core'

interface SharedFile {
  path?: string
  name?: string
  mimeType?: string
  size?: number
}

interface GallerySharePlugin {
  getPending(): Promise<{ files?: SharedFile[] }>
  /** 系统照片选择器多选（不申请相册权限）；用户取消 files 为空，超上限忽略数见 truncatedCount。 */
  pickImages(): Promise<{ files?: SharedFile[]; truncatedCount?: number }>
  addListener(
    eventName: 'shareReceived',
    listener: (data: { files?: SharedFile[] }) => void,
  ): Promise<{ remove: () => Promise<void> | void }>
}

export interface PickedImages {
  files: File[]
  /** 超出单次上限（100 张）被忽略的条数（只在回退文件选择器多选超限时非 0）。 */
  truncatedCount: number
}

const GalleryShare = registerPlugin<GallerySharePlugin>('GalleryShare')

export function shareInSupported(): boolean {
  return Capacitor.isNativePlatform() && Capacitor.getPlatform() === 'android'
}

async function toFile(entry: SharedFile): Promise<File | null> {
  const path = String(entry?.path || '')
  if (!path) return null
  const name = String(entry?.name || 'shared-image.jpg')
  try {
    const response = await fetch(Capacitor.convertFileSrc(path))
    if (!response.ok) return null
    const blob = await response.blob()
    const type = String(entry?.mimeType || blob.type || 'image/jpeg')
    return new File([blob], name, { type })
  } catch {
    return null
  }
}

async function toFiles(list: SharedFile[] | undefined): Promise<File[]> {
  const files: File[] = []
  for (const entry of list ?? []) {
    const file = await toFile(entry)
    if (file) files.push(file)
  }
  return files
}

/**
 * 调起安卓系统照片选择器（按「照片 / 相册」浏览多选，不申请相册权限）。
 * 返回 `null` 表示原生插件不可用或启动失败，调用方应回退 `<input type="file">`；
 * 返回对象表示选择完成（用户取消时 `files` 为 `[]`，此时不要再弹第二个选择器）。
 */
export async function pickImagesFromSystemPicker(): Promise<PickedImages | null> {
  if (!shareInSupported()) return null
  try {
    const result = await GalleryShare.pickImages()
    const files = await toFiles(result?.files)
    return { files, truncatedCount: Number(result?.truncatedCount || 0) }
  } catch {
    return null
  }
}

/** 冷启动：读取启动 Intent 里带进来的分享图片（读一次即清空原生待处理队列）。 */export async function readSharedImages(): Promise<File[]> {
  if (!shareInSupported()) return []
  try {
    const result = await GalleryShare.getPending()
    return await toFiles(result?.files)
  } catch {
    return []
  }
}

/** 热启动：应用已在后台时，其他应用再分享会走 onNewIntent → 事件。 */
export async function listenSharedImages(
  onFiles: (files: File[]) => void,
): Promise<() => Promise<void>> {
  if (!shareInSupported()) return async () => {}
  try {
    const handle = await GalleryShare.addListener('shareReceived', (data) => {
      void toFiles(data?.files).then((files) => {
        if (files.length) onFiles(files)
      })
    })
    return async () => {
      await handle.remove()
    }
  } catch {
    return async () => {}
  }
}
