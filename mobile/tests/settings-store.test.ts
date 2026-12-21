import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  store: new Map<string, string>(),
  removed: [] as string[],
}))

vi.mock('@capacitor/preferences', () => ({
  Preferences: {
    get: vi.fn(async ({ key }: { key: string }) => ({
      value: mocks.store.get(key) ?? null,
    })),
    set: vi.fn(async ({ key, value }: { key: string; value: string }) => {
      mocks.store.set(key, value)
    }),
    remove: vi.fn(async ({ key }: { key: string }) => {
      mocks.removed.push(key)
      mocks.store.delete(key)
    }),
  },
}))

beforeEach(() => {
  vi.resetModules()
  mocks.store.clear()
  mocks.removed.length = 0
})

describe('安卓设置清理旧会话持久化键', () => {
  it('loadSettings 删除遗留的全局与当前分区 lastSessionId 键', async () => {
    const { serverPartitionId } = await import('../src/core/outbox')
    const base = 'http://assistant.test:8800'
    const token = 'token-a'
    const partition = serverPartitionId(base, token)
    const legacyGlobal = 'mobile.lastSessionId'
    const legacyPartition = `${legacyGlobal}.${partition}`
    mocks.store.set('mobile.serverBase', base)
    mocks.store.set('mobile.apiToken', token)
    mocks.store.set(legacyGlobal, 'ses_old')
    mocks.store.set(legacyPartition, 'ses_old')
    const { loadSettings, settings } = await import('../src/stores/settings')

    await loadSettings()

    expect(settings.serverBase).toBe(base)
    expect(settings.apiToken).toBe(token)
    expect(mocks.removed).toEqual(expect.arrayContaining([legacyGlobal, legacyPartition]))
    expect(mocks.store.has(legacyGlobal)).toBe(false)
    expect(mocks.store.has(legacyPartition)).toBe(false)
  })

  it('updateSettings 切换连接时删除新分区的遗留 lastSessionId 键', async () => {
    const { serverPartitionId } = await import('../src/core/outbox')
    const { updateSettings } = await import('../src/stores/settings')
    const base = 'http://new-server.test:8800'
    const token = 'token-new'
    const partition = serverPartitionId(base, token)
    const legacyGlobal = 'mobile.lastSessionId'
    const legacyPartition = `${legacyGlobal}.${partition}`
    mocks.store.set(legacyGlobal, 'ses_old')
    mocks.store.set(legacyPartition, 'ses_old')

    await updateSettings({ serverBase: base, apiToken: token })

    expect(mocks.removed).toEqual(expect.arrayContaining([legacyGlobal, legacyPartition]))
    expect(mocks.store.has(legacyGlobal)).toBe(false)
    expect(mocks.store.has(legacyPartition)).toBe(false)
  })
})
