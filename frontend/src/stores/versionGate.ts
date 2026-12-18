/**
 * 版本兼容闸门。
 *
 * 连接成功后调用 GET /version：服务端返回自身 version 与可选的最低客户端版本
 * （min_pc_version / min_android_version）。桌面端只比较 min_pc_version；
 * 字段缺失或无法解析时不阻断（老服务端不返回该字段属正常情况）。
 */
import { computed, ref } from 'vue'
import { apiRequest } from '../api/client'
import { CLIENT_VERSION } from '../clientMeta'

export const clientVersion = CLIENT_VERSION
export const serverVersion = ref('')
export const minimumPcVersion = ref('')
export const versionChecked = ref(false)
export const versionError = ref('')

function parseVersion(value: string): [number, number, number] | null {
  const matched = /^v?(\d+)\.(\d+)\.(\d+)/i.exec(value.trim())
  if (!matched) return null
  return [Number(matched[1]), Number(matched[2]), Number(matched[3])]
}

/** 客户端版本是否低于服务端要求；要求缺失/非法 = 不阻断。 */
export function isClientBelowMinimum(client: string, minimum: string): boolean {
  const required = parseVersion(minimum)
  if (!required) return false
  const current = parseVersion(client)
  if (!current) return true
  for (let index = 0; index < 3; index += 1) {
    if (current[index] !== required[index]) return current[index] < required[index]
  }
  return false
}

export const versionBlocked = computed(
  () => isClientBelowMinimum(CLIENT_VERSION, minimumPcVersion.value),
)

/** 连接成功后调用；失败只记录提示，不阻断（不能因版本端点缺席锁死客户端）。 */
export async function checkVersionCompatibility(): Promise<void> {
  versionError.value = ''
  try {
    const data = await apiRequest<{
      version?: unknown
      min_pc_version?: unknown
      min_android_version?: unknown
    }>('GET', 'version')
    serverVersion.value = typeof data?.version === 'string' ? data.version : ''
    minimumPcVersion.value =
      typeof data?.min_pc_version === 'string' ? data.min_pc_version.trim() : ''
  } catch (error) {
    serverVersion.value = ''
    minimumPcVersion.value = ''
    versionError.value = error instanceof Error ? error.message : String(error)
  } finally {
    versionChecked.value = true
  }
}

export function resetVersionGate(): void {
  serverVersion.value = ''
  minimumPcVersion.value = ''
  versionChecked.value = false
  versionError.value = ''
}
