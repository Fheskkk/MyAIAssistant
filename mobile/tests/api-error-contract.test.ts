/**
 * 服务端统一错误契约：`{error: <稳定错误码>, detail: <一句中文>}`。
 * 覆盖：码进 ApiError.code、提示取 detail（不能把英文码当提示）、
 * 503 token_not_configured / model_not_configured 分支仍成立、
 * detail 缺失时用 error 兜底、非 JSON 错误体退化。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  settings: { serverBase: 'http://127.0.0.1:8800', apiToken: 'token' },
}))

vi.mock('../src/stores/settings', () => ({ settings: mocks.settings }))

import { ApiError, apiRequest } from '../src/api/client'

const fetchMock = vi.fn()

vi.stubGlobal('fetch', fetchMock)

function jsonResponse(body: unknown, status: number): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

async function failure(promise: Promise<unknown>): Promise<ApiError> {
  try {
    await promise
  } catch (error) {
    expect(error).toBeInstanceOf(ApiError)
    return error as ApiError
  }
  throw new Error('期望请求失败，但实际成功')
}

beforeEach(() => {
  vi.clearAllMocks()
})

describe('统一错误契约 {error: 码, detail: 中文}', () => {
  it('通用 4xx：code 取 error，提示取 detail，不把英文码当文案', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ error: 'invalid_library', detail: '知识库标识非法' }, 400),
    )
    const error = await failure(apiRequest('GET', 'knowledge/libraries/x'))

    expect(error.kind).toBe('http')
    expect(error.status).toBe(400)
    expect(error.code).toBe('invalid_library')
    expect(error.detail).toBe('知识库标识非法')
    expect(error.message).toBe('请求失败（HTTP 400）：知识库标识非法')
    expect(error.message).not.toContain('invalid_library')
  })

  it('503 token_not_configured：仍按 server-config 分级并给中文处理指引', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ error: 'token_not_configured', detail: '服务端未配置访问令牌' }, 503),
    )
    const error = await failure(apiRequest('GET', 'config'))

    expect(error.kind).toBe('server-config')
    expect(error.message).toContain('ASSISTANT_API_TOKEN')
    expect(error.message).not.toContain('token_not_configured')
  })

  it('503 model_not_configured：仍按 model-config 分级，并把码与中文说明带出', async () => {
    fetchMock.mockResolvedValue(
      jsonResponse({ error: 'model_not_configured', detail: '缺少对话模型配置' }, 503),
    )
    const error = await failure(apiRequest('GET', 'config'))

    expect(error.kind).toBe('model-config')
    expect(error.code).toBe('model_not_configured')
    expect(error.detail).toBe('缺少对话模型配置')
    expect(error.message).toBe('服务端还缺模型配置，请在电脑端配置后再发送')
  })

  it('detail 缺失：提示退回 error，不留空文案', async () => {
    fetchMock.mockResolvedValue(jsonResponse({ error: 'rate_limited' }, 429))
    const error = await failure(apiRequest('GET', 'history'))

    expect(error.kind).toBe('http')
    expect(error.code).toBe('rate_limited')
    // 无 detail 时展示文本退回 error（此时码本身即唯一信息）
    expect(error.detail).toBe('rate_limited')
    expect(error.message).toBe('请求失败（HTTP 429）：rate_limited')
  })

  it('非 JSON 错误体：沿用 HTTP 状态兜底', async () => {
    fetchMock.mockResolvedValue(
      new Response('Internal Server Error', { status: 500 }),
    )
    const error = await failure(apiRequest('GET', 'history'))

    expect(error.kind).toBe('http')
    expect(error.code).toBe('')
    expect(error.detail).toBe('')
    expect(error.message).toBe('请求失败（HTTP 500）')
  })
})
