import { describe, expect, it } from 'vitest'

import { encodeWav } from '../src/audio/wav'

function blobToArrayBuffer(blob: Blob): Promise<ArrayBuffer> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(reader.result as ArrayBuffer)
    reader.onerror = () => reject(reader.error)
    reader.readAsArrayBuffer(blob)
  })
}

describe('encodeWav', () => {
  it('写出固定 44 字节 RIFF 头并按 16bit 小端量化裁剪', async () => {
    const pcm = new Float32Array([0, 1, -1, 2, -2])
    const blob = encodeWav(pcm, 16000)

    expect(blob.type).toBe('audio/wav')
    expect(blob.size).toBe(44 + pcm.length * 2)

    const bytes = new Uint8Array(await blobToArrayBuffer(blob))
    const view = new DataView(bytes.buffer)
    const tag = (offset: number) => String.fromCharCode(...bytes.slice(offset, offset + 4))

    expect(tag(0)).toBe('RIFF')
    expect(view.getUint32(4, true)).toBe(36 + pcm.length * 2)
    expect(tag(8)).toBe('WAVE')
    expect(tag(12)).toBe('fmt ')
    expect(view.getUint32(16, true)).toBe(16)
    expect(view.getUint16(20, true)).toBe(1)
    expect(view.getUint16(22, true)).toBe(1)
    expect(view.getUint32(24, true)).toBe(16000)
    expect(view.getUint32(28, true)).toBe(32000)
    expect(view.getUint16(32, true)).toBe(2)
    expect(view.getUint16(34, true)).toBe(16)
    expect(tag(36)).toBe('data')
    expect(view.getUint32(40, true)).toBe(pcm.length * 2)

    expect(view.getInt16(44, true)).toBe(0)
    expect(view.getInt16(46, true)).toBe(32767)
    expect(view.getInt16(48, true)).toBe(-32767)
    expect(view.getInt16(50, true)).toBe(32767)
    expect(view.getInt16(52, true)).toBe(-32767)
  })
})
