<script setup lang="ts">
import { computed, onMounted, onUnmounted, watch } from 'vue'
import { RouterView, useRoute, useRouter } from 'vue-router'
import AppSidebar, { type AppSection } from './components/AppSidebar.vue'
import AppTopbar from './components/AppTopbar.vue'
import CaptureBadge from './components/CaptureBadge.vue'
import CompanionDock from './components/CompanionDock.vue'
import DesktopTitlebar from './components/DesktopTitlebar.vue'
import ErrorBanner from './components/ErrorBanner.vue'
import UpdateBanner from './components/UpdateBanner.vue'
import { appError, clearAppError } from './stores/app-error'
import { loadBrand } from './stores/brand'
import { disposeCompanion, initCompanion } from './stores/companion'
import { connectionEpoch, probeConnection } from './stores/connection'
import { resetRefineStatus } from './stores/refineStatus'
import { disposeUpdater, initUpdater } from './stores/updater'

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
  chat: 'chat', memory: 'memory', diary: 'diary', accounting: 'accounting', soul: 'soul',
  observability: 'observability', settings: 'settings', companion: 'companion',
}
const SECTION_TO_PATH: Record<AppSection, string> = {
  chat: '/', memory: '/memory', diary: '/diary', accounting: '/accounting', soul: '/soul',
  observability: '/observability', settings: '/settings', companion: '/companion',
}
const activeSection = computed<AppSection>(() => {
  const name = String(route.name ?? '')
  if (name.startsWith('settings')) return 'settings'
  return SECTION_BY_ROUTE[name] ?? 'chat'
})
function navigate(section: AppSection): void {
  void router.push(SECTION_TO_PATH[section])
}

/** 主窗左下角后端状态点：启动/切档/重新聚焦时刷新连接态。 */
function refreshBackendStatus(): void {
  if (bareMode.value) return
  void probeConnection()
}

onMounted(() => {
  void loadBrand()
  if (!panelMode.value) void initCompanion()
  if (!bareMode.value) {
    refreshBackendStatus()
    window.addEventListener('focus', refreshBackendStatus)
    void initUpdater()
  }
})
onUnmounted(() => {
  window.removeEventListener('focus', refreshBackendStatus)
  disposeCompanion()
  disposeUpdater()
})

// 切换连接档案 → 旧品牌的迟到响应作废，形象按新后端重新装载。
watch(connectionEpoch, () => {
  if (panelMode.value) return
  resetRefineStatus()
  void loadBrand()
  disposeCompanion()
  void initCompanion()
  refreshBackendStatus()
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
  </div>
</template>
