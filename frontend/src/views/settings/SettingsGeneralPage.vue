<script setup lang="ts">
import { computed, onMounted } from 'vue'
import { setVoiceAutoplay, voiceAutoplay } from '../../stores/voice'
import {
  installPendingUpdate,
  loadUpdaterInfo,
  manualUpdateCheck,
  updater,
  updaterProgress,
} from '../../stores/updater'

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

onMounted(() => {
  void loadUpdaterInfo()
})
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

      <div class="form-note" style="margin-top: 16px">
        公开仓库的 Release 更新无需令牌：检查与下载均匿名进行，安装包仍做签名校验。
      </div>
    </section>
  </div>
</template>
