/**
 * stores/connectionEpoch ——连接代次单一来源。
 *
 * 独立零依赖模块：连接档案切换时递增；HTTP、WS、语音、后台任务与 Live2D
 * 回调在异步续延处比对捕获值，迟到结果直接作废。stores/connection 负责
 * 递增与重置，本模块只持有计数，避免视图层为读取代次引入连接/网络依赖。
 */
import { ref } from 'vue'

export const connectionEpoch = ref(0)

/** 捕获当前代次（异步操作开始处调用）。 */
export function currentConnectionEpoch(): number {
  return connectionEpoch.value
}

/** 捕获值与当前代次一致 = 异步结果仍属于当前连接。 */
export function isConnectionEpochCurrent(epoch: number): boolean {
  return epoch === connectionEpoch.value
}
