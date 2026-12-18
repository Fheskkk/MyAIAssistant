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
  addListener(
    eventName: 'shareReceived',
    listener: (data: { files?: SharedFile[] }) => void,
  ): Promise<{ remove: () => Promise<void> | void }>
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

/** 冷启动：读取启动 Intent 里带进来的分享图片（读一次即清空原生待处理队列）。 */
export async function readSharedImages(): Promise<File[]> {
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
