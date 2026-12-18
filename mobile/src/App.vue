<script setup lang="ts">
/**
 * App 根：视图切换（对话/设置）+ 前台恢复钩子。
 * 未配置服务器地址时强制停留在设置页（首个使用步骤）。
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { App as CapacitorApp } from '@capacitor/app'
import type { PluginListenerHandle } from '@capacitor/core'

import ChatView from './views/ChatView.vue'
import AccountingView from './views/AccountingView.vue'
import SettingsView from './views/SettingsView.vue'
import { onAppActive } from './stores/chat'
import { settings } from './stores/settings'
import {
  getInitialLaunchRoute, listenLaunchRoute, type LaunchRoute,
} from './launchRoute'

const view = ref<LaunchRoute | 'settings'>('chat')
/** 设置保存/关闭后的返回页；账本 Alias 首次配置时仍回到账本。 */
const settingsReturnView = ref<LaunchRoute>('chat')
const openRecordRequest = ref(false)

const needsSetup = computed(() => !settings.serverBase)
const activeView = computed(() => (needsSetup.value ? 'settings' : view.value))

watch(needsSetup, (required) => {
  // 首次配置保存后解除强制设置态：按启动来源进入账本或对话。
  if (!required && view.value === 'settings') view.value = settingsReturnView.value
})

let appListener: PluginListenerHandle | null = null
let removeRouteListener: (() => Promise<void>) | null = null

function openSettings(): void {
  settingsReturnView.value = view.value === 'accounting' ? 'accounting' : 'chat'
  view.value = 'settings'
}

function closeSettings(): void {
  view.value = settingsReturnView.value
}

function applyLaunchRoute(route: LaunchRoute, openRecord = false): void {
  if (needsSetup.value) {
    settingsReturnView.value = route
    if (openRecord) openRecordRequest.value = true
    view.value = 'settings'
    return
  }
  // 从账本图标再次进入时，即使当前在设置页也切到账本；主图标则回对话。
  if (openRecord) openRecordRequest.value = true
  view.value = route
}

function onVisibilityChange(): void {
  if (document.visibilityState === 'visible') void onAppActive()
}

onMounted(() => {
  void getInitialLaunchRoute().then((intent) => applyLaunchRoute(intent.route, intent.openRecord))
  void listenLaunchRoute((intent) => applyLaunchRoute(intent.route, intent.openRecord)).then((dispose) => {
    removeRouteListener = dispose
  })
  document.addEventListener('visibilitychange', onVisibilityChange)
  CapacitorApp.addListener('appStateChange', ({ isActive }) => {
    if (isActive) void onAppActive()
  })
    .then((handle) => {
      appListener = handle
    })
    .catch(() => {
      /* 浏览器 dev：无原生事件，visibilitychange 兜底 */
    })
})

onUnmounted(() => {
  document.removeEventListener('visibilitychange', onVisibilityChange)
  void appListener?.remove()
  void removeRouteListener?.()
})
</script>

<template>
  <ChatView
    v-if="activeView === 'chat'"
    @open-settings="openSettings"
    @open-accounting="view = 'accounting'"
  />
  <AccountingView
    v-else-if="activeView === 'accounting'"
    :open-record-request="openRecordRequest"
    @close="view = 'chat'"
    @open-settings="openSettings"
    @open-record-consumed="openRecordRequest = false"
  />
  <SettingsView v-else :forced="needsSetup" @close="closeSettings" />
</template>
