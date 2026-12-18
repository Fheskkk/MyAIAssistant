/** Local model3.json rewriting for the Tauri resource library. */

const REFERENCE_KEYS = new Set([
  'Moc', 'Textures', 'Physics', 'Pose', 'DisplayInfo', 'UserData', 'File', 'Sound',
])

function encodeRelative(path: string): string {
  return path.split('/').map(encodeURIComponent).join('/')
}

function safeDecodePath(path: string): string {
  try {
    return decodeURIComponent(path)
  } catch {
    return path
  }
}

/** Normalize dot segments without permitting escape above the resource root. */
export function normalizeResourcePath(path: string): string {
  const parts: string[] = []
  for (const part of path.replace(/^\/+/, '').split('/')) {
    if (!part || part === '.') continue
    if (part === '..') {
      if (!parts.length) return ''
      parts.pop()
    } else {
      parts.push(part)
    }
  }
  return parts.join('/')
}

/** Find a cached URL by either decoded logical path or encoded HTTP path. */
export function lookupLocalResource(
  resources: ReadonlyMap<string, string>,
  basePrefix: string,
  relative: string,
): string {
  if (!relative || relative.startsWith('/') || /^[A-Za-z][A-Za-z0-9+.-]*:/.test(relative)) return ''
  const joined = normalizeResourcePath(`${basePrefix}${relative}`)
  if (!joined) return ''
  const decoded = normalizeResourcePath(safeDecodePath(joined))
  const candidates = [
    joined,
    encodeRelative(joined),
    decoded,
    encodeRelative(decoded),
    relative,
    encodeRelative(relative),
  ]
  for (const candidate of candidates) {
    const found = resources.get(candidate.replace(/^\/+/, ''))
    if (found) return found
  }
  return ''
}

function rewriteReferences(
  node: unknown,
  key: string | undefined,
  basePrefix: string,
  resources: ReadonlyMap<string, string>,
): void {
  if (Array.isArray(node)) {
    for (const value of node) {
      if (typeof value === 'string' && key && REFERENCE_KEYS.has(key)) {
        const local = lookupLocalResource(resources, basePrefix, value)
        // Optional motions/sounds may be absent in legacy packages. Keep the
        // original value; required Moc/texture failures are caught by the
        // model loader and trigger one network fallback.
        if (local) {
          const index = node.indexOf(value)
          if (index >= 0) node[index] = local
        }
      } else {
        rewriteReferences(value, key, basePrefix, resources)
      }
    }
    return
  }
  if (node && typeof node === 'object') {
    for (const [childKey, value] of Object.entries(node as Record<string, unknown>)) {
      if (typeof value === 'string' && REFERENCE_KEYS.has(childKey)) {
        const local = lookupLocalResource(resources, basePrefix, value)
        if (local) (node as Record<string, unknown>)[childKey] = local
      } else {
        rewriteReferences(value, childKey, basePrefix, resources)
      }
    }
  }
}

export interface LocalModelSource {
  url: string
  revoke: () => void
}

/**
 * Fetch the cached model entry through the asset protocol and replace every
 * available relative reference with its local URL. Missing optional references
 * remain untouched; a missing required moc/texture is handled by the loader
 * and triggers the caller's network fallback.
 */
export async function createLocalModelSource(options: {
  entryUrl: string
  basePrefix: string
  resources: ReadonlyMap<string, string>
}): Promise<LocalModelSource> {
  const response = await fetch(options.entryUrl)
  if (!response.ok) throw new Error(`local_model_entry_http_${response.status}`)
  const doc = await response.json() as Record<string, unknown>
  const references = doc.FileReferences
  if (references && typeof references === 'object') {
    rewriteReferences(references, 'FileReferences', options.basePrefix, options.resources)
  }
  const blob = new Blob([JSON.stringify(doc)], { type: 'application/json' })
  const url = URL.createObjectURL(blob)
  return { url, revoke: () => URL.revokeObjectURL(url) }
}
