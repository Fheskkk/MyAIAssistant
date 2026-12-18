/** 账本展示与金额输入：移植简记的精确十进制算式规则，不使用浮点累加。 */

export const MAX_AMOUNT_MINOR = 99_999_999_999n
const OPERATORS = new Set(['+', '-', '*', '/'])

export function pad2(value: number): string {
  return String(value).padStart(2, '0')
}

export function todayIso(now = new Date()): string {
  return isoDate(now.getFullYear(), now.getMonth(), now.getDate())
}

export function isoDate(year: number, monthZero: number, day: number): string {
  const date = new Date(year, monthZero, day)
  return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}`
}

export function currentMonth(now = new Date()): string {
  return `${now.getFullYear()}-${pad2(now.getMonth() + 1)}`
}

export function monthRange(month: string): { start: string; end: string } {
  const [year, monthNumber] = month.split('-').map(Number)
  return {
    start: isoDate(year, monthNumber - 1, 1),
    end: isoDate(year, monthNumber, 0),
  }
}

export function shiftMonth(month: string, delta: number): string {
  const [year, monthNumber] = month.split('-').map(Number)
  return currentMonth(new Date(year, monthNumber - 1 + delta, 1))
}

export function shiftIsoDate(date: string, deltaDays: number): string {
  const [year, month, day] = date.split('-').map(Number)
  const value = new Date(year, month - 1, day + deltaDays)
  return todayIso(value)
}

export function monthTitle(month: string): string {
  const [year, monthNumber] = month.split('-').map(Number)
  return `${year}年${monthNumber}月`
}

const WEEKDAYS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']

export function parseIsoDate(value: string): Date {
  const [year, month, day] = value.split('-').map(Number)
  return new Date(year, month - 1, day)
}

/** “今天 · 12月5日 周六”；近三天带今天/昨天/前天前缀。 */
export function dayLabel(value: string, now = new Date()): string {
  const date = parseIsoDate(value)
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate())
  const diff = Math.round((today.getTime() - date.getTime()) / 86_400_000)
  const prefix = diff === 0 ? '今天' : diff === 1 ? '昨天' : diff === 2 ? '前天' : ''
  const base = `${date.getMonth() + 1}月${date.getDate()}日 ${WEEKDAYS[date.getDay()]}`
  return prefix ? `${prefix} · ${base}` : base
}

export interface FormatMoneyOptions {
  symbol?: boolean
  grouped?: boolean
}

export function formatMinor(
  minor: number | bigint,
  options: FormatMoneyOptions | boolean = {},
): string {
  const settings: FormatMoneyOptions = typeof options === 'boolean'
    ? { symbol: options } : options
  const value = BigInt(minor)
  const negative = value < 0n
  const absolute = negative ? -value : value
  const yuan = absolute / 100n
  const cents = String(absolute % 100n).padStart(2, '0')
  let integer = yuan.toString()
  if (settings.grouped) integer = integer.replace(/\B(?=(\d{3})+(?!\d))/g, ',')
  return `${negative ? '-' : ''}${settings.symbol ? '¥' : ''}${integer}.${cents}`
}

/** 支出 -¥32.00 / 收入 +¥11,600.00。 */
export function signedMinor(minor: number | bigint, isExpense: boolean): string {
  return `${isExpense ? '-' : '+'}¥${formatMinor(minor, { grouped: true })}`
}

export function hasOperator(input: string): boolean {
  return [...input].some((char) => OPERATORS.has(char))
}

function tailOperand(input: string): string {
  let index = input.length - 1
  while (index >= 0 && !OPERATORS.has(input[index])) index -= 1
  return input.slice(index + 1)
}

/** 与简记一致的键盘约束：整数最多 9 位、小数最多 2 位、表达式最长 40。 */
export function appendAmount(input: string, rawKey: string): string {
  if (input.length >= 40) return input
  if (/^\d$/.test(rawKey)) {
    const current = tailOperand(input)
    if (current === '0') return input.slice(0, -1) + rawKey
    if (current.includes('.')) {
      if (current.length - current.indexOf('.') - 1 >= 2) return input
    } else if (current.length >= 9) {
      return input
    }
    return input + rawKey
  }
  if (rawKey === '.') {
    const current = tailOperand(input)
    if (current.includes('.')) return input
    return input ? input + '.' : '0.'
  }
  if (OPERATORS.has(rawKey)) {
    if (!input) return input
    if (OPERATORS.has(input[input.length - 1])) return input.slice(0, -1) + rawKey
    return input + rawKey
  }
  return input
}

export function backspaceAmount(input: string): string {
  return input.slice(0, -1)
}

interface Decimal {
  units: bigint
  scale: number
}

function parseOperand(text: string): Decimal | null {
  if (!text) return null
  const normalized = text.endsWith('.') ? text.slice(0, -1) : text
  if (!/^\d+(?:\.\d{1,2})?$/.test(normalized)) return null
  const [integer, fraction = ''] = normalized.split('.')
  if (integer.length > 9) return null
  const units = BigInt(integer + fraction)
  return { units, scale: fraction.length }
}

function align(a: Decimal, b: Decimal): [bigint, bigint, number] {
  const scale = Math.max(a.scale, b.scale)
  return [
    a.units * 10n ** BigInt(scale - a.scale),
    b.units * 10n ** BigInt(scale - b.scale),
    scale,
  ]
}

function roundedDivide(a: Decimal, b: Decimal, scale: number): Decimal | null {
  if (b.units === 0n) return null
  const exponent = scale + b.scale - a.scale
  let numerator = a.units * 10n ** BigInt(Math.max(exponent, 0))
  let denominator = b.units * 10n ** BigInt(Math.max(-exponent, 0))
  let quotient = numerator / denominator
  const remainder = numerator % denominator
  if (remainder !== 0n) {
    const twice = remainder * 2n
    if ((twice >= denominator && denominator > 0n) ||
        (twice <= -denominator && denominator < 0n)) {
      quotient += denominator > 0n ? 1n : -1n
    }
  }
  return { units: quotient, scale }
}

function evaluateDecimal(input: string): Decimal | null {
  if (!input || [...input].some((char) => !(OPERATORS.has(char) || /[\d.]/.test(char)))) {
    return null
  }
  const operands: Decimal[] = []
  const operators: string[] = []
  let start = 0
  for (let index = 0; index < input.length; index += 1) {
    if (OPERATORS.has(input[index])) {
      const operand = parseOperand(input.slice(start, index))
      if (!operand) return null
      operands.push(operand)
      operators.push(input[index])
      start = index + 1
    }
  }
  const last = parseOperand(input.slice(start))
  if (!last) return null
  operands.push(last)

  const folded: Decimal[] = [operands[0]]
  const additive: string[] = []
  for (let index = 0; index < operators.length; index += 1) {
    const operator = operators[index]
    const right = operands[index + 1]
    if (operator === '*') {
      const left = folded[folded.length - 1]
      folded[folded.length - 1] = {
        units: left.units * right.units,
        scale: left.scale + right.scale,
      }
    } else if (operator === '/') {
      const left = folded[folded.length - 1]
      const quotient = roundedDivide(left, right, 10)
      if (!quotient) return null
      folded[folded.length - 1] = quotient
    } else {
      additive.push(operator)
      folded.push(right)
    }
  }

  let result = folded[0]
  for (let index = 0; index < additive.length; index += 1) {
    const [left, right, scale] = align(result, folded[index + 1])
    result = {
      units: additive[index] === '+' ? left + right : left - right,
      scale,
    }
  }
  return result
}

function toMinorRounded(value: Decimal): bigint {
  if (value.scale <= 2) return value.units * 10n ** BigInt(2 - value.scale)
  const divisor = 10n ** BigInt(value.scale - 2)
  let quotient = value.units / divisor
  const remainder = value.units % divisor
  if (remainder !== 0n) {
    const twice = remainder * 2n
    if ((value.units >= 0n && twice >= divisor) ||
        (value.units < 0n && twice <= -divisor)) {
      quotient += value.units >= 0n ? 1n : -1n
    }
  }
  return quotient
}

/** 求值金额表达式并返回分；非法、非正数或超上限返回 null。 */
export function evalAmountMinor(input: string): bigint | null {
  const result = evaluateDecimal(input)
  if (!result) return null
  const minor = toMinorRounded(result)
  if (minor <= 0n || minor > MAX_AMOUNT_MINOR) return null
  return minor
}

export function minorToInput(minor: number | bigint): string {
  const value = BigInt(minor)
  const absolute = value < 0n ? -value : value
  const fraction = String(absolute % 100n).padStart(2, '0').replace(/0+$/, '')
  return `${value < 0n ? '-' : ''}${absolute / 100n}${fraction ? `.${fraction}` : ''}`
}

/** 月度标题合计等场景使用 BigInt，避免客户端浮点累加。 */
export function sumMinor(values: Array<number | bigint>): bigint {
  return values.reduce<bigint>((total, value) => total + BigInt(value), 0n)
}
