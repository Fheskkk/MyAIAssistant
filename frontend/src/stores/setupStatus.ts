/**
 * stores/setupStatus ——「模型未配置」状态缓存 + 低频轮询（桌面对话页共用）。
 *
 * - refreshSetupStatus：拉 GET /config/setup-status；形状不认/请求失败一律按
 *   「未知」降级（不阻塞聊天，界面最多给一行非阻塞提示）；
 * - ready=false（缺配置）期间低频轮询，ready=true / 未知时立即停表；
 * - 对话页挂载即拉一次，切换连接档案、WS 重连后重新拉；设置页保存后回到
 *   对话页会重新挂载，同样重新拉——无需重启。
 */
import { computed, ref } from 'vue'
import { apiRequest } from '../api/client'
import { isChatModelMissing, parseSetupStatus, type SetupStatus } from '../api/setupStatus'

/** 缺配置期间的低频轮询间隔（只在对话页打开时生效）。 */
export const SETUP_POLL_INTERVAL_MS = 30_000

/** 最近一次成功解析的状态；null = 未知（旧服务端/尚未拉到）。 */
export const setupStatus = ref<SetupStatus | null>(null)
/** 状态接口失败或响应形状不认（旧服务端兼容面）。 */
export const setupStatusUnavailable = ref(false)
/** 至少尝试拉过一次。 */
export const setupStatusChecked = ref(false)

/** 缺对话模型 → 禁用发送（唯一的阻塞角色；向量/重排/识图只警告）。 */
export const chatModelMissing = computed(() => isChatModelMissing(setupStatus.value))

let inflight: Promise<void> | null = null
let pollTimer: ReturnType<typeof setTimeout> | null = null
let watchers = 0

function clearPollTimer(): void {
  if (pollTimer !== null) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

function syncPolling(): void {
  const shouldPoll = watchers > 0 && setupStatus.value?.ready === false
  if (!shouldPoll) {
    clearPollTimer()
    return
  }
  if (pollTimer !== null) return
  pollTimer = setTimeout(() => {
    pollTimer = null
    void refreshSetupStatus()
  }, SETUP_POLL_INTERVAL_MS)
}

/** 拉一次状态（并发调用合并为一次请求；force = 等旧请求落定后再拉一次，
 *  用于切换连接/发送 503 这类必须拿到新结果的场合）。失败不抛出，交给界面降级。 */
export function refreshSetupStatus(force = false): Promise<void> {
  if (inflight) {
    if (!force) return inflight
    // 旧请求可能属于上一个连接（已被 abort）：不拿它的结论，落定后重新拉
    return inflight.then(() => refreshSetupStatus())
  }
  inflight = (async () => {
    try {
      const payload = await apiRequest<unknown>('GET', 'config/setup-status')
      const parsed = parseSetupStatus(payload)
      setupStatus.value = parsed
      setupStatusUnavailable.value = parsed === null
    } catch {
      setupStatus.value = null
      setupStatusUnavailable.value = true
    } finally {
      setupStatusChecked.value = true
      inflight = null
      syncPolling()
    }
  })()
  return inflight
}

/** 对话页挂载时订阅（挂载即拉一次；返回取消函数，卸载时清表）。 */
export function startSetupStatusWatch(): () => void {
  watchers += 1
  void refreshSetupStatus()
  return () => {
    watchers = Math.max(0, watchers - 1)
    syncPolling()
  }
}

/** 测试用：复位模块内存态与定时器（localStorage 不动）。 */
export function __resetSetupStatusForTests(): void {
  clearPollTimer()
  inflight = null
  watchers = 0
  setupStatus.value = null
  setupStatusUnavailable.value = false
  setupStatusChecked.value = false
}
