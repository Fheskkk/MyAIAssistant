/**
 * shell/badge ——捕获缩略图角标状态机。
 *
 * 我是：纯本地可感知面的状态机——show(payload) 展示、数秒自动淡出、重复捕获
 * 刷新载荷并重起淡出计时。我不是：渲染本体（components/CaptureBadge.vue 读
 * stores/captureBadge 镜像态）、不是 WS 接线（shell/capture 管线）。
 *
 * - 淡出时长 = 壳端常量 CAPTURE_BADGE_FADE_MS（出厂常量，非配置键、不进
 *   brand.json）；deps.fadeMs 为注入缝，缺席取常量。
 * - 「不阻塞壳其余交互 / 不抢焦点」是渲染面语义（pointer-events:none，组件承载）；
 *   状态机只管可见性生命周期。
 * - 成功载荷带截图缩略图（thumbnailB64），失败载荷 ok=false（渲染面换通用图标）。
 * - 淡出后当前载荷清空（不残留上一张截图）；纯本地：零上报、零持久化。
 */
export interface CaptureBadgePayload {
  ok: boolean
  thumbnailB64?: string
}

/** 状态镜像（onChange 回调载荷——store/渲染面据此同步） */
export interface CaptureBadgeState {
  visible: boolean
  payload: CaptureBadgePayload | null
}

/** 角标淡出时长（毫秒）——「数秒淡出」的壳端常量 */
export const CAPTURE_BADGE_FADE_MS = 4000

export interface CaptureBadgeDeps {
  /** 淡出时长注入缝（测试/壳定制；缺席 = CAPTURE_BADGE_FADE_MS） */
  fadeMs?: number
  /** 状态变化回调（store 镜像挂接；缺席 = 零回调） */
  onChange?: (state: CaptureBadgeState) => void
}

export interface CaptureBadge {
  /** 展示角标并重起淡出计时（重复捕获 = 刷新载荷，旧定时器作废不提前隐藏） */
  show: (payload: CaptureBadgePayload) => void
  isVisible: () => boolean
  current: () => CaptureBadgePayload | null
}

export function createCaptureBadge(deps: CaptureBadgeDeps = {}): CaptureBadge {
  const fadeMs =
    typeof deps.fadeMs === 'number' && deps.fadeMs >= 0 ? deps.fadeMs : CAPTURE_BADGE_FADE_MS
  let visible = false
  let payload: CaptureBadgePayload | null = null
  let timer: ReturnType<typeof setTimeout> | null = null

  const emit = (): void => {
    deps.onChange?.({ visible, payload: payload ? { ...payload } : null })
  }

  function clearTimer(): void {
    if (timer !== null) {
      clearTimeout(timer)
      timer = null
    }
  }

  function show(next: CaptureBadgePayload): void {
    clearTimer() // 重复捕获：旧淡出计时作废，从本次起重新计（不提前隐藏新角标）
    payload = { ...next }
    visible = true
    emit()
    timer = setTimeout(() => {
      timer = null
      visible = false
      payload = null // 淡出即清载荷——不残留上一张截图
      emit()
    }, fadeMs)
  }

  return {
    show,
    isVisible: () => visible,
    current: () => (payload ? { ...payload } : null),
  }
}
