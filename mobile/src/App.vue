<script setup lang="ts">
/**
 * App 根：四个底部页签（对话/记账/形象/我的）+ 覆盖层（设置/图库/笔记/安排等）。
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
import MemoryView from './views/MemoryView.vue'
import KnowledgeView from './views/KnowledgeView.vue'
import NotesView from './views/NotesView.vue'
import IntentionsView from './views/IntentionsView.vue'
import { call } from './call'
import { onAppActive } from './stores/chat'
import { settings } from './stores/settings'
import { importSharedFiles } from './stores/gallery'
import { listenSharedImages, readSharedImages } from './gallery/share'
import { watchKeyboard } from './ui/keyboard'
import {
  getInitialLaunchRoute, listenLaunchRoute,
} from './launchRoute'

type Tab = 'chat' | 'accounting' | 'avatar' | 'mine'

/** 单色线性图标（一个页签一个图标；不用 emoji，保证三端观感一致）。 */
const TABS: { key: Tab; label: string; icon: string }[] = [
  {
    key: 'chat',
    label: '对话',
    icon: 'M4.5 5.5A2.5 2.5 0 0 1 7 3h10a2.5 2.5 0 0 1 2.5 2.5v7A2.5 2.5 0 0 1 17 15H9.4l-3.9 3.2c-.5.4-1.2 0-1.2-.6V5.5Z',
  },
  {
    key: 'accounting',
    label: '记账',
    icon: 'M6 3h12v18l-3-2-3 2-3-2-3 2V3Zm3 5h6M9 12h6',
  },
  {
    key: 'avatar',
    label: '形象',
    icon: 'M12 3.2l1.7 4.4 4.4 1.7-4.4 1.7L12 15.4l-1.7-4.4L5.9 9.3l4.4-1.7L12 3.2ZM6 15.5l.9 2.1 2.1.9-2.1.9L6 21.5l-.9-2.1-2.1-.9 2.1-.9L6 15.5Z',
  },
  {
    key: 'mine',
    label: '我的',
    icon: 'M12 12a4 4 0 1 0 0-8 4 4 0 0 0 0 8Zm-7 8.5c.6-3.6 3.4-5.5 7-5.5s6.4 1.9 7 5.5',
  },
]

const tab = ref<Tab>('chat')
/** 设置覆盖层：全屏、隐藏页签，内容仍是现有设置页。 */
const settingsOpen = ref(false)
/** 从「我的 → 关于」进入时，打开设置并滚到「关于」。 */
const settingsFocus = ref<'about' | null>(null)
const openRecordRequest = ref(false)
/** 图库是覆盖层：下面的页签保持挂载，返回后滚动位置与草稿自然保留。 */
const galleryOpen = ref(false)
/** 记忆页（数字卡 / 资料列表 / 日记与图库入口）是覆盖层，从「我的」进入。 */
const memoryOpen = ref(false)
/** 知识库页（只读库列表与 AI 可读状态）是覆盖层，从「我的」进入。 */
const knowledgeOpen = ref(false)
/** AI 笔记（只读 Markdown 文档区）是覆盖层，从「我的」进入；底部页签不变。 */
const notesOpen = ref(false)
/** 安排（只读待办与日程）是覆盖层，从「我的」进入；底部页签不变。 */
const intentionsOpen = ref(false)
/** 软键盘弹出时隐藏底部页签（不改变页面结构，失焦自动恢复）。 */
const keyboardOpen = ref(false)
/** 首次配置完成前分享进来的图片：先存着，配置好再入队（不能凭空丢图）。 */
const pendingShared = ref<File[]>([])
/** 首次配置期间记住启动来源（小部件 / 冷启动首页）。 */
const pendingLaunch = ref<Tab>(settings.launchTab || 'chat')

const needsSetup = computed(() => !settings.serverBase)
const tabbarVisible = computed(() =>
  !needsSetup.value && !settingsOpen.value && !galleryOpen.value
  && !memoryOpen.value && !knowledgeOpen.value && !notesOpen.value && !intentionsOpen.value
  && !keyboardOpen.value)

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

// ── 左右滑切换页签（保持点按入口不变；覆盖层/输入控件不参与）──

const SWIPE_MIN_PX = 56
const SWIPE_MAX_MS = 700
const SWIPE_SKIP_SELECTOR = [
  'input', 'textarea', 'select', 'button', 'a',
  '[contenteditable="true"]', '[data-no-swipe]',
  '.search-overlay', '.image-viewer', '.settings-overlay',
].join(',')
let touchStart: { x: number; y: number; at: number } | null = null

function onPageTouchStart(event: TouchEvent): void {
  touchStart = null
  if (settingsOpen.value || galleryOpen.value || memoryOpen.value
    || knowledgeOpen.value || notesOpen.value || intentionsOpen.value || needsSetup.value) return
  const target = event.target as HTMLElement | null
  if (target?.closest(SWIPE_SKIP_SELECTOR)) return
  if (event.touches.length !== 1) return
  const touch = event.touches[0]
  touchStart = { x: touch.clientX, y: touch.clientY, at: Date.now() }
}

function onPageTouchEnd(event: TouchEvent): void {
  const start = touchStart
  touchStart = null
  if (!start || keyboardOpen.value) return
  const touch = event.changedTouches[0]
  if (!touch) return
  if (Date.now() - start.at > SWIPE_MAX_MS) return
  const dx = touch.clientX - start.x
  const dy = touch.clientY - start.y
  // 只认「明显横向、且远大于纵向」的手势，避免和消息列表纵向滚动抢事件
  if (Math.abs(dx) < SWIPE_MIN_PX || Math.abs(dx) < Math.abs(dy) * 1.4) return
  const index = TABS.findIndex((item) => item.key === tab.value)
  if (index < 0) return
  const next = TABS[index + (dx < 0 ? 1 : -1)]
  if (next) selectTab(next.key)
}

function openSettings(focus: 'about' | null = null): void {
  galleryOpen.value = false
  knowledgeOpen.value = false
  notesOpen.value = false
  intentionsOpen.value = false
  settingsFocus.value = focus
  settingsOpen.value = true
}

function closeSettings(): void {
  settingsOpen.value = false
  settingsFocus.value = null
}

function openGallery(): void {
  knowledgeOpen.value = false
  notesOpen.value = false
  intentionsOpen.value = false
  galleryOpen.value = true
}

function openMemory(): void {
  galleryOpen.value = false
  knowledgeOpen.value = false
  notesOpen.value = false
  intentionsOpen.value = false
  memoryOpen.value = true
}

function openKnowledge(): void {
  galleryOpen.value = false
  memoryOpen.value = false
  notesOpen.value = false
  intentionsOpen.value = false
  knowledgeOpen.value = true
}

/** AI 笔记只读页：同为覆盖层，同一时刻只留一层。 */
function openNotes(): void {
  galleryOpen.value = false
  memoryOpen.value = false
  knowledgeOpen.value = false
  intentionsOpen.value = false
  notesOpen.value = true
}

/** 安排只读页：同为覆盖层，同一时刻只留一层。 */
function openIntentions(): void {
  galleryOpen.value = false
  memoryOpen.value = false
  knowledgeOpen.value = false
  notesOpen.value = false
  intentionsOpen.value = true
}

/** 安排页空态的「去对话」：只关闭覆盖层并切到对话页签，不携带任何写动作。 */
function goChatFromIntentions(): void {
  intentionsOpen.value = false
  selectTab('chat')
}

function applyLaunchRoute(route: Tab, openRecord = false): void {
  if (needsSetup.value) {
    pendingLaunch.value = route
    if (openRecord) openRecordRequest.value = true
    return
  }
  if (openRecord) openRecordRequest.value = true
  tab.value = route
}

/** App 退到后台（或页面不可见）只闭麦保活不挂断；回到前台恢复收音，切页签不断线。 */
function pauseCallMicOnBackground(): void {
  call.setMicPaused(true)
}

function onVisibilityChange(): void {
  if (document.visibilityState === 'visible') {
    call.setMicPaused(false)
    void onAppActive()
  } else {
    pauseCallMicOnBackground()
  }
}

function onPageExit(): void {
  // 客户端页面退出/卸载：结束通话并丢弃未说完的半句
  call.stop()
}

onMounted(() => {
  // 冷启动才读「冷启动首页」：App 挂载后再从后台切回不会重跑这里，
  // 当前页、滚动位置与未发送草稿都保持原样。
  // 小部件是显式意图，优先于首页设置（openRecord 还要直接记一笔）。
  void getInitialLaunchRoute().then((intent) => {
    if (intent.route === 'chat' && !intent.openRecord) {
      applyLaunchRoute(settings.launchTab || 'chat')
    } else {
      applyLaunchRoute(intent.route, intent.openRecord)
    }
  })
  void listenLaunchRoute((intent) => applyLaunchRoute(intent.route, intent.openRecord)).then((dispose) => {
    removeRouteListener = dispose
  })
  // 分享进来（冷启动读启动 Intent，热启动由原生 onNewIntent 推事件）
  void readSharedImages().then(handleSharedFiles)
  void listenSharedImages(handleSharedFiles).then((dispose) => {
    removeShareListener = dispose
  })
  document.addEventListener('visibilitychange', onVisibilityChange)
  window.addEventListener('pagehide', onPageExit)
  disposeKeyboard = watchKeyboard((open) => {
    keyboardOpen.value = open
  })
  CapacitorApp.addListener('appStateChange', ({ isActive }) => {
    if (isActive) {
      call.setMicPaused(false)
      void onAppActive()
    } else {
      pauseCallMicOnBackground()
    }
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
  window.removeEventListener('pagehide', onPageExit)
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
    <div class="page-host" @touchstart.passive="onPageTouchStart" @touchend.passive="onPageTouchEnd">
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
          @open-memory="openMemory"
          @open-knowledge="openKnowledge"
          @open-notes="openNotes"
          @open-intentions="openIntentions"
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
        :aria-label="item.label"
        :data-tab="item.key"
        @click="selectTab(item.key)"
      >
        <svg class="tab-icon" viewBox="0 0 24 24" width="22" height="22" aria-hidden="true">
          <path
            :d="item.icon"
            fill="none"
            stroke="currentColor"
            stroke-width="1.7"
            stroke-linecap="round"
            stroke-linejoin="round"
          />
        </svg>
        <span class="tab-label">{{ item.label }}</span>
      </button>
    </nav>

    <div v-if="settingsOpen" class="settings-overlay">
      <SettingsView :focus="settingsFocus ?? undefined" @close="closeSettings" />
    </div>

    <GalleryView v-if="galleryOpen" @close="galleryOpen = false" />
    <MemoryView v-if="memoryOpen" @close="memoryOpen = false" @open-gallery="openGallery" />
    <KnowledgeView v-if="knowledgeOpen" @close="knowledgeOpen = false" />
    <NotesView v-if="notesOpen" @close="notesOpen = false" />
    <IntentionsView
      v-if="intentionsOpen"
      @close="intentionsOpen = false"
      @go-chat="goChatFromIntentions"
    />
  </div>
</template>
