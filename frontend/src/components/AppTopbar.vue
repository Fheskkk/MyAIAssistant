<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import ModelSelector from './ModelSelector.vue'
import RefineStatusBadge from './RefineStatusBadge.vue'
import { avatars, brand } from '../stores/brand'
import { theme, toggleTheme } from '../stores/theme'

const route = useRoute()
const avatarBroken = ref(false)
const showAvatar = computed(() => !!avatars.value.ai && !avatarBroken.value)
watch(() => avatars.value.ai, () => { avatarBroken.value = false })
const themeIcon = computed(() => (theme.value === 'dusk' ? '☀' : '☾'))
const themeTitle = computed(() => (theme.value === 'dusk' ? '切换到晨桃主题' : '切换到夜桃主题'))
const settingsActive = computed(() => String(route.name ?? '').startsWith('settings'))
</script>

<template>
  <div class="topbar app-top">
    <div class="brand">
      <img
        v-if="showAvatar"
        class="brand-avatar"
        :src="avatars.ai ?? ''"
        :alt="`${brand.ai_name}头像`"
        @error="avatarBroken = true"
      />
      <span v-else class="peach" aria-hidden="true">🍑</span>
      <span>{{ brand.ai_name }}</span>
    </div>
    <ModelSelector />
    <div class="top-spacer"></div>
    <RefineStatusBadge />
    <div class="top-connection"><span class="status-dot online" aria-label="在线"></span><span>在线 · 客户端</span></div>
    <button type="button" class="icon-btn theme-toggle" :aria-label="themeTitle" :title="themeTitle" @click="toggleTheme()">{{ themeIcon }}</button>
    <RouterLink to="/settings" class="icon-btn" :class="{ active: settingsActive }" aria-label="系统配置" title="系统配置">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="3" /><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33h.08a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51h.08a1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82v.08a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" /></svg>
    </RouterLink>
  </div>
</template>
