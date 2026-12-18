import { afterEach, describe, expect, it, vi } from 'vitest'
import { createLocalModelSource, lookupLocalResource } from '../src/companion/localModel'

function cachedMap(prefix: string): Map<string, string> {
  return new Map([
    [`${prefix}runtime/model.moc3`, 'asset://local/model.moc3'],
    [`${prefix}runtime/textures/a.png`, 'asset://local/a.png'],
    [`${prefix}runtime/motions/idle.motion3.json`, 'asset://local/idle.json'],
    [`${prefix}runtime/expressions/smile.exp3.json`, 'asset://local/smile.json'],
  ])
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('local model source', () => {
  it('resolves every reference relative to a nested model entry', () => {
    const resources = cachedMap('companion/avatars/a/files/')
    const prefix = 'companion/avatars/a/files/runtime/'
    expect(lookupLocalResource(resources, prefix, 'model.moc3')).toBe('asset://local/model.moc3')
    expect(lookupLocalResource(resources, prefix, './textures/a.png')).toBe('asset://local/a.png')
    expect(lookupLocalResource(resources, prefix, 'motions/idle.motion3.json')).toContain('idle')
    expect(lookupLocalResource(resources, prefix, '../secret.png')).toBe('')
    expect(lookupLocalResource(resources, prefix, 'https://evil.test/a.png')).toBe('')
  })

  it('rewrites nested motions and expressions into local URLs and revokes its blob', async () => {
    const doc = {
      FileReferences: {
        Moc: 'model.moc3',
        Textures: ['textures/a.png'],
        Motions: { Idle: [{ File: 'motions/idle.motion3.json' }] },
        Expressions: [{ Name: 'smile', File: 'expressions/smile.exp3.json' }],
      },
    }
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(doc), { status: 200 })))
    const created: string[] = []
    const revoked: string[] = []
    let generatedDoc: Record<string, unknown> | null = null
    const originalBlob = globalThis.Blob
    class TestBlob extends originalBlob {
      constructor(parts?: BlobPart[], options?: BlobPropertyBag) {
        super(parts, options)
        const text = parts?.map((part) => typeof part === 'string' ? part : '').join('') ?? ''
        generatedDoc = JSON.parse(text)
      }
    }
    vi.stubGlobal('Blob', TestBlob)
    Object.assign(URL, {
      createObjectURL: vi.fn(() => {
        const url = `blob:local-${created.length}`
        created.push(url)
        return url
      }),
      revokeObjectURL: vi.fn((url: string) => { revoked.push(url) }),
    })

    try {
      const source = await createLocalModelSource({
        entryUrl: 'asset://local/model.json',
        basePrefix: 'companion/avatars/a/files/runtime/',
        resources: cachedMap('companion/avatars/a/files/'),
      })
      expect(source.url).toBe(created[0])
      expect(URL.createObjectURL).toHaveBeenCalledOnce()
      expect(generatedDoc).not.toBeNull()
      const refs = (generatedDoc as unknown as {
        FileReferences: { Moc: string; Textures: string[] }
      }).FileReferences
      expect(refs.Moc).toBe('asset://local/model.moc3')
      expect(refs.Textures[0]).toBe('asset://local/a.png')
      source.revoke()
      expect(revoked).toContain(source.url)
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('leaves a missing reference unchanged so legacy optional files do not block loading', async () => {
    const doc = { FileReferences: { Moc: 'missing.moc3', Textures: [] } }
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(doc), { status: 200 })))
    let generated: Record<string, unknown> | null = null
    const originalBlob = globalThis.Blob
    class TestBlob extends originalBlob {
      constructor(parts?: BlobPart[], options?: BlobPropertyBag) {
        super(parts, options)
        generated = JSON.parse(String(parts?.[0] ?? '{}'))
      }
    }
    vi.stubGlobal('Blob', TestBlob)
    Object.assign(URL, { createObjectURL: vi.fn(() => 'blob:test'), revokeObjectURL: vi.fn() })
    const source = await createLocalModelSource({
      entryUrl: 'asset://local/model.json',
      basePrefix: 'companion/avatars/a/files/',
      resources: new Map(),
    })
    expect(source.url).toBe('blob:test')
    expect((generated as unknown as typeof doc).FileReferences.Moc).toBe('missing.moc3')
    source.revoke()
  })
})
