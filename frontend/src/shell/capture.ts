/**
 * shell/capture ——壳端屏幕捕获管线。
 *
 * 我是：capture_request → 捕获源 → capture_result/capture_error 的壳侧半面管线，
 * 三帧族信封固定（request_id 回声对账；v1 帧无参数——光标屏判定在捕获源内，
 * display/region 扩展位不进 v1 帧）。我不是：WS 接线
 * （ws/stream 认领 capture_* 帧后交 handleMessage）、不是角标渲染
 * （deps.showBadge 回调壳端 stores/captureBadge）。
 *
 * - 捕获源注入（opts.captureSource，离线测试以假源注入）：capture(): Promise<
 *   {imageB64, metadata}>；分类失败以带 kind 的 CaptureSourceError 拒绝
 *   （kind ∈ black_screen/permission_denied/capture_failed）；无 kind 异常 →
 *   管线兜底映射 capture_failed（其余异常桶）。
 * - 失败不炸壳、不断链：handleMessage 对未知/畸形帧一律忽略（与对端忽略纪律对称）；
 *   捕获异常在异步续延内收敛为 capture_error 帧，零上抛。
 * - 回帧走常驻下行连接（上行 /audio 仅录音时存在）——send 出口由
 *   接线面绑定到下行 socket；连续失败不影响后续请求（管线无状态，逐请求独立）。
 * - 生产捕获源 createTauriCaptureSource：经 window.__TAURI__.core.invoke 调壳侧
 *   Rust 命令（零 @tauri-apps 包依赖）；测试形态桥缺席 →
 *   capture_failed 降级，不炸不重试。
 */
import type { CaptureBadgePayload } from './badge'

/** 分类错误 kind 全集 */
export const ERROR_KINDS = ['black_screen', 'permission_denied', 'capture_failed'] as const
export type CaptureErrorKind = (typeof ERROR_KINDS)[number]

/** 捕获源分类错误（kind 语义：DRM 黑屏 / 权限拒绝 / 其余捕获失败） */
export class CaptureSourceError extends Error {
  readonly kind: CaptureErrorKind
  constructor(kind: CaptureErrorKind, message: string) {
    super(message)
    this.name = 'CaptureSourceError'
    this.kind = kind
  }
}

export function isCaptureSourceError(err: unknown): err is CaptureSourceError {
  return err instanceof CaptureSourceError
}

/** 错误对象 kind 归一：带 kind 且在全集内（CaptureSourceError 语义——鸭子判定，
 *  不锁构造器形态）→ 透传；其余（无 kind / kind 不在全集）→ capture_failed 兜底
 *  （其余异常桶；未知 kind 不回传对端——kind 全集固定）。 */
export function captureKindOf(err: unknown): CaptureErrorKind {
  if (isRecord(err)) {
    const k = err.kind
    if (typeof k === 'string' && (ERROR_KINDS as readonly string[]).includes(k)) {
      return k as CaptureErrorKind
    }
  }
  return 'capture_failed'
}

export interface CaptureSourceResult {
  imageB64: string
  metadata: Record<string, unknown>
}

export interface CaptureSource {
  capture: () => Promise<CaptureSourceResult>
}

export interface ShellCaptureDeps {
  /** 回传帧出口（对象形态；接线面序列化为 JSON 文本走常驻下行连接） */
  send: (frame: unknown) => void
  /** 角标触发面（成功 = 缩略图载荷；失败 = ok:false 通用图标语义） */
  showBadge: (payload: CaptureBadgePayload) => void
}

export interface ShellCaptureOpts {
  /** 捕获源注入点（测试假源；缺席 = 生产 Tauri 源） */
  captureSource?: CaptureSource
}

export interface ShellCaptureEntry {
  /** WS 收帧入口（壳侧半面）。返回是否 capture 帧族（true = 已消费——接线面据此
   *  不再交 parseStreamFrame）；未知/畸形帧返回 false 且零副作用。永不抛。 */
  handleMessage: (text: string) => boolean
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/** 文本帧解析：JSON 对象形态才认（畸形/空帧/裸文本 → null，忽略不炸） */
function parseFrame(text: string): Record<string, unknown> | null {
  const trimmed = text.trim()
  if (!trimmed.startsWith('{')) return null
  try {
    const frame: unknown = JSON.parse(trimmed)
    return isRecord(frame) ? frame : null
  } catch {
    return null
  }
}

/** capture 帧族判定（族内帧含畸形一律消费，不流入文本帧解析） */
function captureFamilyType(
  type: unknown,
): 'capture_request' | 'capture_result' | 'capture_error' | null {
  if (type === 'capture_request' || type === 'capture_result' || type === 'capture_error') {
    return type
  }
  return null
}

export function createShellCapture(
  deps: ShellCaptureDeps,
  opts: ShellCaptureOpts = {},
): ShellCaptureEntry {
  const source = opts.captureSource ?? createTauriCaptureSource()

  /** 一次捕获的异步续延：成功回 capture_result（固定信封）+ 缩略图角标；
   *  任何失败收敛为 capture_error（typed kind 透传，无 kind 兜底 capture_failed）
   *  + 通用角标（失败亦可感知）。 */
  async function process(requestId: string): Promise<void> {
    try {
      const result = await source.capture()
      deps.send({
        type: 'capture_result',
        request_id: requestId,
        image_b64: result.imageB64,
        metadata: result.metadata,
      })
      deps.showBadge({ ok: true, thumbnailB64: result.imageB64 })
    } catch (err) {
      deps.send({ type: 'capture_error', request_id: requestId, kind: captureKindOf(err) })
      deps.showBadge({ ok: false })
    }
  }

  function handleMessage(text: string): boolean {
    const frame = parseFrame(text)
    if (!frame) return false
    const type = captureFamilyType(frame.type)
    if (!type) return false
    // capture_result/capture_error 是壳→服务器回帧：下行收到即忽略（不炸不回——与对端对称）
    if (type !== 'capture_request') return true
    const requestId = frame.request_id
    // 缺 request_id = 畸形：无法对账不收口（错误边界对端对称）——不捕获不回帧不角标
    if (typeof requestId !== 'string' || !requestId) return true
    void process(requestId)
    return true
  }

  return { handleMessage }
}

// ── 生产捕获源（Tauri 壳桥）────────────────────────────────────────────────────

interface TauriGlobal {
  core?: {
    invoke?: <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>
  }
}

interface TauriCaptureReply {
  image_b64?: unknown
  metadata?: unknown
}

function tauriInvoke(): ((cmd: string, args?: Record<string, unknown>) => Promise<unknown>) | null {
  const bridge = (globalThis as { __TAURI__?: TauriGlobal }).__TAURI__
  const invoke = bridge?.core?.invoke
  return typeof invoke === 'function' ? invoke : null
}

/** 桥拒绝值归一：{kind,message} 形态且 kind 在全集内 → 对应分类；其余 → capture_failed */
function toSourceError(err: unknown): CaptureSourceError {
  if (isCaptureSourceError(err)) return err
  const kind = (() => {
    if (!isRecord(err)) return null
    const k = err.kind
    return typeof k === 'string' && (ERROR_KINDS as readonly string[]).includes(k)
      ? (k as CaptureErrorKind)
      : null
  })()
  const message =
    isRecord(err) && typeof err.message === 'string' && err.message
      ? err.message
      : String(err ?? 'capture failed')
  return new CaptureSourceError(kind ?? 'capture_failed', message)
}

/** 生产捕获源：壳侧 Rust 命令 shell_capture_screen（光标所在屏捕获，PNG+b64+五元组）。 */
export function createTauriCaptureSource(): CaptureSource {
  return {
    async capture() {
      const invoke = tauriInvoke()
      if (!invoke) {
        throw new CaptureSourceError(
          'capture_failed',
          'Tauri bridge absent (browser form has no shell capture)',
        )
      }
      try {
        const reply = (await invoke('shell_capture_screen')) as TauriCaptureReply
        const imageB64 = typeof reply?.image_b64 === 'string' ? reply.image_b64 : ''
        const metadata = isRecord(reply?.metadata) ? reply.metadata : {}
        if (!imageB64) {
          throw new CaptureSourceError('capture_failed', 'capture reply missing image_b64')
        }
        return { imageB64, metadata }
      } catch (err) {
        throw toSourceError(err)
      }
    },
  }
}
