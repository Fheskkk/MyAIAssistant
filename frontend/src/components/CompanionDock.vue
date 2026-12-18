<script setup lang="ts">
/**
 * CompanionDock ——形象挂件壳（增量层——App shell
 * 全局单例挂载，六视图内部零侵入）。
 *
 * 可见性 = 装载可用（ready，或装载在途显骨架）∧ 路由白名单（对话页 '/'（路由名 chat
 * 含 /chat 别名）+  第七路 /companion——陪伴视图期迁入视图全屏容器）。v-if 承载
 * 白名单：离开白名单路由整节点摘除（运行时循环经 canvas.isConnected 自暂停——实例
 * 保活不重建，load 计数恒定），回到白名单路由即恢复。
 *
 *  全屏模式：/companion 期
 * dock 同一 DOM 节点迁入视图舞台（data-companion-fullscreen-stage，appendChild 迁移
 * ——零第二实例、零重建），is-fullscreen 模式类 + data-mode=fullscreen 承载全屏信号；
 * 离开路由瞬间（sync watcher 先于视图卸载）原位归还挂件锚（home 锚点）。模式切换不
 * 触发 runtime.load 重载（实例保活）；全屏期挂件拖拽语义退场（assistant_companion_pos
 * 位置记忆不被全屏交互覆盖——位置还原 = 回归挂件位即原样复用持久位）。迁入迁出序列
 * 可重入（快速路由往返幂等——守卫面逐跳判空 + 幂等短路）。
 *
 * 收起/展开：localStorage `assistant_companion_dock`（'1' 收起 / '0' 展开，缺省展开）；
 * 拖拽换位：pointer 序列（pointerdown 于壳 → window pointermove/up），位置持久化
 * `assistant_companion_pos`（{x,y} 绝对坐标），边界钳制（视口内 + 输入区预留——
 * 不遮输入区与 .scroll-bottom-btn；jsdom 零布局下钳制几何归人审演示面）。
 * 位置数据损坏（非 JSON / 非数值位）→ 静默回落默认右下（CSS 锚定），零连坐。
 *
 * 装载在途：dock 内渲染 .loading-skeleton（约定容器复用）；装载完成退场。
 * 画布节点来自 store（运行时交付，元素跨路由持久），经 watchEffect 摆位到 stage。
 * 样式全部落 src/style.css（.companion-dock 规则族——token 取色零字面量）。
 */
import { computed, nextTick, onBeforeUnmount, ref, watch, watchEffect } from 'vue'
import { useRoute } from 'vue-router'
import {
  companionAvailability,
  companionCanvas,
  companionLoading,
  companionName,
  companionResize,
  companionUnavailableReason,
} from '../stores/companion'

const DOCK_PREF_KEY = 'assistant_companion_dock'
const POS_KEY = 'assistant_companion_pos'
const SIZE_KEY = 'assistant_companion_size'
/** 底部安全预留（输入区 + 回底浮钮带——真实几何归人审，测试面为钳制代理锚） */
const BOTTOM_RESERVE_PX = 96
/** 边缘留白 */
const EDGE_MARGIN_PX = 16
/**  迁入目标（CompanionView 全屏舞台——元素在场方可传送） */
const FULLSCREEN_STAGE_SELECTOR = '[data-companion-fullscreen-stage]'
/** stage 出厂尺寸（与 style.css .companion-dock-stage 冻结值同源；jsdom 零布局
 *  下 DOM 量测恒 0——常量为权威缺省，损坏回落即此形态） */
const STAGE_DEFAULT_W = 280
const STAGE_DEFAULT_H = 340
/** resize 钳制（stage 尺寸域：下限保可用，上限防全屏化；视口约束运行期再钳） */
const STAGE_MIN_W = 180
const STAGE_MIN_H = 200
const STAGE_MAX_W = 560
const STAGE_MAX_H = 680

const route = useRoute()

const rootRef = ref<HTMLElement | null>(null)
const stageRef = ref<HTMLElement | null>(null)
const collapsed = ref(readCollapsedPref())

/** 白名单可见性：装载在途/就绪/加载失败待提示 ∧ 路由白名单（chat +  companion） */
const visible = computed(
  () =>
    (companionAvailability.value === 'ready'
      || companionLoading.value
      || (companionAvailability.value === 'unavailable' && !!companionUnavailableReason.value))
    && (route.name === 'chat' || route.name === 'companion'),
)

/** overlay 形象窗口形态：头部 chrome 隐藏，拖动/右键由视图层承载 */
const overlayMode = computed(() => route.query.mode === 'overlay')

/** 收起偏好只在挂件形态生效；overlay 窗口始终展示形象舞台 */
const visualCollapsed = computed(() => collapsed.value && !overlayMode.value)

// ──  全屏模式（迁入迁出——同一 DOM 节点命令式迁移，单例不重建）────────────

/** 迁入目标在文档（isFullscreen 才迁移 + 呈全屏信号）；sync 迁出先于视图卸载 */
const isFullscreen = ref(false)
const homeRef = ref<HTMLElement | null>(null)

/** 迁出：dock 节点原位归还挂件锚（home——App shell 内常驻锚点；幂等短路） */
function moveDockHome(): void {
  const el = rootRef.value
  const home = homeRef.value
  if (!el || !home || el.parentElement === home) return
  home.appendChild(el)
}

/** 迁入：dock 节点迁入陪伴视图全屏舞台（同一节点 appendChild——元素不重建） */
function moveDockIntoStage(): void {
  const el = rootRef.value
  const stage = document.querySelector(FULLSCREEN_STAGE_SELECTOR)
  if (!el || !stage || el.parentElement === stage) return
  stage.appendChild(el)
}

// 迁出：路由名变化瞬间原位归还（flush sync——先于 RouterView 卸载陪伴视图舞台，
// 防「目标先摘除」时序；Teleport 在该时序下无法收回，故取命令式迁移——登记 notes）
watch(
  () => route.name,
  (name) => {
    if (name !== 'companion' && isFullscreen.value) {
      isFullscreen.value = false
      moveDockHome()
    }
  },
  { flush: 'sync' },
)

// 迁入：陪伴视图挂载后方可解析目标（nextTick——舞台已在文档），ready 才有舞台；
// 快速往返幂等：nextTick 后复验路由名，序列可重入（错误与边界规格）
watch(
  [() => route.name, companionAvailability],
  async ([name]) => {
    if (name !== 'companion') return
    await nextTick()
    if (route.name !== 'companion') return
    const migrate =
      companionAvailability.value === 'ready' &&
      !!document.querySelector(FULLSCREEN_STAGE_SELECTOR)
    isFullscreen.value = migrate
    if (migrate) {
      moveDockIntoStage()
    } else {
      moveDockHome()
    }
  },
  { immediate: true },
)

// ── 收起/展开（偏好持久化 + 刷新还原）──────────────────────────────────────

function readCollapsedPref(): boolean {
  try {
    return localStorage.getItem(DOCK_PREF_KEY) === '1'
  } catch {
    return false // 存储不可用：内存态缺省展开
  }
}

function toggleCollapsed(): void {
  collapsed.value = !collapsed.value
  try {
    localStorage.setItem(DOCK_PREF_KEY, collapsed.value ? '1' : '0')
  } catch {
    /* 存储不可用：本会话内存态生效即可 */
  }
}

// ── 位置（持久化 + 损坏回落 + 边界钳制）────────────────────────────────────

interface DockPos {
  x: number
  y: number
}

function readStoredPos(): DockPos | null {
  try {
    const raw = localStorage.getItem(POS_KEY)
    if (!raw) return null
    const parsed: unknown = JSON.parse(raw)
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      const p = parsed as Record<string, unknown>
      if (
        typeof p.x === 'number' &&
        Number.isFinite(p.x) &&
        typeof p.y === 'number' &&
        Number.isFinite(p.y)
      ) {
        return { x: p.x, y: p.y }
      }
    }
  } catch {
    /* 损坏（非 JSON 等）→ null → 回落默认右下 */
  }
  return null
}

/** 恢复持久位（合法才启用；null = 走 CSS 默认右下锚定） */
const pos = ref<DockPos | null>(readStoredPos())

const dockStyle = computed(() => {
  if (!pos.value) return undefined
  // 过约束解除（演示期修订）：壳体 CSS 锚定用 right/bottom——内联 left/top
  // 一旦与它们并存，「top+bottom+height:auto」= 垂直拉抻到底部预留线、
  // 「left+right+width:auto」= 水平拉抻到右缘——壳不跟手（尺寸拖拽时只见画布
  // 内容范围变化而壳框不变，用户实测反馈）。显式置 auto = 盒子回归内容尺寸、
  // 严格按 left/top 定位（拖拽换位与尺寸拖拽共用此修）。
  return {
    left: `${Math.round(pos.value.x)}px`,
    top: `${Math.round(pos.value.y)}px`,
    right: 'auto',
    bottom: 'auto',
  }
})

function dockSize(): { w: number; h: number } {
  const el = rootRef.value
  return { w: el?.offsetWidth ?? 0, h: el?.offsetHeight ?? 0 }
}

/** 默认位 = 右下（视口内、输入区预留之上）——jsdom 零布局时尺寸按 0 兜底 */
function defaultPos(): DockPos {
  const { w, h } = dockSize()
  return {
    x: Math.max(0, window.innerWidth - w - EDGE_MARGIN_PX),
    y: Math.max(0, window.innerHeight - h - BOTTOM_RESERVE_PX),
  }
}

/** 边界钳制：横 [0, 视口宽-壳宽]，纵 [0, 视口高-壳高-底部预留]（不遮输入区） */
function clampPos(x: number, y: number): DockPos {
  const { w, h } = dockSize()
  const maxX = Math.max(0, window.innerWidth - w)
  const maxY = Math.max(0, window.innerHeight - h - BOTTOM_RESERVE_PX)
  return {
    x: Math.min(Math.max(0, x), maxX),
    y: Math.min(Math.max(0, y), maxY),
  }
}

// ── 拖拽（pointer 序列；点按零位移不误触）───────────────────────────────────

let dragging = false
let dragBase: DockPos = { x: 0, y: 0 }
let dragOrigin = { px: 0, py: 0 }

function onPointerDown(event: PointerEvent): void {
  if (event.button !== 0) return
  // 全屏模式拖拽语义退场（挂件位记忆不被全屏交互覆盖——widget 行为零改动）
  if (isFullscreen.value) return
  if (!rootRef.value) return
  dragging = true
  dragBase = pos.value ?? defaultPos()
  dragOrigin = { px: event.clientX, py: event.clientY }
  window.addEventListener('pointermove', onPointerMove)
  window.addEventListener('pointerup', onPointerUp)
  window.addEventListener('pointercancel', onPointerUp)
}

function onPointerMove(event: PointerEvent): void {
  if (!dragging) return
  pos.value = clampPos(
    dragBase.x + (event.clientX - dragOrigin.px),
    dragBase.y + (event.clientY - dragOrigin.py),
  )
}

function onPointerUp(): void {
  if (!dragging) return
  dragging = false
  window.removeEventListener('pointermove', onPointerMove)
  window.removeEventListener('pointerup', onPointerUp)
  window.removeEventListener('pointercancel', onPointerUp)
  if (pos.value) {
    try {
      localStorage.setItem(POS_KEY, JSON.stringify(pos.value))
    } catch {
      /* 存储不可用：本会话位置生效即可 */
    }
  }
}

// ── 尺寸拖拽（演示期只增：高/宽手柄 + 右下锚定 + 持久化）───────────────

interface DockSize {
  w: number
  h: number
}

function clampSize(w: number, h: number): DockSize {
  const maxW = Math.min(STAGE_MAX_W, Math.max(STAGE_MIN_W, window.innerWidth - 2 * EDGE_MARGIN_PX))
  const maxH = Math.min(
    STAGE_MAX_H,
    Math.max(STAGE_MIN_H, window.innerHeight - BOTTOM_RESERVE_PX - EDGE_MARGIN_PX),
  )
  return {
    w: Math.min(Math.max(STAGE_MIN_W, w), maxW),
    h: Math.min(Math.max(STAGE_MIN_H, h), maxH),
  }
}

function readStoredSize(): DockSize | null {
  try {
    const raw = localStorage.getItem(SIZE_KEY)
    if (!raw) return null
    const parsed: unknown = JSON.parse(raw)
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      const s = parsed as Record<string, unknown>
      if (
        typeof s.w === 'number' &&
        Number.isFinite(s.w) &&
        typeof s.h === 'number' &&
        Number.isFinite(s.h)
      ) {
        return clampSize(s.w, s.h)
      }
    }
  } catch {
    /* 损坏（非 JSON 等）→ null → 走 CSS 出厂尺寸 */
  }
  return null
}

/** 持久 stage 尺寸（合法才启用；null = CSS 出厂 280×340） */
const size = ref<DockSize | null>(readStoredSize())

/** stage 内联尺寸（展开挂件模式才生效——全屏模式由 is-fullscreen 规则族接管） */
const stageStyle = computed(() => {
  if (isFullscreen.value || !size.value) return undefined
  return { width: `${Math.round(size.value.w)}px`, height: `${Math.round(size.value.h)}px` }
})

function persistSize(): void {
  if (!size.value) return
  try {
    localStorage.setItem(SIZE_KEY, JSON.stringify({ w: size.value.w, h: size.value.h }))
  } catch {
    /* 存储不可用：本会话尺寸生效即可 */
  }
}

let resizing = false
let resizeMode: 'both' | 'width' | 'height' = 'both'
let resizeStart: DockSize = { w: STAGE_DEFAULT_W, h: STAGE_DEFAULT_H }
let resizeOrigin = { px: 0, py: 0 }
/** 右下锚定角（拖拽期固定——改尺寸不改锚点，位置记忆语义连续） */
let resizeAnchor = { right: 0, bottom: 0 }
/** 壳体 chrome（根尺寸 − stage 尺寸：padding + head + gap——锚定换算用） */
let resizeChrome = { w: 0, h: 0 }

function onResizeDown(mode: 'both' | 'width' | 'height', event: PointerEvent): void {
  if (event.button !== 0) return
  if (isFullscreen.value || collapsed.value || !rootRef.value) return
  event.stopPropagation()
  resizing = true
  resizeMode = mode
  resizeStart = { ...(size.value ?? { w: STAGE_DEFAULT_W, h: STAGE_DEFAULT_H }) }
  resizeOrigin = { px: event.clientX, py: event.clientY }
  const rect = rootRef.value.getBoundingClientRect()
  const stage = stageRef.value?.getBoundingClientRect()
  resizeAnchor = { right: rect.right, bottom: rect.bottom }
  resizeChrome = {
    w: Math.max(0, rect.width - (stage?.width ?? 0)),
    h: Math.max(0, rect.height - (stage?.height ?? 0)),
  }
  window.addEventListener('pointermove', onResizeMove)
  window.addEventListener('pointerup', onResizeUp)
  window.addEventListener('pointercancel', onResizeUp)
}

function applyResize(w: number, h: number): void {
  size.value = clampSize(w, h)
  // 右下锚定：改尺寸同时改位（锚点 = 原右下角），位置记忆语义连续
  pos.value = clampPos(
    resizeAnchor.right - (size.value.w + resizeChrome.w),
    resizeAnchor.bottom - (size.value.h + resizeChrome.h),
  )
  companionResize(size.value.w, size.value.h)
}

function onResizeMove(event: PointerEvent): void {
  if (!resizing) return
  const dx = event.clientX - resizeOrigin.px
  const dy = event.clientY - resizeOrigin.py
  applyResize(
    resizeMode === 'height' ? resizeStart.w : resizeStart.w - dx,
    resizeMode === 'width' ? resizeStart.h : resizeStart.h - dy,
  )
}

function onResizeUp(): void {
  if (!resizing) return
  resizing = false
  window.removeEventListener('pointermove', onResizeMove)
  window.removeEventListener('pointerup', onResizeUp)
  window.removeEventListener('pointercancel', onResizeUp)
  persistSize()
  if (pos.value) {
    try {
      localStorage.setItem(POS_KEY, JSON.stringify(pos.value))
    } catch {
      /* 存储不可用：本会话位置生效即可 */
    }
  }
}

// ── 画布摆位（元素持久——路由往返/装载完成皆复摆位，实例保活）──────────────

watchEffect(() => {
  const stage = stageRef.value
  const canvas = companionCanvas.value
  if (!stage || !canvas) return
  if (canvas.parentElement !== stage) stage.appendChild(canvas)
})

onBeforeUnmount(() => {
  dragging = false
  resizing = false
  window.removeEventListener('pointermove', onPointerMove)
  window.removeEventListener('pointerup', onPointerUp)
  window.removeEventListener('pointercancel', onPointerUp)
  window.removeEventListener('pointermove', onResizeMove)
  window.removeEventListener('pointerup', onResizeUp)
  window.removeEventListener('pointercancel', onResizeUp)
})
</script>

<template>
  <!-- 挂件锚（常驻——App shell 内迁移归还位；空态零占位）＋  挂件本体。
        全屏模式：/companion 期同一 DOM 节点迁入视图舞台（appendChild——单例
       不重建）；挂件模式原位渲染（DOM 形态与 等价） -->
  <div ref="homeRef" class="companion-dock-home">
    <div
      v-if="visible"
      ref="rootRef"
      class="companion-dock"
      :class="{ 'is-collapsed': visualCollapsed, 'is-fullscreen': isFullscreen }"
      :data-state="visualCollapsed ? 'collapsed' : 'expanded'"
      :data-mode="isFullscreen ? 'fullscreen' : 'widget'"
      :style="isFullscreen ? undefined : dockStyle"
      @pointerdown="onPointerDown"
    >
      <div class="companion-dock-head">
        <span class="companion-dock-name">{{ companionName }}</span>
        <button
          type="button"
          class="companion-dock-toggle"
          :aria-expanded="collapsed ? 'false' : 'true'"
          :aria-label="collapsed ? '展开形象挂件' : '收起形象挂件'"
          @click="toggleCollapsed"
        >
          {{ collapsed ? '▢' : '▣' }}
        </button>
      </div>
      <div
        v-show="!visualCollapsed"
        ref="stageRef"
        class="companion-dock-stage"
        :style="stageStyle"
      >
        <div v-if="companionLoading" class="loading-skeleton">
          <div class="loading-skeleton-bar"></div>
          <div class="loading-skeleton-line"></div>
          <div class="loading-skeleton-line"></div>
        </div>
        <div
          v-else-if="companionAvailability === 'unavailable'"
          class="companion-dock-error"
          role="status"
        >
          {{ companionUnavailableReason }}
        </div>
      </div>
      <!-- 尺寸手柄（展开挂件模式才在场；stop 防误触拖拽——上缘调高、左缘调宽、
           角部双向；右下锚定语义：拖小即向右下收，拖大即向左上扩） -->
      <template v-if="!visualCollapsed && !isFullscreen">
        <span
          class="companion-dock-resize"
          data-resize="height"
          aria-hidden="true"
          @pointerdown="onResizeDown('height', $event)"
        ></span>
        <span
          class="companion-dock-resize"
          data-resize="width"
          aria-hidden="true"
          @pointerdown="onResizeDown('width', $event)"
        ></span>
        <span
          class="companion-dock-resize"
          data-resize="both"
          aria-hidden="true"
          @pointerdown="onResizeDown('both', $event)"
        ></span>
      </template>
    </div>
  </div>
</template>
