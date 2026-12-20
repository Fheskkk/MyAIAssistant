/**
 * stores/defaultAvatar ——「日和」内置形象默认下载状态面。
 *
 * 我是：服务端 `companion/default-avatar/*` 四端点（status/ensure/skip/retry）的
 * 唯一前端封装 + 启动 ensure 单次闸 + 下载中的低频轮询；我不是：形象目录、当前
 * 形象切换（stores/companion）或界面（components/DefaultAvatarStatusCard）。
 *
 * 纪律：
 * - ensure 每次应用启动只发一次，全程自捕获——网络/404/任意失败都静默返回 null，
 *   形象是增强面，永不连坐对话主流程，也不弹横幅；
 * - 前端只读服务端事实：`auto_activated` 原样展示，本模块没有任何 activate 调用，
 *   不替用户选择当前形象；
 * - 轮询只在界面声明「正在看」时启动（卡片挂载），默认 3s 一次；进入终态即停。
 * - 服务端尚未部署该能力（404/501）时标记 unsupported，界面整卡隐藏，不打扰用户。
 */
import { ref } from 'vue';
import { apiRequest } from '../api/client';

export type DefaultAvatarState =
  | 'idle'
  | 'downloading'
  | 'ready'
  | 'failed'
  | 'skipped'
  | 'disabled';

export interface DefaultAvatarProgress {
  downloaded: number;
  total: number;
  /** 0..100；total 未知时为 null（界面显示不确定进度）。 */
  percent: number | null;
}

export interface DefaultAvatarError {
  code: string;
  message: string;
}

export interface DefaultAvatarStatus {
  state: DefaultAvatarState;
  /** 服务端可选展示名（缺省用界面兜底「日和」）。 */
  display_name: string;
  /** 服务端可选形象 id（缺省空串）。 */
  avatar_id: string;
  progress: DefaultAvatarProgress | null;
  attempts: number;
  max_attempts: number;
  /** ISO 时间串；null = 没有计划中的自动重试。 */
  next_retry_at: string | null;
  error: DefaultAvatarError | null;
  reason: string;
  skipped: boolean;
  /** 服务端自行激活的事实（只展示，前端不触发）。 */
  auto_activated: boolean;
  /** 用户主动删除内置形象后的持久标记；只有「恢复默认形象」清除。 */
  removed_by_user: boolean;
}

const BASE = 'companion/default-avatar';
const STATUS_PATH = `${BASE}/status`;
const ENSURE_PATH = `${BASE}/ensure`;
const SKIP_PATH = `${BASE}/skip`;
const RETRY_PATH = `${BASE}/retry`;

/** 下载中状态查询间隔：3s（够及时，也不把状态端点当心跳打）。 */
export const DEFAULT_AVATAR_POLL_MS = 3000;

export const defaultAvatarStatus = ref<DefaultAvatarStatus | null>(null);
export const defaultAvatarLoading = ref(false);
export const defaultAvatarQueryError = ref('');
/** 服务端未提供该能力（旧后端 404/501）：界面静默隐藏。 */
export const defaultAvatarUnsupported = ref(false);

let ensureDone = false;
let ensureInFlight: Promise<DefaultAvatarStatus | null> | null = null;
let statusInFlight: Promise<DefaultAvatarStatus | null> | null = null;
let pollTimer: ReturnType<typeof setTimeout> | null = null;
let pollIntervalMs = DEFAULT_AVATAR_POLL_MS;
let polling = false;
/** 代际号：dispose（卸载/换后端）推增，作废在途请求的迟来回填。 */
let statusGeneration = 0;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function asString(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

function asCount(value: unknown): number {
  const numeric = typeof value === 'number' ? value : Number(value);
  return Number.isFinite(numeric) && numeric >= 0 ? Math.trunc(numeric) : 0;
}

function clampPercent(value: number): number {
  return Math.min(100, Math.max(0, Math.round(value)));
}

function normalizeProgress(raw: unknown): DefaultAvatarProgress | null {
  if (!isRecord(raw)) return null;
  const downloaded = asCount(raw.downloaded);
  const total = asCount(raw.total);
  let percent: number | null = null;
  if (typeof raw.percent === 'number' && Number.isFinite(raw.percent)) {
    percent = clampPercent(raw.percent);
  } else if (total > 0) {
    percent = clampPercent((downloaded / total) * 100);
  }
  return { downloaded, total, percent };
}

const KNOWN_STATES: ReadonlySet<string> = new Set([
  'idle',
  'downloading',
  'ready',
  'failed',
  'skipped',
  'disabled',
]);

function normalizeState(raw: Record<string, unknown>): DefaultAvatarState {
  const state = asString(raw.state).toLowerCase() || asString(raw.status).toLowerCase();
  if (KNOWN_STATES.has(state)) return state as DefaultAvatarState;
  if (raw.skipped === true) return 'skipped';
  if (raw.ready === true) return 'ready';
  return 'idle';
}

function normalizeError(raw: unknown): DefaultAvatarError | null {
  if (isRecord(raw)) {
    const code = asString(raw.code) || asString(raw.reason);
    const message = asString(raw.message) || asString(raw.detail);
    if (code || message) return { code, message };
    return null;
  }
  const text = asString(raw);
  return text ? { code: text, message: text } : null;
}

function normalizeNextRetry(raw: unknown): string | null {
  if (typeof raw === 'number' && Number.isFinite(raw) && raw > 0) {
    const millis = raw > 1e12 ? raw : raw * 1000;
    return new Date(millis).toISOString();
  }
  const text = asString(raw);
  return text || null;
}

/**
 * 服务端应答 → 前端状态（形状不合法返回 null）。
 * 兼容 ensure/retry/skip 把状态包在 `status` 键里的实现。
 */
export function normalizeDefaultAvatarStatus(raw: unknown): DefaultAvatarStatus | null {
  if (!isRecord(raw)) return null;
  const source = isRecord(raw.status) ? raw.status : raw;
  const stateText = asString(source.state) || asString(source.status);
  if (!stateText && !('skipped' in source) && !('ready' in source)) {
    return null;
  }
  const skipped = source.skipped === true || normalizeState(source) === 'skipped';
  const state = normalizeState(source);
  return {
    state: skipped && state !== 'ready' && state !== 'downloading' ? 'skipped' : state,
    display_name: asString(source.display_name),
    avatar_id: asString(source.avatar_id),
    progress: normalizeProgress(source.progress),
    attempts: asCount(source.attempts),
    max_attempts: asCount(source.max_attempts),
    next_retry_at: normalizeNextRetry(source.next_retry_at),
    error: normalizeError(source.error),
    reason: asString(source.reason),
    skipped,
    auto_activated: source.auto_activated === true,
    removed_by_user: source.removed_by_user === true,
  };
}

/** 失败原因码 → 用户能读懂的一句话（超时/校验/网络/磁盘等）。 */
const FAILURE_TEXT: Record<string, string> = {
  timeout: '下载超时：网络较慢或服务端下载中断，可以重试',
  download_timeout: '下载超时：网络较慢或服务端下载中断，可以重试',
  idle_timeout: '下载超时：长时间没有收到数据，可以重试',
  checksum: '文件校验失败：下载内容不完整，重试会重新获取',
  checksum_mismatch: '文件校验失败：下载内容不完整，重试会重新获取',
  verify_failed: '文件校验失败：下载内容不完整，重试会重新获取',
  integrity_error: '文件校验失败：下载内容不完整，重试会重新获取',
  bad_archive: '形象包校验失败：文件结构不完整，请联系服务器管理员',
  invalid_package: '形象包校验失败：文件结构不完整，请联系服务器管理员',
  network: '网络不可达：请确认后端服务器可以访问后重试',
  network_error: '网络不可达：请确认后端服务器可以访问后重试',
  connection_error: '网络连接中断：请确认后端服务器可以访问后重试',
  offline: '网络不可达：请确认后端服务器可以访问后重试',
  dns_error: '域名解析失败：请确认后端地址填写正确',
  http_error: '下载源返回错误：官方形象包暂时不可用，可稍后重试',
  upstream_error: '下载源返回错误：官方形象包暂时不可用，可稍后重试',
  server_error: '下载源返回错误：官方形象包暂时不可用，可稍后重试',
  disk_full: '保存失败：服务端磁盘空间不足，请联系服务器管理员',
  write_failed: '保存失败：服务端无法写入形象目录，请检查磁盘与权限',
  permission_denied: '保存失败：服务端没有写入形象目录的权限',
  not_found: '官方形象包暂不可用：请联系服务器管理员检查下载配置',
  package_missing: '官方形象包暂不可用：请联系服务器管理员检查下载配置',
  disabled: '内置形象下载未启用',
};

/** 失败状态的可展示原因（用户可见；不含堆栈）。 */
export function describeDefaultAvatarFailure(status: DefaultAvatarStatus): string {
  const code = (status.error?.code || status.reason || '').trim().toLowerCase();
  const mapped = FAILURE_TEXT[code];
  if (mapped) return mapped;
  const message = status.error?.message?.trim() ?? '';
  if (message) return message;
  if (status.reason) return status.reason;
  return '下载未完成，可以重试或跳过';
}

/** 字节数 → 人读文本（与界面进度文案共用）。 */
export function formatDefaultAvatarBytes(bytes: number): string {
  const value = Number.isFinite(bytes) && bytes > 0 ? bytes : 0;
  if (value < 1024) return `${value} B`;
  const units = ['KB', 'MB', 'GB'];
  let amount = value / 1024;
  let unit = 0;
  while (amount >= 1024 && unit < units.length - 1) {
    amount /= 1024;
    unit += 1;
  }
  return `${amount >= 100 ? amount.toFixed(0) : amount.toFixed(1)} ${units[unit]}`;
}

function isUnsupportedError(error: unknown): boolean {
  // 结构性判断（不依赖 instanceof）：旧后端 404/501 = 未部署该能力。
  const status = (error as { status?: unknown } | null)?.status;
  return status === 404 || status === 501;
}

function applyStatus(next: DefaultAvatarStatus): void {
  defaultAvatarStatus.value = next;
  defaultAvatarQueryError.value = '';
}

/**
 * 拉取一次状态（打开设置页 / 手动刷新 / 轮询共用）。
 * silent = 轮询与启动路径：不置 loading、不写查询错误；任何失败都返回 null。
 */
export function refreshDefaultAvatarStatus(
  options?: { silent?: boolean },
): Promise<DefaultAvatarStatus | null> {
  if (statusInFlight) return statusInFlight;
  const silent = options?.silent === true;
  const generation = statusGeneration;
  if (!silent) defaultAvatarLoading.value = true;
  statusInFlight = (async () => {
    try {
      const data = await apiRequest<unknown>('GET', STATUS_PATH);
      if (generation !== statusGeneration) return null;
      const status = normalizeDefaultAvatarStatus(data);
      if (!status) {
        if (!silent) defaultAvatarQueryError.value = '服务端返回的下载状态无法识别';
        return null;
      }
      defaultAvatarUnsupported.value = false;
      applyStatus(status);
      return status;
    } catch (error) {
      if (generation !== statusGeneration) return null;
      if (isUnsupportedError(error)) {
        defaultAvatarUnsupported.value = true;
      } else if (!silent) {
        defaultAvatarQueryError.value =
          error instanceof Error ? error.message : String(error ?? '状态读取失败');
      }
      return null;
    } finally {
      if (!silent && generation === statusGeneration) defaultAvatarLoading.value = false;
      statusInFlight = null;
    }
  })();
  return statusInFlight;
}

/**
 * 启动触发（App 主窗 onMounted 一次）：POST ensure，幂等。
 * 永不抛错；服务端 disabled/ready/skipped 时不产生任何界面提示。
 */
export function ensureDefaultAvatar(): Promise<DefaultAvatarStatus | null> {
  if (ensureDone) return Promise.resolve(defaultAvatarStatus.value);
  ensureDone = true;
  const generation = statusGeneration;
  ensureInFlight = (async () => {
    try {
      const data = await apiRequest<unknown>('POST', ENSURE_PATH);
      if (generation !== statusGeneration) return null;
      const status = normalizeDefaultAvatarStatus(data);
      if (status) {
        defaultAvatarUnsupported.value = false;
        applyStatus(status);
        return status;
      }
      // 202/204 等无状态体的实现：补一次静默状态读取。
      return await refreshDefaultAvatarStatus({ silent: true });
    } catch (error) {
      if (generation !== statusGeneration) return null;
      if (isUnsupportedError(error)) defaultAvatarUnsupported.value = true;
      // 尚未配置连接档案不算一次真实尝试：配置完成（连接成功）后允许再 ensure 一次。
      const message = error instanceof Error ? error.message : '';
      if (message.includes('尚未配置连接档案')) ensureDone = false;
      return null;
    } finally {
      ensureInFlight = null;
    }
  })();
  return ensureInFlight;
}

/** 手动重试（失败态 / 已跳过态）：POST retry，随后刷新状态。 */
export async function retryDefaultAvatar(): Promise<DefaultAvatarStatus | null> {
  const generation = statusGeneration;
  const data = await apiRequest<unknown>('POST', RETRY_PATH);
  if (generation !== statusGeneration) return null;
  const status = normalizeDefaultAvatarStatus(data);
  if (status) {
    defaultAvatarUnsupported.value = false;
    applyStatus(status);
    return status;
  }
  return refreshDefaultAvatarStatus({ silent: true });
}

/** 持久跳过：POST skip；成功后状态落 skipped，服务端不再自动下载。 */
export async function skipDefaultAvatar(): Promise<DefaultAvatarStatus | null> {
  const generation = statusGeneration;
  const data = await apiRequest<unknown>('POST', SKIP_PATH);
  if (generation !== statusGeneration) return null;
  const status = normalizeDefaultAvatarStatus(data);
  if (status) {
    defaultAvatarUnsupported.value = false;
    applyStatus(status);
    return status;
  }
  return refreshDefaultAvatarStatus({ silent: true });
}

/** 启动低频轮询（界面挂载且状态为下载中时调用；重复调用幂等）。 */
export function startDefaultAvatarPolling(intervalMs = DEFAULT_AVATAR_POLL_MS): void {
  pollIntervalMs = Math.max(1000, intervalMs);
  if (polling) return;
  polling = true;
  const tick = async (): Promise<void> => {
    pollTimer = null;
    if (!polling) return;
    const status = await refreshDefaultAvatarStatus({ silent: true });
    if (!polling) return;
    // 网络失败（null）时继续按间隔再试；进入终态即收手。
    if (status === null || status.state === 'downloading') {
      pollTimer = setTimeout(() => {
        void tick();
      }, pollIntervalMs);
    } else {
      polling = false;
    }
  };
  pollTimer = setTimeout(() => {
    void tick();
  }, pollIntervalMs);
}

export function stopDefaultAvatarPolling(): void {
  polling = false;
  if (pollTimer !== null) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
}

/** 卸载/连接切换时的归零（测试与 App onUnmounted 共用）。 */
export function disposeDefaultAvatar(): void {
  statusGeneration += 1;
  stopDefaultAvatarPolling();
  ensureDone = false;
  ensureInFlight = null;
  statusInFlight = null;
  defaultAvatarStatus.value = null;
  defaultAvatarLoading.value = false;
  defaultAvatarQueryError.value = '';
  defaultAvatarUnsupported.value = false;
}
