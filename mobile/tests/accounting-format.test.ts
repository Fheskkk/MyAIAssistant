import { describe, expect, it } from 'vitest'
import {
  appendAmount, dayLabel, evalAmountMinor, formatMinor, minorToInput,
  monthRange, monthTitle, shiftMonth, signedMinor,
} from '../src/accounting/format'

describe('accounting money formatting', () => {
  it('formats integer cents without floating point and groups thousands', () => {
    expect(formatMinor(2580)).toBe('25.80')
    expect(formatMinor(-2580, { symbol: true })).toBe('-¥25.80')
    expect(formatMinor(11_600_00, { grouped: true })).toBe('11,600.00')
    expect(signedMinor(3200, true)).toBe('-¥32.00')
    expect(signedMinor(1160000, false)).toBe('+¥11,600.00')
    expect(minorToInput(2580)).toBe('25.8')
  })

  it('constrains keypad input like JianJi', () => {
    let input = ''
    for (const key of ['1', '2', '.', '3', '4', '5']) input = appendAmount(input, key)
    expect(input).toBe('12.34')
    input = appendAmount(input, '5')
    expect(input).toBe('12.34')
    expect(appendAmount('0', '5')).toBe('5')
    expect(appendAmount('12+', '3')).toBe('12+3')
    expect(appendAmount('12+', '-')).toBe('12-')
    expect(appendAmount('', '+')).toBe('')
    expect(appendAmount('12', '.')).toBe('12.')
    expect(appendAmount('12.', '.')).toBe('12.')
  })

  it('evaluates precedence, division rounding and invalid expressions', () => {
    expect(evalAmountMinor('32.5')).toBe(3250n)
    expect(evalAmountMinor('12.5+3.2*2')).toBe(1890n)
    expect(evalAmountMinor('10/4')).toBe(250n)
    expect(evalAmountMinor('1/3')).toBe(33n)
    expect(evalAmountMinor('2.01/2')).toBe(101n)
    expect(evalAmountMinor('12+')).toBeNull()
    expect(evalAmountMinor('1/0')).toBeNull()
    expect(evalAmountMinor('2-3')).toBeNull()
    expect(evalAmountMinor('0')).toBeNull()
    expect(evalAmountMinor('1000000000')).toBeNull()
  })
})

describe('accounting dates', () => {
  it('computes month ranges and titles', () => {
    expect(monthRange('2026-12')).toEqual({ start: '2026-12-01', end: '2026-12-31' })
    expect(monthRange('2024-02')).toEqual({ start: '2024-02-01', end: '2024-02-29' })
    expect(shiftMonth('2026-12', 1)).toBe('2027-01')
    expect(monthTitle('2026-12')).toBe('2026年12月')
  })

  it('labels today/yesterday and weekdays', () => {
    const now = new Date(2026, 11, 5)
    expect(dayLabel('2026-12-05', now)).toContain('今天')
    expect(dayLabel('2026-12-04', now)).toContain('昨天')
    expect(dayLabel('2026-12-03', now)).toContain('前天')
    expect(dayLabel('2026-11-30', now)).not.toContain('今天')
  })
})
