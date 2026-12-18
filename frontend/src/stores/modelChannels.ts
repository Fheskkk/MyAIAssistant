/**
 * stores/modelChannels ——模型渠道「模型清单」会话内缓存。
 *
 * 载体选择（「组件外 store 或模块级 ref」）：**模块级 WeakMap 按应用实例分桶**。
 * 桶键 = createAssistantApp 每次装配产出的 app 对象（工厂缝）：
 * - 会话语义：一次应用装配 = 一个会话；页内导航（/settings/* 往返）只换页面组件
 *   不换 app → 组件卸载重挂缓存命中，重进页零重复请求；
 * - 隔离语义：每例独立装配（测试套件 mountAssistant 每例新建 app）→ 新桶 →
 *   进页自动拉取面逐例成立（若用全局单例模块态，跨例缓存残留会让「挂载即拉取」
 * 的请求集断言失真——以 msw 计数为行为观测面，载体不判）。
 * - 组件外模块态（非组件实例 ref）——规格要求；「测试连接并拉取模型」= 该渠道
 *   缓存刷新面（refresh 语义）；失败报文同样入桶（重进页零重复请求同律——
 *   失败渠道的重拉走「测试连接」显式刷新，不静默重试）。
 *
 * 零端点契约改动：纯消费 端点族 GET /config/providers/{name}/models
 * （响应为 {models:[...]} 信封）。
 */
import { getCurrentInstance, reactive } from 'vue'
import { apiRequest } from '../api/client'

/** 渠道拉取态：'idle' 未拉 | 'loading' 在途 | 'settled' 已落定（成功/失败/空清单） */
export type ChannelFetchState = 'idle' | 'loading' | 'settled'

/** 单个应用会话的渠道模型缓存桶（组件外模块态——按 app 实例分桶） */
export interface ChannelModelsCache {
  /** 已拉模型清单（渠道名 → 模型数组；空数组 = 已拉但为空——正常面非错误） */
  models: Record<string, string[]>
  /** 拉取失败报文（失败渠道候选缺席 + 详情行内错误条） */
  errors: Record<string, string>
  /** 各渠道拉取态（降级形态判据：全渠道 settled 且零已拉模型） */
  state: Record<string, ChannelFetchState>
}

const cacheByApp = new WeakMap<object, ChannelModelsCache>()

/** 取指定应用会话的缓存桶（缺席即建；app 缺席形态兜底一次性桶——不落地 WeakMap） */
export function channelModelsCacheFor(app: object | undefined): ChannelModelsCache {
  let cache = app ? cacheByApp.get(app) : undefined
  if (!cache) {
    cache = reactive<ChannelModelsCache>({ models: {}, errors: {}, state: {} })
    if (app) cacheByApp.set(app, cache)
  }
  return cache
}

/**
 * 组件 setup 缝：取当前组件所属应用会话的缓存桶（getCurrentInstance 仅 setup 期有效——
 * 调用点必须在组件顶层，页内导航往返共用同一桶）。
 */
export function useChannelModelsCache(): ChannelModelsCache {
  return channelModelsCacheFor(getCurrentInstance()?.appContext.app)
}

/** 解析 GET /config/providers/{name}/models 响应：{models:[...]} 信封 */
function parseModelsPayload(data: unknown): string[] {
  const raw = (data as { models?: unknown } | null)?.models
  if (!Array.isArray(raw)) return []
  return raw.filter((m): m is string => typeof m === 'string' && m.length > 0)
}

/**
 * 拉取单渠道模型清单并入会话缓存。
 * - refresh 缺省（进页自动拉取/补拉）：缓存命中（settled/loading）直接返回——重进页
 *   零重复请求；
 * - refresh: true（「测试连接并拉取模型」）：强制重拉 = 该渠道缓存刷新面（在途防重复
 *   由页面 testing 旗标承保——按钮禁重复， 交互锚 3 继承）。
 * 失败容忍：报文入 errors、已拉清单出候选（models 条目移除），
 * state 照常落 settled——不阻塞他渠道与角色行。
 */
export async function fetchChannelModels(
  cache: ChannelModelsCache,
  name: string,
  opts: { refresh?: boolean } = {},
): Promise<void> {
  if (!opts.refresh) {
    const st = cache.state[name]
    if (st === 'loading' || st === 'settled') return
  }
  cache.state[name] = 'loading'
  try {
    const data = await apiRequest<unknown>('GET', `config/providers/${encodeURIComponent(name)}/models`)
    cache.models[name] = parseModelsPayload(data)
    delete cache.errors[name]
  } catch (e) {
    delete cache.models[name]
    cache.errors[name] = e instanceof Error ? e.message : String(e)
  } finally {
    cache.state[name] = 'settled'
  }
}

/** 渠道缓存条目清除（添加/删除渠道落点——同渠道名重建时强制重拉，零陈旧候选） */
export function clearChannelModels(cache: ChannelModelsCache, name: string): void {
  delete cache.models[name]
  delete cache.errors[name]
  delete cache.state[name]
}
