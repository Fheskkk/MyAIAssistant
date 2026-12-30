/**
 * 设置 · 备份页：类别勾选、保存确认、立即备份、只读/旧服务端降级与带确认恢复。
 * 使用 mock 的备份接口，不访问真实网络。
 */
import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '../src/api/client'
import * as backupApi from '../src/api/backup'
import SettingsBackupPage from '../src/views/settings/SettingsBackupPage.vue'

vi.mock('../src/api/backup', () => ({
  getBackupView: vi.fn(),
  getBackupStatus: vi.fn(),
  checkBackupPath: vi.fn(),
  saveBackupSettings: vi.fn(),
  runBackupNow: vi.fn(),
  verifyBackup: vi.fn(),
  getBackupHistory: vi.fn(),
  restoreBackup: vi.fn(),
  getRestoreStatus: vi.fn(),
}))

const mocked = vi.mocked(backupApi)

const OPTIONS = [
  { key: 'account', name: '账号与资料', description: '用户名、助手名、聊天头像' },
  { key: 'avatar', name: '虚拟形象', description: 'Live2D 形象与当前选择' },
  { key: 'conversation', name: '对话与记忆', description: '聊天记录、任务与对话检索' },
  { key: 'knowledge', name: '用户知识库', description: '日记、图库、知识库' },
  { key: 'notes', name: 'AI 的笔记', description: 'AI 笔记与回收站' },
  { key: 'soul', name: '灵魂', description: '人格、价值观与关系记录' },
  { key: 'accounting', name: '账本', description: '收支记录与分类' },
] as const

function makeView(overrides: Record<string, unknown> = {}) {
  return {
    settings: {
      repository_dir: '/srv/backups/assistant',
      schedule_enabled: true,
      schedule_frequency: 'daily',
      schedule_time: '03:17',
      schedule_weekday: 1,
      retention_keep: 30,
      categories: ['account', 'avatar', 'conversation', 'knowledge', 'notes', 'soul', 'accounting'],
    },
    meta: {
      editable: true,
      source: 'local',
      timezone: 'Asia/Shanghai',
      config_error: null,
      category_options: OPTIONS,
    },
    capabilities: { git: { available: true, version: '2.39' } },
    repository: {
      state: 'managed', path: '/srv/backups/assistant', initialized: true,
      latest_tag: 'backup-20261222-031700', snapshots_count: 2,
      usage: { bytes: 2048, free_bytes: 10_000_000 },
    },
    run: { state: 'idle' },
    schedule: {
      enabled: true, next_run_at: '2026-12-23T03:17:00+08:00',
      last_success_at: '2026-12-22T03:17:00+08:00', last_failure: null,
    },
    restore: { state: 'idle', pending: false },
    last_verify: null,
    ...overrides,
  }
}

const SNAPSHOT = {
  tag: 'backup-20261222-031700',
  commit: 'abc123',
  created_at: '2026-12-22T03:17:00+08:00',
  categories: ['conversation', 'notes'],
  files: { count: 5, bytes: 2048 },
  bytes: 2048,
  is_latest: true,
}

async function flush(count = 12): Promise<void> {
  for (let index = 0; index < count; index += 1) await Promise.resolve()
}

function mountPage(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  createApp(SettingsBackupPage).mount(host)
  return host
}

beforeEach(() => {
  vi.clearAllMocks()
  mocked.getBackupView.mockResolvedValue(makeView() as never)
  mocked.getBackupHistory.mockResolvedValue({
    snapshots: [SNAPSHOT], runs: [], restore: { state: 'idle' },
  } as never)
  mocked.getBackupStatus.mockResolvedValue({
    configured: true, run: { state: 'idle' }, schedule: makeView().schedule,
    restore: { state: 'idle' }, last_verify: null, config_error: null, timezone: 'Asia/Shanghai',
  } as never)
  mocked.checkBackupPath.mockResolvedValue({
    valid: true, state: 'managed', path: '/srv/backups/assistant', managed: true,
    exists: true, free_bytes: 10_000_000, requires_confirm: false, requires_reinitialize: false,
  } as never)
  mocked.saveBackupSettings.mockResolvedValue(makeView() as never)
  mocked.runBackupNow.mockResolvedValue({ run_id: 'run_1', state: 'running', trigger: 'manual' })
  mocked.verifyBackup.mockResolvedValue({ ok: true, tag: 'backup-20261222-031700' })
  mocked.restoreBackup.mockResolvedValue({ restore_id: 'r1', state: 'preparing' })
  mocked.getRestoreStatus.mockResolvedValue({ state: 'succeeded', pending: false } as never)
})

afterEach(() => {
  vi.useRealTimers()
  document.body.innerHTML = ''
})

describe('SettingsBackupPage 服务端备份', () => {
  it('展示状态、类别、历史，并可保存勾选的类别', async () => {
    const host = mountPage()
    await flush()
    expect(host.textContent).toContain('服务器备份')
    expect(host.textContent).not.toContain('backup-20261222-031700')
    const boxes = host.querySelectorAll<HTMLInputElement>('[data-testid^="backup-category-"]')
    expect(boxes).toHaveLength(7)
    expect([...boxes].every((box) => box.checked)).toBe(true)

    // 取消「账本」并保存（已管理同路径，无需确认）
    boxes[6].click()
    await flush(2)
    mocked.checkBackupPath.mockResolvedValue({
      valid: true, state: 'managed', path: '/srv/backups/assistant', managed: true,
      exists: true, requires_confirm: false, requires_reinitialize: false,
    } as never)
    host.querySelector<HTMLElement>('[data-testid="backup-save"]')?.click()
    await flush()
    expect(mocked.saveBackupSettings).toHaveBeenCalledTimes(1)
    const payload = mocked.saveBackupSettings.mock.calls[0][0]
    expect(payload.categories).toEqual([
      'account', 'avatar', 'conversation', 'knowledge', 'notes', 'soul',
    ])
    expect(payload.repository_dir).toBe('/srv/backups/assistant')
    expect(payload.confirm_initialize).toBeUndefined()
    expect(host.textContent).toContain('备份设置已保存')
  })

  it('新目录保存前要求确认初始化', async () => {
    mocked.getBackupView.mockResolvedValue(makeView({
      settings: { ...makeView().settings, repository_dir: '' },
      repository: { state: 'unconfigured', initialized: false },
      schedule: { ...makeView().schedule, enabled: false, last_success_at: null },
    }) as never)
    mocked.checkBackupPath.mockResolvedValue({
      valid: true, state: 'new', path: '/srv/backups/new', exists: false,
      managed: false, requires_confirm: true, requires_reinitialize: false,
      free_bytes: 10_000_000,
    } as never)
    const host = mountPage()
    await flush()
    const input = host.querySelector<HTMLInputElement>('[data-testid="backup-dir-input"]')!
    input.value = '/srv/backups/new'
    input.dispatchEvent(new Event('input'))
    await flush(2)
    host.querySelector<HTMLElement>('[data-testid="backup-save"]')?.click()
    await flush()
    expect(host.querySelector('[data-testid="backup-save-dialog"]')).not.toBeNull()
    expect(host.querySelector('[data-testid="backup-save-dialog"]')?.textContent).toContain('备份目录')
    expect(mocked.saveBackupSettings).not.toHaveBeenCalled()

    host.querySelector<HTMLElement>('[data-testid="backup-save-confirm"]')?.click()
    await flush()
    expect(mocked.saveBackupSettings).toHaveBeenCalledTimes(1)
    const payload = mocked.saveBackupSettings.mock.calls[0][0]
    expect(payload.confirm_initialize).toBe(true)
    expect(payload.repository_dir).toBe('/srv/backups/new')
  })

  it('只读配置禁用输入与保存，旧服务端显示不支持', async () => {
    mocked.getBackupView.mockResolvedValue(makeView({
      meta: { editable: false, source: 'explicit', timezone: 'Asia/Shanghai', config_error: null },
    }) as never)
    let host = mountPage()
    await flush()
    expect(host.querySelector<HTMLButtonElement>('[data-testid="backup-save"]')?.disabled).toBe(true)
    expect(host.querySelector<HTMLInputElement>('[data-testid="backup-dir-input"]')?.disabled).toBe(true)
    expect(host.textContent).toContain('只能查看')
    document.body.innerHTML = ''

    mocked.getBackupView.mockRejectedValue(
      new ApiError('http', 404, '请求失败', undefined, { error: 'not_found' }))
    host = mountPage()
    await flush()
    expect(host.querySelector('[data-testid="backup-unsupported"]')?.textContent).toContain('不支持')
    expect(host.querySelector('[data-testid="backup-settings-card"]')).toBeNull()
  })

  it('立即备份进入运行态并在完成后刷新', async () => {
    vi.useFakeTimers()
    const host = mountPage()
    await flush()
    mocked.getBackupStatus
      .mockResolvedValueOnce({
        configured: true, run: { state: 'running', phase: 'building' },
        schedule: makeView().schedule, restore: { state: 'idle' },
        last_verify: null, config_error: null, timezone: 'Asia/Shanghai',
      } as never)
      .mockResolvedValue({
        configured: true, run: { state: 'idle', last_result: 'ok' },
        schedule: makeView().schedule, restore: { state: 'idle' },
        last_verify: null, config_error: null, timezone: 'Asia/Shanghai',
      } as never)
    host.querySelector<HTMLElement>('[data-testid="backup-run-now"]')?.click()
    await flush()
    expect(mocked.runBackupNow).toHaveBeenCalledTimes(1)
    expect(host.textContent).toContain('正在备份')
    await vi.advanceTimersByTimeAsync(1600)
    await flush()
    expect(mocked.getBackupStatus).toHaveBeenCalled()
    expect(host.textContent).toContain('备份完成')
    vi.useRealTimers()
  })

  it('恢复需要勾选确认，列出替换与保留类别，确认后提交并轮询结果', async () => {
    vi.useFakeTimers()
    const host = mountPage()
    await flush()
    host.querySelector<HTMLElement>('[data-testid="backup-restore-button"]')?.click()
    await flush(2)
    const dialog = host.querySelector('[data-testid="backup-restore-dialog"]')
    expect(dialog).not.toBeNull()
    expect(host.querySelector('[data-testid="backup-restore-replace"]')?.textContent)
      .toContain('对话与记忆')
    expect(host.querySelector('[data-testid="backup-restore-keep"]')?.textContent)
      .toContain('用户知识库')
    const confirm = host.querySelector<HTMLButtonElement>('[data-testid="backup-restore-confirm"]')!
    expect(confirm.disabled).toBe(true)
    host.querySelector<HTMLInputElement>('[data-testid="backup-restore-ack"]')!.click()
    await flush(2)
    expect(confirm.disabled).toBe(false)
    confirm.click()
    await flush()
    expect(mocked.restoreBackup).toHaveBeenCalledWith('backup-20261222-031700')
    expect(host.querySelector('[data-testid="backup-restore-dialog"]')).toBeNull()
    await vi.advanceTimersByTimeAsync(2100)
    await flush()
    expect(mocked.getRestoreStatus).toHaveBeenCalled()
    expect(host.textContent).toContain('恢复完成')
    vi.useRealTimers()
  })
})