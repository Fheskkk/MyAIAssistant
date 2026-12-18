export interface ReleaseInfo {
  tag: string
  version: string
  notes: string
  publishedAt: string
  apkName: string
  apkUrl: string
  apkSize: number
}

export interface AndroidUpdateManifest {
  tag?: string
  version?: string
  version_code?: number
  notes?: string
  pub_date?: string
  apk_name?: string
  apk_url?: string
  apk_size?: number
}

const SEMVER_RE = /^\d+\.\d+\.\d+$/

/** 按三段式 X.Y.Z 比较版本号；遵循 SemVer 规则，忽略 `+dev...` 构建标识。 */
export function compareVersions(a: string, b: string): number {
  const parse = (value: string): number[] => value
    .trim()
    .replace(/^(?:pc-|android-|server-)?v/i, '')
    .split('+')[0]
    .split('.')
    .map((segment) => (/^\d+$/.test(segment) ? Number(segment) : Number.NaN))
    .filter((n) => !Number.isNaN(n))
  const left = parse(a)
  const right = parse(b)
  const length = Math.max(left.length, right.length)
  for (let index = 0; index < length; index += 1) {
    const l = left[index] ?? 0
    const r = right[index] ?? 0
    if (l !== r) return l > r ? 1 : -1
  }
  return 0
}

/** 解析仓库中的安卓更新清单（updates/android-latest.json）。 */
export function parseAndroidManifest(manifest: unknown): ReleaseInfo | null {
  if (!manifest || typeof manifest !== 'object') return null
  const data = manifest as AndroidUpdateManifest
  const version = typeof data.version === 'string' ? data.version.trim() : ''
  const apkName = typeof data.apk_name === 'string' ? data.apk_name.trim() : ''
  const apkUrl = typeof data.apk_url === 'string' ? data.apk_url.trim() : ''
  if (!SEMVER_RE.test(version) || !apkName.toLowerCase().endsWith('.apk') || !apkUrl) {
    return null
  }
  const tag = typeof data.tag === 'string' && data.tag.trim() ? data.tag.trim() : `android-v${version}`
  return {
    tag,
    version,
    notes: typeof data.notes === 'string' ? data.notes : '',
    publishedAt: typeof data.pub_date === 'string' ? data.pub_date : '',
    apkName,
    apkUrl,
    apkSize: typeof data.apk_size === 'number' && Number.isFinite(data.apk_size) ? data.apk_size : 0,
  }
}
