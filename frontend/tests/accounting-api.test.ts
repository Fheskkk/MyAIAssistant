import { beforeEach, describe, expect, it, vi } from 'vitest'

const request = vi.fn()
const fetchMock = vi.fn()

vi.mock('../src/api/client', () => ({
  apiRequest: (...args: unknown[]) => request(...args),
  authHeaders: () => ({ Authorization: 'Bearer token' }),
  currentApiBase: () => 'http://backend.test',
  joinUrl: (base: string, path: string) => `${base}/${path}`,
  noteUnauthorized: vi.fn(),
}))

import {
  createTransaction, downloadAccountingCsv, listTransactions, getStats,
} from '../src/api/accounting'

beforeEach(() => {
  vi.clearAllMocks()
  globalThis.fetch = fetchMock as unknown as typeof fetch
})

describe('accounting API', () => {
  it('encodes filters and pagination', async () => {
    request.mockResolvedValue({ items: [], total: 0 })
    await listTransactions({
      start: '2026-12-01', end: '2026-12-31', type: 'EXPENSE',
      keyword: '午 饭', categoryIds: ['cat-a', 'cat-b'], page: 2, pageSize: 20,
    })
    const [method, path] = request.mock.calls[0]
    expect(method).toBe('GET')
    expect(path).toContain('accounting/transactions?')
    expect(path).toContain('start=2026-12-01')
    expect(path).toContain('keyword=%E5%8D%88+%E9%A5%AD')
    expect(path).toContain('category_ids=cat-a%2Ccat-b')
    expect(path).toContain('page=2')
  })

  it('posts the exact transaction input', async () => {
    const input = {
      type: 'EXPENSE' as const, amount: '25.80', category_id: 'cat-food',
      date: '2026-12-05', note: '午饭',
    }
    await createTransaction(input)
    expect(request).toHaveBeenCalledWith('POST', 'accounting/transactions', input)
    await getStats({ start: '2026-12-01', end: '2026-12-31' })
    expect(request.mock.calls[1][1]).toContain('accounting/stats?')
  })

  it('downloads CSV with bearer header and returns blob', async () => {
    const blob = new Blob(['date'])
    fetchMock.mockResolvedValue({ ok: true, status: 200, blob: async () => blob })
    const result = await downloadAccountingCsv('2026-12-01', '2026-12-31')
    expect(result).toBe(blob)
    expect(fetchMock.mock.calls[0][1].headers.Authorization).toBe('Bearer token')
    expect(fetchMock.mock.calls[0][0]).toContain('/accounting/export?')
  })
})
