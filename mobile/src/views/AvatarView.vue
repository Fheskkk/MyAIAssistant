<script setup lang="ts">
/**
 * 形象页：形象展示 + 状态文案 + 圆形通话按钮。
 *
 * 素材降级链：静态立绘 → 圆形头像 → 名字首字。
 * 当前后端契约没有立绘字段（brand.json / 形象配置只给头像），因此走第二级：
 * 有角色头像就圆形展示，加载失败退回首字；不伪造 Live2D 或图层。
 *
 * 通话跨页签：通话本身由 App 根持有，形象页与对话页共用同一份 call 状态。
 * 点通话启动后切回对话页；通话中回到形象页，圆形按钮变「挂断」，点它结束
 * 通话（对话页同步收起通话面板），返回对话页用底部对话页签。
 */
import { computed, onActivated, ref } from 'vue'

import { avatars, brand } from '../stores/brand'
import { call } from '../call'
import { chat } from '../stores/chat'
import {
  AVATAR_MOTION_TEXT, deriveAvatarMotion, type AvatarMotion,
} from '../avatar/status'

const emit = defineEmits<{
  (event: 'go-chat'): void
  (event: 'open-settings'): void
}>()

const imageFailed = ref(false)
const callBusy = ref(false)
/** 呼吸动画相位起点：切页签回来接着原来的相位，不从头重播。 */
const stageStartedAt = Date.now()
const phaseDelay = ref(0)

const motion = computed<AvatarMotion>(() => deriveAvatarMotion({
  callState: call.state.value,
  callError: call.error.value,
  callInterrupted: call.interrupted.value,
  chatRunning: chat.running,
  chatStreaming: chat.streaming,
  pendingIncomplete: chat.pendingIncomplete,
}))

const motionText = computed(() => AVATAR_MOTION_TEXT[motion.value])
const callActive = computed(() => call.state.value !== 'idle')
const showImage = computed(() => !!avatars.ai && !imageFailed.value)
const initial = computed(() => (brand.ai_name || 'AI').slice(0, 1))

function phaseStyle(): Record<string, string> {
  return { animationDelay: `${phaseDelay.value}s` }
}

onActivated(() => {
  phaseDelay.value = -((Date.now() - stageStartedAt) / 1000)
})

async function onCall(): Promise<void> {
  if (callActive.value) {
    call.stop()
    return
  }
  if (callBusy.value) return
  callBusy.value = true
  try {
    await call.start()
  } finally {
    callBusy.value = false
  }
  // 启动成功才切走；失败留在形象页看错误与重试入口。
  if (call.state.value !== 'idle') emit('go-chat')
}

async function retry(): Promise<void> {
  await onCall()
}
</script>

<template>
  <div class="avatar-page">
    <header class="avatar-header">
      <span class="avatar-title">形象</span>
      <span class="avatar-sub">{{ brand.ai_name }}</span>
    </header>

    <main class="avatar-stage" :class="motion" data-testid="avatar-stage">
      <div class="avatar-orb" :style="phaseStyle()" data-testid="avatar-orb">
        <img
          v-if="showImage"
          :src="avatars.ai"
          :alt="`${brand.ai_name} 的形象`"
          @error="imageFailed = true"
        />
        <span v-else class="avatar-letter" aria-hidden="true">{{ initial }}</span>
      </div>
      <p class="avatar-name">{{ brand.ai_name }}</p>
      <p class="avatar-state" data-testid="avatar-state" role="status">{{ motionText.label }}</p>
      <p v-if="motion === 'failed' && call.error.value" class="avatar-error" data-testid="avatar-error">
        {{ call.error.value }}
      </p>
      <p class="avatar-hint">{{ motionText.hint }}</p>
    </main>

    <footer class="avatar-actions">
      <template v-if="motion === 'failed' && !callActive">
        <div class="avatar-fail-actions">
          <button class="avatar-retry" type="button" data-testid="avatar-retry" @click="retry">
            重试
          </button>
          <button
            class="avatar-check"
            type="button"
            data-testid="avatar-check-service"
            @click="emit('open-settings')"
          >检查语音服务</button>
        </div>
      </template>
      <button
        v-else
        class="avatar-call"
        :class="{ active: callActive }"
        type="button"
        data-testid="avatar-call"
        :aria-label="callActive ? '挂断通话' : '开始语音通话'"
        :disabled="callBusy"
        @click="onCall"
      >
        <svg viewBox="0 0 24 24" width="24" height="24" aria-hidden="true">
          <path
            d="M7.2 3.5 4.4 5.1c-.8.5-1.2 1.4-1 2.3.8 4.2 3.1 8 6.5 10.5 2.4 1.8 5.2 2.8 7.8 2.6.9-.1 1.7-.7 2-1.6l.8-2.4-4.2-1.9-1.5 1.8c-2.5-1.2-4.5-3.2-5.7-5.7l1.8-1.5-1.7-4.2Z"
            fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"
          />
        </svg>
      </button>
      <p class="avatar-call-label">{{ callActive ? '挂断' : '开始通话' }}</p>
    </footer>
  </div>
</template>
