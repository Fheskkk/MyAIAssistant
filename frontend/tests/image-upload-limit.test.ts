/**
 * 图片上传上限：本地前置 20MB 零请求拒收；服务端 413（上限随 knowledge.image_max_bytes
 * 配置变）用应答里的中文文案，错误体不可读时回落默认文案。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/composables/useVoiceInput', () => ({
  buildMultipartBody: () => ({ body: new Uint8Array(0), contentType: 'multipart/form-data' }),
  readErrorDetail: async () => '',
}))

import { useImageUpload } from '../src/composables/useImageUpload'
import { setApiBase } from '../src/api/client'
import { __clearProfileResetHandlersForTests } from '../src/stores/profileActivity'

const MIB = 1024 * 1024

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0))
  }
}

function pngFile(size: number): File {
  return {
    type: 'image/png', size, name: 'a.png', arrayBuffer: async () => new ArrayBuffer(1),
  } as unknown as File
}

describe('图片上传上限', () => {
  let fetchMock: ReturnType<typeof vi.fn>

  beforeEach(() => {
    __clearProfileResetHandlersForTests()
    setApiBase('http://backend.test')
    fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('超过 20MB 本地拒收、零请求；20MB 整放行', async () => {
    const uploader = useImageUpload({ onAccepted: () => undefined })
    await uploader.upload(pngFile(20 * MIB + 1))
    expect(uploader.state.value).toBe('error')
    expect(uploader.errorText.value).toContain('20MB')
    expect(fetchMock).not.toHaveBeenCalled()

    fetchMock.mockResolvedValue(new Response(JSON.stringify({ content: 'x', asset_id: 'a', event_id: 'e' }), { status: 200 }))
    await uploader.upload(pngFile(20 * MIB))
    await flush()
    expect(uploader.state.value).toBe('idle')
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('服务端 413 用应答文案（上限可配置），错误体不可读时回落默认文案', async () => {
    const uploader = useImageUpload({ onAccepted: () => undefined })
    fetchMock.mockResolvedValueOnce(new Response(
      JSON.stringify({ error: 'file_too_large', detail: '图片超过上传上限 8MB' }), { status: 413 }))
    await uploader.upload(pngFile(16))
    await flush()
    expect(uploader.state.value).toBe('error')
    expect(uploader.errorText.value).toBe('图片超过上传上限 8MB，请压缩后重试')

    fetchMock.mockResolvedValueOnce(new Response('Bad Gateway', { status: 413 }))
    await uploader.upload(pngFile(16))
    await flush()
    expect(uploader.errorText.value).toBe('图片没有发送成功，请重新选择图片重试')
  })
})
