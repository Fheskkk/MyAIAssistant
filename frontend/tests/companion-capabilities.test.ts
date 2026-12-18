import { beforeEach, describe, expect, it, vi } from 'vitest'
import { CompanionRuntime } from '../src/companion/runtime'
import type { CompanionDescriptor } from '../src/companion/runtime'
import { setApiBase } from '../src/api/client'

interface Handler {
  (...args: unknown[]): void
}

function harness() {
  const handlers = new Map<string, Handler>()
  const core = {
    addParameterValueById: vi.fn(),
    setParameterValueById: vi.fn(),
  }
  const evaluateMock = vi.fn()
  const physics = { evaluate: evaluateMock }
  const manager = {
    on: vi.fn((event: string, handler: Handler) => handlers.set(event, handler)),
    off: vi.fn((event: string) => handlers.delete(event)),
    stopAllMotions: vi.fn(),
  }
  const internal = {
    coreModel: core,
    on: vi.fn((event: string, handler: Handler) => handlers.set(event, handler)),
    off: vi.fn((event: string) => handlers.delete(event)),
    motionManager: manager,
    physics,
  }
  const motion = vi.fn(async () => true)
  const model = {
    internalModel: internal,
    motion,
    update: vi.fn(),
  }
  const runtime = new CompanionRuntime()
  const descriptor: CompanionDescriptor = {
    id: 'vts-model',
    display_name: 'VTS',
    model_dir: 'vts-model',
    model_entry: 'runtime/model3.json',
    canvas: { scale: 1, x: 0, y: 0 },
    params: { mouth_open: 'ParamMouthOpenY', mouth_params: ['ParamMouthOpenY'] },
    states: { idle: { group: 'VTSIdle', index: 0 }, thinking: { group: 'Thinking', index: 0 } },
    emotions: {},
    emotion_map: { joy: 'vts:tooth' },
    hit_areas: [],
    model_url: '/companion/avatars/vts-model/files/',
    capabilities: [
      { id: 'vts:tooth', kind: 'expression_toggle', name: '兔牙', file: 'Exp3/tooth.exp3.json' },
      { id: 'vts:glasses', kind: 'expression_toggle', name: '眼镜', file: 'Exp3/glasses.exp3.json' },
      { id: 'vts:lean', kind: 'expression_toggle', name: '前倾', file: 'Exp3/lean.exp3.json' },
      { id: 'vts:bad', kind: 'expression_toggle', name: '不支持', file: 'Exp3/bad.exp3.json', supported: false },
      { id: 'vts:wave', kind: 'action', name: '挥手', group: 'VTSActions', index: 0 },
    ],
  }
  ;(runtime as unknown as { descriptor: CompanionDescriptor }).descriptor = descriptor
  ;(runtime as unknown as { model: unknown }).model = model
  ;(runtime as unknown as { state: string }).state = 'idle'
  ;(runtime as unknown as { mouthParams: Set<string> }).mouthParams = new Set(['ParamMouthOpenY'])
  return { runtime, core, motion, manager, handlers, descriptor, physics, evaluateMock }
}

function expressionResponse(parameter: string, blend = 'Add') {
  return {
    ok: true,
    json: async () => ({ Parameters: [{ Id: parameter, Value: 1, Blend: blend }] }),
  }
}

describe('CompanionRuntime VTS 能力', () => {
  beforeEach(() => {
    setApiBase('http://127.0.0.1:8000')
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      if (url.includes('tooth')) return expressionResponse('ParamTooth')
      if (url.includes('glasses')) return expressionResponse('ParamGlasses')
      if (url.includes('lean')) return {
        ok: true,
        json: async () => ({ Parameters: [{ Id: 'LeanInput', Value: -30, Blend: 'Add' }] }),
      }
      if (url.includes('bad')) return expressionResponse('ParamBad', 'Multiply')
      return { ok: false }
    }))
  })

  it('独立开关表情并在 beforeModelUpdate 后叠加写参', async () => {
    const { runtime, core, handlers } = harness()
    expect(await runtime.toggleExpression('vts:tooth')).toBe(true)
    expect(await runtime.toggleExpression('vts:glasses')).toBe(true)
    // 测试时钟没有推进：直接把权重设为已满，聚焦写入顺序。
    const composer = (runtime as unknown as {
      expressionComposer: { advance: (ms: number) => void }
    }).expressionComposer
    composer.advance(1000)

    handlers.get('beforeModelUpdate')?.()

    expect(core.addParameterValueById).toHaveBeenCalledWith('ParamTooth', 1)
    expect(core.addParameterValueById).toHaveBeenCalledWith('ParamGlasses', 1)

    expect(await runtime.toggleExpression('vts:tooth', false)).toBe(true)
    composer.advance(1000)
    core.addParameterValueById.mockClear()
    handlers.get('beforeModelUpdate')?.()
    expect(core.addParameterValueById.mock.calls).toEqual([['ParamGlasses', 1]])
  })

  it('表情参数在物理求值前写入，物理输入类表情生效', async () => {
    const { runtime, core, physics, evaluateMock } = harness()
    // 提供参数读取面 → 走 VTS 栈式合成（setParameterValueById）。
    ;(core as typeof core & { getParameterValueById: () => number }).getParameterValueById = vi.fn(() => 0)

    expect(await runtime.toggleExpression('vts:lean')).toBe(true)
    const composer = (runtime as unknown as {
      expressionComposer: { advance: (ms: number) => void }
    }).expressionComposer
    composer.advance(1000)

    physics.evaluate(core, 0.016)

    // 物理求值前先写入 LeanInput（否则物理只能读到动作基线）。
    expect(core.setParameterValueById).toHaveBeenCalledWith('LeanInput', -30)
    expect(evaluateMock).toHaveBeenCalledTimes(1)
    expect(core.setParameterValueById.mock.invocationCallOrder[0])
      .toBeLessThan(evaluateMock.mock.invocationCallOrder[0])
  })

  it('neutral 清除上一条语义情绪', async () => {
    const { runtime } = harness()
    runtime.setEmotion('joy')
    await vi.waitFor(() => expect(runtime.getActiveExpressions()).toEqual(['vts:tooth']))

    runtime.setEmotion('neutral')
    await vi.waitFor(() => expect(runtime.getActiveExpressions()).toEqual([]))
  })

  it('拒绝不支持的表情且不发起加载', async () => {
    const { runtime } = harness()
    expect(await runtime.toggleExpression('vts:bad')).toBe(false)
    expect(fetch).not.toHaveBeenCalled()
  })

  it('动作完成后恢复当前状态，新状态使旧动作完成失效', async () => {
    const { runtime, motion, manager, handlers } = harness()

    await runtime.playAction('vts:wave')
    await runtime.playAction('vts:wave')
    expect(manager.on).toHaveBeenCalledTimes(2) // motionStart + motionFinish，各一次
    handlers.get('motionFinish')?.()
    expect(motion).toHaveBeenLastCalledWith('VTSIdle', 0)

    motion.mockClear()
    await runtime.playAction('vts:wave')
    runtime.setState('thinking')
    handlers.get('motionFinish')?.()
    expect(motion).not.toHaveBeenCalledWith('VTSIdle', 0)
  })

  it('没有一次性动作的普通状态迁移不停止既有待机', () => {
    const { runtime, manager, motion } = harness()
    runtime.setState('idle')
    expect(manager.stopAllMotions).not.toHaveBeenCalled()
    expect(motion).toHaveBeenCalledWith('VTSIdle', 0)
  })

  it('新状态没有动作映射时也停止旧动作', async () => {
    const { runtime, motion, manager } = harness()
    await runtime.playAction('vts:wave')
    motion.mockClear()

    runtime.setState('speaking')

    expect(manager.stopAllMotions).toHaveBeenCalled()
    expect(motion).not.toHaveBeenCalled()
  })

  it('口型参数在合成后仍由实时口型覆盖', async () => {
    const { runtime, core, handlers } = harness()
    vi.mocked(fetch).mockResolvedValueOnce(expressionResponse('ParamMouthOpenY'))
    // 动态加入一个口型表情能力。
    runtime.getCapabilities().push({
      id: 'vts:mouth', kind: 'expression_toggle', name: '口型', file: 'Exp3/mouth.exp3.json',
    })
    await runtime.toggleExpression('vts:mouth')
    const composer = (runtime as unknown as { expressionComposer: { advance: (ms: number) => void } }).expressionComposer
    composer.advance(1000)
    runtime.setMouth(0.4)
    handlers.get('beforeModelUpdate')?.()

    expect(core.addParameterValueById).not.toHaveBeenCalled()
    expect(core.setParameterValueById).toHaveBeenCalledWith('ParamMouthOpenY', 0.4)
  })
})
