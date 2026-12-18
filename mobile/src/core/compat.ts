/**
 * core/compat ——服务端版本兼容判定（GET /version 的纯解析与比较）。
 *
 * 契约：响应至少含 version；min_pc_version / min_android_version 可选。
 * 字段缺失或不是合法版本号 → 不阻断（老服务端照常可用）；
 * 只有解析出明确的 min_android_version 且高于本机版本时才要求升级。
 */
import { compareVersions } from './releases'

export interface ServerVersionInfo {
  version: string
  minPcVersion: string
  minAndroidVersion: string
}

export interface AndroidCompatibility {
  /** 服务端要求的最低安卓版本；空串 = 无要求。 */
  requiredVersion: string
  compatible: boolean
}

const VERSION_LIKE_RE = /^v?\d+(?:\.\d+)*$/i

function readVersion(value: unknown): string {
  if (typeof value !== 'string') return ''
  const text = value.trim()
  return VERSION_LIKE_RE.test(text) ? text : ''
}

export function parseServerVersion(data: unknown): ServerVersionInfo {
  const row = data && typeof data === 'object' ? (data as Record<string, unknown>) : {}
  return {
    version: readVersion(row.version),
    minPcVersion: readVersion(row.min_pc_version),
    minAndroidVersion: readVersion(row.min_android_version),
  }
}

export function androidCompatibility(
  info: ServerVersionInfo,
  currentVersion: string,
): AndroidCompatibility {
  const required = info.minAndroidVersion
  if (!required || !VERSION_LIKE_RE.test(currentVersion.trim())) {
    return { requiredVersion: required, compatible: true }
  }
  return {
    requiredVersion: required,
    compatible: compareVersions(currentVersion, required) >= 0,
  }
}
