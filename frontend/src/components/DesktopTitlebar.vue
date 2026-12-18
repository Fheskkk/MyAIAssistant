<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { desktopWindowAction, startDesktopDrag } from '../desktop/bridge'
import { avatars, brand } from '../stores/brand'
import AuthedImage from './AuthedImage.vue'

const route = useRoute()
const avatarBroken = ref(false)
const showAvatar = computed(() => !!avatars.value.ai && !avatarBroken.value)
watch(() => avatars.value.ai, () => { avatarBroken.value = false })
const sectionLabel = computed(() => (String(route.name ?? '').startsWith('settings') ? '系统配置' : ''))
</script>

<template>
  <header class="desktop-titlebar" data-testid="desktop-titlebar" @dblclick="desktopWindowAction('toggleMaximize')">
    <div class="desktop-brand" @pointerdown="startDesktopDrag">
      <AuthedImage
        v-if="showAvatar"
        class="desktop-avatar"
        :src="avatars.ai ?? ''"
        :alt="`${brand.ai_name}头像`"
        @error="avatarBroken = true"
      />
      <span v-else class="desktop-peach" aria-hidden="true">🍑</span>
      <span>{{ brand.ai_name }}</span>
      <span v-if="sectionLabel" class="desktop-section">{{ sectionLabel }}</span>
    </div>
    <div class="desktop-drag-region" aria-hidden="true" @pointerdown="startDesktopDrag"></div>
    <div class="window-controls">
      <button type="button" class="window-btn" aria-label="最小化" title="最小化" @click="desktopWindowAction('minimize')">
        <svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M1 6h10" /></svg>
      </button>
      <button type="button" class="window-btn" aria-label="最大化或还原" title="最大化 / 还原" @click="desktopWindowAction('toggleMaximize')">
        <svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.2"><rect x="1.5" y="1.5" width="9" height="9" /></svg>
      </button>
      <button type="button" class="window-btn close" aria-label="关闭到托盘" title="关闭（托盘常驻）" @click="desktopWindowAction('close')">
        <svg viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M2 2l8 8M10 2l-8 8" /></svg>
      </button>
    </div>
  </header>
</template>
