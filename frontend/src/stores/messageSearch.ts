import { ref } from 'vue'

import { apiRequest } from '../api/client'

/**
 * stores/messageSearch ——消息查找浮层的全局态（侧栏入口与对话页共用）。
 *
 * 产品口径：单窗口一条全局时间线，查找覆盖全部历史（服务端 GET /history/search）。
 * 点结果不走 store 传递目标：浮层直接把对话页推到 `/?anchor=<event_id>`，
 * 由 ChatView 按路由参数拉锚点页并短暂高亮（可刷新、无跨组件竞态）。
 */

/** 搜索浮层开关（侧栏「查找消息」入口） */
export const searchOpen = ref(false)

/** 全局时间线的历史总条数（GET /history 的 total；null = 未知/读取失败）。 */
export const timelineTotal = ref<number | null>(null)

export function openMessageSearch(): void {
  searchOpen.value = true
}

export function closeMessageSearch(): void {
  searchOpen.value = false
}

/** 侧栏总数：只接受非负整数；缺失/异常置 null，界面显示「状态不可用」而不是 0。 */
export function setTimelineTotal(total: unknown): void {
  if (typeof total === 'number' && Number.isFinite(total) && total >= 0) {
    timelineTotal.value = Math.floor(total)
    return
  }
  timelineTotal.value = null
}

/** 非对话页也要有真实概览：只取 1 条，用 total 填侧栏；失败保持 null。 */
export async function refreshTimelineTotal(): Promise<void> {
  try {
    const data = await apiRequest<{ total?: unknown }>('GET', 'history?limit=1')
    setTimelineTotal(data.total)
  } catch {
    /* 保留 null，侧栏显示「状态不可用」，不拿 0 冒充 */
  }
}
