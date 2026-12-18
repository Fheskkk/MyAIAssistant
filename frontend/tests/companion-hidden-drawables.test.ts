import { describe, expect, it, vi } from 'vitest'
import { CompanionRuntime } from '../src/companion/runtime'
import type { CompanionDescriptor } from '../src/companion/runtime'

interface RuntimeTestFace {
  descriptor: CompanionDescriptor | null
  model: {
    internalModel: {
      coreModel: object
      update?: (dt: number, now: number) => void
    }
    update: (deltaMs: number) => void
  } | null
  app: {
    stage: object
    renderer: { render: (stage: object) => void }
  } | null
  configureHiddenDrawables: () => void
  installHiddenDrawableHook?: () => void
  rebuildDrawableIndex: () => void
  renderFrame: (now: number) => void
  renderStaticFrame: () => void
}

function makeRuntime(hiddenDrawables: unknown) {
  const ids = ['ArtMesh245', 'ArtMesh340', 'ArtMesh999']
  const opacities = new Float32Array([0.4, 0.5, 0.6])
  // pixi-live2d-display 的 model.update 只累计时间；internalModel.update 在 renderer.render 内执行。
  const internalUpdate = vi.fn((_dt: number, _now: number) => {
    opacities[1] = 1 // Cubism 求值覆盖外部提前写入的透明度
  })
  const update = vi.fn()
  const internalModel = {
    coreModel: {
      _model: {
        drawables: { count: ids.length, ids, opacities },
      },
    },
    update: internalUpdate,
  }
  const render = vi.fn(() => {
    internalModel.update(1000 / 30, 100)
  })
  const runtime = new CompanionRuntime() as unknown as RuntimeTestFace
  runtime.descriptor = {
    id: 'sample-avatar',
    display_name: '示例形象',
    model_dir: 'sample-avatar',
    model_entry: '示例形象.model3.json',
    canvas: { scale: 1, x: 0, y: 0 },
    params: {},
    states: {},
    emotions: {},
    hit_areas: [],
    model_url: '/companion/avatars/sample-avatar/files/',
    hidden_drawables: hiddenDrawables,
  } as CompanionDescriptor
  runtime.model = { internalModel, update }
  runtime.app = { stage: {}, renderer: { render } }
  runtime.configureHiddenDrawables()
  runtime.installHiddenDrawableHook?.()
  runtime.rebuildDrawableIndex()
  return { runtime, opacities, update, internalUpdate, render }
}

describe('CompanionRuntime 按形象屏蔽网格', () => {
  it('Cubism 在渲染内求值后仍屏蔽配置 ID，静止帧也保持屏蔽', () => {
    const { runtime, opacities, update, internalUpdate, render } = makeRuntime(['ArtMesh340'])

    runtime.renderFrame(100)

    expect(update).toHaveBeenCalledOnce()
    expect(internalUpdate).toHaveBeenCalledOnce()
    expect(render).toHaveBeenCalledOnce()
    expect([...opacities]).toEqual([0.4000000059604645, 0, 0.6000000238418579])

    opacities[1] = 1
    runtime.renderStaticFrame()
    expect(opacities[1]).toBe(0)
  })

  it('未配置的模型不改动任何网格透明度', () => {
    const { runtime, opacities } = makeRuntime(undefined)

    runtime.renderFrame(100)

    expect([...opacities]).toEqual([0.4000000059604645, 1, 0.6000000238418579])
  })
})
