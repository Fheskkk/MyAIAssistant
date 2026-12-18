import { describe, expect, it } from 'vitest'
import {
  formatMinor, monthRange, percent, shiftMonth, signedMinor, todayIso,
} from '../src/accounting/format'

describe('accounting format', () => {
  it('formats integer cents without floating point', () => {
    expect(formatMinor(2580)).toBe('25.80')
    expect(formatMinor(5)).toBe('0.05')
    expect(formatMinor(-4170)).toBe('-41.70')
    expect(formatMinor(10000, true)).toBe('¥100.00')
    expect(signedMinor(2580, 'EXPENSE')).toBe('-¥25.80')
    expect(signedMinor(10000, 'INCOME')).toBe('+¥100.00')
  })

  it('builds inclusive month ranges and shifts across year', () => {
    expect(monthRange('2026-12')).toEqual({ start: '2026-12-01', end: '2026-12-31' })
    expect(monthRange('2026-02')).toEqual({ start: '2026-02-01', end: '2026-02-28' })
    expect(shiftMonth('2026-12', 1)).toBe('2027-01')
    expect(shiftMonth('2027-01', -1)).toBe('2026-12')
    expect(() => monthRange('2026-13')).toThrow('月份')
  })

  it('formats local ISO day and clamps percentages', () => {
    expect(todayIso(new Date(2026, 11, 6))).toBe('2026-12-06')
    expect(percent(25, 100)).toBe(25)
    expect(percent(10, 0)).toBe(0)
    expect(percent(150, 100)).toBe(100)
  })
})
