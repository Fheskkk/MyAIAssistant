<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { setVoiceAutoplay, voiceAutoplay } from '../../stores/voice'
import {
  clearUpdaterToken,
  installPendingUpdate,
  loadUpdaterInfo,
  manualUpdateCheck,
  saveUpdaterToken,
  updater,
  updaterProgress,
} from '../../stores/updater'

const tokenDraft = ref('')
const showToken = ref(false)
const tokenBusy = ref(false)
const tokenNotice = ref('')
const tokenNoticeVisible = ref(false)
const tokenError = ref('')
let tokenNoticeHideTimer: ReturnType<typeof setTimeout> | null = null
let tokenNoticeClearTimer: ReturnType<typeof setTimeout> | null = null

function stopTokenNoticeTimers(): void {
  if (tokenNoticeHideTimer !== null) {
    clearTimeout(tokenNoticeHideTimer)
    tokenNoticeHideTimer = null
  }
  if (tokenNoticeClearTimer !== null) {
    clearTimeout(tokenNoticeClearTimer)
    tokenNoticeClearTimer = null
  }
}

function clearTokenNotice(): void {
  stopTokenNoticeTimers()
  tokenNoticeVisible.value = false
  tokenNotice.value = ''
}

/** 成功提示展示 4 秒后渐隐并移除，避免一直停留在设置卡片里。 */
function showTokenNotice(text: string): void {
  stopTokenNoticeTimers()
  tokenNotice.value = text
  tokenNoticeVisible.value = true
  tokenNoticeHideTimer = setTimeout(() => {
    tokenNoticeHideTimer = null
    tokenNoticeVisible.value = false
    tokenNoticeClearTimer = setTimeout(() => {
      tokenNotice.value = ''
      tokenNoticeClearTimer = null
    }, 200)
  }, 4000)
}

const updateBusy = computed(() =>
  ['checking', 'downloading', 'installing'].includes(updater.phase),
)

const updateStatus = computed<string>(() => {
  if (!updater.available) return '仅桌面客户端支持更新。'
  switch (updater.phase) {
    case 'checking':
      return '正在检查更新…'
    case 'available':
      return `发现新版本 v${updater.version}。`
    case 'up-to-date':
      return '当前已是最新版本。'
    case 'downloading':
      return updaterProgress.value === null
        ? '正在下载更新…'
        : `正在下载更新（${updaterProgress.value}%）…`
    case 'installing':
      return '正在安装，应用即将自动重启…'
    case 'failed':
      return updater.error ? `更新失败：${updater.error}` : '更新失败。'
    default:
      return '尚未检查更新；客户端启动时会自动检查。'
  }
})

async function onSaveToken(): Promise<void> {
  tokenError.value = ''
  clearTokenNotice()
  const token = tokenDraft.value.trim()
  if (!token) {
    tokenError.value = '请填写 GitHub 只读令牌。'
    return
  }
  tokenBusy.value = true
  try {
    const error = await saveUpdaterToken(token)
    if (error) {
      tokenError.value = error
      return
    }
    tokenDraft.value = ''
    showTokenNotice('令牌已保存')
    await manualUpdateCheck()
  } finally {
    tokenBusy.value = false
  }
}

async function onClearToken(): Promise<void> {
  tokenError.value = ''
  clearTokenNotice()
  tokenBusy.value = true
  try {
    const error = await clearUpdaterToken()
    if (error) {
      tokenError.value = error
      return
    }
    showTokenNotice('令牌已清除')
  } finally {
    tokenBusy.value = false
  }
}

onMounted(() => {
  void loadUpdaterInfo()
})

onUnmounted(stopTokenNoticeTimers)
</script>

<template>
  <div class="settings-page-body settings-board">
    <section class="settings-card settings-section">
      <div class="sec-head"><div class="sec-title">语音<span class="sec-sub">本机播放偏好</span></div></div>
      <div class="row-toggle">
        <div class="tg"><div class="tg-label">语音自动播放</div><div class="tg-sub">AI 助手回复后自动朗读；关闭后仍保留可手动回放的播放条。</div></div>
        <button
          type="button"
          role="switch"
          data-testid="setting-autoplay"
          :aria-checked="voiceAutoplay ? 'true' : 'false'"
          :aria-label="voiceAutoplay ? '关闭语音自动播放' : '开启语音自动播放'"
          class="switch"
          :class="{ on: voiceAutoplay }"
          @click="setVoiceAutoplay(!voiceAutoplay)"
        ><span class="sr-only">{{ voiceAutoplay ? '已开启' : '已关闭' }}</span></button>
      </div>
      <div class="form-note">此偏好只保存在当前设备，不会修改后端语音渠道配置。</div>
    </section>

    <section class="settings-card settings-section" data-testid="settings-updater">
      <div class="sec-head">
        <div class="sec-title">关于与更新<span class="sec-sub">GitHub Release · 签名校验</span></div>
        <button
          type="button"
          class="btn-sm"
          data-testid="updater-check"
          :disabled="updateBusy || !updater.available"
          @click="manualUpdateCheck"
        >
          {{ updater.phase === 'checking' ? '检查中…' : '检查更新' }}
        </button>
      </div>

      <div class="form-note">当前版本 v{{ updater.currentVersion || '—' }}</div>
      <div class="form-note" data-testid="updater-status" :data-phase="updater.phase">
        {{ updateStatus }}
      </div>
      <div v-if="updater.phase === 'downloading'" class="update-progress">
        <div class="update-progress-bar" :style="{ width: `${updaterProgress ?? 0}%` }" />
      </div>
      <div v-if="updater.phase === 'available'" class="f-row" style="margin-top: 10px">
        <button
          type="button"
          class="send-btn settings-primary"
          data-testid="updater-install"
          @click="installPendingUpdate"
        >
          立即更新到 v{{ updater.version }}
        </button>
      </div>

      <div class="f-row" style="margin-top: 16px">
        <label class="f-label" for="updater-token">更新访问令牌（可选）<span class="mono">github token</span></label>
        <div class="f-ctrl">
          <input
            id="updater-token"
            v-model="tokenDraft"
            data-testid="updater-token"
            :type="showToken ? 'text' : 'password'"
            class="input mono"
            :placeholder="updater.tokenConfigured ? '已配置；留空可保持不变' : '可选：github_pat_…'"
            autocomplete="off"
            @input="clearTokenNotice(); tokenError = ''"
          />
          <button
            type="button"
            class="btn-sm eye"
            data-testid="updater-token-toggle"
            :aria-pressed="showToken ? 'true' : 'false'"
            @click="showToken = !showToken"
          >{{ showToken ? '隐藏' : '显示' }}</button>
        </div>
        <p class="f-hint">
          公开仓库无需令牌即可检查与下载更新；填写 <span class="mono">Contents: Read-only</span> 只读令牌可提高 GitHub API 限额。
          令牌只保存在本机配置目录，不进入源码仓库与浏览器存储。
        </p>
        <p v-if="updater.tokenPath" class="f-hint mono" data-testid="updater-token-path">
          令牌文件：{{ updater.tokenPath }}
        </p>
      </div>
      <div class="f-ctrl" style="margin-top: 8px">
        <button
          type="button"
          class="send-btn settings-primary"
          data-testid="updater-token-save"
          :disabled="tokenBusy"
          @click="onSaveToken"
        >保存令牌并检查</button>
        <button
          v-if="updater.tokenConfigured"
          type="button"
          class="btn-sm"
          data-testid="updater-token-clear"
          :disabled="tokenBusy"
          @click="onClearToken"
        >清除令牌</button>
        <span
          v-if="tokenNotice"
          class="rc-saved"
          :class="{ show: tokenNoticeVisible }"
          data-testid="updater-token-notice"
          role="status"
        >{{ tokenNotice }}</span>
      </div>
      <p v-if="tokenError" class="f-hint err" data-testid="updater-token-error">{{ tokenError }}</p>
    </section>
  </div>
</template>
