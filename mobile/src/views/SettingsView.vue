<script setup lang="ts">
/**
 * SettingsView ——移动端设置（极简）：服务器连接、外观图标、可选 GitHub 令牌与检查更新。
 * 令牌存放于应用私有 Preferences（v1 取舍，见 stores/settings 注释）。
 */
import { computed, nextTick, onMounted, reactive, ref } from 'vue'

import { getServerVersion, probeConfig, probeIdentity } from '../api/client'
import { call } from '../call'
import { appIconSupported, applyAppIconChoice, getAppIconChoice } from '../appIcon'
import type { AppIconChoice } from '../appIcon'
import { androidCompatibility, parseServerVersion } from '../core/compat'
import { reloadAll, unsentOutboxCount } from '../stores/chat'
import { LAUNCH_TABS, settings, updateSettings } from '../stores/settings'
import type { LaunchTab } from '../stores/settings'
import aiAvatarUrl from '../assets/ai-avatar.png'
import {
  checkLatestRelease,
  downloadAndInstall,
  getAppVersion,
} from '../update'
import type { ReleaseInfo, UpdateCheckResult } from '../update'

const props = defineProps<{ forced?: boolean; focus?: 'about' }>()
const emit = defineEmits<{ (event: 'close'): void }>()
/** 「我的 → 关于」复用同一设置页，进来后滚到「关于」区块。 */
const aboutSection = ref<HTMLElement | null>(null)

const form = reactive({
  serverBase: settings.serverBase,
  apiToken: settings.apiToken,
  githubToken: settings.githubToken,
})

const showApiToken = ref(false)
const showGithubToken = ref(false)

const probeState = ref<'idle' | 'busy' | 'ok' | 'fail'>('idle')
const probeMessage = ref('')
const saveError = ref('')
const savedNotice = ref('')
const baseNotice = ref('')

const appVersion = ref('')
const updateResult = ref<UpdateCheckResult | null>(null)
const updateBusy = ref(false)
const updateMessage = ref('')
const installing = ref(false)

const iconSupported = appIconSupported()
const iconChoice = ref<AppIconChoice>('default')
const iconBusy = ref(false)
const iconMessage = ref('')

/** 冷启动首页：只影响冷启动；从后台切回保持当前页与草稿，不改这里。 */
const launchTab = ref<LaunchTab>(settings.launchTab || 'chat')
const launchMessage = ref('')

async function onLaunchTabChange(event: Event): Promise<void> {
  const value = (event.target as HTMLSelectElement).value as LaunchTab
  launchTab.value = value
  launchMessage.value = ''
  try {
    await updateSettings({ launchTab: value })
    launchMessage.value = '已保存：下次冷启动从这个页签进入'
  } catch (error) {
    launchMessage.value = `保存失败：${error instanceof Error ? error.message : String(error)}`
  }
}

const canSave = computed(() => !!form.serverBase.trim())

const SERVER_SCHEME_RE = /^https?:\/\//i
const ANY_SCHEME_RE = /^[a-z][a-z0-9+.-]*:\/\//i

interface ServerBaseResult {
  base: string
  /** 是否由用户输入自动补全了 http:// 前缀。 */
  completed: boolean
  error: string
}

function validateServerBase(raw: string): ServerBaseResult {
  const text = raw.trim()
  if (!text) {
    return { base: '', completed: false, error: '请填写服务器地址（如 http://你的服务器地址:8800）' }
  }
  if (ANY_SCHEME_RE.test(text) && !SERVER_SCHEME_RE.test(text)) {
    return { base: '', completed: false, error: '服务器地址必须以 http:// 或 https:// 开头' }
  }
  const completed = !SERVER_SCHEME_RE.test(text)
  const base = completed ? `http://${text}` : text
  try {
    const url = new URL(base)
    if (!url.hostname) throw new Error('missing host')
    return { base, completed, error: '' }
  } catch {
    return { base: '', completed: false, error: '服务器地址格式不正确，请检查后重试' }
  }
}

/** 失焦时自动补全 http:// 并提示，避免用户不知道地址该带协议。 */
function onServerBaseBlur(): void {
  const result = validateServerBase(form.serverBase)
  if (result.error) return
  if (result.completed) {
    form.serverBase = result.base
    baseNotice.value = `已自动补全为 ${result.base}；如需加密连接请手动改为 https://`
  }
}

async function onIconToggle(event: Event): Promise<void> {
  const enabled = (event.target as HTMLInputElement).checked
  const next: AppIconChoice = enabled ? 'ai' : 'default'
  const previous = iconChoice.value
  if (next === previous || iconBusy.value) return
  iconBusy.value = true
  iconMessage.value = ''
  iconChoice.value = next
  try {
    await applyAppIconChoice(next)
    iconMessage.value = next === 'ai'
      ? '已切换为 AI 头像；桌面图标可能需要几秒或重新进入桌面后刷新。'
      : '已恢复出厂图标。'
  } catch (error) {
    iconChoice.value = previous
    iconMessage.value = `图标设置失败：${error instanceof Error ? error.message : String(error)}`
  } finally {
    iconBusy.value = false
  }
}

async function onProbe(): Promise<void> {
  if (probeState.value === 'busy') return
  const target = validateServerBase(form.serverBase)
  if (target.error) {
    probeState.value = 'fail'
    probeMessage.value = target.error
    return
  }
  if (target.completed) {
    form.serverBase = target.base
    baseNotice.value = `已自动补全为 ${target.base}；如需加密连接请手动改为 https://`
  }
  probeState.value = 'busy'
  probeMessage.value = '正在测试连接…'
  try {
    const base = target.base
    const token = form.apiToken.trim()
    const config = await probeConfig(base, token)
    const identity = await probeIdentity(base, token)
    const serverId = identity?.server_id ?? ''
    const model = config?.roles?.chat ?? '未绑定'
    let serverVersion = ''
    let versionHint = ''
    try {
      const info = parseServerVersion(await getServerVersion(base, token))
      serverVersion = info.version
      const current = appVersion.value || __APP_VERSION__
      const compat = androidCompatibility(info, current)
      if (!compat.compatible) {
        probeState.value = 'fail'
        probeMessage.value =
          `服务端要求安卓客户端至少 v${compat.requiredVersion}，当前 v${current}，请先升级客户端`
        return
      }
    } catch {
      /* /version 不可达（老服务端）：不阻断连接测试 */
    }
    if (serverVersion) versionHint = ` · 服务端 v${serverVersion}`
    probeState.value = 'ok'
    probeMessage.value =
      `连接成功 · 模型 ${model}${serverId ? ` · 服务器 ${serverId.slice(0, 8)}…` : ''}${versionHint}`
  } catch (error) {
    probeState.value = 'fail'
    probeMessage.value = error instanceof Error ? error.message : String(error)
  }
}

async function onSave(): Promise<void> {
  saveError.value = ''
  const target = validateServerBase(form.serverBase)
  if (target.error) {
    saveError.value = target.error
    return
  }
  if (target.completed) {
    form.serverBase = target.base
    baseNotice.value = `已自动补全为 ${target.base}；如需加密连接请手动改为 https://`
  }
  const base = target.base
  const token = form.apiToken.trim()
  // 切换服务器/令牌 = 切换数据分区：旧分区还有未发送消息时先拦住，
  // 避免用户以为消息会跟着走（它们会留在原服务器分区，不会发到新服务器）。
  if ((base !== settings.serverBase || token !== settings.apiToken)) {
    const unsent = unsentOutboxCount()
    if (unsent > 0) {
      saveError.value =
        `当前服务器还有 ${unsent} 条消息未发送完成；请等待发送完成后再切换，`
        + '切换后这些消息会留在原服务器。'
      return
    }
  }
  // 连接配置变化后旧通话的上下行/鉴权均失效：先释放麦克风，再重建聊天连接。
  if (call.state.value !== 'idle') call.stop()
  await updateSettings({
    serverBase: base,
    apiToken: token,
    githubToken: form.githubToken.trim(),
  })
  await reloadAll()
  savedNotice.value = '已保存'
  if (!props.forced) emit('close')
}

/**
 * 更新令牌不经过“保存”按钮：用户通常只在应用更新卡片内检查/安装。
 * 失焦或检查更新前自动持久化，避免每次进入设置重新粘贴。
 * 存储写入失败不阻断后续检查（内存态仍生效）；返回是否成功落盘。
 */
async function persistGithubToken(): Promise<boolean> {
  const token = form.githubToken.trim()
  if (token === settings.githubToken) return true
  try {
    await updateSettings({ githubToken: token })
    return true
  } catch {
    return false
  }
}

async function onCheckUpdate(): Promise<void> {
  if (updateBusy.value) return
  updateBusy.value = true
  updateMessage.value = '正在检查更新…'
  updateResult.value = null
  try {
    if (!(await persistGithubToken())) {
      updateMessage.value = '检查失败，请稍后再试'
      return
    }
    const result = await checkLatestRelease(form.githubToken.trim())
    updateResult.value = result
    if (!result.ok) updateMessage.value = result.error
    else if (result.hasUpdate) updateMessage.value = `发现新版本 v${result.release.version}`
    else updateMessage.value = '当前已是最新版本'
  } catch {
    // 存储写入或版本查询抛错：必须落到失败提示，不能卡在“正在检查更新…”
    updateMessage.value = '检查失败，请稍后再试'
  } finally {
    updateBusy.value = false
  }
}

async function onDownloadInstall(): Promise<void> {
  const result = updateResult.value
  if (!result || !result.ok) return
  const release: ReleaseInfo = result.release
  updateBusy.value = true
  installing.value = true
  updateMessage.value = '正在下载安装包…'
  try {
    await downloadAndInstall(release, form.githubToken.trim())
    updateMessage.value = '已拉起系统安装器，请按系统提示完成安装'
  } catch (error) {
    updateMessage.value = `安装失败：${error instanceof Error ? error.message : String(error)}`
  } finally {
    installing.value = false
    updateBusy.value = false
  }
}

onMounted(async () => {
  appVersion.value = await getAppVersion()
  if (iconSupported) iconChoice.value = await getAppIconChoice()
  if (props.focus === 'about') {
    await nextTick()
    aboutSection.value?.scrollIntoView({ block: 'start' })
  }
})
</script>

<template>
  <div class="settings-shell">
    <header class="settings-header">
      <button v-if="!props.forced" class="icon-btn" aria-label="返回" @click="emit('close')">←</button>
      <span class="settings-title">设置</span>
      <span class="settings-version">v{{ appVersion }}</span>
    </header>

    <main class="settings-body">
      <div v-if="props.forced" class="setup-hint">
        首次使用：填写后端服务器地址与访问令牌后开始使用；对话与账本共用此连接。
        <div class="setup-sub">
          服务端需配置 ASSISTANT_ENABLE_WEB=1、ASSISTANT_WEB_HOST=0.0.0.0、
          ASSISTANT_API_TOKEN，并将手机来源加入 ASSISTANT_WEB_CORS_ORIGINS（http://localhost）。
        </div>
      </div>

      <section class="card">
        <h2>服务器连接</h2>
        <label class="field">
          <span>服务器地址</span>
          <input
            v-model="form.serverBase"
            type="url"
            inputmode="url"
            autocomplete="off"
            placeholder="http://你的服务器地址:8800"
            @blur="onServerBaseBlur"
          />
        </label>
        <p v-if="baseNotice" class="probe ok" role="status">{{ baseNotice }}</p>
        <label class="field">
          <span>访问令牌（ASSISTANT_API_TOKEN）</span>
          <div class="token-row">
            <input
              v-model="form.apiToken"
              :type="showApiToken ? 'text' : 'password'"
              autocomplete="off"
              placeholder="粘贴访问令牌"
            />
            <button class="ghost-btn" @click="showApiToken = !showApiToken">
              {{ showApiToken ? '隐藏' : '显示' }}
            </button>
          </div>
        </label>
        <div class="actions">
          <button class="ghost-btn" :disabled="probeState === 'busy'" @click="onProbe">测试连接</button>
          <button class="primary-btn" :disabled="!canSave" @click="onSave">
            {{ savedNotice || '保存' }}
          </button>
        </div>
        <p v-if="probeMessage" class="probe" :class="probeState">{{ probeMessage }}</p>
        <p v-if="saveError" class="probe fail">{{ saveError }}</p>
        <p class="hint">即服务端 .env 中的 ASSISTANT_API_TOKEN；仅保存在本机应用私有存储，局域网明文 HTTP 请确保网络可信。</p>
      </section>

      <section v-if="iconSupported" class="card" data-testid="app-icon-settings">
        <h2>外观与图标</h2>
        <div class="icon-setting">
          <img class="icon-preview" :src="aiAvatarUrl" alt="内置 AI 头像预览" />
          <label class="switch-row">
            <span>
              <span class="switch-title">使用 AI 头像作为 APP 图标</span>
              <span class="hint icon-hint">
                使用 APP 内置头像，可在出厂图标与 AI 头像之间切换；不会随服务器或当前形象换头像自动更新。
              </span>
            </span>
            <input
              type="checkbox"
              role="switch"
              :checked="iconChoice === 'ai'"
              :disabled="iconBusy"
              aria-label="使用 AI 头像作为 APP 图标"
              @change="onIconToggle"
            />
          </label>
        </div>
        <p v-if="iconMessage" class="probe" role="status">{{ iconMessage }}</p>
      </section>

      <section v-if="!props.forced" class="card" data-testid="launch-tab-settings">
        <h2>启动与导航</h2>
        <label class="field">
          <span>冷启动首页</span>
          <select class="field-select" :value="launchTab" @change="onLaunchTabChange">
            <option v-for="item in LAUNCH_TABS" :key="item.key" :value="item.key">
              {{ item.label }}
            </option>
          </select>
        </label>
        <p class="hint">
          只影响冷启动（彻底退出后重新打开）；从后台切回会保持当前页、滚动位置和未发送草稿。
          从账本图标或桌面小部件启动时仍直接进入记账。
        </p>
        <p v-if="launchMessage" class="probe" role="status">{{ launchMessage }}</p>
      </section>

      <section class="card">
        <h2>应用更新</h2>
        <label class="field">
          <span>GitHub 只读令牌（可选，公开仓库无需填写）</span>
          <div class="token-row">
            <input
              v-model="form.githubToken"
              :type="showGithubToken ? 'text' : 'password'"
              autocomplete="off"
              placeholder="粘贴 GitHub 只读令牌"
              @change="persistGithubToken"
            />
            <button class="ghost-btn" @click="showGithubToken = !showGithubToken">
              {{ showGithubToken ? '隐藏' : '显示' }}
            </button>
          </div>
        </label>
        <div class="actions">
          <button class="ghost-btn" :disabled="updateBusy" @click="onCheckUpdate">检查更新</button>
          <button
            v-if="updateResult && updateResult.ok && updateResult.hasUpdate"
            class="primary-btn"
            :disabled="updateBusy"
            @click="onDownloadInstall"
          >
            {{ installing ? '正在下载并安装…' : '下载并安装' }}
          </button>
        </div>
        <p v-if="updateMessage" class="probe">{{ updateMessage }}</p>
        <p v-if="updateResult && updateResult.ok && updateResult.hasUpdate" class="release-notes">
          {{ updateResult.release.notes.slice(0, 300) }}{{ updateResult.release.notes.length > 300 ? '…' : '' }}
        </p>
        <p class="hint">当前版本 v{{ appVersion }} · 更新从 GitHub 仓库获取（更新清单与安装包），公开仓库无需令牌；填写只读令牌（Contents: Read）可提高 API 限额，令牌会自动保存在本机，无需重复输入。</p>
      </section>

      <section ref="aboutSection" class="card about" data-testid="settings-about">
        <h2>关于</h2>
        <p class="hint">
          MyAIAssistant 安卓客户端（极简对话版）。数据以服务器端事件流为唯一真值：
          断线、切后台、杀进程后重新打开都会与服务器自动对账，不丢消息、不重复。
        </p>
      </section>
    </main>
  </div>
</template>
