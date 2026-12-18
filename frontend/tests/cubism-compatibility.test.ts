import { describe, expect, it, vi } from 'vitest'
import { configureClippingMaskMode } from '../src/companion/cubismCompatibility'

function modelWithMasks(groups: number[][]) {
  const masks = groups.map(() => [])
  const counts = groups.map(() => 0)
  for (const [drawableIndex, group] of groups.entries()) {
    masks[drawableIndex] = group
    counts[drawableIndex] = group.length
  }
  const useHighPrecisionMask = vi.fn()
  return {
    model: {
      internalModel: {
        coreModel: {
          getDrawableMasks: () => masks,
          getDrawableMaskCounts: () => counts,
        },
        renderer: { useHighPrecisionMask },
      },
    },
    useHighPrecisionMask,
  }
}

describe('Cubism clipping-mask compatibility', () => {
  it('uses high-precision masks when unique clipping groups exceed the atlas limit', () => {
    const { model, useHighPrecisionMask } = modelWithMasks(
      Array.from({ length: 37 }, (_, index) => [index]),
    )

    expect(configureClippingMaskMode(model)).toBe(true)
    expect(useHighPrecisionMask).toHaveBeenCalledOnce()
    expect(useHighPrecisionMask).toHaveBeenCalledWith(true)
  })

  it('deduplicates shared clipping groups regardless of mask order', () => {
    const { model, useHighPrecisionMask } = modelWithMasks([
      ...Array.from({ length: 35 }, (_, index) => [index]),
      [34, 33],
      [33, 34],
      [],
    ])

    expect(configureClippingMaskMode(model)).toBe(false)
    expect(useHighPrecisionMask).not.toHaveBeenCalled()
  })

  it('leaves older or substitute renderers unchanged when mask introspection is unavailable', () => {
    expect(configureClippingMaskMode({ internalModel: {} })).toBe(false)
  })
})
