/**
 * stores/brand ——品牌外置与按连接隔离的头像资源。
 *
 * - 优先从通用资源库读取 brand.json 和头像；缓存分区按连接档案 id 隔离，
 *   服务端清单的 server_id 用于确认后端身份。未变化文件由资源同步层校验后
 *   直接复用；头像只使用本次同步返回的条目，避免换图后继续命中旧文件。
 * - AI 名称与头像还读取 /companion/config：自设名（identity.md）优先于
 *   形象 display_name，再回退 brand.json；后端签发的 ai_avatar_url 是头像
 *   权威（含默认头像），只有完全缺席时才使用当前形象头像。
 * - 无桌面壳/清单失败时回退原网络 fetch；404、网络失败、JSON 损坏
 *   或字段缺失均使用中性回退值，不阻断聊天主链路。
 * - 每次切换连接立即清除上一后端的头像，异步响应落地前校验代次与 base，
 *   防止 A 的图片/品牌名称显示到 B。
 */
import { ref } from 'vue'
import { authHeaders, currentApiBase, joinUrl } from '../api/client'
import { currentConnectionEpoch } from './connectionEpoch'
import { detectResourceTarget, syncResourceCache } from '../companion/resourceCache'

export interface BrandInfo {
  ai_name: string
  user_name: string
  app_title: string
  /** 后端品牌头像版本（用于同 URL 换图后的缓存失效；缺省 = 不附加查询串）。 */
  ai_avatar_version?: string
  user_avatar_version?: string
  /** 后端签发的头像相对 URL（默认头像也会带版本查询串）。 */
  ai_avatar_url?: string
  user_avatar_url?: string
  /** 是否为用户上传的自定义头像；初始默认头像为 false。 */
  ai_avatar_custom?: boolean
  user_avatar_custom?: boolean
  /** 独立名称记录的版本号与状态（仅 GET /config/brand 返回；brand.json 无此字段）。 */
  names_revision?: number
  names_state?: string
}

/** /companion/config 中与展示身份相关的可选键。 */
interface CompanionBrandInfo {
  ai_name?: unknown
  display_name?: unknown
  avatar_url?: unknown
}

/** 中性回退值 = brand.example.json 字面（规格冻结） */
export const BRAND_FALLBACK: BrandInfo = {
  ai_name: 'zero',
  user_name: '用户',
  app_title: 'zero',
}

export const brand = ref<BrandInfo>({ ...BRAND_FALLBACK })

/** 头像 URL 可能是 Tauri asset URL，也可能是后端的 HTTP URL。 */
export const avatars = ref<{ ai: string | null; user: string | null }>({ ai: null, user: null })

function pickField(value: unknown, fallback: string): string {
  return typeof value === 'string' && value.trim() ? value : fallback
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/** 响应内容类型（空值放行：Tauri asset 协议可能不带头）。 */
function responseContentType(response: Response): string {
  return (response.headers.get('content-type') ?? '').toLowerCase()
}

/** brand.json 必须是 JSON；缺失文件被 SPA 回退成 200 text/html 时拒绝。 */
function isJsonResponse(response: Response): boolean {
  const type = responseContentType(response)
  return !type || type.includes('json')
}

/** 头像必须是图片；缺失文件被 SPA 回退成 200 text/html 时拒绝。 */
function isImageResponse(response: Response): boolean {
  const type = responseContentType(response)
  return !type || type.startsWith('image/')
}

/** 拉取代次：切换连接后旧品牌的迟到响应不得覆盖新后端。 */
let brandGeneration = 0

function activeRequest(generation: number, epoch: number, baseUrl: string): boolean {
  return generation === brandGeneration
    && epoch === currentConnectionEpoch()
    && baseUrl === currentApiBase()
}

async function readBrandJson(localUrl: string, baseUrl: string): Promise<unknown> {
  if (localUrl) {
    try {
      const response = await fetch(localUrl)
      if (response.ok && isJsonResponse(response)) return await response.json()
    } catch {
      /* 本地条目异常：继续尝试网络 */
    }
  }
  try {
    const response = await fetch(joinUrl(baseUrl, 'brand.json'))
    if (!response.ok || !isJsonResponse(response)) return null
    return await response.json()
  } catch {
    return null
  }
}

/** 形象配置：companion 关闭 / 未选形象时返回 null，品牌回退保持原样。 */
async function readCompanionConfig(baseUrl: string): Promise<CompanionBrandInfo | null> {
  try {
    const response = await fetch(joinUrl(baseUrl, 'companion/config'), {
      headers: authHeaders(),
    })
    if (!response.ok || !isJsonResponse(response)) return null
    const data: unknown = await response.json()
    return isRecord(data) ? data : null
  } catch {
    return null
  }
}

/** 后端签发的头像路径只接受同源相对路径。 */
function safeAvatarPath(value: unknown): string {
  if (typeof value !== 'string') return ''
  const path = value.trim()
  if (!path.startsWith('/') || path.startsWith('//') || path.includes('\\')) return ''
  if (path.split('/').includes('..')) return ''
  return path
}

/** 资源清单键使用解码后的无查询串路径（与后端 manifest 的 path 对齐）。 */
function localResourceKey(avatarPath: string): string {
  let decoded = avatarPath
  try {
    decoded = decodeURIComponent(avatarPath)
  } catch {
    /* 非法转义保留原路径 */
  }
  return decoded.split('?')[0].replace(/^\/+/, '')
}

/** 按名称约定构造头像路径（静态品牌面约定；后端签发的 ai_avatar_url/user_avatar_url 优先）。 */
function avatarNamePath(name: string, version: string): string {
  if (!name) return ''
  const suffix = version ? `?v=${encodeURIComponent(version)}` : ''
  return `/${name}-头像.png${suffix}`
}

/**
 * 解析单侧头像：只信任本次资源同步返回的本地条目；否则走带版本查询串的
 * 网络请求。换图后 manifest 哈希变化会重新下载，不会继续显示旧头像。
 */
async function resolveAvatarPath(
  avatarPath: string,
  localResources: Map<string, string> | null,
  generation: number,
  epoch: number,
  baseUrl: string,
): Promise<string | null> {
  const safe = safeAvatarPath(avatarPath)
  if (!safe) return null
  const key = localResourceKey(safe)
  const local = key ? localResources?.get(key) ?? '' : ''
  if (local) return local
  try {
    const url = joinUrl(baseUrl, safe)
    // 头像读面与 /assets 同属受保护资源；先带认证探测可用性，
    // 真正显示由 AuthedImage 再取一次 Blob（Tauri 内才能带令牌）。
    const response = await fetch(url, { headers: authHeaders() })
    if (!activeRequest(generation, epoch, baseUrl)) return null
    if (response.ok && isImageResponse(response)) return url
  } catch {
    /* 离线 / 404 / 网络失败 → null（CSS 珠兜底） */
  }
  return null
}

export interface LoadBrandOptions {
  /** true = 等 names_revision 读完才返回（名称保存遇到版本冲突后用：返回时
   *  brand.names_revision 已是服务端当前值，读不到（失败、超时）则缺席）。缺省不等：
   *  品牌主链路不被 GET /config/brand 拖慢。 */
  awaitNamesRevision?: boolean
}

/** 补拉 names_revision 的超时（毫秒）：超过就放弃，按读不到处理。 */
const NAMES_REVISION_TIMEOUT_MS = 5000

/** 拉取品牌；任何失败走回退，不向调用方抛错。 */
export async function loadBrand(options: LoadBrandOptions = {}): Promise<BrandInfo> {
  const generation = ++brandGeneration
  const epoch = currentConnectionEpoch()
  const baseUrl = currentApiBase()
  brand.value = { ...BRAND_FALLBACK }
  avatars.value = { ai: null, user: null }

  let serverId = ''
  let localResources: Map<string, string> | null = null
  try {
    const target = await detectResourceTarget()
    if (!activeRequest(generation, epoch, baseUrl)) return brand.value
    if (target) {
      serverId = target.serverId
      localResources = await syncResourceCache({
        profileId: target.profileId, serverId: target.serverId, epoch, scope: 'brand',
      })
      if (!activeRequest(generation, epoch, baseUrl)) return brand.value
    }
  } catch {
    serverId = ''
    localResources = null
  }

  const loaded: BrandInfo = { ...BRAND_FALLBACK }
  const localBrand = serverId
    ? localResources?.get('brand.json') ?? ''
    : ''
  const [data, companion] = await Promise.all([
    readBrandJson(localBrand, baseUrl),
    readCompanionConfig(baseUrl),
  ])
  if (!activeRequest(generation, epoch, baseUrl)) return brand.value
  let brandAiName = BRAND_FALLBACK.ai_name
  if (isRecord(data)) {
    brandAiName = pickField(data.ai_name, BRAND_FALLBACK.ai_name)
    loaded.ai_name = brandAiName
    loaded.user_name = pickField(data.user_name, BRAND_FALLBACK.user_name)
    loaded.app_title = pickField(data.app_title, BRAND_FALLBACK.app_title)
    loaded.ai_avatar_version = pickField(data.ai_avatar_version, '')
    loaded.user_avatar_version = pickField(data.user_avatar_version, '')
    loaded.ai_avatar_url = pickField(data.ai_avatar_url, '')
    loaded.user_avatar_url = pickField(data.user_avatar_url, '')
    loaded.ai_avatar_custom = data.ai_avatar_custom === true
    loaded.user_avatar_custom = data.user_avatar_custom === true
  }
  // AI 自设名（identity.md）> 形象 display_name > brand.json ai_name。
  const companionAiName = pickField(companion?.ai_name, '')
    || pickField(companion?.display_name, '')
  if (companionAiName) loaded.ai_name = companionAiName
  brand.value = loaded
  if (typeof document !== 'undefined') document.title = loaded.app_title

  const userPromise = resolveAvatarPath(
    loaded.user_avatar_url || avatarNamePath(loaded.user_name, loaded.user_avatar_version ?? ''),
    localResources, generation, epoch, baseUrl,
  )
  // 后端签发的 URL 是权威；没签发（品牌存储不可用、走静态品牌面）时才按品牌名约定探测头像文件。
  let ai = await resolveAvatarPath(
    loaded.ai_avatar_url || avatarNamePath(brandAiName, loaded.ai_avatar_version ?? ''),
    localResources, generation, epoch, baseUrl,
  )
  if (!activeRequest(generation, epoch, baseUrl)) return brand.value
  const user = await userPromise
  if (!activeRequest(generation, epoch, baseUrl)) return brand.value
  if (!ai) {
    // 品牌头像完全缺席（存储降级）时才使用当前形象自带的头像。
    ai = await resolveAvatarPath(
      safeAvatarPath(companion?.avatar_url),
      localResources, generation, epoch, baseUrl,
    )
    if (!activeRequest(generation, epoch, baseUrl)) return brand.value
  }
  avatars.value = { ai, user }
  if (options.awaitNamesRevision) await refreshNamesRevision(generation, epoch, baseUrl)
  else void refreshNamesRevision(generation, epoch, baseUrl)
  return brand.value
}

/**
 * 补拉 names_revision/names_state（唯一来源 GET /config/brand；brand.json 与
 * /companion/config 都不带这两个字段）。失败一律静默（未认证、网络错误、
 * 响应形状不对都一样）：不影响品牌展示主链路，也不触发全局的未授权提示（这里用
 * 裸 fetch，不经 apiRequest）。revision 缺席时名称卡保存不带 expected_revision
 * （后端该字段可选，缺省即不做冲突检查）。
 */
async function refreshNamesRevision(
  generation: number,
  epoch: number,
  baseUrl: string,
): Promise<void> {
  // 带超时：loadBrand({ awaitNamesRevision: true }) 的调用方（名称卡的 409 分支）在等它，
  // 挂死的 GET /config/brand 不能让它的保存键一直忙着。超时按失败处理（同下面的 catch）。
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), NAMES_REVISION_TIMEOUT_MS)
  try {
    const response = await fetch(joinUrl(baseUrl, 'config/brand'), {
      headers: authHeaders(),
      signal: controller.signal,
    })
    if (!activeRequest(generation, epoch, baseUrl)) return
    if (!response.ok || !isJsonResponse(response)) return
    const data: unknown = await response.json()
    if (!activeRequest(generation, epoch, baseUrl)) return
    if (!isRecord(data)) return
    if (typeof data.names_revision === 'number') brand.value.names_revision = data.names_revision
    if (typeof data.names_state === 'string') brand.value.names_state = data.names_state
  } catch {
    /* 离线 / 网络失败 / 超时：名称卡仍可用，仅缺 revision 时退化提示 */
  } finally {
    clearTimeout(timer)
  }
}
