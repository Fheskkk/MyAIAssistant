import { ref } from 'vue'

/**
 * stores/messageSearch ——消息查找浮层的全局态（侧栏入口与对话页共用）。
 *
 * 产品口径：单窗口一条全局时间线，查找覆盖全部历史（服务端 GET /history/search）。
 * 点结果不走 store 传递目标：浮层直接把对话页推到 `/?anchor=<event_id>`，
 * 由 ChatView 按路由参数拉锚点页并短暂高亮（可刷新、无跨组件竞态）。
 */

/** 搜索浮层开关（侧栏「查找消息」入口） */
export const searchOpen = ref(false)

/** 全局时间线的历史总条数（GET /history 的 total；0 = 未知/空，侧栏不展示） */
export const timelineTotal = ref(0)

export function openMessageSearch(): void {
  searchOpen.value = true
}

export function closeMessageSearch(): void {
  searchOpen.value = false
}

/** 侧栏总数：只接受非负整数，异常值按未知（0）处理，不展示伪造数字。 */
export function setTimelineTotal(total: unknown): void {
  const value = typeof total === 'number' && Number.isFinite(total) ? Math.floor(total) : 0
  timelineTotal.value = value > 0 ? value : 0
}
