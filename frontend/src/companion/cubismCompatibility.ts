/**
 * Cubism WebGL compatibility adaptations.
 *
 * The bundled Cubism renderer packs clipping groups into one RGBA atlas by
 * default. That atlas supports at most 36 groups; above the limit it folds
 * every group into the same channel, so unrelated masked drawables leak into
 * one another. Per-draw high-precision masks avoid that fixed atlas limit.
 */

const DEFAULT_MASK_ATLAS_GROUP_LIMIT = 36

interface MaskCoreModel {
  getDrawableMasks?: () => ArrayLike<ArrayLike<number>>
  getDrawableMaskCounts?: () => ArrayLike<number>
}

interface MaskRenderer {
  useHighPrecisionMask?: (enabled: boolean) => void
}

export interface ClippingMaskModel {
  internalModel?: {
    coreModel?: MaskCoreModel
    renderer?: MaskRenderer
  }
}

/**
 * Selects the renderer's standard high-precision path for complex models.
 * This depends only on Cubism model metadata, never on model-specific IDs.
 * Returns true only when the compatibility mode was requested.
 */
export function configureClippingMaskMode(model: ClippingMaskModel): boolean {
  const core = model.internalModel?.coreModel
  const masks = core?.getDrawableMasks?.()
  const counts = core?.getDrawableMaskCounts?.()
  if (!masks || !counts) return false

  const groups = new Set<string>()
  for (let index = 0; index < counts.length; index += 1) {
    const count = counts[index]
    if (!Number.isInteger(count) || count <= 0 || !masks[index]) continue
    const signature = Array.from({ length: count }, (_, offset) => masks[index][offset])
      .sort((left, right) => left - right)
      .join(',')
    groups.add(signature)
  }

  if (groups.size <= DEFAULT_MASK_ATLAS_GROUP_LIMIT) return false
  model.internalModel?.renderer?.useHighPrecisionMask?.(true)
  return true
}
