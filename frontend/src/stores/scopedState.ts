/**
 * stores/scopedState ——按连接作用域（`profile_id:server_id`）隔离的草稿/临时状态。
 *
 * 切换连接档案后，旧档案的草稿与本地临时状态不得串入新档案。所有键
 * 由 api/base 的 `currentProfileScope()` 派生——scope 变化即自然读到另一组值；
 * 不复制、不迁移、不上传。server_id 尚未探测时尾段为空，探测完成后自动落到
 * 新作用域（旧临时态仍保留在旧键下，不污染新身份）。
 */
import { ref } from 'vue'
import { currentProfileScope } from '../api/base'

const SCOPE_PREFIX = 'assistant.scoped'

function storageKey(name: string): string {
  return `${SCOPE_PREFIX}.${currentProfileScope()}.${name}`
}

export function readScopedState(name: string, fallback = ''): string {
  try {
    const value = localStorage.getItem(storageKey(name))
    return typeof value === 'string' ? value : fallback
  } catch {
    return fallback
  }
}

export function writeScopedState(name: string, value: string): void {
  try {
    const key = storageKey(name)
    if (value) localStorage.setItem(key, value)
    else localStorage.removeItem(key)
  } catch {
    /* 存储不可用：本会话内存态仍由调用方持有 */
  }
}

export function removeScopedState(name: string): void {
  try {
    localStorage.removeItem(storageKey(name))
  } catch {
    /* 忽略 */
  }
}

/** 聊天输入草稿（模块级内存 + 按作用域持久化；切换档案时由 connection 重载）。 */
export const composerDraft = ref<string>('')

export function loadComposerDraft(): void {
  composerDraft.value = readScopedState('composerDraft')
}

export function setComposerDraft(value: string): void {
  composerDraft.value = typeof value === 'string' ? value : ''
  writeScopedState('composerDraft', composerDraft.value)
}

/** 切换档案/代次后重置内存临时态（读新作用域值——默认空）。 */
export function resetScopedTemporaryState(): void {
  loadComposerDraft()
}

/** 删除连接档案时清掉该档案名下全部草稿/临时态（不论 server_id 段）。 */
export function clearScopedStateForProfile(profileId: string): void {
  if (!profileId) return
  const prefix = `${SCOPE_PREFIX}.${profileId}:`
  try {
    const keys: string[] = []
    for (let index = 0; index < localStorage.length; index += 1) {
      const key = localStorage.key(index)
      if (key?.startsWith(prefix)) keys.push(key)
    }
    for (const key of keys) localStorage.removeItem(key)
  } catch {
    /* 存储不可用：没有可清理的持久化数据 */
  }
  if (currentProfileScope().startsWith(`${profileId}:`)) composerDraft.value = ''
}

/** 测试专用：清除全部作用域键（不触碰真实业务数据）。 */
export function clearAllScopedStateForTests(): void {
  try {
    const keys: string[] = []
    for (let index = 0; index < localStorage.length; index += 1) {
      const key = localStorage.key(index)
      if (key?.startsWith(`${SCOPE_PREFIX}.`)) keys.push(key)
    }
    for (const key of keys) localStorage.removeItem(key)
  } catch {
    /* 忽略 */
  }
  composerDraft.value = ''
}
