/**
 * stores/profileActivity ——连接档案切换时的活动清理登记处。
 *
 * 长生命周期 composable（实时语音上行、图片/语音上传）在创建时登记清理回调，
 * 档案切换时由 stores/connection 统一调用：关闭上行 WS、停止采集、abort 在途
 * 上传。回调不 dispose 实例本身——切换后同一实例仍可继续为新档案工作。
 */
type ProfileResetHandler = () => void

const handlers = new Set<ProfileResetHandler>()

/** 登记清理回调；返回注销函数（composable dispose 时调用）。 */
export function registerProfileResetHandler(handler: ProfileResetHandler): () => void {
  handlers.add(handler)
  return () => {
    handlers.delete(handler)
  }
}

/** 依次执行全部清理回调（单个失败不影响其他）。 */
export function runProfileResetHandlers(): void {
  for (const handler of Array.from(handlers)) {
    try {
      handler()
    } catch {
      /* 清理失败不阻断其他活动取消 */
    }
  }
}

/** 测试/观测面：当前登记数。 */
export function profileResetHandlerCount(): number {
  return handlers.size
}

export function __clearProfileResetHandlersForTests(): void {
  handlers.clear()
}
