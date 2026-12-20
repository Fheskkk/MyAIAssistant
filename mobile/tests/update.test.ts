import { beforeEach, describe, expect, it, vi } from 'vitest'

/**
 * 回归：GitHub 资产 302 到无 CORS 头的签名 CDN，WebView fetch 必然
 * "Failed to fetch"；下载必须走原生 HTTP 并写入 Cache 后交给安装器。
 */
const mocks = vi.hoisted(() => ({
  isNativePlatform: vi.fn(),
  request: vi.fn(),
  writeFile: vi.fn(),
  install: vi.fn(),
}))

vi.mock('@capacitor/core', () => ({
  Capacitor: { isNativePlatform: mocks.isNativePlatform },
  CapacitorHttp: { request: mocks.request },
  registerPlugin: () => ({ install: mocks.install }),
}))

vi.mock('@capacitor/filesystem', () => ({
  Directory: { Cache: 'CACHE' },
  Filesystem: { writeFile: mocks.writeFile },
}))

vi.mock('@capacitor/app', () => ({
  App: { getInfo: vi.fn(async () => ({ version: '0.10.0' })) },
}))

import { checkLatestRelease, downloadAndInstall } from '../src/update'
import type { ReleaseInfo } from '../src/update'

const release: ReleaseInfo = {
  tag: 'release-2026.12.16',
  version: '0.10.1',
  notes: '',
  publishedAt: '2026-12-16T00:00:00Z',
  apkName: 'Assistant-Android-0.10.1.apk',
  apkUrl: 'https://api.github.com/repos/Fheskkk/MyAIAssistant/releases/assets/1',
  apkSize: 3314201,
}

beforeEach(() => {
  vi.clearAllMocks()
  mocks.isNativePlatform.mockReturnValue(true)
  mocks.request.mockResolvedValue({
    status: 200,
    data: 'UEsDBAoAAAAA\n',
    headers: {},
    url: release.apkUrl,
  })
  mocks.writeFile.mockResolvedValue({ uri: 'file:///cache/assistant-update.apk' })
  mocks.install.mockResolvedValue({ started: true })
})

describe('downloadAndInstall', () => {
  it('安卓端经原生 HTTP 匿名下载、清理 base64 换行并交给安装器', async () => {
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    try {
      await downloadAndInstall(release)

      expect(mocks.request).toHaveBeenCalledWith(
        expect.objectContaining({
          url: release.apkUrl,
          method: 'GET',
          responseType: 'arraybuffer',
          headers: { Accept: 'application/octet-stream' },
        }),
      )
      expect(mocks.writeFile).toHaveBeenCalledWith({
        path: 'assistant-update.apk',
        data: 'UEsDBAoAAAAA',
        directory: 'CACHE',
        recursive: true,
      })
      expect(mocks.install).toHaveBeenCalledWith({ fileName: 'assistant-update.apk' })
      expect(fetchMock).not.toHaveBeenCalled()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('GitHub 返回错误状态时提示 HTTP 状态且不写文件', async () => {
    mocks.request.mockResolvedValue({ status: 403, data: '', headers: {}, url: '' })

    await expect(downloadAndInstall(release)).rejects.toThrow(
      '下载失败（HTTP 403）',
    )
    expect(mocks.writeFile).not.toHaveBeenCalled()
    expect(mocks.install).not.toHaveBeenCalled()
  })

  it('原生请求异常时保留网络错误信息', async () => {
    mocks.request.mockRejectedValue(new Error('Software caused connection abort'))

    await expect(downloadAndInstall(release)).rejects.toThrow(
      '下载失败：Software caused connection abort',
    )
    expect(mocks.writeFile).not.toHaveBeenCalled()
  })

  it('响应数据为空时拒绝写入空安装包', async () => {
    mocks.request.mockResolvedValue({ status: 200, data: '  ', headers: {}, url: '' })

    await expect(downloadAndInstall(release)).rejects.toThrow(
      '安装包数据为空',
    )
    expect(mocks.writeFile).not.toHaveBeenCalled()
  })
})

describe('checkLatestRelease', () => {
  it('从仓库 updates/android-latest.json 读取更新清单并比较三段式版本', async () => {
    const fetchMock = vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({
        tag: 'release-2026.12.16',
        version: '0.10.1',
        version_code: 1001,
        notes: '修复问题',
        pub_date: '2026-12-16T00:00:00Z',
        apk_name: 'Assistant-Android-0.10.1.apk',
        apk_url: release.apkUrl,
        apk_size: 3314201,
      }),
    }))
    vi.stubGlobal('fetch', fetchMock)
    try {
      const result = await checkLatestRelease()
      expect(result.ok).toBe(true)
      if (result.ok) {
        expect(result.hasUpdate).toBe(true)
        expect(result.currentVersion).toBe('0.10.0')
        expect(result.release?.version).toBe('0.10.1')
      }
      expect(fetchMock).toHaveBeenCalledWith(
        'https://api.github.com/repos/Fheskkk/MyAIAssistant/contents/updates/android-latest.json?ref=main',
        expect.objectContaining({
          headers: expect.objectContaining({
            Accept: 'application/vnd.github.raw+json',
          }),
        }),
      )
      const headers = fetchMock.mock.calls[0]?.[1]?.headers as Record<string, string>
      expect(headers.Authorization).toBeUndefined()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('匿名检查更新：不发送 Authorization 头，403 时提示限流', async () => {
    const fetchMock = vi.fn(async (_input: string, _init?: RequestInit) => ({
      ok: true,
      status: 200,
      json: async () => ({
        tag: 'release-2026.12.16',
        version: '0.10.0',
        version_code: 1000,
        notes: '',
        pub_date: '2026-12-16T00:00:00Z',
        apk_name: 'Assistant-Android-0.10.0.apk',
        apk_url: release.apkUrl,
        apk_size: 3314201,
      }),
    }))
    vi.stubGlobal('fetch', fetchMock)
    try {
      const result = await checkLatestRelease()
      expect(result.ok).toBe(true)
      const init = fetchMock.mock.calls[0]?.[1]
      const headers = init?.headers as Record<string, string>
      expect(headers.Authorization).toBeUndefined()
      expect(headers.Accept).toBe('application/vnd.github.raw+json')

      vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false, status: 403 })))
      const denied = await checkLatestRelease()
      expect(denied.ok).toBe(false)
      if (!denied.ok) expect(denied.error).toContain('可能触发限流')
    } finally {
      vi.unstubAllGlobals()
    }
  })
})
