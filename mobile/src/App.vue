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
import GalleryView from './views/GalleryView.vue'
import { onAppActive } from './stores/chat'
import { settings } from './stores/settings'
import { importSharedFiles } from './stores/gallery'
import { listenSharedImages, readSharedImages } from './gallery/share'
import {
  getInitialLaunchRoute, listenLaunchRoute, type LaunchRoute,
} from './launchRoute'

const view = ref<LaunchRoute | 'settings'>('chat')
/** 设置保存/关闭后的返回页；账本 Alias 首次配置时仍回到账本。 */
const settingsReturnView = ref<LaunchRoute>('chat')
const openRecordRequest = ref(false)
/** 图库是覆盖在对话页之上的层：对话页保持挂载，滚动位置与草稿自然保留。 */
const galleryOpen = ref(false)
/** 首次配置完成前分享进来的图片：先存着，配置好再入队（不能凭空丢图）。 */
const pendingShared = ref<File[]>([])

const needsSetup = computed(() => !settings.serverBase)
const activeView = computed(() => (needsSetup.value ? 'settings' : view.value))

watch(needsSetup, (required) => {
  // 首次配置保存后解除强制设置态：按启动来源进入账本或对话。
  if (!required && view.value === 'settings') view.value = settingsReturnView.value
  // 配置前分享进来的图片，配置完成后接着导入
  if (!required && pendingShared.value.length) {
    const files = pendingShared.value
    pendingShared.value = []
    handleSharedFiles(files)
  }
})

let appListener: PluginListenerHandle | null = null
let removeRouteListener: (() => Promise<void>) | null = null
let removeShareListener: (() => Promise<void>) | null = null

watch(view, (next) => {
  // 切到账本/设置时图库层必须让位（图库只属于对话页）
  if (next !== 'chat') galleryOpen.value = false
})

/** 其他应用分享进来的图片：直接打开图库并进导入队列。 */
function handleSharedFiles(files: File[]): void {
  if (!files.length) return
  if (needsSetup.value) {
    pendingShared.value = [...pendingShared.value, ...files]
    return
  }
  view.value = 'chat'
  galleryOpen.value = true
  importSharedFiles(files)
}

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
  // 分享进来（冷启动读启动 Intent，热启动由原生 onNewIntent 推事件）
  void readSharedImages().then(handleSharedFiles)
  void listenSharedImages(handleSharedFiles).then((dispose) => {
    removeShareListener = dispose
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
  void removeShareListener?.()
})
</script>

<template>
  <ChatView
    v-if="activeView === 'chat'"
    @open-settings="openSettings"
    @open-accounting="view = 'accounting'"
    @open-gallery="galleryOpen = true"
  />
  <AccountingView
    v-else-if="activeView === 'accounting'"
    :open-record-request="openRecordRequest"
    @close="view = 'chat'"
    @open-settings="openSettings"
    @open-record-consumed="openRecordRequest = false"
  />
  <SettingsView v-else :forced="needsSetup" @close="closeSettings" />
  <GalleryView v-if="galleryOpen" @close="galleryOpen = false" />
</template>
