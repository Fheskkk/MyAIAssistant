<script setup lang="ts">
import { onMounted } from 'vue'
import { RouterLink, RouterView, useRoute } from 'vue-router'
import { apiRequest } from '../api/client'
import SettingsTabIcon from '../components/SettingsTabIcon.vue'
import { modelProviderCount } from '../stores/modelProviderCount'

const route = useRoute()
const channelCount = modelProviderCount
const TABS = [
  { key: 'general', label: '常规', path: '/settings/general' },
  { key: 'appearance', label: '外观', path: '/settings/appearance' },
  { key: 'model', label: '模型设置', path: '/settings/model' },
  { key: 'mcp', label: 'MCP', path: '/settings/mcp' },
  { key: 'monitor', label: '监测', path: '/settings/monitor' },
  { key: 'connection', label: '连接', path: '/settings/connection' },
] as const

onMounted(async () => {
  try {
    const data = await apiRequest<{ providers?: unknown[] }>('GET', 'config/providers')
    channelCount.value = Array.isArray(data?.providers) ? data.providers.length : 0
  } catch {
    /* 页签计数是非关键增强面，连接失败时保持零计数 */
  }
})
</script>

<template>
  <div class="settings-hub">
    <div class="page-header settings-page-head">
      <div>
        <div class="page-title">系统配置</div>
        <div class="page-desc">渠道管理 · 模型库 · 用途配置 · 外观与连接 · 子路由深链接直达</div>
      </div>
    </div>

    <div class="settings-layout" :class="{ 'settings-layout--model': route.path === '/settings/model' }">
      <nav class="settings-tabs" data-testid="settings-tabs" aria-label="设置分页">
        <RouterLink
          v-for="tab in TABS"
          :key="tab.key"
          :to="tab.path"
          class="settings-tab"
          :class="{ active: route.path === tab.path }"
          :data-testid="`settings-tab-${tab.key}`"
        >
          <SettingsTabIcon :name="tab.key" />
          <span class="settings-tab-label">{{ tab.label }}</span>
          <span v-if="tab.key === 'model'" class="tab-badge" :aria-label="`${channelCount} 个模型渠道`">{{ channelCount }}</span>
        </RouterLink>
      </nav>

      <div class="settings-page" :class="{ 'settings-page--wide': route.path === '/settings/model' }">
        <RouterView />
      </div>
    </div>
  </div>
</template>
