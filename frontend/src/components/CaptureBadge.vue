<script setup lang="ts">
/**
 * CaptureBadge ——捕获角标渲染面（一个组件两处服役——壳端可感知
 * + 形象端显示形态）。纯本地：不经服务器、不落事件流、零上报。
 * 成功显示截图缩略图，失败显示通用图标；数秒自动淡出（淡出计时常量在
 * shell/badge，组件只渲染 stores/captureBadge 镜像态）。
 * pointer-events:none + 零可聚焦节点——不阻塞壳其余交互、不抢占焦点。
 */
import { computed } from 'vue'
import { captureBadgeOk, captureBadgeThumbnail, captureBadgeVisible } from '../stores/captureBadge'

const thumbUrl = computed(() =>
  captureBadgeThumbnail.value ? `data:image/png;base64,${captureBadgeThumbnail.value}` : null,
)
</script>

<template>
  <Transition name="capture-badge-fade">
    <div v-if="captureBadgeVisible" class="capture-badge" data-testid="capture-badge" aria-live="polite">
      <img
        v-if="captureBadgeOk && thumbUrl"
        :src="thumbUrl"
        alt="屏幕捕获缩略图"
        class="capture-badge__thumb"
      />
      <span v-else class="capture-badge__generic" role="img" aria-label="屏幕捕获失败">
        <svg
          viewBox="0 0 24 24"
          width="22"
          height="22"
          fill="none"
          stroke="currentColor"
          stroke-width="2"
          stroke-linecap="round"
          stroke-linejoin="round"
          aria-hidden="true"
        >
          <path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z" />
          <line x1="1" y1="1" x2="23" y2="23" />
        </svg>
      </span>
    </div>
  </Transition>
</template>

<style scoped>
.capture-badge {
  position: fixed;
  right: 16px;
  bottom: 16px;
  z-index: 60;
  pointer-events: none; /* 不阻塞壳其余交互 */
  padding: 6px;
  border-radius: var(--radius-md);
  background: var(--glass-bg);
  border: 1px solid var(--card-border);
  box-shadow: var(--shadow-soft);
  line-height: 0;
}

.capture-badge__thumb {
  max-width: 160px;
  max-height: 100px;
  border-radius: var(--radius-sm);
  display: block;
}

.capture-badge__generic {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  color: var(--text-dim);
}

/* 出现/淡出过渡（数秒驻留由状态机定时，过渡只管淡入淡出观感） */
.capture-badge-fade-enter-active,
.capture-badge-fade-leave-active {
  transition: opacity var(--dur-mid) var(--ease-soft);
}

.capture-badge-fade-enter-from,
.capture-badge-fade-leave-to {
  opacity: 0;
}
</style>
