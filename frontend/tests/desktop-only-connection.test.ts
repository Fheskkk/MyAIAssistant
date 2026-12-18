/**
 * 桌面-only 连接面。
 * 无档案时不回退到其他地址/令牌/同源；相对地址不在支持矩阵内。
 */
import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { joinUrl } from '../src/api/client'
import { readStoredApiToken, resolveApiBase } from '../src/api/base'
import {
  __resetConnectionProfilesForTests,
  addProfile,
  ensureConnectionProfiles,
  profiles,
} from '../src/stores/connection'
import { shouldRedirectCompanion } from '../src/router/companion-guard'

beforeEach(() => {
  localStorage.clear()
  __resetConnectionProfilesForTests()
})

afterEach(() => {
  __resetConnectionProfilesForTests()
  localStorage.clear()
})

describe('桌面-only 连接面', () => {
  it('无档案时 resolveApiBase 为空串，不回落构建期 env 或同源', () => {
    expect(resolveApiBase()).toBe('')
  })

  it('访问令牌不从 localStorage 读取（只来自安全存储的内存缓存）', () => {
    localStorage.setItem('assistant.apiToken', 'plain-token')

    expect(readStoredApiToken()).toBe('')
  })

  it('空 base 不被隐式解析为同源地址', () => {
    expect(() => joinUrl('', 'config')).toThrow()
  })

  it('新增档案拒绝相对/同源地址，只接受 http(s)', async () => {
    await ensureConnectionProfiles()

    await expect(addProfile({ name: '同源', baseUrl: '/' })).rejects.toThrow('服务器地址')
    await expect(addProfile({ name: '相对', baseUrl: './' })).rejects.toThrow('服务器地址')
    await expect(addProfile({ name: '空', baseUrl: '' })).rejects.toThrow('服务器地址')
    expect(profiles.value).toHaveLength(0)
  })

  it('主窗陪伴路由始终回对话页，overlay 形态放行', () => {
    expect(shouldRedirectCompanion({ name: 'companion' })).toBe(true)
    expect(shouldRedirectCompanion({ name: 'companion', query: { mode: 'overlay' } })).toBe(false)
  })
})
