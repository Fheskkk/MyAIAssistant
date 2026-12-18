/**
 * update ——应用自更新（读取仓库更新清单并从 GitHub Releases 下载安装包）。
 *
 * 公开仓库无需令牌即可读取 main 分支的 updates/android-latest.json（正式发布后由发布流程
 * 写入）→ 取清单里的 APK 下载地址，下载到 Cache → 经原生 ApkInstaller 插件拉起系统安装器
 * （FileProvider）。可选填写 GitHub 只读令牌（Contents: Read）以提高 GitHub API 限额。
 *
 * 资产下载必须走原生 HTTP：GitHub 资产会 302 跳到
 * release-assets.githubusercontent.com，该域最终响应不带 CORS 头，
 * WebView 里 fetch 会直接抛 "Failed to fetch"。浏览器 dev 无安装能力。
 */
import { App } from '@capacitor/app'
import { Directory, Filesystem } from '@capacitor/filesystem'
import { Capacitor, CapacitorHttp, registerPlugin } from '@capacitor/core'
import { compareVersions, parseAndroidManifest } from './core/releases'
import type { ReleaseInfo } from './core/releases'

export { compareVersions } from './core/releases'
export type { ReleaseInfo } from './core/releases'

interface ApkInstallerPlugin {
  install(options: { fileName: string }): Promise<{ started?: boolean }>
}

const ApkInstaller = registerPlugin<ApkInstallerPlugin>('ApkInstaller')

const REPO = 'Fheskkk/MyAIAssistant'
const API_BASE = 'https://api.github.com'
const ANDROID_MANIFEST_PATH = 'updates/android-latest.json'
const APK_FILE_NAME = 'assistant-update.apk'

export type UpdateCheckResult =
  | { ok: true; release: ReleaseInfo; hasUpdate: boolean; currentVersion: string }
  | { ok: false; error: string }

export async function getAppVersion(): Promise<string> {
  try {
    const info = await App.getInfo()
    if (info?.version) return info.version
  } catch {
    /* 浏览器 dev：回落构建注入版本 */
  }
  return __APP_VERSION__
}

function githubHeaders(token: string): Record<string, string> {
  const headers: Record<string, string> = {
    Accept: 'application/vnd.github+json',
    'X-GitHub-Api-Version': '2022-11-28',
  }
  if (token.trim()) headers.Authorization = `Bearer ${token.trim()}`
  return headers
}

export async function checkLatestRelease(githubToken: string): Promise<UpdateCheckResult> {
  const currentVersion = await getAppVersion()
  let response: Response
  try {
    response = await fetch(
      `${API_BASE}/repos/${REPO}/contents/${ANDROID_MANIFEST_PATH}?ref=main`,
      {
        headers: {
          ...githubHeaders(githubToken),
          Accept: 'application/vnd.github.raw+json',
        },
      },
    )
  } catch {
    return { ok: false, error: '无法连接 GitHub（网络错误）' }
  }
  if (response.status === 404) {
    return { ok: false, error: '未找到更新清单（尚未正式发布）' }
  }
  if (response.status === 401 || response.status === 403) {
    return { ok: false, error: `GitHub 请求被拒绝（HTTP ${response.status}，请检查令牌或稍后重试）` }
  }
  if (!response.ok) {
    return { ok: false, error: `GitHub API 请求失败（HTTP ${response.status}）` }
  }
  let data: unknown
  try {
    data = await response.json()
  } catch {
    return { ok: false, error: '更新清单格式错误' }
  }
  const release = parseAndroidManifest(data)
  if (!release) return { ok: false, error: '更新清单格式错误' }
  return {
    ok: true,
    release,
    hasUpdate: compareVersions(release.version, currentVersion) > 0,
    currentVersion,
  }
}

/**
 * 原生 HTTP 下载 APK。GitHub 资产经 api.github.com 302 跳到签名 CDN，
 * 浏览器 fetch 会因 CDN 响应缺少 CORS 头失败；CapacitorHttp 在原生层请求并
 * 自动跟随跳转。Android 侧 arraybuffer 以 Base64.DEFAULT 返回，含换行需清理。
 */
async function downloadApkBase64(url: string, githubToken: string): Promise<string> {
  let response: Awaited<ReturnType<typeof CapacitorHttp.request>>
  try {
    response = await CapacitorHttp.request({
      url,
      method: 'GET',
      headers: {
        ...githubHeaders(githubToken),
        Accept: 'application/octet-stream',
      },
      responseType: 'arraybuffer',
      connectTimeout: 15_000,
      readTimeout: 120_000,
    })
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error)
    throw new Error(`下载失败：${detail}`)
  }
  if (response.status < 200 || response.status >= 300) {
    throw new Error(`下载失败（HTTP ${response.status}）`)
  }
  const data = typeof response.data === 'string' ? response.data.replace(/\s+/g, '') : ''
  if (!data) throw new Error('下载失败（安装包数据为空）')
  return data
}

/** 下载 APK（可选携带令牌）→ Cache → 拉起系统安装器。 */
export async function downloadAndInstall(
  release: ReleaseInfo,
  githubToken: string,
): Promise<void> {
  if (!release.apkUrl) throw new Error('更新清单没有 APK 下载地址')
  if (!Capacitor.isNativePlatform()) {
    throw new Error('浏览器调试环境不支持安装，请在安卓 APP 内使用')
  }
  const base64 = await downloadApkBase64(release.apkUrl, githubToken)
  await Filesystem.writeFile({
    path: APK_FILE_NAME,
    data: base64,
    directory: Directory.Cache,
    recursive: true,
  })
  await ApkInstaller.install({ fileName: APK_FILE_NAME })
}
