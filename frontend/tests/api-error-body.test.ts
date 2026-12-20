import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError, apiRequest, setApiBase } from '../src/api/client'

/**
 * apiRequest 的错误体。ApiError.detail 只取响应里的 detail 键（既有契约，例如
 * soul capacity_exceeded 的结构化体）；而本项目后端的多数错误是扁平体
 * {error, ...附加字段}，例如 PUT /config/brand/names 的
 * {error:'invalid_name', field, reason}。调用方要读这些附加字段，所以
 * ApiError.body 带出解析后的完整对象（只增不改，detail 与 message 不变）。
 */

let fetchMock: ReturnType<typeof vi.fn>

function reply(body: string, status: number, contentType = 'application/json'): void {
  fetchMock.mockResolvedValueOnce(new Response(body, {
    status,
    headers: { 'content-type': contentType },
  }))
}

async function rejection(): Promise<ApiError> {
  try {
    await apiRequest('PUT', 'config/brand/names', {})
  } catch (error) {
    return error as ApiError
  }
  throw new Error('apiRequest 应当被拒绝')
}

beforeEach(() => {
  fetchMock = vi.fn()
  vi.stubGlobal('fetch', fetchMock)
  setApiBase('http://backend.test')
})

afterEach(() => {
  setApiBase(undefined)
  vi.unstubAllGlobals()
})

describe('ApiError.body', () => {
  it('扁平错误体（没有 detail 键）：body 带出完整对象，detail 仍为空，message 不变', async () => {
    const flat = { error: 'invalid_name', field: 'ai_name', reason: 'too_long' }
    reply(JSON.stringify(flat), 400)

    const error = await rejection()

    expect(error).toBeInstanceOf(ApiError)
    expect(error.status).toBe(400)
    expect(error.message).toBe('请求失败（HTTP 400）：invalid_name')
    expect(error.detail).toBeUndefined()
    expect(error.body).toEqual(flat)
  })

  it('带 detail 键的错误体：detail 照旧只取该键，body 是整个对象', async () => {
    const structured = { detail: { file: 'values.md', capacity: 800 } }
    reply(JSON.stringify(structured), 400)

    const error = await rejection()

    expect(error.detail).toEqual({ file: 'values.md', capacity: 800 })
    expect(error.body).toEqual(structured)
  })

  it('新错误契约 {error, detail}：message 带中文 detail，body.error 保留稳定错误码', async () => {
    const contract = { error: 'invalid_name', detail: '名字太长，最多 32 个字' }
    reply(JSON.stringify(contract), 400)

    const error = await rejection()

    expect(error.message).toBe('请求失败（HTTP 400）：名字太长，最多 32 个字')
    expect(error.detail).toBe('名字太长，最多 32 个字')
    expect(error.body?.error).toBe('invalid_name')
  })

  it('不是 JSON 的错误应答（网关的纯文本页）：没有 body 也没有 detail，message 仍是状态码', async () => {
    reply('upstream down', 502, 'text/plain')

    const error = await rejection()

    expect(error.status).toBe(502)
    expect(error.message).toBe('请求失败（HTTP 502）')
    expect(error.body).toBeUndefined()
    expect(error.detail).toBeUndefined()
  })

  it('JSON 但不是对象（字符串、数组）：不当作错误体暴露', async () => {
    reply('"oops"', 500)
    expect((await rejection()).body).toBeUndefined()

    reply('[1,2]', 500)
    expect((await rejection()).body).toBeUndefined()
  })
})
