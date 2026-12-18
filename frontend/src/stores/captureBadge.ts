/**
 * stores/captureBadge ——捕获角标 per-webview 响应式镜像。
 *
 * 角标是纯本地可感知面：不经服务器、不落事件流、零上报。
 * 状态机在 shell/badge（createCaptureBadge——淡出常量在彼处）；本件只把状态机
 * 镜像成 Vue 响应式 ref 供 components/CaptureBadge.vue 渲染。主窗口与形象窗口
 * 是两个 webview（两份 JS 上下文）——capture_request 落在哪个窗口的下行连接，
 * 角标就出现在哪个窗口（该窗口即当次捕获的感知面；形象窗口即形象端显示形态）。
 */
import { ref } from 'vue'
import { createCaptureBadge, type CaptureBadgePayload } from '../shell/badge'

/** 角标可见性（渲染面唯一开关） */
export const captureBadgeVisible = ref(false)
/** 当次捕获成败（true = 缩略图；false = 通用图标） */
export const captureBadgeOk = ref(false)
/** 成功缩略图（PNG base64；失败/缺席 = null） */
export const captureBadgeThumbnail = ref<string | null>(null)

const badge = createCaptureBadge({
  onChange: ({ visible, payload }) => {
    captureBadgeVisible.value = visible
    captureBadgeOk.value = payload?.ok ?? false
    captureBadgeThumbnail.value = payload?.ok ? (payload.thumbnailB64 ?? null) : null
  },
})

/** 管线角标通知面（deps.showBadge 唯一挂接点）；静默兜底——可感知面永不连坐主干 */
export function notifyCaptureBadge(payload: CaptureBadgePayload): void {
  try {
    badge.show(payload)
  } catch {
    /* 角标缺席不连坐 */
  }
}
