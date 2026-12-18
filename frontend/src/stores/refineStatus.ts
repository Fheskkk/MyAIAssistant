/**
 * stores/refineStatus —— 提炼管道运行状态（全局单例轮询）。
 *
 * 后端 `/monitor/refine/status` 只读 `data/state/refine_runtime.json` 轻量镜像；
 * 客户端在顶栏徽标与监测页共享同一份数据，只启动一个轮询器：
 * 运行中 2s、需关注 5s、空闲 15s。
 */
import { ref } from 'vue'
import { apiRequest } from '../api/client'

export type RefineState = 'idle' | 'running' | 'waiting' | 'attention'

export interface RefinePipelineStatus {
  state: RefineState
  processed: number
  total: number | null
  pending: number | null
  started_at: string | null
  finished_at: string | null
  message: string | null
  error: string | null
}

export interface RefineStatusBody {
  updated_at: string | null
  nightly_at: string | null
  pipelines: Record<string, RefinePipelineStatus>
}

export const refineStatus = ref<RefineStatusBody | null>(null)
export const refineStatusError = ref('')

let timer: ReturnType<typeof setTimeout> | null = null
let subscribers = 0
let inflight: Promise<void> | null = null

export async function refreshRefineStatus(): Promise<void> {
  if (inflight) return inflight
  inflight = (async () => {
    try {
      const body = await apiRequest<RefineStatusBody>('GET', 'monitor/refine/status')
      // 服务端不给 pipelines 时按空表处理。
      refineStatus.value = { ...body, pipelines: body?.pipelines ?? {} }
      refineStatusError.value = ''
    } catch (e) {
      refineStatusError.value = e instanceof Error ? e.message : String(e)
    } finally {
      inflight = null
    }
  })()
  return inflight
}

function nextInterval(): number {
  const pipelines = Object.values(refineStatus.value?.pipelines ?? {})
  if (pipelines.some((p) => p.state === 'running' || p.state === 'waiting')) return 2000
  if (pipelines.some((p) => p.state === 'attention')) return 5000
  return 15000
}

function schedule(): void {
  if (subscribers <= 0) return
  timer = setTimeout(async () => {
    await refreshRefineStatus()
    schedule()
  }, nextInterval())
}

/** 引用计数订阅：多个组件共享一个轮询器。 */
export function subscribeRefineStatus(): void {
  subscribers += 1
  if (subscribers === 1) {
    void refreshRefineStatus().then(schedule)
  }
}

export function unsubscribeRefineStatus(): void {
  subscribers = Math.max(0, subscribers - 1)
  if (subscribers === 0 && timer) {
    clearTimeout(timer)
    timer = null
  }
}

/** 连接档案切换：旧后端状态立即失效（下一次轮询落新连接）。 */
export function resetRefineStatus(): void {
  refineStatus.value = null
  refineStatusError.value = ''
}
