<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { Capacitor } from '@capacitor/core'
import {
  downloadExport, downloadTemplate, importAccountingFile,
} from '../../api/accounting'
import { categories, reloadAll, revision } from '../../stores/accounting'
import { categoryGroups } from '../categories'
import { currentMonth, shiftMonth, todayIso } from '../format'
import { shareAccountingFile } from '../files'
import { readLockEnabled, setLockEnabled } from '../lock'
import { checkLatestRelease, downloadAndInstall, getAppVersion } from '../../update'
import type { ReleaseInfo } from '../../update'
import { settings } from '../../stores/settings'

const emit = defineEmits<{ categories: []; settings: []; close: []; imported: [] }>()
const busy = ref(false)
const message = ref('')
const errorText = ref('')
const lockEnabled = ref(false)
const showExport = ref(false)
const exportStart = ref(shiftMonth(currentMonth(), -12) + '-01')
const exportEnd = ref(todayIso())
const fileInput = ref<HTMLInputElement | null>(null)
const pendingFile = ref<File | null>(null)
const appVersion = ref('')
const updateState = ref('')
const availableRelease = ref<ReleaseInfo | null>(null)
const installing = ref(false)
const releaseNotes = ref('')

const expenseGroups = computed(() => categoryGroups(categories.value, 'EXPENSE').length)
const incomeGroups = computed(() => categoryGroups(categories.value, 'INCOME').length)
const exportInvalid = computed(() => exportStart.value > exportEnd.value)

onMounted(async () => {
  lockEnabled.value = await readLockEnabled()
  appVersion.value = await getAppVersion()
  await checkUpdate()
})

async function toggleLock(event: Event): Promise<void> {
  const enabled = (event.target as HTMLInputElement).checked
  lockEnabled.value = enabled
  try {
    await setLockEnabled(enabled)
  } catch (e) {
    lockEnabled.value = !enabled
    errorText.value = e instanceof Error ? e.message : String(e)
  }
}

function chooseImport(): void {
  fileInput.value?.click()
}

async function onFile(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0] || null
  input.value = ''
  pendingFile.value = file
}

async function confirmImport(): Promise<void> {
  const file = pendingFile.value
  if (!file) return
  busy.value = true
  errorText.value = ''
  try {
    const result = await importAccountingFile(await file.arrayBuffer(), file.name)
    message.value = `已导入 ${result.imported} 条，跳过 ${result.skipped} 条` +
      (result.first_error ? `；${result.first_error}` : '')
    pendingFile.value = null
    revision.value += 1
    await reloadAll()
    emit('imported')
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}

async function template(format: 'csv' | 'xlsx'): Promise<void> {
  busy.value = true
  errorText.value = ''
  try {
    const file = await downloadTemplate(format)
    const result = await shareAccountingFile(file, `分享 ${format.toUpperCase()} 模板`)
    message.value = result === 'downloaded' ? `${format.toUpperCase()} 模板已下载` : '模板已分享'
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}

async function exportCsv(): Promise<void> {
  if (exportInvalid.value) return
  busy.value = true
  errorText.value = ''
  try {
    const file = await downloadExport(exportStart.value, exportEnd.value)
    const result = await shareAccountingFile(file, '导出账本 CSV')
    message.value = result === 'downloaded' ? 'CSV 已下载' : 'CSV 已导出并分享'
    showExport.value = false
  } catch (e) {
    errorText.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}

async function checkUpdate(): Promise<ReleaseInfo | null> {
  updateState.value = '正在检查…'
  const result = await checkLatestRelease(settings.githubToken)
  if (!result.ok) {
    updateState.value = result.error
    return null
  }
  if (result.hasUpdate) {
    availableRelease.value = result.release
    releaseNotes.value = result.release.notes || ''
    updateState.value = `发现新版本 ${result.release.version}，点击更新`
    return result.release
  }
  updateState.value = '已是最新版本'
  return null
}

async function showUpdate(): Promise<void> {
  if (availableRelease.value) {
    if (window.confirm(`发现新版本 ${availableRelease.value.version}，是否下载并安装？\n\n${releaseNotes.value.slice(0, 800)}`)) {
      await installUpdate()
    }
  } else {
    const release = await checkUpdate()
    if (release && window.confirm(
      `发现新版本 ${release.version}，是否下载并安装？`,
    )) await installUpdate()
  }
}

async function installUpdate(): Promise<void> {
  if (!availableRelease.value || installing.value) return
  if (!Capacitor.isNativePlatform()) {
    updateState.value = '浏览器调试环境不支持安装，请在安卓 APP 内使用'
    return
  }
  installing.value = true
  try {
    updateState.value = '正在下载安装包…'
    await downloadAndInstall(availableRelease.value, settings.githubToken)
    updateState.value = '下载完成，请在系统界面确认安装'
  } catch (e) {
    updateState.value = e instanceof Error ? e.message : String(e)
  } finally {
    installing.value = false
  }
}
</script>

<template>
  <section class="l-page">
    <div class="l-title-row"><h1>我的</h1></div>
    <div class="l-scroll">
      <p v-if="message" class="l-notice" @click="message = ''">{{ message }}</p>
      <p v-if="errorText" class="l-error">{{ errorText }}</p>

      <h2 class="group-label">记账</h2>
      <div class="l-card menu-card">
        <button class="menu-row" @click="emit('categories')">
          <span class="menu-icon">🏷️</span>
          <span class="menu-copy"><strong>分类管理</strong><small>支出 {{ expenseGroups }} 组 · 收入 {{ incomeGroups }} 组</small></span>
          <span class="l-faint">›</span>
        </button>
      </div>

      <h2 class="group-label">数据</h2>
      <div class="l-card menu-card">
        <button class="menu-row" :disabled="busy" @click="chooseImport">
          <span class="menu-icon">📥</span>
          <span class="menu-copy"><strong>导入 CSV / Excel</strong><small>支持 .xlsx 与 .csv，重复导入不会自动去重</small></span>
          <span class="l-faint">›</span>
        </button>
        <button class="menu-row" :disabled="busy" @click="showExport = true">
          <span class="menu-icon">📤</span>
          <span class="menu-copy"><strong>导出 CSV</strong><small>选择起止日期，导出后可直接分享</small></span>
          <span class="l-faint">›</span>
        </button>
        <button class="menu-row" :disabled="busy" @click="template('csv')">
          <span class="menu-icon">📄</span>
          <span class="menu-copy"><strong>分享 CSV 模板</strong><small>Excel / WPS 可直接打开</small></span>
          <span class="l-faint">›</span>
        </button>
        <button class="menu-row" :disabled="busy" @click="template('xlsx')">
          <span class="menu-icon">📊</span>
          <span class="menu-copy"><strong>分享 Excel 模板</strong><small>.xlsx，第一个工作表</small></span>
          <span class="l-faint">›</span>
        </button>
      </div>

      <h2 class="group-label">安全与连接</h2>
      <div class="l-card menu-card">
        <label class="menu-row">
          <span class="menu-icon">🔒</span>
          <span class="menu-copy"><strong>应用锁</strong><small>进入账本时验证指纹 / 系统锁屏</small></span>
          <input type="checkbox" :checked="lockEnabled" @change="toggleLock" />
        </label>
        <button class="menu-row" @click="emit('settings')">
          <span class="menu-icon">🔗</span>
          <span class="menu-copy"><strong>服务器与访问令牌</strong><small>与 AI 对话共用同一连接配置</small></span>
          <span class="l-faint">›</span>
        </button>
      </div>

      <h2 class="group-label">关于</h2>
      <div class="l-card menu-card">
        <div class="menu-row">
          <span class="menu-icon">ℹ️</span>
          <span class="menu-copy"><strong>版本</strong><small>{{ appVersion }} · 账本数据保存在你的服务器</small></span>
        </div>
        <button class="menu-row" @click="showUpdate">
          <span class="menu-icon">🔄</span>
          <span class="menu-copy"><strong>检查更新</strong><small>{{ updateState || '点击检查新版本' }}</small></span>
          <span class="l-faint">›</span>
        </button>
        <button class="menu-row" @click="emit('close')">
          <span class="menu-icon">💬</span>
          <span class="menu-copy"><strong>返回对话</strong><small>回到 MyAIAssistant 主对话</small></span>
          <span class="l-faint">›</span>
        </button>
      </div>
    </div>

    <input ref="fileInput" type="file" accept=".csv,.xlsx,text/csv,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" hidden @change="onFile" />

    <div v-if="pendingFile" class="l-dialog-wrap" @click.self="pendingFile = null">
      <section class="l-dialog" role="dialog" aria-modal="true" aria-label="确认导入">
        <h3 style="margin:0 0 8px;font-size:16px">导入外部文件</h3>
        <p style="font-size:13px;word-break:break-all">{{ pendingFile.name }}</p>
        <p class="l-muted" style="font-size:12px;line-height:1.7">
          确认将此文件中的账目导入吗？重复导入会生成新记录，且不会自动去重。
        </p>
        <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:12px">
          <button class="l-text-btn" @click="pendingFile = null">取消</button>
          <button class="l-primary-btn" :disabled="busy" @click="confirmImport">{{ busy ? '导入中…' : '确认导入' }}</button>
        </div>
      </section>
    </div>

    <div v-if="showExport" class="l-dialog-wrap" @click.self="showExport = false">
      <section class="l-dialog" role="dialog" aria-modal="true" aria-label="导出账单">
        <h3 style="margin:0 0 10px;font-size:16px">导出账单</h3>
        <label class="l-field-label">开始日期<input v-model="exportStart" type="date" class="l-text-input" /></label>
        <label class="l-field-label">结束日期<input v-model="exportEnd" type="date" class="l-text-input" /></label>
        <p v-if="exportInvalid" class="l-danger" style="font-size:12px">开始日期不能晚于结束日期</p>
        <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:14px">
          <button class="l-text-btn" @click="showExport = false">取消</button>
          <button class="l-primary-btn" :disabled="busy || exportInvalid" @click="exportCsv">导出并分享</button>
        </div>
      </section>
    </div>
  </section>
</template>

<style scoped>
.group-label { margin: 10px 17px 4px; font-size: 10.5px; color: var(--l-sub); font-weight: 500; }
.menu-card { padding: 0; overflow: hidden; }
.menu-row {
  width: 100%; display: flex; align-items: center; gap: 12px;
  padding: 11px 16px; text-align: left;
}
.menu-row + .menu-row { border-top: 1px solid var(--l-line-soft); }
.menu-icon {
  width: 34px; height: 34px; flex: none; display: grid; place-items: center;
  border-radius: 11px; background: var(--l-primary-container); font-size: 17px;
}
.menu-copy { flex: 1; min-width: 0; }
.menu-copy strong { display: block; font-size: 13.5px; font-weight: 600; }
.menu-copy small { display: block; margin-top: 2px; font-size: 11px; color: var(--l-sub); line-height: 1.45; }
.menu-row input[type='checkbox'] { width: 22px; height: 22px; accent-color: var(--l-primary); }
</style>
