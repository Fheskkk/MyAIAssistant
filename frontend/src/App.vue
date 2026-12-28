<script setup lang="ts">
import { computed, onMounted, onUnmounted, watch } from 'vue'
import { RouterView, useRoute, useRouter } from 'vue-router'
import AppSidebar, { type AppSection } from './components/AppSidebar.vue'
import AppTopbar from './components/AppTopbar.vue'
import CaptureBadge from './components/CaptureBadge.vue'
import CompanionDock from './components/CompanionDock.vue'
import DesktopTitlebar from './components/DesktopTitlebar.vue'
import ErrorBanner from './components/ErrorBanner.vue'
import MessageSearchPanel from './components/MessageSearchPanel.vue'
import UpdateBanner from './components/UpdateBanner.vue'
import { appError, clearAppError } from './stores/app-error'
import { loadBrand } from './stores/brand'
import { disposeCompanion, initCompanion } from './stores/companion'
import { disposeDefaultAvatar, ensureDefaultAvatar } from './stores/defaultAvatar'
import { connectionEpoch, connectionState, probeConnection } from './stores/connection'
import { resetRefineStatus } from './stores/refineStatus'
import { disposeUpdater, initUpdater } from './stores/updater'
import {
  checkVersionCompatibility,
  clientVersion,
  minimumPcVersion,
  resetVersionGate,
  versionBlocked,
} from './stores/versionGate'
import { clearAssetCache } from './composables/useAuthenticatedAssets'

const router = useRouter()
const route = useRoute()
const overlayMode = computed(() => route.query.mode === 'overlay')
/** 独立部件面板窗口：裸布局、不加载形象运行时。 */
const panelMode = computed(
  () => route.name === 'companion-parts' || route.query.mode === 'panel',
)
/** overlay / 面板均为无 chrome 裸窗口。 */
const bareMode = computed(() => overlayMode.value || panelMode.value)
/** Tauri 桌面客户端是唯一正式前端；主窗不展示形象挂件，overlay 保留。 */
const showCompanionDock = computed(() => overlayMode.value)

const SECTION_BY_ROUTE: Record<string, AppSection> = {
  chat: 'chat', intentions: 'intentions', memory: 'memory', diary: 'diary', gallery: 'gallery',
  knowledge: 'knowledge', accounting: 'accounting', notes: 'notes', soul: 'soul',
  settings: 'settings', companion: 'companion',
}
const SECTION_TO_PATH: Record<AppSection, string> = {
  chat: '/', intentions: '/intentions', memory: '/memory', diary: '/diary', gallery: '/gallery',
  knowledge: '/knowledge', accounting: '/accounting', notes: '/notes', soul: '/soul',
  settings: '/settings', companion: '/companion',
}
const activeSection = computed<AppSection>(() => {
  const name = String(route.name ?? '')
  if (name.startsWith('settings')) return 'settings'
  return SECTION_BY_ROUTE[name] ?? 'chat'
})
function navigate(section: AppSection): void {
  void router.push(SECTION_TO_PATH[section])
}

/** 主窗状态点：启动/切档/重新聚焦时刷新连接态。 */
async function refreshBackendStatus(): Promise<void> {
  if (bareMode.value) return
  await probeConnection()
}

function openConnectionSettings(): void {
  void router.push('/settings/connection')
}

onMounted(() => {
  void loadBrand()
  if (!panelMode.value) void initCompanion()
  if (!bareMode.value) {
    void refreshBackendStatus()
    // 内置形象默认下载：启动只 ensure 一次，静默且不阻塞界面。
    void ensureDefaultAvatar()
    window.addEventListener('focus', refreshBackendStatus)
    void initUpdater()
  }
})
onUnmounted(() => {
  window.removeEventListener('focus', refreshBackendStatus)
  disposeCompanion()
  disposeDefaultAvatar()
  disposeUpdater()
})

// 任一入口把连接探测为 connected（启动/重试/换档）→ 核对最低版本要求；
// 首次连接成功也补一次内置形象 ensure（全新安装时启动那一次会因未配置而静默跳过）。
watch(connectionState, (state) => {
  if (!bareMode.value && state === 'connected') {
    void checkVersionCompatibility()
    void ensureDefaultAvatar()
  }
}, { immediate: true })

// 切换连接档案 → 旧品牌的迟到响应作废，形象按新后端重新装载。
watch(connectionEpoch, () => {
  clearAssetCache()
  resetVersionGate()
  if (panelMode.value) return
  resetRefineStatus()
  void loadBrand()
  disposeCompanion()
  void initCompanion()
  // 换后端：旧服务器的下载状态不得留在设置页；打开形象页时按新后端重新查询。
  disposeDefaultAvatar()
  void refreshBackendStatus()
})
</script>

<template>
  <div
    class="app-shell"
    :class="{
      'app-shell--overlay': overlayMode,
      'app-shell--panel': panelMode,
      'app-shell--desktop': !bareMode,
    }"
  >
    <DesktopTitlebar v-if="!bareMode" />
    <AppTopbar v-if="!bareMode" />
    <AppSidebar v-if="!bareMode" :active="activeSection" @select="navigate" />
    <main class="main-area">
      <UpdateBanner v-if="!bareMode" />
      <div v-if="appError && !bareMode" class="flex items-start gap-2 px-4 pt-3">
        <ErrorBanner :message="appError" class="flex-1" />
        <button type="button" class="btn-sm shrink-0" @click="clearAppError">关闭</button>
      </div>
      <RouterView />
    </main>
    <CompanionDock v-if="showCompanionDock" />
    <CaptureBadge v-if="!panelMode" />
    <!-- 消息查找浮层：任意页面可开（侧栏「查找消息」入口） -->
    <MessageSearchPanel v-if="!bareMode" />

    <!-- 服务端要求更高版本时整页阻断：数据仍在服务器，升级客户端即可继续使用 -->
    <div
      v-if="!bareMode && versionBlocked"
      class="version-gate"
      role="alertdialog"
      aria-modal="true"
      aria-labelledby="version-gate-title"
    >
      <div class="version-gate-card">
        <h1 id="version-gate-title">需要升级客户端</h1>
        <p>
          服务器要求至少使用 <strong>{{ minimumPcVersion || '更高' }}</strong> 版桌面客户端，
          当前版本是 <strong>{{ clientVersion }}</strong>。
        </p>
        <p>你的聊天与资料都保存在服务器上，升级后不会丢失。</p>
        <div class="version-gate-actions">
          <button type="button" class="btn-sm" @click="refreshBackendStatus">重新检测</button>
          <button type="button" class="btn-sm" @click="openConnectionSettings">更换连接</button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.version-gate {
  position: fixed;
  inset: 0;
  z-index: 200;
  display: grid;
  place-items: center;
  padding: 24px;
  background: color-mix(in srgb, var(--bg-0, #121014) 82%, transparent);
  backdrop-filter: blur(6px);
  -webkit-backdrop-filter: blur(6px);
}
.version-gate-card {
  width: min(440px, 100%);
  padding: 26px 26px 20px;
  border: 1px solid var(--card-border);
  border-radius: 14px;
  background: var(--card-bg);
  box-shadow: var(--popover-shadow);
  color: var(--text-soft);
}
.version-gate-card h1 {
  margin: 0 0 12px;
  font-size: 19px;
  color: var(--text-bright);
}
.version-gate-card p {
  margin: 0 0 10px;
  font-size: 13px;
  line-height: 1.7;
}
.version-gate-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 18px;
}
</style>
