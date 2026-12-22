import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const cacheState = {
  profileId: 'profile-1',
  serverId: 'server-a',
  result: null as null | Map<string, string>,
  complete: true,
  core: 'asset://cache/core.js',
}
const epoch = { value: 0 }

vi.mock('../src/api/client', () => ({
  currentApiBase: () => 'https://backend-a.test',
  joinUrl: (base: string, path: string) => `${base}/${path}`,
}))
vi.mock('../src/stores/connectionEpoch', () => ({
  currentConnectionEpoch: () => epoch.value,
}))
vi.mock('../src/companion/resourceCache', () => ({
  detectResourceTarget: vi.fn(async () => ({
    profileId: cacheState.profileId, serverId: cacheState.serverId,
  })),
  syncResourceCache: vi.fn(async () => cacheState.result ? Object.assign(cacheState.result, {
    complete: cacheState.complete, serverId: cacheState.serverId,
  }) : null),
  cachedResourceUrl: vi.fn((_profileId: string, path: string) => {
    if (path === 'live2d/live2dcubismcore.min.js') return cacheState.core
    return cacheState.result?.get(path) ?? ''
  }),
}))

const modelFrom = vi.fn()
vi.mock('pixi.js', () => ({
  Application: class {
    view = document.createElement('canvas')
    stage = { addChild: vi.fn() }
    renderer = { render: vi.fn(), resize: vi.fn() }
    destroy = vi.fn()
  },
}))
vi.mock('pixi-live2d-display/cubism4', () => ({
  Live2DModel: { from: (...args: unknown[]) => modelFrom(...args) },
}))

import { CompanionRuntime, type CompanionDescriptor } from '../src/companion/runtime'

function descriptor(): CompanionDescriptor {
  return {
    id: 'hiyori', display_name: '日和', model_dir: 'hiyori',
    model_entry: 'runtime/model.model3.json',
    canvas: { scale: 1, x: 0, y: 0 }, params: {}, states: {}, emotions: {}, hit_areas: [],
    model_url: '/companion/avatars/hiyori/files/',
  }
}

function modelFace() {
  return {
    width: 500, height: 800,
    scale: { set: vi.fn(), x: 1, y: 1 },
    position: { set: vi.fn(), x: 0, y: 0 },
    internalModel: {},
    update: vi.fn(), motion: vi.fn(async () => true), expression: vi.fn(async () => true),
    destroy: vi.fn(),
  }
}

describe('CompanionRuntime resource loading', () => {
  beforeEach(() => {
    epoch.value = 0
    cacheState.profileId = 'profile-1'
    cacheState.serverId = 'server-a'
    cacheState.complete = true
    cacheState.core = 'asset://cache/core.js'
    const prefix = 'companion/avatars/hiyori/files/runtime/'
    cacheState.result = new Map([
      [`${prefix}model.model3.json`, 'asset://cache/model.json'],
      [`${prefix}model.moc3`, 'asset://cache/model.moc3'],
      [`${prefix}textures/a.png`, 'asset://cache/a.png'],
    ])
    modelFrom.mockReset()
    modelFrom.mockResolvedValue(modelFace())
    vi.spyOn(CompanionRuntime, 'detectWebGLFailure').mockReturnValue(false)
    vi.spyOn(CompanionRuntime, 'prefersReduceMotion').mockReturnValue(true)
    ;(CompanionRuntime as unknown as { ensureCubismCore: ReturnType<typeof vi.fn> }).ensureCubismCore =
      vi.fn(async () => {})
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      expect(String(input)).toBe('asset://cache/model.json')
      return new Response(JSON.stringify({
        FileReferences: { Moc: 'model.moc3', Textures: ['textures/a.png'] },
      }), { status: 200 })
    }))
    Object.assign(URL, {
      createObjectURL: vi.fn(() => 'blob:local-model'),
      revokeObjectURL: vi.fn(),
    })
  })

  afterEach(() => {
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  })

  it('uses local core and model entry when the complete snapshot is cached', async () => {
    const runtime = new CompanionRuntime({ probeLowPerformance: () => false })
    await runtime.load(descriptor())

    const ensureCore = (CompanionRuntime as unknown as { ensureCubismCore: ReturnType<typeof vi.fn> }).ensureCubismCore
    expect(ensureCore).toHaveBeenCalledWith('asset://cache/core.js')
    expect(modelFrom).toHaveBeenCalledWith('blob:local-model', expect.objectContaining({ autoUpdate: false }))
    expect(global.fetch).toHaveBeenCalledOnce()
    expect(vi.mocked(global.fetch).mock.calls[0][0]).toBe('asset://cache/model.json')
    runtime.dispose()
    expect(vi.mocked(URL.revokeObjectURL)).toHaveBeenCalledWith('blob:local-model')
  })

  it('falls back to the original HTTP model URL when cache is unsupported', async () => {
    cacheState.result = null
    const runtime = new CompanionRuntime({ probeLowPerformance: () => false })
    await runtime.load(descriptor())
    expect(modelFrom).toHaveBeenCalledWith(
      'https://backend-a.test/companion/avatars/hiyori/files/runtime/model.model3.json',
      expect.anything(),
    )
    runtime.dispose()
  })

  it('applies the high-precision mask mode during model loading when required', async () => {
    const useHighPrecisionMask = vi.fn()
    const masks = Array.from({ length: 37 }, (_, index) => [index])
    modelFrom.mockResolvedValue({
      ...modelFace(),
      internalModel: {
        coreModel: {
          getDrawableMasks: () => masks,
          getDrawableMaskCounts: () => masks.map((group) => group.length),
        },
        renderer: { useHighPrecisionMask },
      },
    })
    const runtime = new CompanionRuntime({ probeLowPerformance: () => false })

    await runtime.load(descriptor())

    expect(useHighPrecisionMask).toHaveBeenCalledWith(true)
    runtime.dispose()
  })
})
