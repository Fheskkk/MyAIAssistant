<script setup lang="ts">
import { computed, onMounted } from 'vue'
import { RouterLink } from 'vue-router'

import { brand } from '../stores/brand'
import { connectionState, type ConnectionState } from '../stores/connection'
import { openMessageSearch, refreshTimelineTotal, timelineTotal } from '../stores/messageSearch'
import { notesTitle } from '../lib/notesTitle'

export type AppSection = 'chat' | 'intentions' | 'memory' | 'diary' | 'gallery' | 'knowledge' | 'accounting' | 'notes' | 'soul' | 'settings' | 'companion'

defineProps<{ active: AppSection }>()
defineEmits<{ select: [section: AppSection] }>()

/** 笔记入口标签跟随品牌里的助手名（「<助手名> 的笔记」，取不到名时「助手笔记」）。 */
const navItems = computed<Array<{ id: AppSection; label: string; icon: string; section: string }>>(() => [
  { id: 'chat', label: '对话', icon: '💬', section: '日常' },
  { id: 'intentions', label: '安排', icon: '🗓', section: '日常' },
  { id: 'memory', label: '记忆', icon: '🧠', section: '日常' },
  { id: 'diary', label: '日记', icon: '📔', section: '日常' },
  { id: 'gallery', label: '图库', icon: '🖼', section: '日常' },
  { id: 'knowledge', label: '知识库', icon: '📚', section: '日常' },
  { id: 'accounting', label: '账本', icon: '💰', section: '日常' },
  { id: 'notes', label: notesTitle(brand.value.ai_name), icon: '🗒', section: '日常' },
  { id: 'soul', label: '灵魂', icon: '🌙', section: '日常' },
])
/** A7 起观测只有一个入口（设置 → 监测），侧栏「观测看板」退场；空分组不渲染。 */
const sections = computed(() =>
  ['日常', '系统'].filter((section) => navItems.value.some((item) => item.section === section)))

/** 后端连接状态文案（悬停提示与读屏共用；状态面见 stores/connection）。 */
const STATUS_LABELS: Record<ConnectionState, string> = {
  unconfigured: '未配置 · 请先在设置中添加后端',
  configured: '待连接 · 尚未检测后端',
  checking: '检测中 · 正在连接后端',
  connected: '已连接 · 后端正常',
  'auth-failed': '认证失败 · 请检查访问令牌',
  unreachable: '断开 · 待后端连接',
}

const statusLabel = computed(() => STATUS_LABELS[connectionState.value] ?? '状态不可用')

// 侧栏在所有页面都显示时间线概览：没有对话页加载时，自己取一次真实总数。
onMounted(() => {
  if (timelineTotal.value === null) void refreshTimelineTotal()
})

const statusClass = computed(() => {
  switch (connectionState.value) {
    case 'connected':
      return 'online'
    case 'configured':
      return 'pending'
    case 'checking':
      return 'pending blink'
    case 'auth-failed':
      return 'auth'
    case 'unreachable':
      return 'offline blink'
    default:
      return 'unknown'
  }
})
</script>

<template>
  <div class="sidebar app-side">
    <template v-for="section in sections" :key="section">
      <div class="nav-section-label nav-group">{{ section }}</div>
      <div
        v-for="item in navItems.filter((n) => n.section === section)"
        :key="item.id"
        class="nav-item"
        :class="{ active: active === item.id }"
        :title="item.label"
        :aria-current="active === item.id ? 'page' : undefined"
        @click="$emit('select', item.id)"
      >
        <span class="nav-icon">{{ item.icon }}</span><span class="nav-label">{{ item.label }}</span>
      </div>
    </template>

    <!-- 单窗口单时间线：侧栏不列会话、不按日期分组，只给真实总数与查找入口 -->
    <div class="side-search side-timeline" data-testid="sidebar-timeline">
      <div class="side-timeline-head">
        <span class="side-timeline-title">时间线</span>
        <span class="side-timeline-caption">单窗口 · 全部历史</span>
      </div>
      <div
        v-if="timelineTotal !== null"
        class="side-total"
        data-testid="sidebar-total"
      >
        {{ timelineTotal === 0 ? '还没有消息' : `共 ${timelineTotal} 条消息` }}
      </div>
      <div v-else class="side-total side-total--unknown" data-testid="sidebar-total">
        状态不可用
      </div>
      <button
        type="button"
        class="nav-item side-search-btn"
        data-testid="sidebar-search"
        title="查找历史消息"
        aria-label="查找历史消息"
        @click="openMessageSearch"
      >
        <span class="nav-icon">🔍</span><span class="nav-label">查找消息</span>
      </button>
    </div>

    <div class="side-status" data-testid="backend-status">
      <span
        class="status-dot"
        :class="statusClass"
        role="img"
        tabindex="0"
        :aria-label="statusLabel"
      ></span>
      <span class="side-status-tip" role="tooltip">{{ statusLabel }}</span>
    </div>
    <!-- A9b：设置入口按已定规范只留齿轮图标、无文字；悬停/读屏给「设置」。 -->
    <RouterLink
      to="/settings"
      class="nav-item settings-gear"
      :class="{ active: active === 'settings' }"
      title="设置"
      aria-label="设置"
      :aria-current="active === 'settings' ? 'page' : undefined"
    >
      <span class="nav-icon">⚙</span>
    </RouterLink>
  </div>
</template>
