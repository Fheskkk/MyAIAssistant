import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/api/client', () => ({
  currentApiBase: () => 'https://backend.test',
  joinUrl: (base: string, path: string) => `${base}/${path}`,
}))
vi.mock('../src/stores/connectionEpoch', () => ({
  currentConnectionEpoch: () => 0,
}))
vi.mock('../src/companion/resourceCache', () => ({
  detectResourceTarget: vi.fn(async () => null),
  syncResourceCache: vi.fn(async () => null),
  cachedResourceUrl: vi.fn(() => ''),
}))

type CoreLoader = {
  ensureCubismCore: () => Promise<void>
}

async function loadCoreLoader(): Promise<CoreLoader> {
  const mod = await import('../src/companion/runtime')
  return mod.CompanionRuntime as unknown as CoreLoader
}

function captureAppendedScripts(): HTMLScriptElement[] {
  const scripts: HTMLScriptElement[] = []
  vi.spyOn(document.head, 'appendChild').mockImplementation(((node: Node) => {
    scripts.push(node as HTMLScriptElement)
    return node
  }) as typeof document.head.appendChild)
  return scripts
}

function fireLoad(script: HTMLScriptElement): void {
  const handler = script.onload as ((event: Event) => void) | null
  handler?.(new Event('load'))
}

function clearCoreGlobal(): void {
  delete (window as unknown as { Live2DCubismCore?: unknown }).Live2DCubismCore
}

describe('CompanionRuntime Cubism Core loading', () => {
  beforeEach(() => {
    vi.resetModules()
    clearCoreGlobal()
  })

  afterEach(() => {
    vi.restoreAllMocks()
    clearCoreGlobal()
  })

  it('loads Cubism Core from the bundled desktop assets instead of the backend', async () => {
    const scripts = captureAppendedScripts()
    const runtime = await loadCoreLoader()

    const pending = runtime.ensureCubismCore()
    expect(scripts).toHaveLength(1)
    const source = new URL(scripts[0].src, location.href)
    expect(source.origin).toBe(location.origin)
    expect(source.pathname).toMatch(/\/live2d\/live2dcubismcore\.min\.js$/)
    expect(scripts[0].src).not.toContain('backend.test')

    ;(window as unknown as { Live2DCubismCore?: unknown }).Live2DCubismCore = {}
    fireLoad(scripts[0])
    await expect(pending).resolves.toBeUndefined()
  })

  it('rejects a script that does not define the runtime and retries on the next load', async () => {
    const scripts = captureAppendedScripts()
    const runtime = await loadCoreLoader()

    const first = runtime.ensureCubismCore()
    expect(scripts).toHaveLength(1)
    fireLoad(scripts[0])
    await expect(first).rejects.toThrow('companion_core_missing')

    const second = runtime.ensureCubismCore()
    expect(scripts).toHaveLength(2)
    ;(window as unknown as { Live2DCubismCore?: unknown }).Live2DCubismCore = {}
    fireLoad(scripts[1])
    await expect(second).resolves.toBeUndefined()
  })
})