/**
 * api/base ——API base 与连接档案存储（桌面-only 解析）。
 *
 * - 解析顺序：当前连接档案 base_url → 空串（未配置）。不回落其他地址、
 *   构建期 env 或页面同源；普通浏览器调试 URL 不属于支持矩阵。
 * - 档案元数据（id/name/base_url/server_id/credential_ref/last_used）存
 *   localStorage；访问令牌只存系统安全存储，本模块只持有运行时内存缓存。
 */
export const LS_CONNECTION_PROFILES = 'assistant.connectionProfiles'
export const LS_ACTIVE_PROFILE = 'assistant.activeProfileId'
/** 跨窗口连接变更广播键（主窗切换后 overlay 窗口同步取消旧活动）。 */
export const LS_CONNECTION_REVISION = 'assistant.connectionRevision'

/** 连接档案元数据（token 不在其中——安全存储按 id 索引）。 */
export interface ConnectionProfileMeta {
  id: string
  name: string
  base_url: string
  server_id: string
  last_used: string
  /** 凭证引用标识（非凭证本身）：指向操作系统安全存储中的条目。 */
  credential_ref: string
}

/** 桌面安全存储条目引用（keyring service + 档案 id；不含令牌）。 */
export function credentialRefFor(profileId: string): string {
  return `keyring://my-ai-assistant.connection/${profileId}`
}

function readKey(key: string): string {
  try {
    const raw = localStorage.getItem(key)
    return typeof raw === 'string' ? raw : ''
  } catch {
    return ''
  }
}

function writeKey(key: string, value: string): void {
  try {
    if (value) localStorage.setItem(key, value)
    else localStorage.removeItem(key)
  } catch {
    /* 存储不可用：调用面降级 */
  }
}

// 令牌运行时缓存：'' = 已知为空；null = 尚未从安全存储水合。
let runtimeApiToken: string | null = null

/** 安全存储水合/切换档案后写入（仅内存，永不落 localStorage）。 */
export function setRuntimeApiToken(token: string): void {
  runtimeApiToken = typeof token === 'string' ? token : ''
}

export function clearRuntimeApiToken(): void {
  runtimeApiToken = null
}

/** 运行时读访问令牌：只来自安全存储水合的运行时缓存。
 *  token 仅经此进入请求头/WS 查询参数，不进日志、不进错误文案。 */
export function readStoredApiToken(): string {
  return runtimeApiToken ?? ''
}

/** 档案元数据读取（畸形/缺席 = []；非法条目跳过）。 */
export function readStoredProfiles(): ConnectionProfileMeta[] {
  const raw = readKey(LS_CONNECTION_PROFILES)
  if (!raw) return []
  try {
    const parsed: unknown = JSON.parse(raw)
    if (!Array.isArray(parsed)) return []
    const out: ConnectionProfileMeta[] = []
    for (const row of parsed) {
      if (!row || typeof row !== 'object') continue
      const item = row as Record<string, unknown>
      const id = typeof item.id === 'string' ? item.id.trim() : ''
      if (!id) continue
      out.push({
        id,
        name: typeof item.name === 'string' && item.name ? item.name : '连接',
        base_url: normalizeBase(typeof item.base_url === 'string' ? item.base_url : ''),
        server_id: typeof item.server_id === 'string' ? item.server_id : '',
        last_used: typeof item.last_used === 'string' ? item.last_used : '',
        credential_ref: typeof item.credential_ref === 'string' && item.credential_ref
          ? item.credential_ref
          : credentialRefFor(id),
      })
    }
    return out
  } catch {
    return []
  }
}

export function readActiveProfileId(): string {
  return readKey(LS_ACTIVE_PROFILE)
}

export function readActiveProfile(): ConnectionProfileMeta | null {
  const id = readActiveProfileId()
  if (!id) return null
  return readStoredProfiles().find((profile) => profile.id === id) ?? null
}

/** 当前档案作用域键：`profile_id:server_id`（server_id 未探测 = 空尾段）。
 *  草稿/临时状态按此隔离；切换档案即换键，旧状态自然不可见。 */
export function currentProfileScope(): string {
  const profile = readActiveProfile()
  if (!profile) return ':'
  return `${profile.id}:${profile.server_id}`
}

/** strip 尾部斜杠归一（'http://h:1/' → 'http://h:1'；裸 '/' 与 './' 保留）。 */
export function normalizeBase(value: string): string {
  let text = (typeof value === 'string' ? value : '').trim()
  while (text.length > 1 && text.endsWith('/')) text = text.slice(0, -1)
  return text
}

/** 当前档案的 base_url；未配置 = 空串（调用方必须显式失败，不回落同源）。 */
export function resolveApiBase(): string {
  const active = readActiveProfile()
  return active ? normalizeBase(active.base_url) : ''
}

/** 测试/档案层写面（stores/connection 使用；不暴露给视图层）。 */
export function writeStoredProfiles(profiles: ConnectionProfileMeta[]): void {
  writeKey(LS_CONNECTION_PROFILES, JSON.stringify(profiles))
}

export function writeActiveProfileId(id: string): void {
  writeKey(LS_ACTIVE_PROFILE, id)
}

/** 写跨窗口连接变更广播（storage 事件只触达其他窗口）。 */
export function writeConnectionRevision(): void {
  writeKey(
    LS_CONNECTION_REVISION,
    `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`,
  )
}
