/** 账本文件：Web 选择/下载 + 安卓缓存分享；复用统一后端鉴权。 */
import { Capacitor, registerPlugin } from '@capacitor/core'
import { Directory, Filesystem } from '@capacitor/filesystem'
import type { DownloadedAccountingFile } from '../api/accounting'

interface ShareFilePlugin {
  share(options: { fileName: string; mimeType: string; title?: string }): Promise<{ started?: boolean }>
}

const ShareFile = registerPlugin<ShareFilePlugin>('ShareFile')

function bytesToBase64(buffer: ArrayBuffer): string {
  const bytes = new Uint8Array(buffer)
  let binary = ''
  const chunk = 0x8000
  for (let index = 0; index < bytes.length; index += chunk) {
    binary += String.fromCharCode(...bytes.subarray(index, index + chunk))
  }
  return btoa(binary)
}

function browserDownload(file: DownloadedAccountingFile): void {
  const blob = new Blob([file.data], { type: file.contentType })
  const url = URL.createObjectURL(blob)
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = file.filename
  anchor.click()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

/** 写入缓存 share/ 并调起系统分享；浏览器 dev 回退普通下载。 */
export async function shareAccountingFile(
  file: DownloadedAccountingFile,
  title = '分享账本文件',
): Promise<'shared' | 'downloaded'> {
  if (!Capacitor.isNativePlatform()) {
    browserDownload(file)
    return 'downloaded'
  }
  const path = `share/${file.filename.replace(/[\\/]/g, '_')}`
  await Filesystem.writeFile({
    path,
    data: bytesToBase64(file.data),
    directory: Directory.Cache,
    recursive: true,
  })
  try {
    await ShareFile.share({
      fileName: file.filename.replace(/[\\/]/g, '_'),
      mimeType: file.contentType.split(';')[0] || 'application/octet-stream',
      title,
    })
    return 'shared'
  } catch {
    // 原生分享不可用时仍保留缓存文件，浏览器式下载在 WebView 中通常无效，
    // 因此把错误交给 UI，避免谎报“已导出/已分享”。
    throw new Error('无法打开系统分享面板，文件已写入应用缓存 share 目录')
  }
}
