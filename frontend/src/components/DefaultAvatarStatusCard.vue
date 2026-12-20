<script setup lang="ts">
/**
 * DefaultAvatarStatusCard ——「日和」内置形象下载状态卡（设置 → 外观 → 形象）。
 *
 * 只在需要用户知情/操作时出现：下载中（进度）、失败（原因 + 重试/跳过）、
 * 已跳过（可重新下载）、服务端已自动激活（如实说明）。idle / disabled / ready
 * （未自动激活）不渲染任何打扰性提示。组件只读 store 事实，永不调用形象切换。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  DEFAULT_AVATAR_POLL_MS,
  defaultAvatarLoading,
  defaultAvatarQueryError,
  defaultAvatarStatus,
  defaultAvatarUnsupported,
  describeDefaultAvatarFailure,
  formatDefaultAvatarBytes,
  refreshDefaultAvatarStatus,
  retryDefaultAvatar,
  skipDefaultAvatar,
  startDefaultAvatarPolling,
  stopDefaultAvatarPolling,
  type DefaultAvatarStatus,
} from '../stores/defaultAvatar'

const props = withDefaults(defineProps<{ pollIntervalMs?: number }>(), {
  pollIntervalMs: DEFAULT_AVATAR_POLL_MS,
})
const emit = defineEmits<{ ready: [DefaultAvatarStatus] }>()

const DEFAULT_LABEL = '日和'

const actionBusy = ref<'' | 'retry' | 'skip'>('')
const actionError = ref('')
const refreshBusy = ref(false)

const status = computed(() => defaultAvatarStatus.value)
const state = computed(() => status.value?.state ?? '')
const avatarLabel = computed(() => status.value?.display_name || DEFAULT_LABEL)
const removedByUser = computed(() => status.value?.removed_by_user === true)
const visible = computed(() => {
  if (defaultAvatarUnsupported.value) return false
  const current = status.value
  if (!current) return Boolean(defaultAvatarQueryError.value)
  if (current.state === 'downloading' || current.state === 'failed' || current.state === 'skipped') {
    return true
  }
  return current.state === 'ready' && current.auto_activated
})

const title = computed(() => {
  switch (state.value) {
    case 'downloading':
      return `正在下载内置形象「${avatarLabel.value}」`
    case 'failed':
      return `内置形象「${avatarLabel.value}」下载未完成`
    case 'skipped':
      return removedByUser.value
        ? `内置形象「${avatarLabel.value}」已删除`
        : `已跳过内置形象「${avatarLabel.value}」`
    case 'ready':
      return `内置形象「${avatarLabel.value}」已就绪`
    default:
      return '内置形象下载状态暂时不可用'
  }
})

const subtitle = computed(() => {
  switch (state.value) {
    case 'downloading':
      return '后台下载，不影响聊天和其他功能；可以关闭此页，服务端会继续。'
    case 'failed': {
      const attempts = status.value?.attempts ?? 0
      const max = status.value?.max_attempts ?? 0
      return max > 0 ? `已尝试 ${attempts} 次，最多 ${max} 次。` : `已尝试 ${attempts} 次。`
    }
    case 'skipped':
      return removedByUser.value
        ? '删除后不会自动下载；需要时点「恢复默认形象」，下载完成后再自行选择是否使用。'
        : '已跳过，可手动重新下载。'
    case 'ready':
      return '服务端已自动把它设为当前形象；桌面界面没有替你切换。'
    default:
      return defaultAvatarQueryError.value || '请稍后刷新重试。'
  }
})

const percent = computed<number | null>(() => status.value?.progress?.percent ?? null)
const progressStyle = computed(() => {
  if (percent.value === null) return undefined
  return { width: `${percent.value}%` }
})

const progressText = computed(() => {
  const progress = status.value?.progress
  if (!progress) return '正在准备下载…'
  const downloaded = formatDefaultAvatarBytes(progress.downloaded)
  if (progress.percent === null) return `已下载 ${downloaded}`
  if (progress.total > 0) {
    return `${progress.percent}% · ${downloaded} / ${formatDefaultAvatarBytes(progress.total)}`
  }
  return `${progress.percent}% · 已下载 ${downloaded}`
})

const failureText = computed(() => {
  if (!status.value || state.value !== 'failed') return ''
  return describeDefaultAvatarFailure(status.value)
})

const nextRetryText = computed(() => {
  const raw = status.value?.next_retry_at
  if (!raw) return ''
  const date = new Date(raw)
  if (Number.isNaN(date.getTime())) return ''
  if (date.getTime() <= Date.now()) return '服务端即将自动重试。'
  const time = date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
  return `服务端计划 ${time} 自动重试；也可以现在手动重试。`
})

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error ?? '未知错误')
}

async function refreshNow(): Promise<void> {
  if (refreshBusy.value) return
  refreshBusy.value = true
  try {
    await refreshDefaultAvatarStatus()
  } finally {
    refreshBusy.value = false
  }
}

async function runAction(kind: 'retry' | 'skip'): Promise<void> {
  if (actionBusy.value) return
  actionBusy.value = kind
  actionError.value = ''
  try {
    if (kind === 'retry') await retryDefaultAvatar()
    else await skipDefaultAvatar()
  } catch (error) {
    actionError.value = `${kind === 'retry' ? '重试' : '跳过'}失败：${errorText(error)}`
  } finally {
    actionBusy.value = ''
  }
}

watch(
  status,
  (next, previous) => {
    if (!next) {
      stopDefaultAvatarPolling()
      return
    }
    if (next.state === 'downloading') {
      startDefaultAvatarPolling(props.pollIntervalMs)
    } else {
      stopDefaultAvatarPolling()
    }
    if (next.state === 'ready' && previous?.state === 'downloading') {
      emit('ready', next)
    }
  },
  { immediate: true },
)

onMounted(() => {
  if (defaultAvatarUnsupported.value) return
  void refreshDefaultAvatarStatus()
})

onBeforeUnmount(() => {
  stopDefaultAvatarPolling()
})
</script>

<template>
  <section
    v-if="visible"
    class="default-avatar-card"
    :class="`default-avatar-card--${state || 'unknown'}`"
    data-testid="default-avatar-card"
  >
    <div class="default-avatar-head">
      <div class="tg">
        <div class="tg-label" data-testid="default-avatar-title">{{ title }}</div>
        <div class="tg-sub" data-testid="default-avatar-subtitle">{{ subtitle }}</div>
      </div>
      <button
        type="button"
        class="btn-sm"
        data-testid="default-avatar-refresh"
        :disabled="refreshBusy || defaultAvatarLoading"
        @click="refreshNow"
      >
        {{ refreshBusy || defaultAvatarLoading ? '刷新中…' : '刷新' }}
      </button>
    </div>

    <div v-if="state === 'downloading'" class="default-avatar-progress" data-testid="default-avatar-progress">
      <div
        class="default-avatar-progress-track"
        role="progressbar"
        aria-label="内置形象下载进度"
        aria-valuemin="0"
        aria-valuemax="100"
        :aria-valuenow="percent === null ? undefined : percent"
      >
        <div
          class="default-avatar-progress-bar"
          :class="{ 'is-indeterminate': percent === null }"
          :style="progressStyle"
          data-testid="default-avatar-progress-bar"
        ></div>
      </div>
      <div class="form-note" data-testid="default-avatar-progress-text">{{ progressText }}</div>
    </div>

    <template v-else-if="state === 'failed'">
      <div class="form-note default-avatar-failure" data-testid="default-avatar-failure">
        {{ failureText }}
      </div>
      <div v-if="nextRetryText" class="form-note" data-testid="default-avatar-next-retry">
        {{ nextRetryText }}
      </div>
      <div class="avatar-actions">
        <button
          type="button"
          class="settings-primary send-btn"
          data-testid="default-avatar-retry"
          :disabled="actionBusy !== ''"
          @click="runAction('retry')"
        >
          {{ actionBusy === 'retry' ? '重试中…' : '重试' }}
        </button>
        <button
          type="button"
          class="btn-sm"
          data-testid="default-avatar-skip"
          :disabled="actionBusy !== ''"
          @click="runAction('skip')"
        >
          {{ actionBusy === 'skip' ? '跳过中…' : '跳过' }}
        </button>
      </div>
    </template>

    <template v-else-if="state === 'skipped'">
      <div class="avatar-actions">
        <button
          type="button"
          class="btn-sm"
          :data-testid="removedByUser ? 'default-avatar-restore' : 'default-avatar-redownload'"
          :disabled="actionBusy !== ''"
          @click="runAction('retry')"
        >
          {{ actionBusy === 'retry' ? '开始中…' : removedByUser ? '恢复默认形象' : '重新下载' }}
        </button>
      </div>
    </template>

    <div
      v-else-if="state === 'ready'"
      class="form-note"
      data-testid="default-avatar-auto-activated"
    >
      服务端返回 auto_activated = true；如果你此前手动选择过其他形象，以当前设置为准。
    </div>

    <div v-if="actionError" class="form-note default-avatar-failure" data-testid="default-avatar-action-error">
      {{ actionError }}
    </div>
  </section>
</template>
