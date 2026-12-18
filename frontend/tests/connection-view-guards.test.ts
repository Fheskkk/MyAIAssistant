/**
 * 视图层连接代次守卫（后台任务 / Live2D）。
 * apiRequest 用替身注入迟到响应；不访问真实网络。
 */
import { createApp, h } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../src/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/api/client')>()
  return { ...actual, apiRequest: vi.fn() }
})

import { apiRequest } from '../src/api/client'
import BackgroundTaskPanel from '../src/components/BackgroundTaskPanel.vue'
import { useRunControl } from '../src/composables/useRunControl'
import { connectionEpoch } from '../src/stores/connection'
import {
  companionAvailability,
  disposeCompanion,
  initCompanion,
} from '../src/stores/companion'

const mockedRequest = vi.mocked(apiRequest)

function task(id: string, title: string) {
  return {
    task_id: id,
    session_id: 'ses_bg',
    title,
    state: 'running',
    progress: '正在处理',
    result_ref: null,
    delivery_state: 'pending',
    error: null,
    created_at: '2026-11-24T10:00:00+08:00',
    updated_at: '2026-11-24T10:00:00+08:00',
    started_at: null,
    finished_at: null,
  }
}

async function flush(count = 12): Promise<void> {
  for (let index = 0; index < count; index += 1) await Promise.resolve()
}

beforeEach(() => {
  connectionEpoch.value = 0
  disposeCompanion()
  mockedRequest.mockReset()
})

afterEach(() => {
  document.body.innerHTML = ''
  disposeCompanion()
  vi.restoreAllMocks()
})

describe('后台任务代次', () => {
  it('切换档案后旧任务列表迟到返回时不覆盖新档案，并自动刷新', async () => {
    let resolveOld: (value: unknown) => void = () => undefined
    mockedRequest
      .mockReturnValueOnce(new Promise((resolve) => {
        resolveOld = resolve
      }) as never)
      .mockResolvedValueOnce({ tasks: [task('tsk_new', '新档案任务')] } as never)

    const host = document.createElement('div')
    document.body.appendChild(host)
    createApp({ render: () => h(BackgroundTaskPanel, { sessionId: 'ses_bg' }) }).mount(host)
    await flush()
    expect(mockedRequest).toHaveBeenCalledTimes(1)

    connectionEpoch.value += 1
    await flush()
    expect(mockedRequest).toHaveBeenCalledTimes(2)

    resolveOld({ tasks: [task('tsk_old', '旧档案任务')] } as never)
    await flush()

    expect(host.textContent).not.toContain('旧档案任务')
    expect(host.textContent).toContain('新档案任务')
  })
})

describe('运行停止代次', () => {
  it('切换后旧停止请求迟到失败不把新运行态拉回 running', async () => {
    let rejectStop: (error: Error) => void = () => undefined
    const control = useRunControl(() => new Promise((_resolve, reject) => {
      rejectStop = reject
    }))
    control.begin('turn-1')
    const pending = control.stop('ses_1')
    await flush()
    expect(control.phase.value).toBe('stopping')

    connectionEpoch.value += 1
    control.reset()
    rejectStop(new Error('aborted'))
    await pending

    expect(control.phase.value).toBe('idle')
    expect(control.stopError.value).toBe('')
  })
})

describe('Live2D 代次', () => {
  it('切换档案后旧 descriptor 迟到返回时不装载形象', async () => {
    let resolveConfig: (value: unknown) => void = () => undefined
    mockedRequest.mockReturnValueOnce(new Promise((resolve) => {
      resolveConfig = resolve
    }) as never)

    const pending = initCompanion()
    await flush()
    connectionEpoch.value += 1
    resolveConfig({
      ai_name: '旧形象',
      display_name: '旧形象',
      model_url: '/companion/avatars/old/files/model3.json',
    } as never)
    await pending
    await flush()

    expect(companionAvailability.value).toBe('disabled')
  })
})
