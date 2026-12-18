<script setup lang="ts">
/**
 * App 根：四个底部页签（对话/记账/形象/我的）+ 覆盖层（设置/图库）。
 *
 * - 页签用 KeepAlive 保持：对话草稿/滚动/流式、账本筛选/滚动、形象动画相位都不丢。
 * - 通话由这里持有生命周期：切页签不断线，App 退到后台才挂断。
 * - 设置全屏覆盖并隐藏页签；未配置服务器时强制停留在设置。
 * - 键盘弹出时隐藏页签（视觉视口变矮），失焦恢复。
 */
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { App as CapacitorApp } from '@capacitor/app'
import type { PluginListenerHandle } from '@capacitor/core'

import ChatView from './views/ChatView.vue'
import AccountingView from './views/AccountingView.vue'
import AvatarView from './views/AvatarView.vue'
import MineView from './views/MineView.vue'
import SettingsView from './views/SettingsView.vue'
import GalleryView from './views/GalleryView.vue'
import { call } from './call'
import { onAppActive } from './stores/chat'
import { settings } from './stores/settings'
import { importSharedFiles } from './stores/gallery'
import { listenSharedImages, readSharedImages } from './gallery/share'
import { watchKeyboard } from './ui/keyboard'
import {
  getInitialLaunchRoute, listenLaunchRoute, type LaunchRoute,
} from './launchRoute'

type Tab = 'chat' | 'accounting' | 'avatar' | 'mine'

const TABS: { key: Tab; label: string; icon: string }[] = [
  { key: 'chat', label: '对话', icon: '💬' },
  { key: 'accounting', label: '记账', icon: '🧾' },
  { key: 'avatar', label: '形象', icon: '✨' },
  { key: 'mine', label: '我的', icon: '👤' },
]

const tab = ref<Tab>('chat')
/** 设置覆盖层：全屏、隐藏页签，内容仍是现有设置页。 */
const settingsOpen = ref(false)
/** 从「我的 → 关于」进入时，打开设置并滚到「关于」。 */
const settingsFocus = ref<'about' | null>(null)
const openRecordRequest = ref(false)
/** 图库是覆盖层：下面的页签保持挂载，返回后滚动位置与草稿自然保留。 */
const galleryOpen = ref(false)
/** 软键盘弹出时隐藏底部页签（不改变页面结构，失焦自动恢复）。 */
const keyboardOpen = ref(false)
/** 首次配置完成前分享进来的图片：先存着，配置好再入队（不能凭空丢图）。 */
const pendingShared = ref<File[]>([])
/** 首次配置期间记住启动来源（账本 Alias / 小部件）。 */
const pendingLaunch = ref<LaunchRoute>('chat')

const needsSetup = computed(() => !settings.serverBase)
const tabbarVisible = computed(() =>
  !needsSetup.value && !settingsOpen.value && !galleryOpen.value && !keyboardOpen.value)

watch(needsSetup, (required) => {
  // 首次配置保存后解除强制设置态：按启动来源进入账本或对话。
  if (!required) {
    tab.value = pendingLaunch.value
    if (pendingShared.value.length) {
      const files = pendingShared.value
      pendingShared.value = []
      handleSharedFiles(files)
    }
  }
})

watch(tab, (next) => {
  // 切到其他页签时图库层让位（图库只属于对话页上下文，可从「我的」再次打开）
  if (next !== 'chat') galleryOpen.value = false
})

let appStateListener: PluginListenerHandle | null = null
let removeRouteListener: (() => Promise<void>) | null = null
let removeShareListener: (() => Promise<void>) | null = null
let disposeKeyboard: (() => void) | null = null

/** 其他应用分享进来的图片：直接打开图库并进导入队列。 */
function handleSharedFiles(files: File[]): void {
  if (!files.length) return
  if (needsSetup.value) {
    pendingShared.value = [...pendingShared.value, ...files]
    return
  }
  tab.value = 'chat'
  galleryOpen.value = true
  importSharedFiles(files)
}

function selectTab(next: Tab): void {
  if (next === 'chat') galleryOpen.value = false
  tab.value = next
}

function openSettings(focus: 'about' | null = null): void {
  galleryOpen.value = false
  settingsFocus.value = focus
  settingsOpen.value = true
}

function closeSettings(): void {
  settingsOpen.value = false
  settingsFocus.value = null
}

function openGallery(): void {
  galleryOpen.value = true
}

function applyLaunchRoute(route: LaunchRoute, openRecord = false): void {
  if (needsSetup.value) {
    pendingLaunch.value = route
    if (openRecord) openRecordRequest.value = true
    return
  }
  if (openRecord) openRecordRequest.value = true
  tab.value = route
}

/** App 退到后台（或页面不可见）才挂断：切页签不断线。 */
function stopCallOnBackground(): void {
  if (call.state.value !== 'idle') call.stop()
}

function onVisibilityChange(): void {
  if (document.visibilityState === 'visible') void onAppActive()
  else stopCallOnBackground()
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
  disposeKeyboard = watchKeyboard((open) => {
    keyboardOpen.value = open
  })
  CapacitorApp.addListener('appStateChange', ({ isActive }) => {
    if (isActive) void onAppActive()
    else stopCallOnBackground()
  })
    .then((handle) => {
      appStateListener = handle
    })
    .catch(() => {
      /* 浏览器 dev：无原生事件，visibilitychange 兜底 */
    })
})

onUnmounted(() => {
  document.removeEventListener('visibilitychange', onVisibilityChange)
  disposeKeyboard?.()
  disposeKeyboard = null
  void appStateListener?.remove()
  void removeRouteListener?.()
  void removeShareListener?.()
})
</script>

<template>
  <div v-if="needsSetup" class="app-shell">
    <SettingsView forced @close="closeSettings" />
  </div>

  <div v-else class="app-shell">
    <div class="page-host">
      <KeepAlive>
        <ChatView
          v-if="tab === 'chat'"
          @open-settings="openSettings()"
          @open-gallery="openGallery"
        />
        <AccountingView
          v-else-if="tab === 'accounting'"
          :open-record-request="openRecordRequest"
          @close="selectTab('chat')"
          @open-record-consumed="openRecordRequest = false"
        />
        <AvatarView
          v-else-if="tab === 'avatar'"
          @go-chat="selectTab('chat')"
          @open-settings="openSettings()"
        />
        <MineView
          v-else
          @open-settings="openSettings()"
          @open-about="openSettings('about')"
          @open-gallery="openGallery"
        />
      </KeepAlive>
    </div>

    <nav v-if="tabbarVisible" class="app-tabbar" aria-label="主导航" data-testid="app-tabbar">
      <button
        v-for="item in TABS"
        :key="item.key"
        type="button"
        class="app-tab"
        :class="{ active: tab === item.key }"
        :aria-current="tab === item.key ? 'page' : undefined"
        :data-tab="item.key"
        @click="selectTab(item.key)"
      >
        <span class="tab-icon" aria-hidden="true">{{ item.icon }}</span>
        <span class="tab-label">{{ item.label }}</span>
      </button>
    </nav>

    <div v-if="settingsOpen" class="settings-overlay">
      <SettingsView :focus="settingsFocus ?? undefined" @close="closeSettings" />
    </div>

    <GalleryView v-if="galleryOpen" @close="galleryOpen = false" />
  </div>
</template>
