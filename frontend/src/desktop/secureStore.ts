/**
 * desktop/secureStore ——连接令牌的桌面安全存储缝。
 *
 * 生产（Tauri 壳）：经 `window.__TAURI__.core.invoke` 调用壳侧 keyring 命令
 * `save_connection_token` / `get_connection_token` / `delete_connection_token`；
 * 令牌永不进入 localStorage、URL、日志或错误文案。
 * vitest/jsdom：仅在明确测试环境（`import.meta.env.MODE === 'test'`）使用
 * localStorage 代际键，便于纯前端测试；普通浏览器/生产构建无回退——
 * `secure_storage_unavailable` 显式失败，绝不静默存明文。
 */

export type SecureStorageMode = 'tauri' | 'test' | 'unavailable'

export class SecureStorageError extends Error {
  readonly code: 'secure_storage_unavailable' | 'secure_storage_error' | 'invalid_profile_id'

  constructor(code: SecureStorageError['code'], message: string) {
    super(message)
    this.name = 'SecureStorageError'
    this.code = code
  }
}

const TEST_TOKEN_PREFIX = 'assistant.test.secureToken.'

interface TauriGlobal {
  core?: {
    invoke?: (command: string, args?: Record<string, unknown>) => Promise<unknown>
  }
}

function tauriInvoke(): ((command: string, args?: Record<string, unknown>) => Promise<unknown>) | null {
  if (typeof window === 'undefined') return null
  const bridge = (window as unknown as { __TAURI__?: TauriGlobal }).__TAURI__
  const invoke = bridge?.core?.invoke
  return typeof invoke === 'function' ? invoke : null
}

function isTestEnvironment(): boolean {
  try {
    return import.meta.env?.MODE === 'test'
  } catch {
    return false
  }
}

export function secureStorageMode(): SecureStorageMode {
  if (tauriInvoke()) return 'tauri'
  if (isTestEnvironment()) return 'test'
  return 'unavailable'
}

export function secureStorageAvailable(): boolean {
  return secureStorageMode() !== 'unavailable'
}

function validateProfileId(profileId: string): string {
  const id = typeof profileId === 'string' ? profileId.trim() : ''
  if (!id) {
    throw new SecureStorageError('invalid_profile_id', '连接档案 id 不能为空')
  }
  if (id.length > 128) {
    throw new SecureStorageError('invalid_profile_id', '连接档案 id 过长')
  }
  if (!/^[A-Za-z0-9._-]+$/.test(id)) {
    throw new SecureStorageError('invalid_profile_id', '连接档案 id 含非法字符')
  }
  return id
}

function invokeError(error: unknown): SecureStorageError {
  const message = error instanceof Error ? error.message : String(error ?? '')
  return new SecureStorageError(
    'secure_storage_error',
    `系统安全存储不可用：${message || '未知错误'}`,
  )
}

export async function saveConnectionToken(profileId: string, token: string): Promise<void> {
  const id = validateProfileId(profileId)
  const value = typeof token === 'string' ? token : ''
  if (!value) {
    throw new SecureStorageError('secure_storage_error', '令牌不能为空')
  }
  const invoke = tauriInvoke()
  if (invoke) {
    try {
      await invoke('save_connection_token', { profileId: id, token: value })
    } catch (error) {
      throw invokeError(error)
    }
    return
  }
  if (isTestEnvironment()) {
    try {
      localStorage.setItem(`${TEST_TOKEN_PREFIX}${id}`, value)
    } catch {
      throw new SecureStorageError('secure_storage_error', '测试存储不可用')
    }
    return
  }
  throw new SecureStorageError(
    'secure_storage_unavailable',
    '系统安全存储不可用：请在桌面客户端中保存访问令牌',
  )
}

export async function getConnectionToken(profileId: string): Promise<string | null> {
  const id = validateProfileId(profileId)
  const invoke = tauriInvoke()
  if (invoke) {
    try {
      const value = await invoke('get_connection_token', { profileId: id })
      return typeof value === 'string' && value ? value : null
    } catch (error) {
      throw invokeError(error)
    }
  }
  if (isTestEnvironment()) {
    try {
      const value = localStorage.getItem(`${TEST_TOKEN_PREFIX}${id}`)
      return value || null
    } catch {
      throw new SecureStorageError('secure_storage_error', '测试存储不可用')
    }
  }
  throw new SecureStorageError(
    'secure_storage_unavailable',
    '系统安全存储不可用：请在桌面客户端中读取访问令牌',
  )
}

export async function deleteConnectionToken(profileId: string): Promise<void> {
  const id = validateProfileId(profileId)
  const invoke = tauriInvoke()
  if (invoke) {
    try {
      await invoke('delete_connection_token', { profileId: id })
    } catch (error) {
      throw invokeError(error)
    }
    return
  }
  if (isTestEnvironment()) {
    try {
      localStorage.removeItem(`${TEST_TOKEN_PREFIX}${id}`)
    } catch {
      throw new SecureStorageError('secure_storage_error', '测试存储不可用')
    }
    return
  }
  throw new SecureStorageError(
    'secure_storage_unavailable',
    '系统安全存储不可用：请在桌面客户端中删除访问令牌',
  )
}

/** 测试专用：清空测试代际令牌（不触碰真实安全存储）。 */
export function clearTestSecureTokens(): void {
  if (!isTestEnvironment()) return
  try {
    const keys: string[] = []
    for (let index = 0; index < localStorage.length; index += 1) {
      const key = localStorage.key(index)
      if (key?.startsWith(TEST_TOKEN_PREFIX)) keys.push(key)
    }
    for (const key of keys) localStorage.removeItem(key)
  } catch {
    /* 存储不可用忽略 */
  }
}
