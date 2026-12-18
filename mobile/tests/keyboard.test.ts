import { describe, expect, it } from 'vitest'

import { isKeyboardOpen, KEYBOARD_MIN_GAP_PX } from '../src/ui/keyboard'

describe('keyboard visibility', () => {
  it('ignores small viewport changes (address bar, gesture bar)', () => {
    expect(isKeyboardOpen(640, 640)).toBe(false)
    expect(isKeyboardOpen(640, 640 - KEYBOARD_MIN_GAP_PX)).toBe(false)
  })

  it('treats a large shrink as an open keyboard', () => {
    expect(isKeyboardOpen(640, 640 - KEYBOARD_MIN_GAP_PX - 1)).toBe(true)
    expect(isKeyboardOpen(640, 360)).toBe(true)
  })

  it('is false for unusable measurements', () => {
    expect(isKeyboardOpen(0, 0)).toBe(false)
    expect(isKeyboardOpen(Number.NaN, 500)).toBe(false)
  })
})
