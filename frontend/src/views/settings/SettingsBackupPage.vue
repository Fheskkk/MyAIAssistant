<script setup lang="ts">
/**
 * 设置 · 备份页：服务端内置 Git 备份。
 *
 * - 设置：Linux 备份目录（检查/确认初始化）、每天/每周时间（北京时间）、保留份数、
 *   7 个粗粒度数据类别（默认全选，未选类别不进备份且恢复时保持当前数据不变）；
 * - 状态：上次成功/失败、下次运行、运行阶段、仓库信息；立即备份/校验/历史；
 * - 恢复：选快照 → 确认框列出替换/保留类别与后果 → 服务端自动安全备份并短暂重启
 *   → 桌面端断线重试轮询，直到成功/失败或自动退回。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { ApiError } from '../../api/client'
import {
  checkBackupPath,
  getBackupHistory,
  getBackupStatus,
  getBackupView,
  getRestoreStatus,
  restoreBackup,
  runBackupNow,
  saveBackupSettings,
  verifyBackup,
} from '../../api/backup'
import type {
  BackupCategoryKey,
  BackupHistory,
  BackupPathPreview,
  BackupRestoreView,
  BackupSettingsPayload,
  BackupSnapshot,
  BackupStatus,
  BackupView,
} from '../../api/backup'
import ErrorBanner from '../../components/ErrorBanner.vue'

const loading = ref(true)
const error = ref('')
const notice = ref('')
const unsupported = ref('')
const view = ref<BackupView | null>(null)
const history = ref<BackupHistory>({ snapshots: [], runs: [], restore: { state: 'idle' } })
const restoreState = ref<BackupRestoreView>({ state: 'idle' })
const historyLoading = ref(false)
const saving = ref(false)
const running = ref(false)
const verifying = ref(false)
const restoring = ref(false)
const preview = ref<BackupPathPreview | null>(null)
const checking = ref(false)

const form = reactive({
  repositoryDir: '',
  scheduleEnabled: false,
  frequency: 'daily' as 'daily' | 'weekly',
  time: '03:17',
  weekday: 1,
  retentionKeep: 30,
  categories: [] as BackupCategoryKey[],
})

const saveDialogOpen = ref(false)
const pendingPayload = ref<BackupSettingsPayload | null>(null)
const saveDialog = reactive({
  title: '',
  lines: [] as string[],
  needsInit: false,
  needsReinit: false,
})
const restoreDialogOpen = ref(false)
const restoreTarget = ref<BackupSnapshot | null>(null)
const restoreAcknowledged = ref(false)

let runTimer: ReturnType<typeof setInterval> | undefined
let restoreTimer: ReturnType<typeof setInterval> | undefined
let runPollBusy = false
let restorePollBusy = false
let restorePollFailures = 0

const WEEKDAYS = [
  { value: 1, label: '周一' }, { value: 2, label: '周二' }, { value: 3, label: '周三' },
  { value: 4, label: '周四' }, { value: 5, label: '周五' }, { value: 6, label: '周六' },
  { value: 7, label: '周日' },
]
const CATEGORY_FALLBACK: BackupCategoryKey[] = [
  'account', 'avatar', 'conversation', 'knowledge', 'notes', 'soul', 'accounting',
]
const CATEGORY_NAMES: Record<string, string> = {
  account: '账号与资料',
  avatar: '虚拟形象',
  conversation: '对话与记忆',
  knowledge: '用户知识库',
  notes: 'AI 的笔记',
  soul: '灵魂',
  accounting: '账本',
}

const editable = computed(() =>
  !!view.value && view.value.meta.editable && !view.value.meta.config_error)
const configError = computed(() => view.value?.meta.config_error || '')
const gitInfo = computed(() => view.value?.capabilities?.git)
const categoryOptions = computed(() => {
  const options = view.value?.meta?.category_options
  if (options?.length) return options
  return CATEGORY_FALLBACK.map((key) => ({ key, name: CATEGORY_NAMES[key], description: '' }))
})
const busy = computed(() => running.value || restoring.value)
const repoState = computed(() => view.value?.repository?.state || 'unconfigured')
const repoReady = computed(() =>
  repoState.value === 'managed' && !!view.value?.repository?.initialized)
const currentRestoreActive = computed(() =>
  ['preparing', 'restarting', 'restoring'].includes(restoreState.value.state)
  || restoreState.value.pending === true)
const runLabel = computed(() => {
  const run = view.value?.run
  if (!run || run.state !== 'running') return ''
  switch (run.phase) {
    case 'preparing': return '准备中…'
    case 'building': return '正在复制数据并导出数据库…'
    case 'committing': return '正在写入 Git 版本…'
    case 'pruning': return '正在清理旧版本…'
    default: return '正在备份…'
  }
})
const restoreLabel = computed(() => {
  const st = restoreState.value
  if (!currentRestoreActive.value && st.state !== 'succeeded' && st.state !== 'failed') return ''
  if (st.state === 'preparing') return '正在保存当前数据的安全备份…'
  if (st.state === 'restarting') return '服务端正在重启并恢复数据…'
  if (st.state === 'restoring') return '正在恢复备份数据…'
  if (st.state === 'succeeded') return '恢复完成'
  if (st.state === 'failed') {
    return st.rolled_back
      ? '恢复失败，已自动退回恢复前的数据'
      : '恢复失败，服务需要人工处理'
  }
  return ''
})

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : String(err)
}

function categoryName(key: string): string {
  return categoryOptions.value.find((item) => item.key === key)?.name || CATEGORY_NAMES[key] || key
}

function categoryNames(keys: string[] | undefined): string {
  return (keys || []).map(categoryName).join('、') || '—'
}

function fmtBytes(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—'
  if (value < 1024) return `${value} B`
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`
  return `${(value / 1024 / 1024 / 1024).toFixed(2)} GB`
}

function fmtTime(value: string | null | undefined): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} `
    + `${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function applyFormFromView(next: BackupView): void {
  const s = next.settings
  form.repositoryDir = s.repository_dir || ''
  form.scheduleEnabled = !!s.schedule_enabled
  form.frequency = s.schedule_frequency === 'weekly' ? 'weekly' : 'daily'
  form.time = s.schedule_time || '03:17'
  form.weekday = Number(s.schedule_weekday) || 1
  form.retentionKeep = Number.isFinite(Number(s.retention_keep)) ? Number(s.retention_keep) : 30
  form.categories = Array.isArray(s.categories) ? [...s.categories] : [...CATEGORY_FALLBACK]
}

async function loadView(): Promise<void> {
  error.value = ''
  unsupported.value = ''
  try {
    const next = await getBackupView()
    view.value = next
    restoreState.value = next.restore || { state: 'idle' }
    if (!running.value && !restoring.value) applyFormFromView(next)
    if (next.run?.state === 'running') {
      running.value = true
      startRunPolling()
    }
    if (currentRestoreActive.value) {
      restoring.value = true
      startRestorePolling()
    }
  } catch (err) {
    if (err instanceof ApiError) {
      const code = typeof err.body?.error === 'string' ? err.body.error : ''
      if (err.status === 404 || code === 'backup_unavailable') {
        unsupported.value = code === 'backup_unavailable'
          ? '服务端未启用备份管理功能（可能未完成装配）。'
          : '当前服务端版本不支持备份设置，请升级服务端后再试。'
        return
      }
    }
    error.value = `读取备份状态失败：${errorText(err)}`
  } finally {
    loading.value = false
  }
}

async function loadHistory(): Promise<void> {
  if (unsupported.value) return
  historyLoading.value = true
  try {
    history.value = await getBackupHistory(30)
    if (history.value.restore && history.value.restore.state !== 'idle'
        && restoreState.value.state === 'idle') {
      restoreState.value = history.value.restore
    }
  } catch (err) {
    if (!(err instanceof ApiError && (err.status === 404 || err.status === 503))) {
      error.value = `读取备份历史失败：${errorText(err)}`
    }
  } finally {
    historyLoading.value = false
  }
}

function toggleCategory(key: BackupCategoryKey): void {
  if (!editable.value || busy.value) return
  const set = new Set(form.categories)
  if (set.has(key)) set.delete(key)
  else set.add(key)
  form.categories = CATEGORY_FALLBACK.filter((item) => set.has(item))
}

function selectAllCategories(): void {
  if (!editable.value || busy.value) return
  form.categories = categoryOptions.value.map((item) => item.key)
}

function categoryKeySet(): Set<string> {
  return new Set(form.categories)
}

async function onCheckPath(): Promise<void> {
  error.value = ''
  notice.value = ''
  const dir = form.repositoryDir.trim()
  if (!dir) {
    preview.value = null
    return
  }
  checking.value = true
  try {
    preview.value = await checkBackupPath(dir)
    if (!preview.value.valid) {
      error.value = preview.value.message || '备份目录不可用'
    }
  } catch (err) {
    error.value = `检查目录失败：${errorText(err)}`
  } finally {
    checking.value = false
  }
}

function buildPayload(): BackupSettingsPayload {
  return {
    repository_dir: form.repositoryDir.trim(),
    schedule_enabled: form.scheduleEnabled,
    schedule_frequency: form.frequency,
    schedule_time: form.time,
    schedule_weekday: Number(form.weekday),
    retention_keep: Number(form.retentionKeep),
    categories: [...form.categories],
  }
}

async function onSave(): Promise<void> {
  error.value = ''
  notice.value = ''
  if (!editable.value || saving.value || busy.value) return
  if (!form.categories.length) {
    error.value = '至少选择一个要备份的数据类别。'
    return
  }
  if (!form.time || !/^([01]\d|2[0-3]):[0-5]\d$/.test(form.time)) {
    error.value = '备份时间格式必须是 HH:MM（24 小时制）。'
    return
  }
  if (!Number.isInteger(Number(form.retentionKeep)) || Number(form.retentionKeep) < 0) {
    error.value = '保留份数必须是非负整数。'
    return
  }
  if (form.scheduleEnabled && !form.repositoryDir.trim()) {
    error.value = '启用自动备份前需要先设置备份目录。'
    return
  }
  saving.value = true
  try {
    const dir = form.repositoryDir.trim()
    const previousDir = view.value?.settings.repository_dir || ''
    let info: BackupPathPreview | null = null
    if (dir) {
      info = await checkBackupPath(dir)
      preview.value = info
      if (!info.valid) {
        error.value = info.message || '备份目录不可用'
        return
      }
    }
    const payload = buildPayload()
    const pathChanged = !!previousDir && !!dir && info?.path !== previousDir
    const adoptingExisting = !!dir && !!info?.managed && info?.path !== previousDir
    const needsInit = !!dir && !info?.managed
    const needsReinit = !!info?.requires_reinitialize
    const needsConfirm = !!dir && (needsInit || needsReinit || pathChanged || adoptingExisting)
    if (needsConfirm) {
      saveDialog.needsInit = needsInit
      saveDialog.needsReinit = needsReinit
      saveDialog.title = needsReinit
        ? '确认重新初始化备份目录'
        : needsInit
          ? '确认初始化备份仓库'
          : '确认使用该备份目录'
      const lines: string[] = []
      if (needsReinit) {
        lines.push('原备份目录里的仓库标记不见了（磁盘可能未挂载或被清空）。')
        lines.push('请先确认磁盘已正确挂载；继续后会在这个目录重新初始化 Git 仓库并保留新的备份历史。')
      } else {
        if (pathChanged) {
          lines.push('将把备份目录切换到新位置；旧目录里的备份不会删除，也不会自动迁移。')
        }
        if (needsInit) {
          lines.push('将在服务器上初始化 Git 备份仓库；请确认这是独立、持久、已挂载的目录。')
        } else if (adoptingExisting) {
          lines.push('目标目录已有本服务端的备份仓库，将沿用它的历史记录。')
        }
      }
      if (info?.path) lines.push(`目录：${info.path}`)
      if (info?.free_bytes !== undefined) lines.push(`可用空间：${fmtBytes(info.free_bytes)}`)
      if (info?.same_filesystem_as_data) {
        lines.push('提示：该目录与正式数据在同一磁盘/卷上；磁盘故障时两者可能一起丢失，建议使用独立磁盘或挂载卷。')
      }
      saveDialog.lines = lines
      pendingPayload.value = payload
      saveDialogOpen.value = true
      return
    }
    await doSave(payload)
  } catch (err) {
    error.value = `保存失败：${errorText(err)}`
  } finally {
    saving.value = false
  }
}

async function doSave(payload: BackupSettingsPayload): Promise<void> {
  saving.value = true
  try {
    const next = await saveBackupSettings(payload)
    view.value = next
    restoreState.value = next.restore || { state: 'idle' }
    applyFormFromView(next)
    preview.value = null
    saveDialogOpen.value = false
    pendingPayload.value = null
    notice.value = '备份设置已保存'
    await loadHistory()
  } catch (err) {
    error.value = `保存失败：${errorText(err)}`
    saveDialogOpen.value = false
  } finally {
    saving.value = false
  }
}

async function confirmSaveDialog(): Promise<void> {
  const payload = pendingPayload.value
  if (!payload) return
  const confirmed: BackupSettingsPayload = {
    ...payload,
    // 后端只在需要初始化/改用已有仓库时检查这些确认位；同路径已管理仓库会忽略它们。
    confirm_initialize: !!payload.repository_dir,
    confirm_reinitialize: saveDialog.needsReinit,
  }
  await doSave(confirmed)
}

function closeSaveDialog(): void {
  if (saving.value) return
  saveDialogOpen.value = false
  pendingPayload.value = null
}

async function onRunNow(): Promise<void> {
  if (busy.value) return
  error.value = ''
  notice.value = ''
  try {
    await runBackupNow()
    running.value = true
    if (view.value) {
      view.value.run = { ...view.value.run, state: 'running', phase: 'preparing' }
    }
    startRunPolling()
  } catch (err) {
    error.value = `启动备份失败：${errorText(err)}`
  }
}

function startRunPolling(): void {
  if (runTimer) clearInterval(runTimer)
  runTimer = setInterval(() => { void pollRun() }, 1500)
  void pollRun()
}

function stopRunPolling(): void {
  if (runTimer) clearInterval(runTimer)
  runTimer = undefined
}

async function pollRun(): Promise<void> {
  if (runPollBusy) return
  runPollBusy = true
  try {
    const status: BackupStatus = await getBackupStatus()
    if (view.value) {
      view.value.run = status.run
      view.value.schedule = status.schedule
      view.value.last_verify = status.last_verify
    }
    if (status.run?.state !== 'running') {
      running.value = false
      stopRunPolling()
      const result = status.run?.last_result
      if (result === 'ok') notice.value = '备份完成'
      else if (result === 'failed') error.value = `备份失败：${status.run?.error || '未知原因'}`
      await loadView()
      await loadHistory()
    }
  } catch {
    // 轮询偶发失败时继续；下次再试
  } finally {
    runPollBusy = false
  }
}

async function onVerify(): Promise<void> {
  if (busy.value || verifying.value) return
  error.value = ''
  notice.value = ''
  verifying.value = true
  try {
    const result = await verifyBackup()
    notice.value = result.tag
      ? `备份仓库校验通过（${result.tag}）`
      : (result.ok ? '备份仓库校验通过（尚无备份版本）' : '')
    await loadView()
  } catch (err) {
    error.value = `校验失败：${errorText(err)}`
  } finally {
    verifying.value = false
  }
}

function openRestore(snapshot: BackupSnapshot): void {
  if (busy.value) return
  restoreTarget.value = snapshot
  restoreAcknowledged.value = false
  restoreDialogOpen.value = true
}

function closeRestoreDialog(): void {
  if (restoring.value) return
  restoreDialogOpen.value = false
  restoreTarget.value = null
}

const restoreReplacedNames = computed(() =>
  categoryNames(restoreTarget.value?.categories || []))
const restoreKeptNames = computed(() => {
  const included = new Set(restoreTarget.value?.categories || [])
  return categoryOptions.value
    .map((item) => item.key)
    .filter((key) => !included.has(key))
    .map(categoryName)
    .join('、') || '无（这份备份包含全部类别）'
})

async function confirmRestore(): Promise<void> {
  const target = restoreTarget.value
  if (!target || !restoreAcknowledged.value || busy.value) return
  error.value = ''
  notice.value = ''
  restoring.value = true
  restorePollFailures = 0
  try {
    const result = await restoreBackup(target.tag)
    restoreState.value = {
      state: 'preparing',
      pending: false,
      restore_id: result.restore_id,
      snapshot: target.tag,
      categories: target.categories,
      phase: 'saving_current',
    }
    restoreDialogOpen.value = false
    restoreTarget.value = null
    startRestorePolling()
  } catch (err) {
    restoring.value = false
    error.value = `恢复失败：${errorText(err)}`
    restoreDialogOpen.value = false
  }
}

function startRestorePolling(): void {
  if (restoreTimer) clearInterval(restoreTimer)
  restoring.value = true
  restoreTimer = setInterval(() => { void pollRestore() }, 2000)
  void pollRestore()
}

function stopRestorePolling(): void {
  if (restoreTimer) clearInterval(restoreTimer)
  restoreTimer = undefined
}

async function pollRestore(): Promise<void> {
  if (restorePollBusy) return
  restorePollBusy = true
  try {
    let state: BackupRestoreView
    try {
      state = await getRestoreStatus()
    } catch (err) {
      // 服务端恢复时会短暂重启；连接失败/网关错误属于预期，继续等待重连
      restorePollFailures += 1
      if (restorePollFailures > 150) {
        restoring.value = false
        stopRestorePolling()
        error.value = '等待服务端重启超时；请稍后刷新查看恢复结果。'
      }
      return
    }
    restorePollFailures = 0
    restoreState.value = state
    if (state.state === 'succeeded') {
      restoring.value = false
      stopRestorePolling()
      notice.value = '数据已恢复完成；请刷新应用以读取恢复后的数据。'
      await loadView()
      await loadHistory()
    } else if (state.state === 'failed') {
      restoring.value = false
      stopRestorePolling()
      error.value = state.rolled_back
        ? '恢复失败，已自动退回恢复前的数据。'
        : `恢复失败：${state.error || '请使用命令行恢复工具检查'}`
      await loadView()
      await loadHistory()
    } else if (state.state === 'idle' && !state.pending) {
      // 等待线程写入 preparing；继续轮询
    }
  } finally {
    restorePollBusy = false
  }
}

function reloadApp(): void {
  window.location.reload()
}

function refreshAll(): void {
  error.value = ''
  notice.value = ''
  void loadView().then(() => loadHistory())
}

onMounted(async () => {
  await loadView()
  if (!unsupported.value) await loadHistory()
})

onBeforeUnmount(() => {
  stopRunPolling()
  stopRestorePolling()
})

watch(() => form.repositoryDir, () => {
  preview.value = null
})
</script>

<template>
  <div class="settings-page-body settings-board backup-page" data-testid="backup-page">
    <div v-if="loading" class="loading-skeleton" aria-hidden="true">
      <div class="loading-skeleton-bar"></div>
      <div class="loading-skeleton-line"></div>
      <div class="loading-skeleton-line"></div>
    </div>

    <section v-else-if="unsupported" class="settings-card settings-section" data-testid="backup-unsupported">
      <div class="sec-head"><div class="sec-title">服务端备份</div></div>
      <div class="form-note">{{ unsupported }}</div>
    </section>

    <template v-else>
      <div v-if="error || notice || configError" class="backup-messages">
        <ErrorBanner :message="error || configError" />
        <div v-if="notice" class="backup-notice" role="status" data-testid="backup-notice">{{ notice }}</div>
      </div>

      <!-- 状态卡 -->
      <section class="settings-card settings-section" data-testid="backup-status-card">
        <div class="sec-head">
          <div class="sec-title">服务端备份<span class="sec-sub">数据保存在服务器上的 Git 仓库，所有客户端共用</span></div>
          <div class="backup-actions">
            <button type="button" class="btn-sm" data-testid="backup-refresh" :disabled="busy" @click="refreshAll">
              刷新
            </button>
            <button
              type="button"
              class="btn-sm"
              data-testid="backup-verify"
              :disabled="busy || verifying || !repoReady"
              @click="onVerify"
            >
              {{ verifying ? '校验中…' : '校验备份' }}
            </button>
            <button
              type="button"
              class="send-btn settings-primary"
              data-testid="backup-run-now"
              :disabled="busy || !repoReady"
              @click="onRunNow"
            >
              {{ running ? '正在备份…' : '立即备份' }}
            </button>
          </div>
        </div>

        <div class="backup-status-grid">
          <div>
            <span class="backup-label">备份目录</span>
            <span class="backup-value backup-path" data-testid="backup-repo-state">
              {{ form.repositoryDir || '未设置' }}
            </span>
            <span class="backup-sub">
              状态：{{
                repoState === 'managed' ? '已初始化' :
                repoState === 'unconfigured' ? '未配置' :
                repoState === 'error' ? '异常' : '未就绪'
              }}
              <template v-if="view?.repository?.message"> · {{ view.repository.message }}</template>
            </span>
          </div>
          <div>
            <span class="backup-label">上次成功</span>
            <span class="backup-value" data-testid="backup-last-success">
              {{ fmtTime(view?.schedule?.last_success_at) }}
            </span>
            <span v-if="view?.repository?.latest_tag" class="backup-sub">
              最新版本：{{ view.repository.latest_tag }}
            </span>
          </div>
          <div>
            <span class="backup-label">下次自动备份</span>
            <span class="backup-value" data-testid="backup-next-run">
              {{ view?.schedule?.enabled ? fmtTime(view?.schedule?.next_run_at) : '未启用' }}
            </span>
            <span class="backup-sub">按北京时间执行；默认 03:17 避开夜间整理</span>
          </div>
          <div>
            <span class="backup-label">仓库占用 / 可用空间</span>
            <span class="backup-value">
              {{ fmtBytes(view?.repository?.usage?.bytes) }}
            </span>
            <span class="backup-sub">
              可用 {{ fmtBytes(view?.repository?.usage?.free_bytes ?? view?.repository?.free_bytes) }}
              · {{ view?.repository?.snapshots_count ?? 0 }} 个版本
            </span>
          </div>
        </div>

        <div v-if="view?.schedule?.last_failure" class="backup-failure" data-testid="backup-last-failure">
          上次失败：{{ fmtTime(view.schedule.last_failure.ts) }} · {{ view.schedule.last_failure.error || '未知原因' }}
        </div>
        <div v-if="runLabel" class="backup-running" data-testid="backup-running">{{ runLabel }}</div>
        <div v-if="gitInfo && !gitInfo.available" class="backup-failure" data-testid="backup-git-unavailable">
          服务器 Git 不可用：{{ gitInfo.message || '请安装 git 2.30 及以上版本' }}
        </div>
        <div v-if="view?.last_verify" class="form-note">
          最近校验：{{ fmtTime(view.last_verify.verified_at) }}（{{ view.last_verify.tag || '无版本' }}）
        </div>
        <div class="form-note">
          备份只保存在当前服务端的备份目录中；不包含模型/语音/MCP 设置与密钥，恢复后需要重新配置。
        </div>
      </section>

      <!-- 恢复状态 -->
      <section
        v-if="restoreLabel || restoreState.state !== 'idle'"
        class="settings-card settings-section backup-restore-card"
        data-testid="backup-restore-state"
      >
        <div class="sec-head"><div class="sec-title">恢复状态</div></div>
        <div class="backup-value">{{ restoreLabel }}</div>
        <div v-if="restoreState.snapshot" class="form-note">
          目标版本：{{ restoreState.snapshot }}
          <template v-if="restoreState.safety_tag"> · 恢复前安全备份：{{ restoreState.safety_tag }}</template>
        </div>
        <div v-if="restoreState.state === 'succeeded'" class="backup-actions" style="margin-top: 10px">
          <button type="button" class="send-btn settings-primary" data-testid="backup-reload-app" @click="reloadApp">
            刷新应用
          </button>
        </div>
        <div v-if="restoreState.state === 'failed' && restoreState.error" class="backup-failure">
          {{ restoreState.error }}
        </div>
      </section>

      <!-- 设置卡 -->
      <section class="settings-card settings-section" data-testid="backup-settings-card">
        <div class="sec-head">
          <div class="sec-title">备份设置<span class="sec-sub">保存后从下一次备份开始生效</span></div>
        </div>

        <label class="backup-field">
          <span class="backup-label">服务器备份目录（Linux 绝对路径）</span>
          <div class="backup-inline">
            <input
              v-model="form.repositoryDir"
              type="text"
              class="model-select backup-dir-input"
              data-testid="backup-dir-input"
              placeholder="/srv/backups/assistant"
              :disabled="!editable || busy || saving"
            />
            <button
              type="button"
              class="btn-sm"
              data-testid="backup-check-dir"
              :disabled="!form.repositoryDir.trim() || checking || busy || saving"
              @click="onCheckPath"
            >
              {{ checking ? '检查中…' : '检查目录' }}
            </button>
          </div>
          <span class="backup-sub">
            目录会初始化为 Git 仓库（只保存历史记录）。不能放在数据、日志、配置或代码目录内；
            Docker 部署需先挂载宿主机目录并授权 UID 10001。
          </span>
          <div v-if="preview" class="backup-preview" :class="{ bad: !preview.valid }" data-testid="backup-path-preview">
            <template v-if="preview.valid">
              <span>目录状态：{{
                preview.state === 'managed' ? '已初始化备份仓库' :
                preview.state === 'new' ? '新目录（保存时创建）' :
                preview.state === 'empty' ? '空目录（保存时初始化）' :
                preview.state === 'missing_marker' ? '原仓库标记缺失' : preview.state
              }}</span>
              <span>可用空间 {{ fmtBytes(preview.free_bytes) }}</span>
              <span v-if="preview.mount_point">挂载点 {{ preview.mount_point }}</span>
              <span v-if="preview.same_filesystem_as_data" class="backup-warn">与正式数据同一磁盘</span>
              <span v-if="preview.message">{{ preview.message }}</span>
            </template>
            <span v-else>{{ preview.message || '目录不可用' }}</span>
          </div>
        </label>

        <div class="backup-field">
          <div class="row-toggle">
            <div class="tg">
              <div class="tg-label">自动备份</div>
              <div class="tg-sub">到设定时间自动生成一份快照；默认关闭。</div>
            </div>
            <button
              type="button"
              role="switch"
              class="switch"
              :class="{ on: form.scheduleEnabled }"
              :aria-checked="form.scheduleEnabled ? 'true' : 'false'"
              :disabled="!editable || busy || saving"
              data-testid="backup-schedule-switch"
              @click="form.scheduleEnabled = !form.scheduleEnabled"
            >
              <span class="sr-only">{{ form.scheduleEnabled ? '已开启' : '已关闭' }}</span>
            </button>
          </div>
        </div>

        <div class="backup-form-row">
          <label class="backup-field">
            <span class="backup-label">频率</span>
            <select
              v-model="form.frequency"
              class="model-select"
              data-testid="backup-frequency"
              :disabled="!editable || busy || saving"
            >
              <option value="daily">每天</option>
              <option value="weekly">每周</option>
            </select>
          </label>
          <label v-if="form.frequency === 'weekly'" class="backup-field">
            <span class="backup-label">星期</span>
            <select
              v-model.number="form.weekday"
              class="model-select"
              data-testid="backup-weekday"
              :disabled="!editable || busy || saving"
            >
              <option v-for="day in WEEKDAYS" :key="day.value" :value="day.value">{{ day.label }}</option>
            </select>
          </label>
          <label class="backup-field">
            <span class="backup-label">时间（北京时间）</span>
            <input
              v-model="form.time"
              type="time"
              class="model-select"
              data-testid="backup-time"
              :disabled="!editable || busy || saving"
            />
          </label>
          <label class="backup-field">
            <span class="backup-label">保留份数</span>
            <input
              v-model.number="form.retentionKeep"
              type="number"
              min="0"
              max="3650"
              class="model-select backup-number"
              data-testid="backup-retention"
              :disabled="!editable || busy || saving"
            />
            <span class="backup-sub">普通备份保留最近 N 份；0 = 不自动清理。恢复前安全备份不自动清理。</span>
          </label>
        </div>

        <div class="backup-field">
          <div class="backup-category-head">
            <span class="backup-label">要备份的数据类别（默认全选）</span>
            <button
              type="button"
              class="btn-sm"
              data-testid="backup-select-all"
              :disabled="!editable || busy || saving"
              @click="selectAllCategories"
            >
              全选
            </button>
          </div>
          <div class="backup-category-grid" role="group" aria-label="数据类别">
            <label
              v-for="item in categoryOptions"
              :key="item.key"
              class="backup-category"
              :class="{ checked: categoryKeySet().has(item.key) }"
            >
              <input
                type="checkbox"
                :checked="categoryKeySet().has(item.key)"
                :disabled="!editable || busy || saving"
                :data-testid="`backup-category-${item.key}`"
                @change="toggleCategory(item.key)"
              />
              <span class="backup-category-copy">
                <strong>{{ item.name }}</strong>
                <small>{{ item.description }}</small>
              </span>
            </label>
          </div>
          <span class="backup-sub">
            未勾选的数据不进备份；恢复这份备份时，未包含的类别保持当前数据不变。
            服务端身份和删除保护记录始终随备份保存，不在勾选项内。
          </span>
        </div>

        <div class="form-note" v-if="view?.meta?.source === 'explicit' || !editable">
          备份配置当前由服务端环境变量或配置文件管理，客户端只能查看，不能修改。
        </div>
        <div class="backup-actions" style="margin-top: 14px">
          <button
            type="button"
            class="send-btn settings-primary"
            data-testid="backup-save"
            :disabled="!editable || saving || busy"
            @click="onSave"
          >
            {{ saving ? '保存中…' : '保存设置' }}
          </button>
        </div>
      </section>

      <!-- 历史卡 -->
      <section class="settings-card settings-section settings-card--wide" data-testid="backup-history-card">
        <div class="sec-head">
          <div class="sec-title">备份历史与恢复<span class="sec-sub">恢复会替换选中类别并重启服务端，需要确认</span></div>
          <button type="button" class="btn-sm" :disabled="historyLoading || busy" @click="loadHistory">
            {{ historyLoading ? '读取中…' : '刷新历史' }}
          </button>
        </div>

        <div v-if="!history.snapshots.length" class="empty-state" data-testid="backup-history-empty">
          还没有备份版本。设置好备份目录并启用自动备份，或点击「立即备份」创建第一份。
        </div>
        <div v-else class="backup-snapshots">
          <div
            v-for="snap in history.snapshots"
            :key="snap.tag"
            class="backup-snapshot-row"
            data-testid="backup-snapshot-row"
          >
            <div class="backup-snapshot-main">
              <strong>{{ fmtTime(snap.created_at) }}</strong>
              <span class="backup-tag">{{ snap.tag }}</span>
              <span v-if="snap.is_latest" class="backup-badge">最新</span>
              <span v-if="snap.is_safety" class="backup-badge safety">恢复前自动保存</span>
              <span class="backup-sub">{{ categoryNames(snap.categories) }}</span>
            </div>
            <div class="backup-snapshot-meta">
              <span>{{ fmtBytes(snap.bytes) }}</span>
              <span>{{ snap.files?.count ?? '—' }} 个文件</span>
              <button
                type="button"
                class="btn-sm"
                data-testid="backup-restore-button"
                :disabled="busy || !snap.categories?.length"
                @click="openRestore(snap)"
              >
                恢复到此备份
              </button>
            </div>
          </div>
        </div>

        <div class="form-note" style="margin-top: 14px">
          每次成功备份都会在备份目录生成一个 Git 版本；恢复前会自动保存当前数据（恢复前自动保存），
          恢复过程中服务端会短暂重启，桌面端会自动等待重连。恢复后请刷新应用读取新数据。
        </div>
      </section>

      <!-- 保存确认弹窗 -->
      <div v-if="saveDialogOpen" class="backup-modal-mask" role="dialog" aria-modal="true" data-testid="backup-save-dialog">
        <div class="backup-modal">
          <h3>{{ saveDialog.title }}</h3>
          <p v-for="(line, index) in saveDialog.lines" :key="index">{{ line }}</p>
          <div class="backup-modal-actions">
            <button type="button" class="btn-sm" :disabled="saving" data-testid="backup-save-cancel" @click="closeSaveDialog">取消</button>
            <button type="button" class="send-btn settings-primary" :disabled="saving" data-testid="backup-save-confirm" @click="confirmSaveDialog">
              {{ saving ? '保存中…' : '确认并保存' }}
            </button>
          </div>
        </div>
      </div>

      <!-- 恢复确认弹窗 -->
      <div v-if="restoreDialogOpen && restoreTarget" class="backup-modal-mask" role="dialog" aria-modal="true" data-testid="backup-restore-dialog">
        <div class="backup-modal">
          <h3>确认恢复到此备份？</h3>
          <div class="backup-modal-info">
            <div><span>备份时间</span><strong>{{ fmtTime(restoreTarget.created_at) }}</strong></div>
            <div><span>版本标签</span><strong>{{ restoreTarget.tag }}</strong></div>
            <div><span>将替换</span><strong data-testid="backup-restore-replace">{{ restoreReplacedNames }}</strong></div>
            <div><span>保持不变</span><strong data-testid="backup-restore-keep">{{ restoreKeptNames }}</strong></div>
          </div>
          <p>恢复后，上述被替换类别的数据会回到这份备份的时间点，之后的新数据会丢失。</p>
          <p>恢复前会自动把当前数据保存为一份“恢复前安全备份”；服务端会短暂重启，期间连接中断，完成后桌面端会自动重连。</p>
          <p v-if="restoreTarget.is_safety" class="backup-warn">
            这是一份恢复前自动保存的数据；恢复到它等于回退到上一次恢复操作之前。
          </p>
          <label class="backup-check">
            <input v-model="restoreAcknowledged" type="checkbox" data-testid="backup-restore-ack" />
            <span>我已了解会替换现有数据，并确认恢复到这份备份</span>
          </label>
          <div class="backup-modal-actions">
            <button type="button" class="btn-sm" :disabled="restoring" data-testid="backup-restore-cancel" @click="closeRestoreDialog">取消</button>
            <button
              type="button"
              class="send-btn settings-primary"
              :disabled="!restoreAcknowledged || restoring"
              data-testid="backup-restore-confirm"
              @click="confirmRestore"
            >
              {{ restoring ? '正在开始…' : '确认恢复' }}
            </button>
          </div>
        </div>
      </div>
    </template>
  </div>
</template>

<style scoped>
.backup-page { min-width: 0; }
.backup-messages { grid-column: 1 / -1; display: flex; flex-direction: column; gap: 8px; margin-bottom: 12px; }
.backup-notice {
  border: 1px solid var(--border-soft);
  border-radius: 8px;
  padding: 8px 12px;
  color: var(--success, var(--text-body));
  background: var(--card-bg);
  font-size: 12px;
}
.backup-actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.backup-status-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 14px;
  margin-bottom: 10px;
}
.backup-status-grid > div { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.backup-label { color: var(--text-dim); font-size: 12px; }
.backup-value { color: var(--text-hi); font-size: 14px; font-weight: 600; word-break: break-word; }
.backup-path { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
.backup-sub { color: var(--text-dim); font-size: 11px; line-height: 1.6; word-break: break-word; }
.backup-failure {
  margin-top: 8px; padding: 8px 10px; border-radius: 8px;
  border: 1px solid var(--danger, #b45353); color: var(--danger, #e07a7a);
  font-size: 12px; line-height: 1.6;
}
.backup-running {
  margin-top: 8px; padding: 8px 10px; border-radius: 8px;
  border: 1px solid var(--accent-dim, var(--border-soft)); color: var(--accent, var(--text-body));
  font-size: 12px;
}
.backup-field { display: flex; flex-direction: column; gap: 6px; margin-top: 14px; }
.backup-inline { display: flex; gap: 8px; align-items: center; }
.backup-dir-input { flex: 1; min-width: 0; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.backup-form-row { display: flex; flex-wrap: wrap; gap: 14px; }
.backup-form-row > .backup-field { flex: 1 1 150px; min-width: 130px; }
.backup-number { width: 120px; }
.backup-preview {
  display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
  border: 1px solid var(--border-soft); border-radius: 8px; padding: 8px 10px;
  font-size: 12px; color: var(--text-body); background: var(--input-bg);
}
.backup-preview.bad { border-color: var(--danger, #b45353); color: var(--danger, #e07a7a); }
.backup-warn { color: var(--warn, #c08a3e); }
.backup-category-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.backup-category-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 8px; }
.backup-category {
  display: flex; gap: 8px; align-items: flex-start;
  border: 1px solid var(--border-soft); border-radius: 8px; padding: 9px 10px;
  background: var(--input-bg); cursor: pointer;
}
.backup-category.checked { border-color: var(--accent-dim, var(--accent)); }
.backup-category input { margin-top: 3px; }
.backup-category-copy { display: flex; flex-direction: column; gap: 3px; min-width: 0; }
.backup-category-copy strong { font-size: 13px; color: var(--text-hi); font-weight: 600; }
.backup-category-copy small { font-size: 11px; color: var(--text-dim); line-height: 1.5; }
.backup-snapshots { display: flex; flex-direction: column; gap: 8px; }
.backup-snapshot-row {
  display: flex; flex-wrap: wrap; justify-content: space-between; gap: 10px;
  padding: 10px 12px; border: 1px solid var(--border-soft); border-radius: 8px;
  background: var(--input-bg);
}
.backup-snapshot-main { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; min-width: 0; }
.backup-snapshot-meta { display: flex; align-items: center; gap: 10px; color: var(--text-dim); font-size: 12px; }
.backup-tag { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; color: var(--text-body); }
.backup-badge {
  font-size: 10px; padding: 1px 6px; border-radius: 999px;
  border: 1px solid var(--accent-dim, var(--border-soft)); color: var(--accent, var(--text-body));
}
.backup-badge.safety { border-color: var(--warn, #c08a3e); color: var(--warn, #c08a3e); }
.backup-restore-card { border-color: var(--accent-dim, var(--border-soft)); }
.backup-modal-mask {
  position: fixed; inset: 0; z-index: 1000; display: flex; align-items: center; justify-content: center;
  background: rgba(0, 0, 0, 0.55); padding: 20px;
}
.backup-modal {
  width: min(560px, 100%); max-height: 86vh; overflow: auto;
  border: 1px solid var(--border-soft); border-radius: 12px;
  background: var(--card-bg, var(--bg, #1b1c22)); color: var(--text-body);
  padding: 20px; box-shadow: 0 18px 50px rgba(0, 0, 0, 0.4);
}
.backup-modal h3 { margin: 0 0 12px; font-size: 16px; color: var(--text-hi); }
.backup-modal p { font-size: 12px; line-height: 1.7; color: var(--text-body); margin: 8px 0; }
.backup-modal-info { display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; }
.backup-modal-info > div { display: flex; gap: 10px; font-size: 12px; }
.backup-modal-info span { color: var(--text-dim); flex: 0 0 72px; }
.backup-modal-info strong { color: var(--text-hi); font-weight: 600; word-break: break-word; }
.backup-check { display: flex; gap: 8px; align-items: flex-start; margin: 12px 0; font-size: 12px; cursor: pointer; }
.backup-modal-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 14px; }
@media (max-width: 640px) {
  .backup-inline { flex-direction: column; align-items: stretch; }
  .backup-snapshot-row { flex-direction: column; align-items: flex-start; }
}
</style>