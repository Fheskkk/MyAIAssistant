import { describe, expect, it, vi } from 'vitest'
import { ExpressionComposer, type ExpressionDefinition } from '../src/companion/expressionComposer'

function definition(id: string, parameter: string, value = 1): ExpressionDefinition {
  return {
    id,
    supported: true,
    parameters: [{ id: parameter, value, blend: 'Add' }],
  }
}

describe('ExpressionComposer', () => {
  it('清除全部并恢复导入默认激活集', () => {
    const composer = new ExpressionComposer(
      [definition('a', 'ParamA'), definition('b', 'ParamB')],
      ['a'],
    )
    composer.restoreDefaults()
    composer.advance(220)
    expect(composer.activeIds).toEqual(['a'])

    composer.toggle('b')
    composer.clear()
    composer.advance(220)
    expect(composer.activeIds).toEqual([])

    composer.restoreDefaults()
    composer.advance(220)
    expect(composer.activeIds).toEqual(['a'])
  })

  // ── VTS 栈式合成（core 具备 get/set 参数面时启用）─────────────────────

  function liveCore(baseline: Record<string, number> = {}) {
    // 真实 core 每帧末尾 loadParameters 回滚参数：get 恒返回动画/默认基线，
    // 合成结果只记录在 written（模拟当帧 core.update 消费的写入值）。
    const written = new Map<string, number>()
    return {
      written,
      getParameterValueById: vi.fn((id: string) => baseline[id] ?? 0),
      setParameterValueById: vi.fn((id: string, value: number) => { written.set(id, value) }),
      addParameterValueById: vi.fn(),
    }
  }

  function blendDefinition(id: string, parameter: string, value: number, blend = 'Add') {
    return { id, supported: true, parameters: [{ id: parameter, value, blend }] }
  }

  it('同参数集合的表情互斥：开启新体型会关闭旧体型（VTS 栈式语义）', () => {
    const composer = new ExpressionComposer([
      blendDefinition('body1', 'Clothes2', 0.4),
      blendDefinition('body2', 'Clothes2', 1),
      blendDefinition('default', 'Clothes2', 0),
    ])
    const writer = liveCore()
    composer.toggle('body1')
    composer.advance(220)
    composer.apply(writer)
    expect(writer.written.get('Clothes2')).toBeCloseTo(0.4)

    composer.toggle('body2')
    composer.advance(220)
    composer.apply(writer)
    // 同组互斥：body1 被关闭，只保留后开启的 body2。
    expect(composer.activeIds).toEqual(['body2'])
    expect(writer.written.get('Clothes2')).toBeCloseTo(1)

    composer.toggle('default')
    composer.advance(220)
    composer.apply(writer)
    expect(composer.activeIds).toEqual(['default'])
    expect(writer.written.get('Clothes2')).toBeCloseTo(0)

    // 关闭当前项 → 回到动作/默认基线，而不是回退到已互斥关闭的旧体型。
    composer.toggle('default', false)
    composer.advance(220)
    expect(composer.activeIds).toEqual([])
  })

  it('参数集合不同的表情仍可叠加（爱心眼等叠加层不被误关）', () => {
    const composer = new ExpressionComposer([
      {
        id: 'circle', supported: true,
        parameters: [
          { id: 'key3', value: 1, blend: 'Add' },
          { id: 'key4', value: 0, blend: 'Add' },
        ],
      },
      blendDefinition('heart', 'key4', 1),
    ])
    composer.toggle('circle')
    composer.toggle('heart')
    expect(composer.activeIds).toEqual(['circle', 'heart'])
  })

  it('同一帧重复合成不会把 Add 值叠加两次', () => {
    const written = new Map<string, number>()
    const writer = {
      written,
      getParameterValueById: vi.fn((id: string) => written.get(id) ?? 0),
      setParameterValueById: vi.fn((id: string, value: number) => { written.set(id, value) }),
      addParameterValueById: vi.fn(),
    }
    const composer = new ExpressionComposer([blendDefinition('body1', 'Clothes2', 0.4)])
    composer.toggle('body1')
    composer.advance(220)
    // 物理求值前 + 模型更新前各合成一次：应复用同一基线。
    composer.apply(writer)
    composer.apply(writer)
    expect(written.get('Clothes2')).toBeCloseTo(0.4)
  })

  it('显式 0 值参数参与合成，压掉先激活表情的贡献（互斥清零）', () => {
    const composer = new ExpressionComposer([
      blendDefinition('heart', 'key4', 1),
      {
        id: 'circle', supported: true,
        parameters: [
          { id: 'key3', value: 1, blend: 'Add' },
          { id: 'key4', value: 0, blend: 'Add' },
        ],
      },
    ])
    const writer = liveCore()
    composer.toggle('heart')
    composer.advance(220)
    composer.apply(writer)
    expect(writer.written.get('key4')).toBeCloseTo(1)

    composer.toggle('circle')
    composer.advance(220)
    composer.apply(writer)
    expect(writer.written.get('key3')).toBeCloseTo(1)
    // key4 由后激活的 circle 决定：基线 0 + 0 = 0，爱心眼被互斥关闭
    expect(writer.written.get('key4')).toBeCloseTo(0)
  })

  it('Multiply 与 Overwrite 以基线为基准应用', () => {
    const composer = new ExpressionComposer([
      blendDefinition('scale', 'ParamSize', 2, 'Multiply'),
      blendDefinition('fix', 'ParamFixed', 0.7, 'Overwrite'),
    ])
    const writer = liveCore({ ParamSize: 0.5, ParamFixed: 0.1 })
    composer.toggle('scale')
    composer.toggle('fix')
    composer.advance(220)
    composer.apply(writer)
    expect(writer.written.get('ParamSize')).toBeCloseTo(1)
    expect(writer.written.get('ParamFixed')).toBeCloseTo(0.7)
  })

  it('淡入淡出期间按栈插值平滑过渡', () => {
    const composer = new ExpressionComposer([
      blendDefinition('a', 'ParamA', 1),
      blendDefinition('b', 'ParamA', 3),
    ])
    const writer = liveCore()
    composer.toggle('a')
    composer.advance(220)
    composer.toggle('b')
    composer.advance(110) // a 淡出到 0.5，b 淡入到 0.5：两者之间平滑插值
    composer.apply(writer)
    expect(writer.written.get('ParamA')).toBeCloseTo(1.75)
  })
})
