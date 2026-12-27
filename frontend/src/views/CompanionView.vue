<script setup lang="ts">
/**
 * CompanionView（companion）——陪伴视图。
 *
 * 我是：第七视图——同一 dock 单例的全屏模式容器（「单例不重建」：路由切换
 * 只变容器尺寸与交互面，模型零重载）。迁入迁出由 CompanionDock 以 Teleport 承载
 * （本视图只交付迁入目标舞台 data-companion-fullscreen-stage），本组件零实例管理。
 * 我不是：运行时（src/companion/runtime，零直接触达——「视图不直接碰运行时」）、
 * 不是装载编排（stores/companion）、不是挂件拖拽（交付面只消费）。
 *
 * 注视跟随：视图容器 pointermove → 坐标相对画布中心归一化
 * [-1,1]，y 轴翻转钉死（屏幕系向下为正 → 模型系向上为正：左上=(-1,1)、右下=(1,-1)）
 * → store 缝 companionLookAt(x, y)；指针离场 → 回中；路由离开 → 停跟（监听随组件
 * 卸载自清理）。reduce-motion → 瞬时化（无插值，单次调用直达目标）；常态 →
 * 30fps 心跳循环内缓动步进（渲染循环陪伴视图期在跑的上限同 runtime 30fps），
 * 收敛后贴值调用（坐标去重）。
 *
 * 点击热区：视图容器 pointerdown → store 缝 companionTapAt(x, y)
 * 坐标转发（命中判定由 runtime 承载——模型几何唯一持有者；本组件零几何知识）。
 *
 * 空态：availability ≠ ready → .empty-state 容器 + 温情语义占位文案；
 * 导航第七路同域门控（AppSidebar）。
 *
 * 形象窗口形态（单页双形态）：路由 query mode === 'overlay' 时进入 overlay 形态——
 * 本视图只渲染 companion 画布（连接态徽标 DOM 保留但视觉退场；头部/导航/设置/chat
 * 面由 App.vue 壳层退场）；document.body 挂 overlay 形态专属 transparent class
 * （路由离开即摘除——生命周期随本组件 watch/unmount 自清理）；存储同源 = overlay
 * 窗口与主窗同 webview 存储分区，store 直读零二次配置 UI。
 * mode 缺席 = 默认形态零改动。
 * 视图层零 Tauri npm 包依赖：拖动与右键菜单动作只读 window.__TAURI__ 全局桥
 * （window/overlay-actions.ts），浏览器/测试环境静默缺席。
 *
 * overlay 语音主互动（语音 + emotion 驱动）：overlay 形态下右键菜单「开始/结束
 * 语音对话」= 一轮语音会话切换（idle → start；任何态 → stop——编排面
 * useOverlayConversation，本视图只承接菜单动作/预探/提示/当轮气泡 DOM 观测面）；
 * 麦克风权限预探在本视图承载（先探权限零 POST：被拒即不建会话不起上行，回 idle +
 * 菜单内提示）；离线（connectionState ≠ connected）菜单语音项禁用、零请求；
 * 窗口 hide 收尾在编排面 visibilitychange 承载。默认形态零触碰。
 *
 * 小屏：stage 以 aspect-ratio 锁 280:340 内部分辨率比 + max 约束等比缩放不裁剪
 * 头部（保底面——本实现只做等比，布局适配归）。
 * 样式全部落 src/style.css（.companion-view 规则族——组件零 scoped 块）。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { classifyMicFailure } from '../audio/voiceErrors'
import {
  companionAvailability,
  companionCapabilities,
  companionActiveExpressions,
  companionActionBusyId,
  companionCapabilityError,
  companionClearExpressions,
  companionLookAt,
  companionName,
  companionPanBy,
  companionPanEnd,
  companionParts,
  companionPartsError,
  companionPartsLoading,
  companionResetView,
  companionResize,
  companionTapAt,
  companionToggleExpression,
  companionPlayAction,
  companionUnavailableReason,
  companionZoomBy,
  startOverlayCompanionStream,
  stopOverlayCompanionStream,
} from '../stores/companion'
import {
  publishCompanionPartsSnapshot,
  subscribeCompanionPartsCommands,
} from '../overlay/parts-bridge'
import { connectionState, probeConnection, type ConnectionState } from '../stores/connection'
import { useOverlayConversation } from '../composables/useOverlayConversation'
import {
  invokeOverlayWindowAction,
  setOverlayWindowSize,
  toggleOverlayPartsPanel,
  startOverlayWindowDrag,
  startOverlayWindowResize,
  type OverlayResizeDirection,
  type OverlayWindowAction,
} from '../overlay/window-actions'

/** 渲染循环节流上限：30fps（与 runtime 同限） */
const FRAME_MIN_INTERVAL_MS = 1000 / 30
/** 注视缓动步进系数（0..1；reduce-motion 旁路本系数——瞬时化） */
const GAZE_EASE_FACTOR = 0.35
/** 注视收敛阈值（|Δ| 低于即贴值收敛——保证末值精确） */
const GAZE_EPSILON = 0.005
/** overlay 拖动阈值（px）：小于该位移视为原地点击，不启动窗口拖动 */
const DRAG_THRESHOLD_PX = 5
/** 右键菜单尺寸估算（用于把菜单夹在窗口内；含缩放项与提示行） */
const MENU_WIDTH_PX = 164
const MENU_HEIGHT_PX = 320
/** overlay 窗口尺寸记忆（逻辑像素；与 tauri.conf.json min/max 同源） */
const OVERLAY_SIZE_KEY = 'assistant_companion_overlay_size'
const OVERLAY_MIN_W = 180
const OVERLAY_MIN_H = 200
const OVERLAY_MAX_W = 800
const OVERLAY_MAX_H = 1000
/** overlay 八向缩放命中面（四边 + 四角——正常窗口拖拽直觉；pos 决定 CSS 位置）。 */
const OVERLAY_RESIZE_HANDLES: ReadonlyArray<{
  direction: OverlayResizeDirection
  pos: 'n' | 's' | 'e' | 'w' | 'nw' | 'ne' | 'sw' | 'se'
}> = [
  { direction: 'North', pos: 'n' },
  { direction: 'South', pos: 's' },
  { direction: 'East', pos: 'e' },
  { direction: 'West', pos: 'w' },
  { direction: 'NorthWest', pos: 'nw' },
  { direction: 'NorthEast', pos: 'ne' },
  { direction: 'SouthWest', pos: 'sw' },
  { direction: 'SouthEast', pos: 'se' },
]

const rootRef = ref<HTMLElement | null>(null)
const stageRef = ref<HTMLElement | null>(null)

const ready = computed(() => companionAvailability.value === 'ready')

// ── overlay 形态（单页双形态——query mode=overlay 才进入；缺席 = 默认形态） ──

const route = useRoute()

/** 形象窗口形态判据（路由参数而非新入口文件） */
const overlayMode = computed(() => route.query.mode === 'overlay')

/** body 形态专属 class：overlay 在场挂上（Tauri 透明窗需要 document 背景透明），
 *  路由离开/组件卸载即摘除（形态专属，离即摘——watch + unmount 双保险）。 */
const OVERLAY_BODY_CLASS = 'overlay-transparent'

function setOverlayBodyClass(on: boolean): void {
  if (typeof document === 'undefined') return
  document.body.classList.toggle(OVERLAY_BODY_CLASS, on)
}

watch(overlayMode, (on) => setOverlayBodyClass(on), { immediate: true })

// ── 连接态徽标（connectionState 面直读——离线降级/恢复复用现有状态） ──

/** 徽标文案映射（色盲面走文案词族：在线/离线/连接中/认证失败——UNREACHABLE
 *  = 离线，CONNECTED = 已连接） */
const BADGE_LABELS: Record<ConnectionState, string> = {
  configured: '待连接',
  unconfigured: '待连接',
  checking: '连接中',
  connected: '已连接',
  'auth-failed': '认证失败',
  unreachable: '离线',
}

const badgeLabel = computed(() => BADGE_LABELS[connectionState.value] ?? '待连接')

// ── overlay 语音主互动（点击唤起——编排面在 useOverlayConversation）────────

const overlayVoice = useOverlayConversation()
const overlayVoiceState = overlayVoice.state
const overlayUserText = overlayVoice.userText
const overlayAssistantText = overlayVoice.assistantText

/** 权限被拒/启动失败提示（气泡行内承托，菜单收起后仍保留原因可见） */
const OVERLAY_VOICE_HINT_FAILED = '语音启动失败，请检查麦克风或语音服务配置后重试。'
const overlayVoiceHint = ref('')

watch(overlayVoice.notice, (value) => {
  if (value) overlayVoiceHint.value = value
})

const voiceActionBusy = ref(false)

// ── overlay 右键菜单（形象功能入口；左键只负责拖动）────────────────────────
/** 窗口活动边框：点击/聚焦窗口内显示，点击窗口外（失焦）隐藏——透明窗可拖拽边界提示 */
const overlayFrameActive = ref(false)
const menuOpen = ref(false)
const menuX = ref(0)
const menuY = ref(0)
let dragPending = false
let dragStartX = 0
let dragStartY = 0
/** 模型平移手势态（左键拖动形象；与窗口移动/缩放解耦） */
let panning = false
let panPointerId = -1
let lastPanX = 0
let lastPanY = 0

const menuVoiceDisabled = computed(
  () =>
    voiceActionBusy.value ||
    overlayVoice.starting.value ||
    (overlayVoiceState.value === 'idle' && connectionState.value !== 'connected'),
)

const menuVoiceLabel = computed(() => {
  if (voiceActionBusy.value || overlayVoice.starting.value) return '正在启动语音…'
  if (overlayVoiceState.value !== 'idle') return '结束语音对话'
  if (connectionState.value !== 'connected') return '语音不可用（未连接）'
  return '开始语音对话'
})

function closeOverlayMenu(): void {
  menuOpen.value = false
}

/** 打开独立形象控制面板窗口（定位/尺寸由壳侧紧贴形象窗口右侧；不改形象窗口尺寸）。 */
function openPartsPanel(): void {
  closeOverlayMenu()
  toggleOverlayPartsPanel()
}

/** overlay → 面板：下发当前部件目录与加载态。 */
function publishPartsSnapshot(): void {
  publishCompanionPartsSnapshot({
    displayName: companionName.value,
    parts: companionParts.value,
    loading: companionPartsLoading.value,
    error: companionPartsError.value,
    capabilities: companionCapabilities.value.map((item) => ({
      id: item.id,
      kind: item.kind,
      name: item.name,
      supported: item.supported !== false,
    })),
    activeExpressions: companionActiveExpressions.value,
    actionBusyId: companionActionBusyId.value,
    capabilityError: companionCapabilityError.value,
  })
}

let unsubscribePartsCommands: (() => void) | null = null

/** 右键菜单定位：夹在窗口矩形内，避免菜单溢出 248×340 */
function openOverlayMenu(event: MouseEvent): void {
  if (!overlayMode.value) return
  event.preventDefault()
  const maxX = Math.max(8, window.innerWidth - MENU_WIDTH_PX - 8)
  const maxY = Math.max(8, window.innerHeight - MENU_HEIGHT_PX - 8)
  menuX.value = Math.min(Math.max(8, event.clientX), maxX)
  menuY.value = Math.min(Math.max(8, event.clientY), maxY)
  dragPending = false
  menuOpen.value = true
  // overlay 与主窗口各持独立 store：启动探测失败/迟到配置后，下一次打开菜单
  // 再探一次（connected/checking 不重复打 /config）。
  if (connectionState.value !== 'connected' && connectionState.value !== 'checking') {
    void probeConnection()
  }
}

function onContextMenu(event: MouseEvent): void {
  if (!overlayMode.value) return
  openOverlayMenu(event)
}

function onWindowKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape' && menuOpen.value) closeOverlayMenu()
}

function onWindowFocus(): void {
  if (overlayMode.value) overlayFrameActive.value = true
}

function onWindowBlur(): void {
  // 点击窗口外 = 失焦：活动边框/部件面板退场（透明窗边界提示随之消失）
  overlayFrameActive.value = false
  // 语音启动中保留菜单以承接权限失败提示；其余失焦即收起，避免菜单浮在别的窗口上
  if (!voiceActionBusy.value) closeOverlayMenu()
}

function runMenuAction(action: OverlayWindowAction): void {
  closeOverlayMenu()
  invokeOverlayWindowAction(action)
}

/** 麦克风权限/设备预探：返回 null = 可用；非 null = 具体原因（权限/无设备/被占用分开，不误报权限） */
async function probeOverlayMic(): Promise<string | null> {
  const md = navigator.mediaDevices
  if (!md || typeof md.getUserMedia !== 'function') {
    return classifyMicFailure(null, { probeUnavailable: true }).message
  }
  try {
    const stream = await md.getUserMedia({ audio: true })
    for (const t of stream.getTracks()) t.stop()
    return null
  } catch (err) {
    return classifyMicFailure(err).message
  }
}

/** 语音会话开关（右键菜单入口；左键只负责拖动） */
async function toggleOverlayVoice(): Promise<void> {
  if (!overlayMode.value || !ready.value) return
  if (connectionState.value !== 'connected') {
    overlayVoiceHint.value = connectionState.value === 'auth-failed'
      ? '语音不可用：访问令牌无效，请在主窗口「设置 → 连接」里检查令牌。'
      : '语音不可用：连不上后端服务器，请检查网络或服务器地址。'
    return
  }
  if (voiceActionBusy.value || overlayVoice.starting.value) return
  if (overlayVoiceState.value !== 'idle') {
    overlayVoice.stop()
    overlayVoice.notice.value = ''
    overlayVoiceHint.value = ''
    return
  }
  voiceActionBusy.value = true
  try {
    overlayVoiceHint.value = ''
    overlayVoice.notice.value = ''
    const micError = await probeOverlayMic()
    if (micError) {
      overlayVoiceHint.value = micError
      return
    }
    await overlayVoice.start()
    if (overlayVoiceState.value === 'idle' && !overlayVoice.starting.value) {
      overlayVoiceHint.value = overlayVoice.notice.value || OVERLAY_VOICE_HINT_FAILED
    }
  } finally {
    voiceActionBusy.value = false
  }
}

async function onMenuVoice(): Promise<void> {
  if (menuVoiceDisabled.value) return
  if (overlayVoiceState.value !== 'idle') {
    overlayVoice.stop()
    closeOverlayMenu()
    return
  }
  await toggleOverlayVoice()
  if (!overlayVoiceHint.value) closeOverlayMenu()
}

/** overlay 滚轮缩放形象（每格 10%，0.5..2.5 倍率；仅形象窗口，不劫持主聊天滚动）。 */
function onWheelZoom(event: WheelEvent): void {
  if (!overlayMode.value || !ready.value) return
  event.preventDefault()
  companionZoomBy(event.deltaY < 0 ? 1.1 : 1 / 1.1)
  closeOverlayMenu()
}

/** 右键菜单：恢复自动适配基线（清除本形象已记住的缩放与位置）。 */
function onMenuResetView(): void {
  companionResetView()
  closeOverlayMenu()
}

// ── overlay 窗口缩放（右下角抓手 / 系统边缘；尺寸记忆 + 画布同步）────────────

function clampOverlaySize(width: number, height: number): { w: number; h: number } {
  return {
    w: Math.min(OVERLAY_MAX_W, Math.max(OVERLAY_MIN_W, Math.round(width))),
    h: Math.min(OVERLAY_MAX_H, Math.max(OVERLAY_MIN_H, Math.round(height))),
  }
}

function readStoredOverlaySize(): { w: number; h: number } | null {
  try {
    const raw = localStorage.getItem(OVERLAY_SIZE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as { w?: unknown; h?: unknown }
    const width = Number(parsed?.w)
    const height = Number(parsed?.h)
    if (!Number.isFinite(width) || !Number.isFinite(height)) return null
    return clampOverlaySize(width, height)
  } catch {
    return null
  }
}

function persistOverlaySize(width: number, height: number): void {
  try {
    localStorage.setItem(OVERLAY_SIZE_KEY, JSON.stringify(clampOverlaySize(width, height)))
  } catch {
    /* 存储不可用：本会话尺寸生效即可 */
  }
}

let overlayResizeObserver: ResizeObserver | null = null
let overlaySizeSaveTimer: ReturnType<typeof setTimeout> | null = null
/** 首次观察回调只同步画布（窗口尺寸恢复可能尚在途中，避免把旧尺寸写回记忆）。 */
let overlaySizeBaselineReady = false

function attachOverlayResizeObserver(el: HTMLElement | null): void {
  overlayResizeObserver?.disconnect()
  overlayResizeObserver = null
  overlaySizeBaselineReady = false
  if (!overlayMode.value || !el || typeof ResizeObserver === 'undefined') return
  overlayResizeObserver = new ResizeObserver((entries) => {
    const rect = entries[0]?.contentRect
    if (!rect || rect.width <= 0 || rect.height <= 0) return
    const size = clampOverlaySize(rect.width, rect.height)
    companionResize(size.w, size.h)
    if (!overlaySizeBaselineReady) {
      overlaySizeBaselineReady = true
      return
    }
    if (overlaySizeSaveTimer !== null) clearTimeout(overlaySizeSaveTimer)
    overlaySizeSaveTimer = setTimeout(() => {
      overlaySizeSaveTimer = null
      persistOverlaySize(size.w, size.h)
    }, 300)
  })
  overlayResizeObserver.observe(el)
}

/** 边/角抓手：交给系统做窗口 resize（ResizeObserver 负责画布与记忆同步）。 */
function onOverlayResizeDown(
  direction: OverlayResizeDirection,
  event: PointerEvent,
): void {
  if (event.button !== 0) return
  event.preventDefault()
  event.stopPropagation()
  overlayFrameActive.value = true
  startOverlayWindowResize(direction)
}

/** 顶部移动条：拖动移动窗口（OS 级窗口拖动，与模型平移分离）。 */
function onMoveBarDown(event: PointerEvent): void {
  if (event.button !== 0) return
  event.preventDefault()
  event.stopPropagation()
  overlayFrameActive.value = true
  startOverlayWindowDrag()
}

// ── 注视跟随（归一化 + y 轴翻转 + 缓动/瞬时双模）──────────────────────────────

const gazeTarget = { x: 0, y: 0 }
const gazeCurrent = { x: 0, y: 0 }
let gazeRaf = 0
let lastStepAt = 0

function prefersReduceMotion(): boolean {
  try {
    return (
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches
    )
  } catch {
    return false
  }
}

/** 视口坐标 → 画布中心归一化 [-1,1]；y 轴翻转（屏幕向下为正 → 模型向上为正）。
 *  基准元素 = 迁入画布（模型视觉中心）→ 全屏舞台 → 视图根（逐级回落；jsdom 零布局
 *  下统一矩形桩同值收敛）。宽/高非正（零布局）→ null 零调用。 */
function normalizePoint(clientX: number, clientY: number): { x: number; y: number } | null {
  const el =
    (stageRef.value?.querySelector('canvas') as HTMLElement | null) ??
    stageRef.value ??
    rootRef.value
  if (!el) return null
  const rect = el.getBoundingClientRect()
  if (!(rect.width > 0) || !(rect.height > 0)) return null
  const nx = ((clientX - rect.left) / rect.width) * 2 - 1
  const ny = 1 - ((clientY - rect.top) / rect.height) * 2
  return { x: Math.min(1, Math.max(-1, nx)), y: Math.min(1, Math.max(-1, ny)) }
}

function applyGaze(): void {
  companionLookAt(gazeCurrent.x, gazeCurrent.y)
}

/** 缓动步进（心跳循环帧内调用）：向目标推进一步并调用注视缝；收敛即贴值一次 */
function stepGaze(): void {
  const dx = gazeTarget.x - gazeCurrent.x
  const dy = gazeTarget.y - gazeCurrent.y
  if (Math.abs(dx) <= GAZE_EPSILON && Math.abs(dy) <= GAZE_EPSILON) {
    if (gazeCurrent.x !== gazeTarget.x || gazeCurrent.y !== gazeTarget.y) {
      gazeCurrent.x = gazeTarget.x
      gazeCurrent.y = gazeTarget.y
      applyGaze()
    }
    return
  }
  gazeCurrent.x += dx * GAZE_EASE_FACTOR
  gazeCurrent.y += dy * GAZE_EASE_FACTOR
  applyGaze()
}

/** 渲染循环心跳：陪伴视图期自续调度（30fps 上限，跳帧仍续帧），驱动注视
 *  缓动；离开视图即取消（onBeforeUnmount）。reduce-motion 命中则循环不启动。 */
function viewTick(now: number): void {
  gazeRaf = requestAnimationFrame(viewTick)
  if (now - lastStepAt < FRAME_MIN_INTERVAL_MS) return
  lastStepAt = now
  stepGaze()
}

function startGazeLoop(): void {
  if (gazeRaf || typeof requestAnimationFrame !== 'function') return
  lastStepAt = 0
  gazeRaf = requestAnimationFrame(viewTick)
}

function stopGazeLoop(): void {
  if (gazeRaf) {
    cancelAnimationFrame(gazeRaf)
    gazeRaf = 0
  }
}

function onPointerMove(event: PointerEvent): void {
  // 模型平移：超过阈值后持续跟随（指针捕获防拖出窗口丢事件）
  if (overlayMode.value && panning) {
    const dx = event.clientX - lastPanX
    const dy = event.clientY - lastPanY
    lastPanX = event.clientX
    lastPanY = event.clientY
    if (dx !== 0 || dy !== 0) companionPanBy(dx, dy)
    return
  }
  if (overlayMode.value && dragPending) {
    if ((event.buttons & 1) === 0) {
      dragPending = false
    } else if (
      Math.hypot(event.clientX - dragStartX, event.clientY - dragStartY) >= DRAG_THRESHOLD_PX
    ) {
      dragPending = false
      panning = true
      lastPanX = event.clientX
      lastPanY = event.clientY
      try {
        rootRef.value?.setPointerCapture?.(panPointerId)
      } catch {
        /* 捕获失败：窗口内移动仍生效 */
      }
      return
    }
  }
  if (!ready.value) return
  const p = normalizePoint(event.clientX, event.clientY)
  if (!p) return
  gazeTarget.x = p.x
  gazeTarget.y = p.y
  if (prefersReduceMotion() || typeof requestAnimationFrame !== 'function') {
    // reduce-motion：瞬时化（无缓动插值；distinct 坐标 ≤1）
    gazeCurrent.x = p.x
    gazeCurrent.y = p.y
    applyGaze()
    return
  }
  startGazeLoop()
}

function onPointerLeave(): void {
  if (panning) return
  dragPending = false
  if (!ready.value) return
  gazeTarget.x = 0
  gazeTarget.y = 0
  const settled = Math.abs(gazeCurrent.x) <= GAZE_EPSILON && Math.abs(gazeCurrent.y) <= GAZE_EPSILON
  if (prefersReduceMotion() || typeof requestAnimationFrame !== 'function' || settled) {
    // 回中瞬时调用（once）：reduce / 无 rAF / 已在中心域——单次 lookAt(0,0) 直达
    gazeCurrent.x = 0
    gazeCurrent.y = 0
    applyGaze()
    return
  }
  // 常态缓回正中：心跳循环步进收敛，末次贴值 (0,0)
  startGazeLoop()
}

function endPan(): void {
  if (!panning) return
  panning = false
  try {
    rootRef.value?.releasePointerCapture?.(panPointerId)
  } catch {
    /* 已释放/捕获缺席：静默 */
  }
  panPointerId = -1
  companionPanEnd()
}

function onPointerUp(event: PointerEvent): void {
  if (panning) {
    endPan()
    dragPending = false
    return
  }
  if (dragPending) {
    dragPending = false
    // 未拖动才算点击（点触热区在抬手时触发——拖动平移不误触点触动作）
    if (overlayMode.value && ready.value) {
      companionTapAt(event.clientX, event.clientY)
    }
  }
}

function onPointerCancel(): void {
  dragPending = false
  endPan()
}

// ── 点击热区 / overlay 阈值拖动（坐标转发缝——命中判定在 runtime）────────────

function onPointerDown(event: PointerEvent): void {
  if (overlayMode.value) overlayFrameActive.value = true
  if (event.button !== 0) return
  const target = event.target
  // 菜单/壳内控件不参与模型热区与拖动
  if (target instanceof HTMLElement && target.closest('button, a, input, textarea, select')) return
  if (overlayMode.value) {
    // 兜底窗口移动：Alt + 左键拖动任意空白/形象区域（顶部横条被遮挡时仍可移动）
    if (event.altKey) {
      event.preventDefault()
      overlayFrameActive.value = true
      startOverlayWindowDrag()
      return
    }
    if (menuOpen.value) closeOverlayMenu()
    dragPending = true
    dragStartX = event.clientX
    dragStartY = event.clientY
    panning = false
    panPointerId = event.pointerId
    return
  }
  if (!ready.value) return
  companionTapAt?.(event.clientX, event.clientY)
}

// ── 生命周期（循环启停——离开视图即暂停）────────────────────────────────

onMounted(() => {
  window.addEventListener('keydown', onWindowKeydown)
  window.addEventListener('focus', onWindowFocus)
  window.addEventListener('blur', onWindowBlur)
  if (ready.value && !prefersReduceMotion()) startGazeLoop()
  // overlay 是独立 webview/独立 store：启动探测一次，令徽标与语音菜单拿到
  // 真实连接态；非 overlay 形态零新增 /config 请求。
  if (overlayMode.value) {
    // 常驻形象指令通道：不开语音也直接收服务端 avatar_action / emotion（不依赖主窗转发）。
    startOverlayCompanionStream()
    const stored = readStoredOverlaySize()
    if (stored) setOverlayWindowSize(stored.w, stored.h)
    void probeConnection()
    // 独立形象控制面板：overlay 持有能力目录与激活态，面板经 Tauri 事件订阅快照并回发命令
    void subscribeCompanionPartsCommands({
      onRequest: publishPartsSnapshot,
      onExpressionToggle: (id) => { void companionToggleExpression(id) },
      onExpressionsClear: () => companionClearExpressions(),
      onAction: (id) => { void companionPlayAction(id) },
    }).then((unsubscribe) => {
      unsubscribePartsCommands = unsubscribe
    })
    publishPartsSnapshot()
    watch(
      [
        companionName,
        companionParts,
        companionPartsLoading,
        companionPartsError,
        companionCapabilities,
        companionActiveExpressions,
        companionActionBusyId,
        companionCapabilityError,
      ],
      () => publishPartsSnapshot(),
    )
  }
  attachOverlayResizeObserver(stageRef.value)
})

// 舞台在 ready 后才挂载：ref 就绪即接管尺寸观测（窗口缩放 → 画布/模型适配）
watch(stageRef, (el) => attachOverlayResizeObserver(el), { flush: 'post' })

watch(ready, (isReady) => {
  if (isReady && !prefersReduceMotion()) {
    startGazeLoop()
  } else {
    stopGazeLoop()
  }
})

onBeforeUnmount(() => {
  stopGazeLoop()
  window.removeEventListener('keydown', onWindowKeydown)
  window.removeEventListener('focus', onWindowFocus)
  window.removeEventListener('blur', onWindowBlur)
  overlayFrameActive.value = false
  overlayResizeObserver?.disconnect()
  overlayResizeObserver = null
  if (overlaySizeSaveTimer !== null) {
    clearTimeout(overlaySizeSaveTimer)
    overlaySizeSaveTimer = null
  }
  setOverlayBodyClass(false) // overlay 形态 class 随组件卸载摘除（防跨形态串扰）
  menuOpen.value = false
  unsubscribePartsCommands?.()
  unsubscribePartsCommands = null
  stopOverlayCompanionStream()
  overlayVoice.dispose() // 录音中卸载 = stop 收尾 + 下行订阅释放 + hide 监听摘除
})
</script>

<template>
  <div
    ref="rootRef"
    class="companion-view"
    :class="{ 'companion-view--overlay': overlayMode }"
    @pointermove="onPointerMove"
    @pointerleave="onPointerLeave"
    @pointerdown="onPointerDown"
    @pointerup="onPointerUp"
    @pointercancel="onPointerCancel"
    @contextmenu="onContextMenu"
    @wheel="onWheelZoom"
  >
    <!-- 活动边框（背景保持透明；点击/聚焦窗口内显示，点击窗口外失焦隐藏） -->
    <div
      v-if="overlayMode"
      class="companion-overlay-frame"
      :class="{ 'is-on': overlayFrameActive }"
      data-testid="overlay-frame"
      aria-hidden="true"
    ></div>
    <!-- 顶部移动条（拖动移动窗口；与模型平移/缩放分离） -->
    <div
      v-if="overlayMode"
      class="companion-overlay-move-bar"
      :class="{ 'is-on': overlayFrameActive }"
      data-testid="overlay-move-bar"
      title="拖动移动窗口（或按住 Alt 拖动任意位置）"
      aria-hidden="true"
      @pointerdown="onMoveBarDown"
      @click.stop
    ></div>
    <template v-if="ready">
      <!-- 迁入舞台：dock 单例经 Teleport 迁入（元素不重建——CompanionDock 负责迁入迁出） -->
      <div ref="stageRef" class="companion-view-stage" data-companion-fullscreen-stage></div>
      <!-- 四边 + 四角窗口缩放命中面（仅 overlay；透明窗口用光标反馈可拖拽方向） -->
      <template v-if="overlayMode">
        <span
          v-for="handle in OVERLAY_RESIZE_HANDLES"
          :key="handle.pos"
          class="companion-overlay-resize"
          :class="`companion-overlay-resize--${handle.pos}`"
          :data-testid="`overlay-resize-${handle.pos}`"
          aria-hidden="true"
          @pointerdown="onOverlayResizeDown(handle.direction, $event)"
          @click.stop
        ></span>
      </template>
      <p v-if="!overlayMode" class="companion-view-hint">指针移动，它会看向你；轻点它，会有回应。</p>
      <!-- 连接态徽标（overlay 形态专属——离线降级面：复用 stores/connection
           既有 connectionState，data-state 随态直读；
           离线点击闪烁提示——提示语义在场） -->
      <div
        v-if="overlayMode"
        class="companion-overlay-badge"
        data-testid="connection-status-badge"
        :data-state="connectionState"
      >
        <span class="companion-overlay-badge-dot" aria-hidden="true"></span>
        <span>{{ badgeLabel }}</span>
      </div>
      <!-- 当轮气泡 + 会话态载体（data-state 四态直读——直接反映 composable
           state；user final 定稿滞留 + assistant chunk 累积，新一轮 start 轮替清空；
           提示行 = 权限被拒/启动失败错误面。气泡零 pointer 事件——点击穿透至形象热区） -->
      <div
        v-if="overlayMode"
        class="companion-overlay-conv"
        data-testid="overlay-conversation"
        :data-state="overlayVoiceState"
        aria-live="polite"
      >
        <p v-if="overlayUserText" class="companion-overlay-conv-line companion-overlay-conv-user">
          {{ overlayUserText }}
        </p>
        <p
          v-if="overlayAssistantText"
          class="companion-overlay-conv-line companion-overlay-conv-assistant"
        >
          {{ overlayAssistantText }}
        </p>
        <p v-if="overlayVoiceHint" class="companion-overlay-conv-line companion-overlay-conv-hint">
          {{ overlayVoiceHint }}
        </p>
      </div>
    </template>
    <div v-else class="empty-state">
      它还没有形象——等它到来，这里就是它陪你待着的地方。
      <p v-if="companionUnavailableReason" class="companion-empty-reason">
        {{ companionUnavailableReason }}
      </p>
    </div>
    <!-- overlay 右键菜单：左键只拖动，语音/窗口动作统一从这里进入 -->
    <div
      v-if="overlayMode && menuOpen"
      class="companion-overlay-menu"
      role="menu"
      data-testid="overlay-context-menu"
      :style="{ left: `${menuX}px`, top: `${menuY}px` }"
      @pointerdown.stop
      @click.stop
      @contextmenu.prevent.stop
    >
      <button
        type="button"
        class="companion-overlay-menu-item"
        role="menuitem"
        data-testid="overlay-menu-voice"
        :disabled="menuVoiceDisabled"
        @click="onMenuVoice"
      >
        {{ menuVoiceLabel }}
      </button>
      <div class="companion-overlay-menu-separator" aria-hidden="true"></div>
      <button
        type="button"
        class="companion-overlay-menu-item"
        role="menuitem"
        data-testid="overlay-menu-open-main"
        @click="runMenuAction('overlay_open_main')"
      >
        打开主窗口
      </button>
      <button
        type="button"
        class="companion-overlay-menu-item"
        role="menuitem"
        data-testid="overlay-menu-parts"
        @click="openPartsPanel"
      >
        表情与动作
      </button>
      <button
        type="button"
        class="companion-overlay-menu-item"
        role="menuitem"
        data-testid="overlay-menu-reset-view"
        @click="onMenuResetView"
      >
        重置形象位置和大小
      </button>
      <button
        type="button"
        class="companion-overlay-menu-item"
        role="menuitem"
        data-testid="overlay-menu-hide"
        @click="runMenuAction('overlay_hide')"
      >
        隐藏形象
      </button>
      <button
        type="button"
        class="companion-overlay-menu-item"
        role="menuitem"
        data-testid="overlay-menu-quit"
        @click="runMenuAction('overlay_quit')"
      >
        退出应用
      </button>
      <p class="companion-overlay-menu-hint" data-testid="overlay-menu-controls-hint">
        拖动形象移动模型 · 顶部横条/Alt+拖动移动窗口 · 滚轮缩放
      </p>
      <p
        v-if="overlayVoiceHint"
        class="companion-overlay-menu-hint"
        data-testid="overlay-menu-hint"
      >
        {{ overlayVoiceHint }}
      </p>
    </div>
  </div>
</template>
