<script setup lang="ts">
import { computed, onMounted } from 'vue'
import { RouterLink, RouterView, useRoute } from 'vue-router'
import { apiRequest } from '../api/client'
import SettingsTabIcon from '../components/SettingsTabIcon.vue'
import { modelProviderCount } from '../stores/modelProviderCount'

const route = useRoute()
const channelCount = modelProviderCount
const TABS = [
  { key: 'general', label: '常规', desc: '语音播放、版本与更新、本机偏好', path: '/settings/general' },
  { key: 'appearance', label: '外观', desc: '主题、聊天头像、名称、形象与 APP 图标', path: '/settings/appearance' },
  { key: 'model', label: '模型设置', desc: '渠道与模型、用途绑定、向量空间与语音服务', path: '/settings/model' },
  { key: 'mcp', label: 'MCP', desc: '外部工具服务的启停、工具清单与调用确认', path: '/settings/mcp' },
  { key: 'monitor', label: '监测', desc: '真实运行数据：存储、事件、同步、提炼与调用', path: '/settings/monitor' },
  { key: 'backup', label: '备份', desc: '服务端数据备份：目录、类别、自动时间、历史与恢复', path: '/settings/backup' },
  { key: 'connection', label: '连接', desc: '后端地址、访问令牌与连接测试', path: '/settings/connection' },
] as const
const currentTab = computed(() =>
  TABS.find((tab) => route.path === tab.path) ?? TABS[0])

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
      <div class="page-header-copy">
        <div class="page-title">系统配置</div>
        <div class="page-desc">渠道管理 · 用途配置 · 外观与连接 · 子路由深链接直达</div>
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
        <div class="settings-subhead">
          <h1 class="settings-subhead-title">{{ currentTab.label }}</h1>
          <p class="settings-subhead-desc">{{ currentTab.desc }}</p>
        </div>
        <RouterView />
      </div>
    </div>
  </div>
</template>
