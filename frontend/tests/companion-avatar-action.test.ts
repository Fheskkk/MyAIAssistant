/**
 * avatar_action 帧消费（stores/companion）电脑端验收：
 * 1. expression_on → toggleExpression(capability_id, true)，并记 AI 管理标记 + 40s TTL；
 * 2. expression_on 先清上一个 AI 设的表情（用户手点的不动）；
 * 3. expression_off / clear_expressions → 只清 AI 设的表情；
 * 4. motion → playAction(capability_id)；
 * 5. 未知 id / supported:false / avatar_id 不匹配 → 静默零调用；
 * 6. 40s TTL 到期清 AI 表情；用户手点后该表情不再被 TTL 清；
 * 7. 打断（user_activity）保留用户手点的表情；切换形象清定时器并重置 AI 标记。
 *
 * 运行时模块整体替身（零 WebGL / 零第三方渲染库）；不联网、不读真实连接档案。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'

const { apiRequestMock, runtimeSpies, streamSpies } = vi.hoisted(() => ({
  apiRequestMock: vi.fn(),
  runtimeSpies: {
    toggleExpression: vi.fn(async () => true),
    playAction: vi.fn(async () => true),
    setEmotion: vi.fn(),
    active: [] as string[],
  },
  streamSpies: {
    instances: [] as Array<{
      handlers: Record<string, (...args: any[]) => void>
      options: Record<string, unknown>
      connect: ReturnType<typeof vi.fn>
      dispose: ReturnType<typeof vi.fn>
    }>,
  },
}))

vi.mock('../src/ws/stream', () => ({
  StreamConnection: class {
    handlers: Record<string, (...args: any[]) => void>
    options: Record<string, unknown>
    connect = vi.fn()
    dispose = vi.fn()

    constructor(handlers: Record<string, (...args: any[]) => void>, options: Record<string, unknown>) {
      this.handlers = handlers
      this.options = options
      streamSpies.instances.push(this)
    }
  },
}))

vi.mock('../src/api/client', () => {
  class ApiError extends Error {
    status: number
    detail?: unknown
    body?: Record<string, unknown>
    constructor(message: string, status = 0, body?: Record<string, unknown>) {
      super(message)
      this.status = status
      this.body = body
    }
  }
  return {
    ApiError,
    apiRequest: (...args: unknown[]) => apiRequestMock(...args),
    authHeaders: () => undefined,
    currentApiBase: () => 'https://backend.test',
    joinUrl: (base: string, path: string) => `${base}/${path}`,
    noteUnauthorized: () => undefined,
  }
})

vi.mock('../src/companion/runtime', () => ({
  CompanionRuntime: class {
    private capabilities: Array<Record<string, unknown>> = []

    async load(descriptor: { capabilities?: Array<Record<string, unknown>> }): Promise<null> {
      this.capabilities = Array.isArray(descriptor.capabilities) ? descriptor.capabilities : []
      return null
    }

    dispose(): void {}
    setZoom(): void {}
    setPan(): void {}
    setHiddenParts(): void {}
    setState(): void {}
    setEmotion(label: string): void {
      runtimeSpies.setEmotion(label)
    }

    getCapabilities(): Array<Record<string, unknown>> {
      return this.capabilities
    }

    getActiveExpressions(): string[] {
      return [...runtimeSpies.active]
    }

    async toggleExpression(id: string, on?: boolean): Promise<boolean> {
      const ok = await runtimeSpies.toggleExpression(id, on)
      if (ok === false) return false
      runtimeSpies.active = on === false
        ? runtimeSpies.active.filter((item) => item !== id)
        : [...new Set([...runtimeSpies.active, id])]
      return true
    }

    async playAction(id: string): Promise<boolean> {
      return runtimeSpies.playAction(id)
    }

    clearExpressions(): void {
      runtimeSpies.active = []
    }
  },
}))

import {
  activateCompanionAvatar,
  clearCompanionAiExpressions,
  companionActiveExpressions,
  companionAvailability,
  companionToggleExpression,
  disposeCompanion,
  initCompanion,
  notifyCompanionAvatarAction,
  startOverlayCompanionStream,
  stopOverlayCompanionStream,
  withCompanionHooks,
} from '../src/stores/companion'
import { connectionEpoch } from '../src/stores/connectionEpoch'

const TOOTH = 'expression:vts:tooth'
const GLASSES = 'expression:vts:glasses'
const WAVE = 'motion:VTSActions:0'
const BAD = 'expression:vts:bad'

function descriptor(id = 'alpha') {
  return {
    id,
    display_name: '阿尔法',
    model_dir: id,
    model_entry: 'index.model3.json',
    canvas: { scale: 1, x: 0, y: 0 },
    params: {},
    states: { idle: { group: 'Idle', index: 0 } },
    emotions: {},
    hit_areas: [],
    model_url: `/companion/avatars/${id}/files/`,
    capabilities: [
      { id: TOOTH, kind: 'expression_toggle', name: '兔牙', file: 'Exp3/tooth.exp3.json' },
      { id: GLASSES, kind: 'expression_toggle', name: '眼镜', file: 'Exp3/glasses.exp3.json' },
      { id: BAD, kind: 'expression_toggle', name: '不支持', file: 'Exp3/bad.exp3.json', supported: false },
      { id: WAVE, kind: 'action', name: '挥手', group: 'VTSActions', index: 0 },
    ],
  }
}

/** 让 AI 指令的异步续延跑完（toggleExpression 是异步装载 → 让微任务排空） */
async function flush(): Promise<void> {
  for (let i = 0; i < 20; i += 1) await Promise.resolve()
}

async function ready(avatarId = 'alpha'): Promise<void> {
  apiRequestMock.mockResolvedValueOnce(descriptor(avatarId))
  await initCompanion()
  expect(companionAvailability.value).toBe('ready')
}

function send(action: string, capabilityId: string, avatarId = 'alpha'): void {
  notifyCompanionAvatarAction({ avatarId, action, capabilityId })
}

beforeEach(async () => {
  stopOverlayCompanionStream()
  streamSpies.instances = []
  connectionEpoch.value = 0
  disposeCompanion()
  apiRequestMock.mockReset()
  runtimeSpies.toggleExpression.mockReset()
  runtimeSpies.toggleExpression.mockResolvedValue(true)
  runtimeSpies.playAction.mockReset()
  runtimeSpies.playAction.mockResolvedValue(true)
  runtimeSpies.setEmotion.mockReset()
  runtimeSpies.active = []
  await ready()
})

afterEach(() => {
  stopOverlayCompanionStream()
  connectionEpoch.value = 0
  disposeCompanion()
  vi.useRealTimers()
})

describe('expression_on / expression_off / clear_expressions', () => {
  it('expression_on → 点亮该表情并记为 AI 管理', async () => {
    send('expression_on', TOOTH)
    await flush()

    expect(runtimeSpies.toggleExpression).toHaveBeenCalledWith(TOOTH, true)
    expect(runtimeSpies.active).toContain(TOOTH)
    expect(companionActiveExpressions.value).toContain(TOOTH)
  })

  it('expression_on 先清掉上一个 AI 设的表情', async () => {
    send('expression_on', TOOTH)
    await flush()
    runtimeSpies.toggleExpression.mockClear()

    send('expression_on', GLASSES)
    await flush()

    expect(runtimeSpies.toggleExpression).toHaveBeenCalledWith(TOOTH, false)
    expect(runtimeSpies.toggleExpression).toHaveBeenCalledWith(GLASSES, true)
    expect(runtimeSpies.active).toEqual([GLASSES])
  })

  it('expression_off → 关掉 AI 设的那一个', async () => {
    send('expression_on', TOOTH)
    await flush()
    runtimeSpies.toggleExpression.mockClear()

    send('expression_off', TOOTH)
    await flush()

    expect(runtimeSpies.toggleExpression).toHaveBeenCalledWith(TOOTH, false)
    expect(runtimeSpies.active).toEqual([])
  })

  it('clear_expressions → 清 AI 表情，用户手点的保留', async () => {
    await companionToggleExpression(GLASSES) // 用户手点：不归 AI 管
    send('expression_on', TOOTH)
    await flush()
    runtimeSpies.toggleExpression.mockClear()

    send('clear_expressions', '')
    await flush()

    expect(runtimeSpies.toggleExpression).toHaveBeenCalledWith(TOOTH, false)
    expect(runtimeSpies.toggleExpression).not.toHaveBeenCalledWith(GLASSES, false)
    expect(runtimeSpies.active).toEqual([GLASSES])
  })
})

describe('motion', () => {
  it('motion → playAction(capability_id)', async () => {
    send('motion', WAVE)
    await flush()
    expect(runtimeSpies.playAction).toHaveBeenCalledWith(WAVE)
  })
})

describe('静默忽略', () => {
  it('未知 capability_id → 零调用且不抛错', async () => {
    expect(() => send('expression_on', 'expression:nope')).not.toThrow()
    await flush()
    expect(runtimeSpies.toggleExpression).not.toHaveBeenCalled()
  })

  it('supported:false → 静默忽略', async () => {
    send('expression_on', BAD)
    await flush()
    expect(runtimeSpies.toggleExpression).not.toHaveBeenCalled()
  })

  it('avatar_id 与当前形象不一致 → 整帧忽略', async () => {
    send('expression_on', TOOTH, 'hiyori')
    await flush()
    expect(runtimeSpies.toggleExpression).not.toHaveBeenCalled()
  })

  it('能力类型不匹配（表情 id 当 motion 用）→ 忽略', async () => {
    send('motion', TOOTH)
    await flush()
    expect(runtimeSpies.playAction).not.toHaveBeenCalled()
  })

  it('形象未就绪 → 丢弃（增强面缺席不报错）', async () => {
    disposeCompanion()
    expect(() => send('expression_on', TOOTH)).not.toThrow()
    await flush()
    expect(runtimeSpies.toggleExpression).not.toHaveBeenCalled()
  })
})

describe('40 秒 TTL', () => {
  it('到期清 AI 设的表情', async () => {
    vi.useFakeTimers()
    send('expression_on', TOOTH)
    await flush()
    expect(runtimeSpies.active).toContain(TOOTH)
    runtimeSpies.toggleExpression.mockClear()

    await vi.advanceTimersByTimeAsync(40000)
    await flush()

    expect(runtimeSpies.toggleExpression).toHaveBeenCalledWith(TOOTH, false)
    expect(runtimeSpies.active).toEqual([])
  })

  it('用户手点后该表情不再被 TTL 清', async () => {
    vi.useFakeTimers()
    send('expression_on', TOOTH)
    await flush()

    // 用户手点（关掉再点亮 = 接管这条表情）
    await companionToggleExpression(TOOTH)
    await companionToggleExpression(TOOTH)
    expect(runtimeSpies.active).toContain(TOOTH)
    runtimeSpies.toggleExpression.mockClear()

    await vi.advanceTimersByTimeAsync(40000)
    await flush()

    expect(runtimeSpies.toggleExpression).not.toHaveBeenCalled()
    expect(runtimeSpies.active).toContain(TOOTH)
  })
})

describe('打断与形象切换', () => {
  it('打断（user_activity）只清 AI 设的表情，保留用户手点的', async () => {
    await companionToggleExpression(GLASSES)
    send('expression_on', TOOTH)
    await flush()
    runtimeSpies.toggleExpression.mockClear()

    const wrapped = withCompanionHooks({ onUserActivity: vi.fn() })
    wrapped.onUserActivity?.({ interruptedSpeechId: 'sp_1' })
    await flush()

    expect(runtimeSpies.toggleExpression).toHaveBeenCalledWith(TOOTH, false)
    expect(runtimeSpies.toggleExpression).not.toHaveBeenCalledWith(GLASSES, false)
    expect(runtimeSpies.active).toEqual([GLASSES])
  })

  it('打断后原 onUserActivity 回调照旧收到事件', async () => {
    const original = vi.fn()
    const wrapped = withCompanionHooks({ onUserActivity: original })
    wrapped.onUserActivity?.({ interruptedSpeechId: 'sp_2' })
    expect(original).toHaveBeenCalledWith({ interruptedSpeechId: 'sp_2' })
  })

  it('clearCompanionAiExpressions 幂等（无 AI 表情时不调用运行时）', async () => {
    clearCompanionAiExpressions()
    await flush()
    expect(runtimeSpies.toggleExpression).not.toHaveBeenCalled()
  })

  it('切换形象清定时器并重置 AI 标记', async () => {
    vi.useFakeTimers()
    send('expression_on', TOOTH)
    await flush()
    runtimeSpies.toggleExpression.mockClear()

    apiRequestMock.mockResolvedValueOnce({
      active_avatar_id: 'beta',
      descriptor: descriptor('beta'),
    })
    await activateCompanionAvatar('beta')
    runtimeSpies.toggleExpression.mockClear()

    await vi.advanceTimersByTimeAsync(40000)
    await flush()

    // 旧形象的 TTL 已作废：不再对旧表达式下关闭指令
    expect(runtimeSpies.toggleExpression).not.toHaveBeenCalled()
    // AI 标记已重置：新形象收到的 clear_expressions 不再清任何东西
    send('clear_expressions', '', 'beta')
    await flush()
    expect(runtimeSpies.toggleExpression).not.toHaveBeenCalled()
  })
})

describe('同一条指令窗口内去重（requestId）', () => {
  it('同一 requestId 的 motion 到达两次只播一次；新 requestId 照常播放', async () => {
    const frame = { avatarId: 'alpha', action: 'motion', capabilityId: WAVE, requestId: 'ava_dup_1' }
    notifyCompanionAvatarAction(frame)
    notifyCompanionAvatarAction(frame) // 模拟常驻连接与语音连接先后投递同一帧
    await flush()

    expect(runtimeSpies.playAction).toHaveBeenCalledTimes(1)
    expect(runtimeSpies.playAction).toHaveBeenCalledWith(WAVE)

    notifyCompanionAvatarAction({ ...frame, requestId: 'ava_dup_2' })
    await flush()
    expect(runtimeSpies.playAction).toHaveBeenCalledTimes(2)
  })

  it('同一 requestId 的 expression_on 到达两次只开关一次', async () => {
    const frame = { avatarId: 'alpha', action: 'expression_on', capabilityId: TOOTH, requestId: 'ava_exp_1' }
    notifyCompanionAvatarAction(frame)
    notifyCompanionAvatarAction(frame)
    await flush()

    expect(runtimeSpies.toggleExpression).toHaveBeenCalledTimes(1)
    expect(runtimeSpies.toggleExpression).toHaveBeenCalledWith(TOOTH, true)
    expect(runtimeSpies.active).toEqual([TOOTH])
  })
})

describe('悬浮小窗常驻形象指令通道', () => {
  it('不开语音也用自己的 pc-overlay 连接接收并执行表情、情绪与打断清除；关闭后旧帧不再生效', async () => {
    startOverlayCompanionStream()
    startOverlayCompanionStream() // 幂等：重复启动不重复建连

    expect(streamSpies.instances).toHaveLength(1)
    const instance = streamSpies.instances[0]
    expect(instance.options).toEqual({ capture: false, clientKind: 'pc-overlay' })
    expect(instance.connect).toHaveBeenCalledTimes(1)
    // 不接管聊天文字/语音输出：正文到达不触发模型副作用，音频无人消费不会发声
    expect(instance.handlers.onAudioBinary).toBeUndefined()
    instance.handlers.onDelta?.('你好')
    expect(runtimeSpies.toggleExpression).not.toHaveBeenCalled()
    expect(runtimeSpies.playAction).not.toHaveBeenCalled()

    instance.handlers.onAvatarAction({
      avatarId: 'alpha', action: 'expression_on', capabilityId: TOOTH, requestId: 'ava_s_1',
    })
    await flush()
    expect(runtimeSpies.active).toContain(TOOTH)

    instance.handlers.onEmotion({ label: 'joy' })
    expect(runtimeSpies.setEmotion).toHaveBeenCalledWith('joy')

    await companionToggleExpression(GLASSES) // 用户手点：不归 AI 管
    instance.handlers.onUserActivity({ interruptedSpeechId: 'sp_1' })
    await flush()
    expect(runtimeSpies.active).not.toContain(TOOTH)
    expect(runtimeSpies.active).toContain(GLASSES)

    stopOverlayCompanionStream()
    expect(instance.dispose).toHaveBeenCalledTimes(1)
    runtimeSpies.toggleExpression.mockClear()
    instance.handlers.onAvatarAction({
      avatarId: 'alpha', action: 'expression_on', capabilityId: TOOTH, requestId: 'ava_s_late',
    })
    await flush()
    expect(runtimeSpies.toggleExpression).not.toHaveBeenCalled()
  })

  it('切换连接档案后旧连接关闭并按新档案重连', async () => {
    startOverlayCompanionStream()
    const first = streamSpies.instances[0]
    expect(streamSpies.instances).toHaveLength(1)

    connectionEpoch.value += 1
    await nextTick()

    expect(streamSpies.instances).toHaveLength(2)
    expect(first.dispose).toHaveBeenCalledTimes(1)
    const second = streamSpies.instances[1]
    expect(second).not.toBe(first)
    expect(second.options).toEqual({ capture: false, clientKind: 'pc-overlay' })
    expect(second.connect).toHaveBeenCalledTimes(1)
  })
})
