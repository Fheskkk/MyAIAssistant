/**
 * 软键盘可见性：安卓 WebView 弹出键盘时视觉视口会明显变矮。
 * 用视觉视口与布局视口的高度差判断，只影响底部页签显隐，不改页面结构。
 */

/** 高度差超过这个值才当作键盘（地址栏收缩、手势条等小变化不算）。 */
export const KEYBOARD_MIN_GAP_PX = 160

export function isKeyboardOpen(layoutHeight: number, visualHeight: number): boolean {
  if (!Number.isFinite(layoutHeight) || !Number.isFinite(visualHeight)) return false
  if (layoutHeight <= 0 || visualHeight <= 0) return false
  return layoutHeight - visualHeight > KEYBOARD_MIN_GAP_PX
}

interface VisualViewportLike {
  height: number
  addEventListener(type: 'resize' | 'scroll', listener: () => void): void
  removeEventListener(type: 'resize' | 'scroll', listener: () => void): void
}

/**
 * 监听键盘显隐，回调只在状态变化时触发。
 * 浏览器 / jsdom 没有 visualViewport 时静默不监听（键盘事件不影响页签）。
 */
export function watchKeyboard(onChange: (open: boolean) => void): () => void {
  const viewport = (window as unknown as { visualViewport?: VisualViewportLike }).visualViewport
  if (!viewport) return () => {}
  let last = false
  const update = (): void => {
    const next = isKeyboardOpen(window.innerHeight, viewport.height)
    if (next === last) return
    last = next
    onChange(next)
  }
  viewport.addEventListener('resize', update)
  viewport.addEventListener('scroll', update)
  update()
  return () => {
    viewport.removeEventListener('resize', update)
    viewport.removeEventListener('scroll', update)
  }
}
