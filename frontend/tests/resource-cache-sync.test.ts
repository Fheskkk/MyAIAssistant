import { beforeEach, describe, expect, it, vi } from 'vitest'

const epoch = { value: 0 }
const apiState = { base: 'https://backend.test' }
vi.mock('../src/stores/connectionEpoch', () => ({
  currentConnectionEpoch: () => epoch.value,
}))
vi.mock('../src/api/client', () => ({
  currentApiBase: () => apiState.base,
  joinUrl: (base: string, path: string) => `${base}/${path}`,
  authHeaders: () => ({ Authorization: 'Bearer test-token' }),
}))

import {
  resetResourceCacheForTests,
  syncResourceCache,
  cachedResourceUrl,
  clearResourceCache,
  resourceCacheStatus,
  subscribeResourceCache,
} from '../src/companion/resourceCache'

const sha = 'a'.repeat(64)

function installTauri(overrides: Record<string, unknown> = {}) {
  const invoke = vi.fn(async (command: string, args: Record<string, unknown>) => {
    if (command === 'resource_cache_stat') {
      return {
        path: args.path, sha256: args.sha256, size: args.size,
        local_path: `/cache/${args.profileId}/${args.path}`, cached: true,
      }
    }
    if (command === 'resource_cache_ensure') {
      return {
        path: args.resource.path, sha256: args.resource.sha256, size: args.resource.size,
        local_path: `/cache/${args.profileId}/${args.resource.path}`, cached: false,
      }
    }
    return null
  })
  const convertFileSrc = vi.fn((path: string) => `asset://${path}`)
  ;(window as unknown as { __TAURI__: unknown }).__TAURI__ = {
    core: { invoke, convertFileSrc, ...overrides },
  }
  return { invoke, convertFileSrc }
}

function manifest(serverId = 'server-a') {
  return {
    server_id: serverId,
    version: 1,
    resources: [
      { path: 'core.js', size: 10, sha256: sha, kind: 'core' },
      { path: 'hiyori/model.json', size: 20, sha256: sha, avatar_id: 'hiyori', kind: 'model' },
      { path: 'sample-avatar/model.json', size: 30, sha256: sha, avatar_id: 'sample-avatar', kind: 'model' },
    ],
  }
}

describe('resource cache sync', () => {
  beforeEach(() => {
    resetResourceCacheForTests()
    localStorage.clear()
    epoch.value = 0
    apiState.base = 'https://backend.test'
    vi.restoreAllMocks()
    global.fetch = vi.fn(async () => new Response(JSON.stringify(manifest()), { status: 200 })) as unknown as typeof fetch
  })

  it('rejects manifest for a different server identity', async () => {
    installTauri()
    global.fetch = vi.fn(async () => new Response(JSON.stringify(manifest('server-b')), { status: 200 })) as unknown as typeof fetch
    await expect(syncResourceCache({ profileId: 'profile-a', serverId: 'server-a' })).resolves.toBeNull()
  })

  it('does not publish results after connection epoch changes', async () => {
    const { invoke } = installTauri()
    epoch.value = 0
    const pending = syncResourceCache({ profileId: 'profile-a', serverId: 'server-a', epoch: 0 })
    epoch.value = 1
    await expect(pending).resolves.toBeNull()
    expect(invoke).not.toHaveBeenCalled()
  })

  it('reuses offline manifest and cached files without downloads', async () => {
    const { invoke } = installTauri()
    localStorage.setItem('assistant.resourceManifest.profile-a', JSON.stringify(manifest()))
    global.fetch = vi.fn(async () => { throw new Error('offline') }) as unknown as typeof fetch
    const urls = await syncResourceCache({ profileId: 'profile-a', serverId: 'server-a', avatarId: 'hiyori' })
    expect(urls?.size).toBe(2)
    expect(invoke.mock.calls.every(([command]) => command === 'resource_cache_stat')).toBe(true)
  })

  it('downloads only missing or changed files and reports byte counts', async () => {
    const { invoke } = installTauri()
    invoke.mockImplementation(async (command: string, args: Record<string, unknown>) => {
      if (command === 'resource_cache_stat') {
        return args.path === 'core.js' ? {
          path: args.path, sha256: args.sha256, size: 10,
          local_path: `/cache/a/${args.path}`, cached: true,
        } : null
      }
      if (command === 'resource_cache_ensure') {
        return {
          path: args.resource.path, sha256: args.resource.sha256, size: 20,
          local_path: `/cache/a/${args.resource.path}`, cached: false,
        }
      }
      return null
    })
    const states: string[] = []
    const stop = subscribeResourceCache((id, status) => {
      if (id === 'profile-a') states.push(status.message)
    })
    const result = await syncResourceCache({ profileId: 'profile-a', serverId: 'server-a', avatarId: 'hiyori' })
    stop()

    expect(result?.complete).toBe(true)
    expect(invoke).toHaveBeenCalledTimes(3)
    expect(invoke.mock.calls.filter(([command]) => command === 'resource_cache_ensure')).toHaveLength(1)
    expect(resourceCacheStatus('profile-a')).toMatchObject({
      phase: 'ready', total: 2, cached: 1, downloaded: 1, failed: 0, bytes: 30,
    })
    expect(states.some((message) => message.includes('正在下载'))).toBe(true)
  })

  it('keeps different profiles independent and clears only the requested profile', async () => {
    const { invoke } = installTauri()
    await syncResourceCache({ profileId: 'profile-a', serverId: 'server-a', avatarId: 'hiyori' })
    global.fetch = vi.fn(async () => new Response(JSON.stringify(manifest('server-b')), { status: 200 })) as unknown as typeof fetch
    await syncResourceCache({ profileId: 'profile-b', serverId: 'server-b', avatarId: 'hiyori' })
    expect(cachedResourceUrl('profile-a', 'core.js')).toBe('asset:///cache/profile-a/core.js')
    expect(cachedResourceUrl('profile-b', 'core.js')).toBe('asset:///cache/profile-b/core.js')

    await clearResourceCache('profile-b')
    expect(invoke).toHaveBeenCalledWith('resource_cache_clear', { profileId: 'profile-b' })
    expect(cachedResourceUrl('profile-a', 'core.js')).toContain('/cache/profile-a/')
    expect(cachedResourceUrl('profile-b', 'core.js')).toBe('')
  })

  it('isolates two profiles pointing to the same backend', async () => {
    const { invoke } = installTauri()
    await syncResourceCache({ profileId: 'profile-a', serverId: 'server-a', avatarId: 'hiyori' })
    await syncResourceCache({ profileId: 'profile-b', serverId: 'server-a', avatarId: 'hiyori' })

    expect(invoke).toHaveBeenCalledWith('resource_cache_stat', expect.objectContaining({
      profileId: 'profile-a', path: 'hiyori/model.json',
    }))
    expect(invoke).toHaveBeenCalledWith('resource_cache_stat', expect.objectContaining({
      profileId: 'profile-b', path: 'hiyori/model.json',
    }))
    expect(cachedResourceUrl('profile-a', 'core.js')).toBe('asset:///cache/profile-a/core.js')
    expect(cachedResourceUrl('profile-b', 'core.js')).toBe('asset:///cache/profile-b/core.js')
    expect(localStorage.getItem('assistant.resourceManifest.profile-a')).toContain('server-a')
    expect(localStorage.getItem('assistant.resourceManifest.profile-b')).toContain('server-a')

    await clearResourceCache('profile-a')
    expect(cachedResourceUrl('profile-a', 'core.js')).toBe('')
    expect(localStorage.getItem('assistant.resourceManifest.profile-a')).toBeNull()
    expect(cachedResourceUrl('profile-b', 'core.js')).toBe('asset:///cache/profile-b/core.js')
    expect(localStorage.getItem('assistant.resourceManifest.profile-b')).toContain('server-a')
  })

  it('shares simultaneous work for the same server, avatar and epoch', async () => {
    const { invoke } = installTauri()
    const first = syncResourceCache({ profileId: 'profile-a', serverId: 'server-a', avatarId: 'hiyori', epoch: 0 })
    const second = syncResourceCache({ profileId: 'profile-a', serverId: 'server-a', avatarId: 'hiyori', epoch: 0 })
    expect(first).toBe(second)
    await Promise.all([first, second])
    expect(invoke).toHaveBeenCalledTimes(2)
  })

  it('brand scope syncs only brand.json and avatars, never model files', async () => {
    const { invoke } = installTauri()
    const brandManifest = {
      server_id: 'server-a',
      resources: [
        ...manifest().resources,
        { path: 'brand.json', size: 5, sha256: sha, kind: 'brand' },
        { path: 'custom-头像.png', size: 7, sha256: sha, kind: 'avatar' },
      ],
    }
    global.fetch = vi.fn(async () => new Response(JSON.stringify(brandManifest), { status: 200 })) as unknown as typeof fetch
    const result = await syncResourceCache({ profileId: 'profile-a', serverId: 'server-a', scope: 'brand' })
    expect(result?.complete).toBe(true)
    expect(result?.size).toBe(2)
    expect(invoke).toHaveBeenCalledTimes(2)
    expect(invoke.mock.calls.some(([, args]) => String(args.path).includes('model.json'))).toBe(false)
  })

  it('does not send the old base URL and current token after a mid-stat connection switch', async () => {
    const { invoke } = installTauri()
    let releaseStat: () => void = () => {}
    const gate = new Promise<void>((resolve) => { releaseStat = resolve })
    invoke.mockImplementation(async (command: string) => {
      if (command === 'resource_cache_stat') {
        await gate
        return null
      }
      throw new Error(`unexpected ${command}`)
    })
    const pending = syncResourceCache({ profileId: 'profile-a', serverId: 'server-a', avatarId: 'hiyori', epoch: 0 })
    await vi.waitFor(() => expect(invoke).toHaveBeenCalled())
    epoch.value = 1
    apiState.base = 'https://backend-b.test'
    releaseStat()
    await expect(pending).resolves.toBeNull()
    expect(invoke).not.toHaveBeenCalledWith('resource_cache_ensure', expect.anything())
  })

  it('invalidates late sync results when the same backend cache is cleared', async () => {
    const { invoke } = installTauri()
    let releaseStat: () => void = () => {}
    const gate = new Promise<void>((resolve) => { releaseStat = resolve })
    invoke.mockImplementation(async (command: string) => {
      if (command === 'resource_cache_stat') {
        await gate
        return {
          path: 'core.js', sha256: sha, size: 10,
          local_path: '/cache/profile-a/core.js', cached: true,
        }
      }
      if (command === 'resource_cache_clear') return null
      return null
    })
    const pending = syncResourceCache({ profileId: 'profile-a', serverId: 'server-a', avatarId: 'hiyori' })
    await vi.waitFor(() => expect(invoke).toHaveBeenCalled())
    await clearResourceCache('profile-a')
    releaseStat()
    await expect(pending).resolves.toBeNull()
    expect(cachedResourceUrl('profile-a', 'core.js')).toBe('')
  })

  it('returns incomplete when a file cannot be validated instead of claiming offline success', async () => {
    const { invoke } = installTauri()
    invoke.mockImplementation(async (command: string) => {
      if (command === 'resource_cache_stat') return null
      throw new Error('download failed')
    })
    const result = await syncResourceCache({ profileId: 'profile-a', serverId: 'server-a', avatarId: 'hiyori' })
    expect(result?.complete).toBe(false)
    expect(resourceCacheStatus('profile-a').failed).toBe(2)
  })
})
