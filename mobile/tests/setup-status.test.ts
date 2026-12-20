/**
 * 模型配置状态（GET /config/setup-status）的解析与提示口径。
 * 覆盖：缺 chat/embedding、仅缺 embedding、optional 不阻塞、ready=null、
 * 接口失败/旧服务端 404、503 兜底、ready=true 立即收起。
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  getSetupStatus: vi.fn(),
  settings: { serverBase: 'http://127.0.0.1:8800', apiToken: 'token' },
}))

vi.mock('../src/api/client', () => ({
  getSetupStatus: mocks.getSetupStatus,
}))

vi.mock('../src/stores/settings', () => ({
  settings: mocks.settings,
}))

async function loadStore() {
  return import('../src/stores/setup')
}

function payload(patch: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    schema_version: 1,
    ready: false,
    summary: '',
    required_missing: [],
    missing: [],
    items: [],
    config: {},
    checked_at: '2026-12-20T10:00:00Z',
    ...patch,
  }
}

function missingItem(role: string, patch: Record<string, unknown> = {}): Record<string, unknown> {
  return {
    role,
    label: role === 'chat' ? '对话模型' : role === 'embedding' ? '向量模型' : role,
    required: true,
    optional: false,
    state: 'missing',
    code: 'not_configured',
    reason: '',
    provider: '',
    model: '',
    fix: '请在电脑端配置',
    ...patch,
  }
}

beforeEach(() => {
  vi.resetModules()
  mocks.getSetupStatus.mockReset()
  mocks.settings.serverBase = 'http://127.0.0.1:8800'
})

describe('模型配置状态：缺项与提示', () => {
  it('缺对话模型和向量模型：只说明无法发送，不再出现“聊天仍可正常使用”', async () => {
    mocks.getSetupStatus.mockResolvedValue(payload({
      required_missing: ['chat', 'embedding'],
      missing: [missingItem('chat'), missingItem('embedding')],
    }))
    const store = await loadStore()

    await store.refreshSetupStatus()

    expect(store.chatSendBlocked.value).toBe(true)
    expect(store.embeddingUnavailable.value).toBe(true)
    const notice = store.setupNotice.value
    expect(notice?.tone).toBe('block')
    expect(notice?.title).toBe('服务端还缺对话模型和向量模型，请在电脑端配置')
    expect(notice?.lines.join('')).toContain('暂时无法发送消息')
    // 同一屏只给一个结论：缺对话模型时不得同时说聊天可用
    expect(notice?.lines.join('')).not.toContain('聊天仍可正常使用')
    expect(notice?.lines.join('')).not.toContain('记忆/知识库暂不可用')
    store.resetSetup()
  })

  it('只缺对话模型：禁用发送，标题只提对话模型，不误报向量', async () => {
    mocks.getSetupStatus.mockResolvedValue(payload({
      required_missing: ['chat'],
      missing: [missingItem('chat')],
    }))
    const store = await loadStore()

    await store.refreshSetupStatus()

    expect(store.chatSendBlocked.value).toBe(true)
    expect(store.embeddingUnavailable.value).toBe(false)
    const notice = store.setupNotice.value
    expect(notice?.title).toBe('服务端还缺对话模型，请在电脑端配置')
    expect(notice?.lines.join('')).not.toContain('记忆/知识库')
    expect(notice?.lines.join('')).not.toContain('聊天仍可正常使用')
    store.resetSetup()
  })

  it('只缺向量模型：聊天仍可发送，只警告记忆/知识库不可用', async () => {
    mocks.getSetupStatus.mockResolvedValue(payload({
      required_missing: ['embedding'],
      missing: [missingItem('embedding')],
    }))
    const store = await loadStore()

    await store.refreshSetupStatus()

    expect(store.chatSendBlocked.value).toBe(false)
    expect(store.embeddingUnavailable.value).toBe(true)
    const notice = store.setupNotice.value
    expect(notice?.tone).toBe('warn')
    expect(notice?.title).toBe('服务端还缺向量模型，请在电脑端配置')
    expect(notice?.lines.join('')).toContain('聊天仍可正常使用')
    expect(notice?.lines.join('')).toContain('记忆/知识库暂不可用')
    store.resetSetup()
  })

  it('三种缺项组合：同屏只给一个结论（无法发送 / 聊天可用但记忆不可用）', async () => {
    const cases = [
      {
        name: '缺 chat + embedding',
        roles: ['chat', 'embedding'],
        tone: 'block',
        blocked: true,
        saysCannotSend: true,
        saysChatUsable: false,
      },
      {
        name: '只缺 chat',
        roles: ['chat'],
        tone: 'block',
        blocked: true,
        saysCannotSend: true,
        saysChatUsable: false,
      },
      {
        name: '只缺 embedding',
        roles: ['embedding'],
        tone: 'warn',
        blocked: false,
        saysCannotSend: false,
        saysChatUsable: true,
      },
    ] as const

    for (const item of cases) {
      mocks.getSetupStatus.mockResolvedValue(payload({
        required_missing: [...item.roles],
        missing: item.roles.map((role) => missingItem(role)),
      }))
      const store = await loadStore()
      await store.refreshSetupStatus()

      const notice = store.setupNotice.value
      const text = `${notice?.title ?? ''}${notice?.lines.join('') ?? ''}`
      expect(store.chatSendBlocked.value, item.name).toBe(item.blocked)
      expect(notice?.tone, item.name).toBe(item.tone)
      expect(text.includes('暂时无法发送消息'), item.name).toBe(item.saysCannotSend)
      expect(text.includes('聊天仍可正常使用'), item.name).toBe(item.saysChatUsable)
      // 同屏不得同时出现两个相反结论
      expect(text.includes('暂时无法发送消息') && text.includes('聊天仍可正常使用'), item.name).toBe(false)
      store.resetSetup()
    }
  })

  it('optional:true 的缺项收成一条摘要，不阻塞聊天', async () => {
    mocks.getSetupStatus.mockResolvedValue(payload({
      required_missing: [],
      missing: [
        missingItem('chat', { required: false, optional: true, label: '语音模型' }),
      ],
    }))
    const store = await loadStore()

    await store.refreshSetupStatus()

    expect(store.chatSendBlocked.value).toBe(false)
    const notice = store.setupNotice.value
    expect(notice?.tone).not.toBe('block')
    expect(notice?.title).toBe('另有 1 项可选能力未配置（语音模型）')
    expect(notice?.lines).toEqual([])
    store.resetSetup()
  })

  it('必需项 + 两个可选项：可选收成紧凑摘要，正文仍只讲必需项', async () => {
    mocks.getSetupStatus.mockResolvedValue(payload({
      required_missing: ['chat', 'embedding'],
      missing: [
        missingItem('chat'),
        missingItem('embedding'),
        missingItem('rerank', { required: false, optional: true, label: '重排' }),
        missingItem('vision', { required: false, optional: true, label: '识图' }),
      ],
    }))
    const store = await loadStore()

    await store.refreshSetupStatus()

    const notice = store.setupNotice.value
    expect(notice?.tone).toBe('block')
    expect(notice?.title).toBe('服务端还缺对话模型和向量模型，请在电脑端配置')
    // 正文只有一句结论；可选项不逐行铺开
    expect(notice?.lines).toHaveLength(1)
    expect(notice?.lines[0]).toContain('暂时无法发送消息')
    expect(notice?.optionalSummary).toBe('另有 2 项可选能力未配置（重排、识图）')
    expect(notice?.optionalLabels).toEqual(['重排', '识图'])
    expect(notice?.lines.join('')).not.toContain('重排')
    expect(notice?.lines.join('')).not.toContain('识图')
    store.resetSetup()
  })

  it('missing 字段缺席时用 items 里 state=missing 的项兜底', async () => {
    mocks.getSetupStatus.mockResolvedValue(payload({
      missing: undefined,
      required_missing: ['chat'],
      items: [
        missingItem('chat'),
        missingItem('embedding', { state: 'configured', required: false }),
      ],
    }))
    const store = await loadStore()

    await store.refreshSetupStatus()

    expect(store.chatSendBlocked.value).toBe(true)
    expect(store.setup.missing.map((item) => item.role)).toEqual(['chat'])
    store.resetSetup()
  })

  it('配置好后重新拉状态：ready=true 立即收起，不需要重启', async () => {
    mocks.getSetupStatus.mockResolvedValueOnce(payload({
      required_missing: ['chat'],
      missing: [missingItem('chat')],
    }))
    const store = await loadStore()
    await store.refreshSetupStatus()
    expect(store.setupNotice.value?.tone).toBe('block')

    mocks.getSetupStatus.mockResolvedValueOnce(payload({
      ready: true,
      required_missing: [],
      missing: [],
    }))
    await store.refreshSetupStatus()

    expect(store.setup.ready).toBe(true)
    expect(store.chatSendBlocked.value).toBe(false)
    expect(store.setupNotice.value).toBeNull()
    store.resetSetup()
  })

  it('ready=null（未知）：不阻塞、不禁用，也不提示（与电脑端一致静默）', async () => {
    mocks.getSetupStatus.mockResolvedValue(payload({ ready: null }))
    const store = await loadStore()

    await store.refreshSetupStatus()

    expect(store.setup.status).toBe('unavailable')
    expect(store.chatSendBlocked.value).toBe(false)
    expect(store.setupNotice.value).toBeNull()
    store.resetSetup()
  })

  it('旧服务端没有该端点（404）：静默兼容，不阻塞聊天', async () => {
    mocks.getSetupStatus.mockRejectedValue(new Error('请求失败（HTTP 404）'))
    const store = await loadStore()

    await store.refreshSetupStatus()

    expect(store.setup.status).toBe('unavailable')
    expect(store.chatSendBlocked.value).toBe(false)
    expect(store.setupNotice.value).toBeNull()
    store.resetSetup()
  })

  it('POST /chat 503 model_not_configured：先按缺对话模型阻塞，再复查状态', async () => {
    const pending = new Promise(() => {}) // 状态接口还没回来
    mocks.getSetupStatus.mockReturnValue(pending)
    const store = await loadStore()

    store.noteChatModelMissing()

    expect(store.chatSendBlocked.value).toBe(true)
    expect(store.setupNotice.value?.tone).toBe('block')
    expect(store.setupNotice.value?.title).toContain('对话模型')
    expect(store.setupNotice.value?.lines.join('')).toContain('暂时无法发送消息')
    store.resetSetup()
  })
})
