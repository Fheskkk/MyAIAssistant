/**
 * stores/companion ——形象单例状态机（与
 * stores/voice.ts 同约定——ref 模块单例，零 class 零状态库）。
 *
 * 我是：availability 三态机 + state 四态面 + emotion 叠加层 + 手动驱动缝 + 装载
 * 编排（GET /companion/config 分支）。我不是：渲染本体（src/companion/runtime，
 * 仅在 200 分支动态装载）、不是 WS 接线、不是情绪分类（后端）。
 *
 * 降级三支：
 * - 503 {"error":"companion_disabled","detail":"<中文>"}（出厂关闭声明式缺席，
 *   冻结形态；只认错误体里的 error 字段，不看中文 message）→
 *   availability = 'disabled'，全功能静默隐藏（零横幅零日志噪声）；
 * - 200 → 动态装载运行时（渲染库全链路只在这条路径上被加载）：
 *   构造/装载成功 → 'ready'；WebGL 不可用 / 模型加载失败 → 'unavailable'
 *   （同样零横幅零噪声——形象是增强面，永不连坐对话主干）；
 * - 配置端点网络失败 → 与 503 同归 'disabled'（缺席语义，静默）。
 *
 * 装载时序与代际守卫：initCompanion 幂等（initInFlight + runtimeInstance 双闸）；
 * 每次 App 挂载触发一次；App 卸载（disposeCompanion）推增代际号使在途装载的
 * 续延全部作废——防「卸载后旧装载复活单例态」的时序污染（换皮重挂载面）。
 * 增补：对话流联动缝（withCompanionHooks / notifyCompanionSent /
 * notifyCompanionFailed，导出只增不删）——本模块仍不做 WS 传输接线
 * （那在 ChatView connectStream），只承载状态联动的驱动缝与 error 回落定时器。
 * 增补：emotion 帧消费缝（notifyCompanionEmotion 新导出 + withCompanionHooks
 * onEmotion 转发 + sent 支清零增量， 消费缝钉点）——label 原样转发
 * setCompanionEmotion（映射回落归 runtime.setEmotion 内部 descriptor.emotions 查表，
 *），衰减定时器单槽 30s 回中性 + 新轮清零作废；与状态机正交
 * （零 setState），形象未 ready 静默丢弃。
 * 增补：companionName 回退链（字面——形象名回答「这个
 * 生命体叫什么」：descriptor.ai_name > 皮 display_name > brand.ai_name > 中性
 * 「AI助手」）。descriptor 级名在装载期落内部 ref，brand 级与末级中性名由 computed
 * 派生（brand 异步装载后响应式更新——无需二次装载）；空串按 falsy 落下一级。
 * 句读纪律：本文件全分号（与 src/companion/runtime.ts 同件族——语句边界即
 * 扫描边界）。
 * 桌面端指令投递：avatar_action 由服务端定向发给 pc-overlay 连接；悬浮小窗经
 * startOverlayCompanionStream 常驻接收（不开语音也可达），emotion 仍广播消费，
 * avatar_action 在本窗口按 request_id 去重。
 */
import { computed, ref, watch } from 'vue';
import { ApiError, apiRequest, authHeaders, currentApiBase, joinUrl, noteUnauthorized } from '../api/client';
import { StreamConnection } from '../ws/stream';
import { brand } from './brand';
import type {
  CompanionDescriptor,
  CompanionRuntime,
  CompanionState,
  AvatarCapability,
} from '../companion/runtime';
import { connectionEpoch } from './connectionEpoch';
import { readScopedState, writeScopedState } from './scopedState';

// ── 状态面（ref 模块单例）────────────────────────────────────────────────────

export type CompanionAvailability = 'disabled' | 'unavailable' | 'ready';

/** 装载可用性三态 */
export const companionAvailability = ref<CompanionAvailability>('disabled');
/** 形象状态四态（状态机本体； 接 WS 驱动，本实现交状态面 + 手动缝） */
export const companionState = ref<CompanionState>('idle');
/** 情绪叠加层（点亮；null = 无叠加） */
export const companionEmotion = ref<string | null>(null);
/** 装载在途（挂载期骨架位的驱动面——dock 据此渲染 .loading-skeleton） */
export const companionLoading = ref(false);
/** 装载失败原因（unavailable 时展示；区分资源缺失/运行库/WebGL/网络）。 */
export const companionUnavailableReason = ref('');

/** 把运行时抛出的技术错误翻译成可展示的原因。 */
function describeCompanionLoadError(error: unknown): string {
  const message = (error instanceof Error ? error.message : String(error ?? '')).toLowerCase();
  if (message.includes('webgl')) {
    return '当前设备不支持 WebGL，形象无法渲染';
  }
  if (message.includes('core_missing') || message.includes('core_timeout')) {
    return '形象运行库缺失或加载超时（live2dcubismcore.min.js）';
  }
  if (message.includes('unexpected token') || message.includes('json')) {
    return '形象资源返回异常，可能缺少模型文件';
  }
  if (message.includes('404') || message.includes('not found') || message.includes('failed to fetch')) {
    return '形象资源缺失或网络不可达';
  }
  return '形象加载失败，请检查后端形象资源';
}

/** 回退链末级中性名（契约字面：全缺席 → 'AI助手'） */
const NAME_NEUTRAL = 'AI助手';

/** descriptor 级名（装载期落位：descriptor.ai_name || descriptor.display_name；
 *  空串 = 缺席——回退链继续走 brand 级） */
const companionDescriptorName = ref('');

/** 单值取用（`||` falsy 语义的字符串化形态：非字符串 / 空串 → 落下一级；
 *  非字符串真值（畸形 descriptor）同样降级为空串——ref 类型面恒 string） */
function pickName(value: unknown): string {
  return typeof value === 'string' ? value : '';
}

/**
 * brand 级回退值（回退链第三级）：品牌 store 既有面。品牌面缺席
 * （/brand.json 404 / 损坏 / 字段缺失）时 brand store 落其初始回退值
 * （zero），该值就是产品初始 AI 名，可作为权威名。装载成功后响应式重算
 * （computed 依赖 brand ref）。
 */
function brandLevelName(): string {
  return pickName(brand.value.ai_name);
}

/**
 * 形象展示名（壳标注面； 回退链四级， 冻结字面）：
 * descriptor.ai_name（AI 自设名，权威）> 皮 display_name（衣服）> brand.ai_name
 * （部署品牌）> 'AI助手'（中性）。换皮不改名（自设名在场时皮切换零影响）；
 * descriptor 没有 ai_name 键时逐字等价 display_name 直取（回归基准）。
 */
export const companionName = computed<string>(
  () => companionDescriptorName.value || brandLevelName() || NAME_NEUTRAL,
);
/** 运行时交付的画布节点（dock stage 摆位；路由往返实例保活——元素不重建） */
export const companionCanvas = ref<HTMLCanvasElement | null>(null);
/** 当前形象的用户缩放倍率（1 = 自动适配基线；按连接作用域 + 形象 id 持久化） */
export const companionZoom = ref(1);
/** 当前形象在窗口内的平移量（像素；左键拖动模型调整，按形象记忆） */
export const companionPanX = ref(0);
export const companionPanY = ref(0);

/** 当前运行时对应的形象 id（缩放/平移持久化键；装载成功才落位） */
let activeAvatarId = '';
/** 平移持久化防抖（拖动期间高频写 localStorage 收敛为一次） */
let panSaveTimer: ReturnType<typeof setTimeout> | null = null;

function zoomStorageName(avatarId: string): string {
  return `companionZoom:${avatarId}`;
}

function panStorageName(avatarId: string): string {
  return `companionPan:${avatarId}`;
}

function readStoredZoom(avatarId: string): number {
  if (!avatarId) return 1;
  const raw = readScopedState(zoomStorageName(avatarId), '1');
  const value = Number(raw);
  return Number.isFinite(value) && value >= 0.5 && value <= 2.5 ? value : 1;
}

function readStoredPan(avatarId: string): { x: number; y: number } {
  if (!avatarId) return { x: 0, y: 0 };
  const raw = readScopedState(panStorageName(avatarId), '');
  if (!raw) return { x: 0, y: 0 };
  try {
    const parsed = JSON.parse(raw) as { x?: unknown; y?: unknown };
    const x = Number(parsed?.x);
    const y = Number(parsed?.y);
    return Number.isFinite(x) && Number.isFinite(y) ? { x, y } : { x: 0, y: 0 };
  } catch {
    return { x: 0, y: 0 };
  }
}

function persistPanNow(): void {
  if (!activeAvatarId) return;
  const zero = companionPanX.value === 0 && companionPanY.value === 0;
  writeScopedState(
    panStorageName(activeAvatarId),
    zero ? '' : JSON.stringify({ x: companionPanX.value, y: companionPanY.value }),
  );
}

/**
 * 用户缩放（滚轮/菜单驱动；0.5..2.5 倍率）：运行时即时应用并持久化到本机
 * 连接作用域。缩放时平移量按倍率同步（取景中心不漂移）。
 */
export function companionZoomBy(factor: number): void {
  if (!Number.isFinite(factor) || factor === 0) return;
  const next = Math.min(2.5, Math.max(0.5, companionZoom.value * factor));
  if (Math.abs(next - companionZoom.value) < 0.001) return;
  const ratio = next / companionZoom.value;
  companionZoom.value = next;
  companionPanX.value *= ratio;
  companionPanY.value *= ratio;
  if (activeAvatarId) {
    writeScopedState(zoomStorageName(activeAvatarId), String(next));
  }
  runtimeInstance?.setZoom?.(next);
  const pan = runtimeInstance?.getPan?.();
  if (pan) {
    companionPanX.value = pan.x;
    companionPanY.value = pan.y;
  }
  persistPanNow();
}

/**
 * 模型平移（左键拖动形象）：运行时即时应用；store 侧记内部防抖持久化，
 * 拖动结束经 companionPanEnd 立即落盘。
 */
export function companionPanBy(dx: number, dy: number): void {
  if (!Number.isFinite(dx) || !Number.isFinite(dy)) return;
  runtimeInstance?.panBy?.(dx, dy);
  const pan = runtimeInstance?.getPan?.();
  if (pan) {
    companionPanX.value = pan.x;
    companionPanY.value = pan.y;
  } else {
    companionPanX.value += dx;
    companionPanY.value += dy;
  }
  if (panSaveTimer !== null) clearTimeout(panSaveTimer);
  panSaveTimer = setTimeout(() => {
    panSaveTimer = null;
    persistPanNow();
  }, 250);
}

/** 拖动结束：立即落盘当前平移量。 */
export function companionPanEnd(): void {
  if (panSaveTimer !== null) {
    clearTimeout(panSaveTimer);
    panSaveTimer = null;
  }
  persistPanNow();
}

// ── 部件目录与 VTS 能力状态（界面只提供表情/动作面板，没有逐部件开关）─────

export interface CompanionPartInfo {
  id: string;
  name: string;
}

export const companionParts = ref<CompanionPartInfo[]>([]);
export const companionPartsLoading = ref(false);
export const companionPartsError = ref('');
/** 当前模型的 VTS 能力与手动开关状态（没有 VTS 配置的模型为空，不显示额外面板）。 */
export const companionCapabilities = ref<AvatarCapability[]>([]);
export const companionActiveExpressions = ref<string[]>([]);
export const companionActionBusyId = ref('');
export const companionCapabilityError = ref('');

function refreshCapabilityState(): void {
  const runtime = runtimeInstance;
  companionCapabilities.value = runtime?.getCapabilities?.() ?? [];
  companionActiveExpressions.value = runtime?.getActiveExpressions?.()
    ?? companionCapabilities.value
      .filter((item) => item.default_active && item.kind === 'expression_toggle')
      .map((item) => item.id);
}

/** 重置当前形象的缩放与平移为自动适配基线。 */
export function companionResetView(): void {
  companionZoom.value = 1;
  companionPanX.value = 0;
  companionPanY.value = 0;
  if (panSaveTimer !== null) {
    clearTimeout(panSaveTimer);
    panSaveTimer = null;
  }
  if (activeAvatarId) {
    writeScopedState(zoomStorageName(activeAvatarId), '');
    writeScopedState(panStorageName(activeAvatarId), '');
  }
  runtimeInstance?.setZoom?.(1);
  runtimeInstance?.setPan?.(0, 0);
}

// ── 装载编排（模块私有单例面）──────────────────────────────────────────────

let runtimeInstance: CompanionRuntime | null = null;
let initInFlight = false;
/** 代际号：dispose 推增，作废全部在途装载续延（时序污染防线） */
let initGeneration = 0;

/** 配置瞬时失败的静默重试：2s 起步、指数退避，最高每 30s 一次。 */
const CONFIG_RETRY_INITIAL_MS = 2000;
const CONFIG_RETRY_MAX_MS = 30000;
let configRetryTimer: ReturnType<typeof setTimeout> | null = null;
let configRetryDelay = CONFIG_RETRY_INITIAL_MS;

function clearConfigRetry(): void {
  if (configRetryTimer !== null) {
    clearTimeout(configRetryTimer);
    configRetryTimer = null;
  }
}

/** 运行时实例（测试/观测缝；装载未成 = null） */
export function currentCompanionRuntime(): CompanionRuntime | null {
  return runtimeInstance;
}

/** 形象目录列表摘要（与后端 /companion/avatars 对齐） */
export interface CompanionAvatarSummary {
  id: string;
  display_name: string;
  model_entry: string;
  model_url?: string;
  active?: boolean;
}

export interface CompanionAvatarList {
  active_avatar_id: string;
  /** 服务端配置的内置默认形象 id（旧后端无此键 = 空串）。 */
  default_avatar_id?: string;
  avatars: CompanionAvatarSummary[];
}

/** 导出产物（桌面客户端下载用） */
export interface CompanionAvatarExport {
  blob: Blob;
  filename: string;
}

/**
 * 跨窗口形象切换广播键（与连接档案 revision 同型）：设置页在主窗
 * 切换形象后，overlay 形象窗口经 storage 事件感知并重载运行时——无需重启客户端。
 * storage 事件只触达其他窗口，不会形成广播回环。
 */
export const LS_COMPANION_AVATAR_REVISION = 'assistant.companionAvatarRevision';

/** 发布形象切换版本号（存储不可用时静默——其他窗口保持旧运行时，重启可恢复）。 */
function publishCompanionAvatarRevision(): void {
  try {
    localStorage.setItem(LS_COMPANION_AVATAR_REVISION, String(Date.now()));
  } catch {
    /* 存储不可用：跨窗同步降级缺席（当前窗口的切换流程不受影响） */
  }
}

/** 释放当前运行时（不重置可用性/名字；切换重载复用）。 */
function disposeRuntimeInstance(): void {
  try {
    runtimeInstance?.dispose();
  } catch {
    /* 释放失败静默 */
  }
  runtimeInstance = null;
  const oldCanvas = companionCanvas.value;
  if (oldCanvas?.parentElement) {
    oldCanvas.parentElement.removeChild(oldCanvas);
  }
  companionCanvas.value = null;
  companionLoading.value = false;
  companionUnavailableReason.value = '';
  activeAvatarId = '';
  companionZoom.value = 1;
  companionPanX.value = 0;
  companionPanY.value = 0;
  if (panSaveTimer !== null) {
    clearTimeout(panSaveTimer);
    panSaveTimer = null;
  }
  companionParts.value = [];
  companionPartsLoading.value = false;
  companionPartsError.value = '';
  companionCapabilities.value = [];
  companionActiveExpressions.value = [];
  companionActionBusyId.value = '';
  companionCapabilityError.value = '';
  resetAiExpressionManagement(); // 换形象/卸载：清 TTL 并重置 AI 管理标记
}

/** descriptor → 运行时装载（initCompanion 与形象切换共用；代际失配即作废）。 */
async function loadDescriptorIntoRuntime(
  descriptor: CompanionDescriptor,
  generation: number,
): Promise<void> {
  const epoch = connectionEpoch.value;
  // 回退链前两级：AI 自设名（权威）> 皮 display_name
  // （衣服）；空串 / 非字符串 = 缺席落下一级（brand 级与中性末级由 computed 派生）。
  companionDescriptorName.value =
    pickName(descriptor.ai_name) || pickName(descriptor.display_name);
  companionLoading.value = true;
  companionUnavailableReason.value = '';
  let instance: CompanionRuntime | null = null;
  try {
    // 动态装载（渲染库全链路只在此 200 分支发生）
    const mod = await import('../companion/runtime');
    instance = new mod.CompanionRuntime();
    runtimeInstance = instance;
    const canvas = await instance.load(descriptor);
    if (generation !== initGeneration || epoch !== connectionEpoch.value) {
      instance?.dispose();
      if (runtimeInstance === instance) runtimeInstance = null;
      return; // 装载在途被卸载/连接切换作废
    }
    companionUnavailableReason.value = '';
    // 用户缩放/平移按形象 id 记忆：装载成功后恢复该形象的上次倍率与位置
    activeAvatarId = descriptor.id;
    companionZoom.value = readStoredZoom(descriptor.id);
    const pan = readStoredPan(descriptor.id);
    companionPanX.value = pan.x;
    companionPanY.value = pan.y;
    instance.setZoom(companionZoom.value);
    instance.setPan(pan.x, pan.y);
    // 部件级显隐不作为用户功能（VTS 式简化：只暴露模型配好的表情/动作）。
    companionParts.value = [];
    instance.setHiddenParts([]);
    if (canvas instanceof HTMLCanvasElement) {
      companionCanvas.value = canvas;
    }
    companionAvailability.value = 'ready';
    companionState.value = 'idle';
    refreshCapabilityState();
    instance.setState('idle'); // 待机呼吸起步（states.idle 映射）
  } catch (error) {
    // WebGL 不可用 / Core 缺席 / 模型加载失败 → unavailable + 可展示原因
    if (generation !== initGeneration || epoch !== connectionEpoch.value) {
      return;
    }
    companionUnavailableReason.value = describeCompanionLoadError(error);
    companionAvailability.value = 'unavailable';
    try {
      instance?.dispose();
    } catch {
      /* 释放失败静默 */
    }
    if (runtimeInstance === instance) {
      runtimeInstance = null;
    }
  } finally {
    if (generation === initGeneration && epoch === connectionEpoch.value) {
      companionLoading.value = false;
    }
  }
}

/** 列出当前后端目录型形象（坏目录由后端忽略）。 */
export async function listCompanionAvatars(): Promise<CompanionAvatarList> {
  const data = await apiRequest<CompanionAvatarList>('GET', 'companion/avatars');
  return {
    active_avatar_id:
      typeof data?.active_avatar_id === 'string' ? data.active_avatar_id : '',
    default_avatar_id:
      typeof data?.default_avatar_id === 'string' ? data.default_avatar_id : '',
    avatars: Array.isArray(data?.avatars) ? data.avatars : [],
  };
}

/** 预览单个形象 descriptor（不切换当前形象）。 */
export function previewCompanionAvatar(id: string): Promise<CompanionDescriptor> {
  return apiRequest<CompanionDescriptor>(
    'GET',
    `companion/avatars/${encodeURIComponent(id)}`,
  );
}

/**
 * 切换当前形象（后端成功后用返回 descriptor 原地重载运行时——
 * 不刷新页面/不重启应用）。失败时旧运行时与旧配置保持不动。
 */
export async function activateCompanionAvatar(id: string): Promise<CompanionDescriptor> {
  const result = await apiRequest<{
    active_avatar_id?: string;
    descriptor?: CompanionDescriptor;
  }>('POST', `companion/avatars/${encodeURIComponent(id)}/activate`);
  const descriptor = result?.descriptor;
  if (!descriptor || typeof descriptor.model_url !== 'string') {
    throw new Error('切换失败：后端未返回形象 descriptor');
  }
  // 后端 active_skin 已落盘：先广播，再重载本窗口运行时——其他窗口（overlay）
  // 收到 storage 事件后各自重载，避免「设置页切换成功但形象窗口无反应」。
  publishCompanionAvatarRevision();
  const generation = ++initGeneration;
  initInFlight = true;
  clearConfigRetry();
  configRetryDelay = CONFIG_RETRY_INITIAL_MS;
  disposeRuntimeInstance();
  try {
    await loadDescriptorIntoRuntime(descriptor, generation);
  } finally {
    if (generation === initGeneration) {
      initInFlight = false;
    }
  }
  return descriptor;
}

/**
 * multipart/blob 请求统一封装（apiRequest 只支持 JSON）。
 * 认证头、401 统一落点与 apiRequest 同源；非 2xx 读取后端 detail/error 文案。
 */
async function avatarBinaryRequest(path: string, init: RequestInit): Promise<Response> {
  const epoch = connectionEpoch.value;
  const url = joinUrl(currentApiBase(), path);
  let response: Response;
  try {
    response = await fetch(url, init);
  } catch {
    throw new Error(`无法连接服务（网络错误）——请确认后端可达：${url}`);
  }
  if (epoch !== connectionEpoch.value) {
    throw new Error('请求已取消（连接已切换）');
  }
  noteUnauthorized(response);
  if (!response.ok) {
    let detail = '';
    try {
      const data = (await response.json()) as {
        detail?: unknown;
        error?: unknown;
        message?: unknown;
      };
      for (const key of ['detail', 'error', 'message'] as const) {
        const value = data?.[key];
        if (typeof value === 'string' && value) {
          detail = value;
          break;
        }
      }
    } catch {
      /* 非 JSON 错误体：只保留状态码 */
    }
    throw new Error(
      `请求失败（HTTP ${response.status}）${detail ? `：${detail}` : ''}`,
    );
  }
  return response;
}

/**
 * 导入 ZIP 形象包（服务端校验/原子发布；成功后不自动切换当前形象）。
 * 返回新形象摘要；调用方需重新拉取列表。
 */
export async function importCompanionAvatar(file: File): Promise<CompanionAvatarSummary> {
  const form = new FormData();
  form.append('file', file, file.name);
  const response = await avatarBinaryRequest('companion/avatars/import', {
    method: 'POST',
    headers: authHeaders(),
    body: form,
  });
  const data = (await response.json()) as {
    avatar?: CompanionAvatarSummary;
    active_avatar_id?: string;
  };
  const avatar = data?.avatar;
  if (!avatar || typeof avatar.id !== 'string') {
    throw new Error('导入失败：后端未返回新形象信息');
  }
  return avatar;
}

/** 导出完整形象目录为 ZIP（桌面客户端下载用）。 */
export async function exportCompanionAvatar(id: string): Promise<CompanionAvatarExport> {
  const response = await avatarBinaryRequest(
    `companion/avatars/${encodeURIComponent(id)}/export`,
    { method: 'GET', headers: authHeaders() },
  );
  const disposition = response.headers.get('content-disposition') ?? '';
  const match = /filename="?([^";]+)"?/i.exec(disposition);
  const filename = match?.[1] || `${id}.zip`;
  return { blob: await response.blob(), filename };
}

/** 删除非活动形象（当前活动 id 会被后端 409 avatar_in_use 拒绝）。 */
export async function deleteCompanionAvatar(id: string): Promise<{
  deleted: string;
  active_avatar_id: string;
}> {
  const response = await avatarBinaryRequest(`companion/avatars/${encodeURIComponent(id)}`, {
    method: 'DELETE',
    headers: authHeaders(),
  });
  const data = await response.json().catch(() => null)
  return {
    deleted: typeof data?.deleted === 'string' ? data.deleted : id,
    active_avatar_id:
      typeof data?.active_avatar_id === 'string' ? data.active_avatar_id : '',
  };
}

/** 关闭虚拟形象：清空 active_skin（不删目录）；关闭后原形象可删除。 */
export async function deactivateCompanionAvatar(): Promise<void> {
  await apiRequest('POST', 'companion/avatars/deactivate');
  publishCompanionAvatarRevision();
  disposeCompanion();
}

/** 错误体里的稳定错误码（契约 {"error": "<code>", "detail": "<中文>"}）：
 *  非 ApiError / 无 body / error 非字符串 → 空串。 */
function errorCodeOf(error: ApiError): string {
  const code = error.body?.error;
  return typeof code === 'string' ? code : '';
}

/**
 * 启动装载（App onMounted 触发，幂等）：GET /companion/config →
 * 明确 companion_disabled 的 503 → 永久静默缺席；网络/401/其余 HTTP 失败 →
 * disabled 并静默退避重试；200 → 动态 import 运行时并 load(descriptor 全键)。
 * 全程自捕获——永不向调用面抛错（零横幅零噪声纪律）。
 */
export async function initCompanion(): Promise<void> {
  if (initInFlight || runtimeInstance) {
    return;
  }
  clearConfigRetry();
  initInFlight = true;
  const generation = ++initGeneration;
  const epoch = connectionEpoch.value;
  try {
    let descriptor: CompanionDescriptor;
    try {
      descriptor = await apiRequest<CompanionDescriptor>('GET', 'companion/config');
    } catch (error) {
      if (generation !== initGeneration || epoch !== connectionEpoch.value) {
        return;
      }
      companionAvailability.value = 'disabled';
      const permanentlyDisabled =
        error instanceof ApiError &&
        error.status === 503 &&
        errorCodeOf(error) === 'companion_disabled';
      if (permanentlyDisabled) {
        configRetryDelay = CONFIG_RETRY_INITIAL_MS;
        return;
      }
      const delay = configRetryDelay;
      configRetryDelay = Math.min(CONFIG_RETRY_MAX_MS, delay * 2);
      configRetryTimer = setTimeout(() => {
        configRetryTimer = null;
        if (generation === initGeneration) {
          void initCompanion();
        }
      }, delay);
      return;
    }
    if (generation !== initGeneration || epoch !== connectionEpoch.value) {
      return; // 已被卸载/连接切换作废
    }
    configRetryDelay = CONFIG_RETRY_INITIAL_MS;
    await loadDescriptorIntoRuntime(descriptor, generation);
  } finally {
    if (generation === initGeneration && epoch === connectionEpoch.value) {
      initInFlight = false;
    }
  }
}

// 其他窗口（主窗设置页 / overlay）切换形象：本窗口作废旧运行时并按后端
// active_skin 重新装载。storage 事件不触达写入方，故当前窗口不会重复装载。
if (typeof window !== 'undefined') {
  window.addEventListener('storage', (event: StorageEvent) => {
    if (event.key !== LS_COMPANION_AVATAR_REVISION) return;
    disposeCompanion();
    void initCompanion();
  });
}

/** 卸载释放（App onUnmounted 触发）：dispose 运行时 + 推增代际作废在途装载 + 状态归零 */
export function disposeCompanion(): void {
  initGeneration += 1;
  initInFlight = false;
  clearConfigRetry();
  configRetryDelay = CONFIG_RETRY_INITIAL_MS;
  disposeRuntimeInstance();
  clearEmotionDecayTimer(); // ：卸载作废在途衰减定时器（防跨代际迟到回中性）
  companionAvailability.value = 'disabled';
  companionState.value = 'idle';
  companionEmotion.value = null;
  companionUnavailableReason.value = '';
  companionDescriptorName.value = ''; // ：descriptor 级名归零（brand 级随既有限定面）
}

// ── 手动驱动缝（消费面；本实现只交付，不自驱动）──────────────────

/** 状态机驱动缝（接线：WS 会话态 → 此缝） */
export function setCompanionState(state: CompanionState): void {
  companionState.value = state;
  runtimeInstance?.setState(state);
}

/** 情绪叠加驱动缝（接线：emotion 帧 label → 此缝；null = 清叠加） */
export function setCompanionEmotion(label: string | null): void {
  companionEmotion.value = label;
  if (label) {
    runtimeInstance?.setEmotion(label);
  }
}

/** 唇形驱动缝 0..1（接线：voice 唇形流 → 此缝） */
export function setCompanionMouth(value: number): void {
  runtimeInstance?.setMouth(value);
}

/** 手动开关 VTS 表情；失败仅在能力面板提示，不影响对话主干。 */
export async function companionToggleExpression(id: string): Promise<void> {
  if (!id) return;
  releaseAiManagementFor(id); // 用户手点即接管该表情（TTL 不再清它）
  companionCapabilityError.value = '';
  try {
    const enabled = companionActiveExpressions.value.includes(id);
    const ok = await runtimeInstance?.toggleExpression?.(id, !enabled);
    if (ok === false) companionCapabilityError.value = '表情加载失败或当前模型不支持该效果';
  } catch {
    companionCapabilityError.value = '表情控制暂不可用';
  } finally {
    refreshCapabilityState();
  }
}

export function companionClearExpressions(): void {
  resetAiExpressionManagement(); // 用户清空 = 收回 AI 管理权
  try {
    runtimeInstance?.clearExpressions?.();
  } catch {
    /* 增强面静默 */
  }
  refreshCapabilityState();
}

export async function companionPlayAction(id: string): Promise<void> {
  if (!id || companionActionBusyId.value) return;
  resetAiExpressionManagement(); // 用户手动播动作 = 收回 AI 管理权（不动已亮表情）
  companionActionBusyId.value = id;
  companionCapabilityError.value = '';
  try {
    const ok = await runtimeInstance?.playAction?.(id);
    if (ok === false) companionCapabilityError.value = '动作无法播放或已被新状态替换';
  } catch {
    companionCapabilityError.value = '动作控制暂不可用';
  } finally {
    companionActionBusyId.value = '';
  }
}

/** 视线驱动缝（归一 -1..1） */
export function companionLookAt(x: number, y: number): void {
  runtimeInstance?.lookAt(x, y);
}

/** 点触驱动缝（hit_areas 命中名； 交互接线） */
export function companionTap(hitArea: string): void {
  runtimeInstance?.tap(hitArea);
}

/**
 * 坐标点触转发缝（——接口只增不改）：视图 pointerdown 视口坐标 →
 * runtime.tapAt 命中判定（模型几何唯一持有者）→ 命中区名经 companionTap 转达（触发
 * 模型自带 motion）；未命中（'' / 运行时缺席 tapAt 的替身环境）→ companionTap('')
 * 中性哨兵。全程自捕获——交互面永不连坐主干（零抛错零横幅纪律）。
 */
export function companionTapAt(x: number, y: number): void {
  if (!Number.isFinite(x) || !Number.isFinite(y)) {
    return;
  }
  let hit = '';
  try {
    const result = runtimeInstance?.tapAt?.(x, y);
    if (typeof result === 'string') {
      hit = result;
    }
  } catch {
    hit = '';
  }
  companionTap(hit);
}

/**
 * 画布尺寸转发缝（演示期只增——挂件尺寸拖拽）：dock stage 尺寸变化 →
 * runtime.resize 渲染面同步（CSS 画布 100% 拉伸不糊的前提）。运行时缺席/替身
 * 环境 = no-op；全程自捕获——尺寸面永不连坐主干（零抛错零横幅纪律）。
 */
export function companionResize(width: number, height: number): void {
  if (!Number.isFinite(width) || !Number.isFinite(height)) {
    return;
  }
  try {
    runtimeInstance?.resize?.(width, height);
  } catch {
    /* 渲染面尺寸同步失败静默（旧分辨率继续生效） */
  }
}

// ── 对话流联动缝──

/** error → idle 回落窗（状态迁移：「error，3s 后 → idle」） */
const ERROR_FALLBACK_MS = 3000;
/**
 * error 回落定时器单槽：缝 B notifyCompanionFailed 与缝 A onStatus
 * 失败支共享同一槽——后到覆盖（clear + 重排）；新一轮发送（notifyCompanionSent）作废。
 */
let errorFallbackTimer: ReturnType<typeof setTimeout> | null = null;
/**
 * 联动代际号：每次 withCompanionHooks 包裹推增——新连接后到者覆盖，
 * 旧包裹回调经代际失配致盲，不再驱动状态（切窗/换会话时序污染防线）。
 */
let hookEpoch = 0;

function clearErrorFallbackTimer(): void {
  if (errorFallbackTimer !== null) {
    clearTimeout(errorFallbackTimer);
    errorFallbackTimer = null;
  }
}

/**
 * 状态联动驱动（descriptor 缺席容错形态）：全程自捕获，永不向流回调
 * 抛错；runtime 缺席（disabled/unavailable）时 setCompanionState 内部已静默吞，
 * 此处再兜一层 try/catch（新链路容错同型）。
 */
function driveCompanionState(state: CompanionState): void {
  try {
    setCompanionState(state);
  } catch {
    /* 联动静默（状态机语义不受渲染面牵连） */
  }
}

/**
 * 缝 A 包裹器（connectStream 构造点包一层——既有回调逻辑零改动）：
 * 流事件 handlers → 附加状态联动，既有键（onDelta/onDone/onStatus/
 * onConfirmRequest/onConfirmResult/onAudio 等）原样透传。驱动面：
 * - onDelta 非 speaking 态首帧 → speaking（后续 delta 零重复迁移——同回合多次
 *   增量与工具资产帧不产生额外 setState）；confirm_request/confirm_result/audio 帧
 *   不改状态（说话中遇到确认卡保持 speaking）；
 * - onDone → idle（流收尾）；
 * - onStatus 'closed' = 客户端主动 dispose（StreamConnection.setStatus('closed')
 * 唯一来源 = 切窗/换会话/卸载）→ clean close 不进失败支，并落
 *   切窗复位 idle 钉点（切窗 → 状态复位 idle）；
 * - onStatus 'reconnecting' = 连接意外断开 → 失败支同等处理 error
 *   （「speaking 态遇流静默超时（断线重连 statusNotice 面）→ 失败支同等处理」）；
 *   每断连片段只进一次（重连尝试自带的重复 'reconnecting' 不重复进支——3s 回落窗
 *   以首次中断为基准），重连成功（'open'）后重新武装；
 * - 'connecting'/'open' 不改状态。
 * - onEmotion（增量，对象载荷 {label}）：转发
 *   notifyCompanionEmotion（叠加层衰减链宿主）；零 setState——与状态机正交。
 * - onAvatarAction（服务端 avatar_action 帧）：转发 notifyCompanionAvatarAction
 *   （只认 capability_id 查本地 descriptor；查不到/形象不匹配整帧忽略）。
 *   服务端只把该帧投给 pc-overlay 连接，主窗（pc）正常收不到；悬浮小窗由
 *   startOverlayCompanionStream 常驻连接直接消费。
 * - onUserActivity（打断确认）：先清 AI 设的表情（用户手点的保留），原回调照旧。
 * 包裹时同步复位 idle（新连接代际 = 新回合上下文；connectStream 重连路径同缝覆盖
 * 切窗复位钉点）。
 */
export function withCompanionHooks<T extends object>(handlers: T): T {
  const original = handlers as {
    onDelta?: (delta: string) => void;
    onDone?: () => void;
    onStatus?: (status: string) => void;
    onUserActivity?: (event: { interruptedSpeechId: string | null }) => void;
  };
  const epoch = ++hookEpoch;
  let blind = false; // clean close 后致盲——旧连接回调不再驱动状态
  let failureArmed = false; // 断连片段去重（每片段一次失败支）
  const wrapped: T = { ...handlers };
  const seams = wrapped as unknown as {
    onDelta?: (delta: string) => void;
    onDone?: () => void;
    onStatus?: (status: string) => void;
    onEmotion?: (event: { label: string }) => void;
    onAvatarAction?: (event: { avatarId?: string; action?: string; capabilityId?: string; requestId?: string }) => void;
    onUserActivity?: (event: { interruptedSpeechId: string | null }) => void;
  };
  const originalUserActivity = original.onUserActivity;
  seams.onAvatarAction = (event: {
    avatarId?: string;
    action?: string;
    capabilityId?: string;
    requestId?: string;
  }): void => {
    if (epoch !== hookEpoch || blind) return;
    try {
      notifyCompanionAvatarAction(event);
    } catch {
      /* 动作联动静默（增强面永不连坐对话主干） */
    }
  };
  seams.onUserActivity = (event: { interruptedSpeechId: string | null }): void => {
    if (epoch !== hookEpoch || blind) return;
    try {
      clearCompanionAiExpressions(); // 打断只清 AI 设的表情（用户手点的保留）
    } catch {
      /* 联动静默 */
    }
    originalUserActivity?.(event);
  };
  seams.onEmotion = (event: { label: string }): void => {
    if (epoch !== hookEpoch || blind) return;
    // 增量：emotion 帧消费转发（解析面已滤畸形 label，此处再守一道）；
    // 状态机零触达（正交），形象缺席由 notifyCompanionEmotion 静默丢弃。
    try {
      if (event && typeof event.label === 'string' && event.label) {
        notifyCompanionEmotion(event.label);
      }
    } catch {
      /* 情绪联动静默（增强面永不连坐对话主干） */
    }
  };
  seams.onDelta = (delta: string): void => {
    if (epoch !== hookEpoch || blind) return;
    if (companionState.value !== 'speaking') {
      driveCompanionState('speaking'); // 首 chunk delta → speaking（缝 A）
    }
    original.onDelta?.(delta);
  };
  seams.onDone = (): void => {
    if (epoch !== hookEpoch || blind) return;
    driveCompanionState('idle'); // 流收尾（done 语义/close）→ idle（缝 A）
    original.onDone?.();
  };
  seams.onStatus = (status: string): void => {
    if (epoch !== hookEpoch || blind) return;
    if (status === 'closed') {
      // 客户端主动 dispose = clean close：失败支零关联+ 切窗复位 idle
      blind = true;
      driveCompanionState('idle');
    } else if (status === 'reconnecting' && !failureArmed) {
      // 连接意外断开 → 失败支同等处理（每片段一次）
      failureArmed = true;
      notifyCompanionFailed();
    } else if (status === 'open') {
      failureArmed = false; // 重连成功：片段结束，后续断开重新计一次
    }
    original.onStatus?.(status);
  };
  return wrapped;
}

/**
 * 缝 B：新一轮发送 → thinking；error 回落定时器作废（迁移表
 * 「新一轮发送 → 重置 → thinking（error 定时器作废）」）。ChatView 发送路径在置
 * awaitingReply = true 处增量调用。
 */
export function notifyCompanionSent(): void {
  clearErrorFallbackTimer();
  driveCompanionState('thinking');
  // sent 支增量：新一轮发送 → 叠加层即刻回中性 + 衰减定时器作废
  // （清零即作废旧定时器，无滞后回落）；thinking 迁移语义零改动。
  clearEmotionDecayTimer();
  neutralizeCompanionEmotion();
}

/**
 * 缝 B 失败支（请求失败 → error，3s 后 → idle），缝 A onStatus 失败支
 * 同享此缝：error 态 + 单槽定时器 3s 回落 idle（后到覆盖）。回落带
 * 状态守卫：定时器到点时若状态已被后续迁移（新一轮发送 / 切窗复位）带走则不连坐。
 */
export function notifyCompanionFailed(): void {
  driveCompanionState('error');
  clearErrorFallbackTimer();
  errorFallbackTimer = setTimeout(() => {
    errorFallbackTimer = null;
    if (companionState.value === 'error') {
      driveCompanionState('idle');
    }
  }, ERROR_FALLBACK_MS);
}

// ── 情绪叠加联动缝────

/** 情绪衰减回落窗（30s 无新 emotion 帧自动回中性——情绪不滞留成面具） */
const EMOTION_DECAY_MS = 30000;
/**
 * 中性回落协议 label（六族白名单字面）：映射经 runtime.setEmotion
 * 内部 descriptor.emotions 查表（映射点在 runtime——本模块零预映射）；键缺席
 * 即 runtime 静默 = 中性语义（既有形态），模型无关。
 */
const NEUTRAL_EMOTION_LABEL = 'neutral';
/**
 * 情绪衰减定时器单槽（同 errorFallbackTimer 形态）：emotion 新帧后到覆盖
 * （clear + 重排）；新一轮发送作废（notifyCompanionSent——清零即作废）；
 * App 卸载作废（disposeCompanion）。
 */
let emotionDecayTimer: ReturnType<typeof setTimeout> | null = null;

function clearEmotionDecayTimer(): void {
  if (emotionDecayTimer !== null) {
    clearTimeout(emotionDecayTimer);
    emotionDecayTimer = null;
  }
}

/**
 * 情绪回中性（衰减到点 / 新一轮清零共用缝）：叠加层 ref 归位（null = 无叠加——
 *  冻结语义）+ runtime 表情层归位（中性 label 经 descriptor.emotions 映射）。
 * 零 setState——与状态机正交。全程自捕获。
 */
function neutralizeCompanionEmotion(): void {
  companionEmotion.value = null;
  try {
    runtimeInstance?.setEmotion(NEUTRAL_EMOTION_LABEL);
  } catch {
    /* 联动静默（情绪增强面永不连坐对话主干） */
  }
}

/**
 * emotion 帧消费缝（withCompanionHooks onEmotion 转发宿主）：label 原样
 * 经 setCompanionEmotion 转发（映射回落由 runtime.setEmotion 内部 descriptor.emotions
 * 查表承载——本模块零预映射）；衰减定时器单槽 clear + 重排（新帧后到覆盖）。
 * 形象未 ready（disabled/unavailable）→ 静默丢弃（解析照常、消费缺席）；
 * 零 setState（正交）。
 */
export function notifyCompanionEmotion(label: string): void {
  if (companionAvailability.value !== 'ready') {
    return; // 形象缺席静默丢弃——情绪是增强面
  }
  try {
    setCompanionEmotion(label);
  } catch {
    /* 联动静默 */
  }
  clearEmotionDecayTimer();
  emotionDecayTimer = setTimeout(() => {
    emotionDecayTimer = null;
    neutralizeCompanionEmotion();
  }, EMOTION_DECAY_MS);
}

// ── avatar_action 帧消费缝─────────────

/** AI 设的表情停留窗（到期自动清；与情绪 30s 衰减同型，单槽定时器） */
const AI_EXPRESSION_TTL_MS = 40000;

/** 当前由 AI 设的表情 id（用户手点的从不进本集合——打断/TTL 只清这里面的） */
let aiManagedExpressions: string[] = [];
/** AI 表情 TTL 定时器单槽（新指令 clear + 重排；打断/换形象/卸载作废） */
let aiExpressionTtlTimer: ReturnType<typeof setTimeout> | null = null;
/** AI 指令代际：每次新指令/打断推增，异步装载续延据此作废（防旧指令回写） */
let aiActionRevision = 0;
/** 本窗口已处理过的 avatar_action request_id（同一条广播被多条本窗连接收到时只执行一次） */
let handledAvatarRequestIds: string[] = [];
const HANDLED_REQUEST_IDS_MAX = 64;

function clearAiExpressionTtl(): void {
  if (aiExpressionTtlTimer !== null) {
    clearTimeout(aiExpressionTtlTimer);
    aiExpressionTtlTimer = null;
  }
}

/** 清空 AI 管理标记并作废在途 AI 指令（不动画面——换形象/用户接管用） */
function resetAiExpressionManagement(): void {
  aiActionRevision += 1;
  aiManagedExpressions = [];
  handledAvatarRequestIds = [];
  clearAiExpressionTtl();
}

function armAiExpressionTtl(): void {
  clearAiExpressionTtl();
  aiExpressionTtlTimer = setTimeout(() => {
    aiExpressionTtlTimer = null;
    void releaseAiManagedExpressions();
  }, AI_EXPRESSION_TTL_MS);
}

function isCompanionExpressionActive(id: string): boolean {
  return (runtimeInstance?.getActiveExpressions?.() ?? []).includes(id);
}

/** 静默开关表情（增强面：失败不弹错、不断对话） */
async function toggleExpressionQuietly(id: string, on: boolean): Promise<boolean> {
  if (!runtimeInstance) return false;
  try {
    const ok = await runtimeInstance.toggleExpression?.(id, on);
    return ok !== false;
  } catch {
    return false;
  }
}

/** 关闭 AI 设的表情（keep 里的除外），并清标记与 TTL；用户手点的从不进集合。 */
async function releaseAiManagedExpressions(keep: string[] = []): Promise<void> {
  const targets = aiManagedExpressions.filter((id) => !keep.includes(id));
  aiManagedExpressions = aiManagedExpressions.filter((id) => keep.includes(id));
  if (!aiManagedExpressions.length) clearAiExpressionTtl();
  for (const id of targets) {
    await toggleExpressionQuietly(id, false);
  }
  refreshCapabilityState();
}

/**
 * 用户打断（语音插话等 user_activity 路径）：只清 AI 设的表情，
 * 用户手点的保留；在途 AI 指令一并作废。
 */
export function clearCompanionAiExpressions(): void {
  aiActionRevision += 1;
  clearAiExpressionTtl();
  if (!aiManagedExpressions.length) return;
  void releaseAiManagedExpressions();
}

/** 用户手点某个表情：该表情转归用户（AI 标记取消，TTL 不再清它）。 */
function releaseAiManagementFor(id: string): void {
  if (!aiManagedExpressions.includes(id)) return;
  aiManagedExpressions = aiManagedExpressions.filter((item) => item !== id);
  if (!aiManagedExpressions.length) clearAiExpressionTtl();
}

/** 静默回执：帧被忽略的原因只落 debug（增强面零横幅零噪声）。 */
function debugAvatarAction(reason: string, detail: string): void {
  if (typeof console === 'undefined') return;
  console.debug(`[companion] 忽略 avatar_action（${reason}）：${detail}`);
}

/** expression_on：先清上一个 AI 设的表情，再点亮新表情并挂 40s TTL。 */
async function applyAiExpressionOn(id: string, revision: number): Promise<void> {
  // 用户手点亮的同一个表情：保留用户所有权（不接管、不挂 TTL）
  const userOwned = isCompanionExpressionActive(id) && !aiManagedExpressions.includes(id);
  await releaseAiManagedExpressions([id]);
  if (revision !== aiActionRevision) return; // 已被后续指令/打断接管
  if (userOwned) return;
  if (!isCompanionExpressionActive(id)) {
    const ok = await toggleExpressionQuietly(id, true);
    if (revision !== aiActionRevision) return;
    if (!ok && !isCompanionExpressionActive(id)) {
      refreshCapabilityState();
      return; // 载入失败/不支持：静默，不占 TTL
    }
  }
  aiManagedExpressions = [id];
  armAiExpressionTtl();
  refreshCapabilityState();
}

/** expression_off：只关 AI 设的那一个（用户手点的不归 AI 管）。 */
function applyAiExpressionOff(id: string): void {
  if (!aiManagedExpressions.includes(id)) {
    debugAvatarAction('非 AI 管理的表情', id);
    return;
  }
  aiManagedExpressions = aiManagedExpressions.filter((item) => item !== id);
  if (!aiManagedExpressions.length) clearAiExpressionTtl();
  void (async (): Promise<void> => {
    await toggleExpressionQuietly(id, false);
    refreshCapabilityState();
  })();
}

/**
 * avatar_action 帧消费缝（overlay 常驻下行连接 / withCompanionHooks onAvatarAction）。
 * 只认 capability_id：在运行时已加载的 descriptor 里查，查不到 / supported:false /
 * 形象 id 与当前形象不一致 / 未知 action → 整帧忽略并记 debug（不断流、不影响对话）。
 * 带非空 requestId 时在同一窗口内去重（只执行一次）。
 */
export function notifyCompanionAvatarAction(command: {
  avatarId?: string;
  action?: string;
  capabilityId?: string;
  requestId?: string;
}): void {
  if (!command) return;
  // 窗口内去重：悬浮小窗常驻连接与语音下行连接同属本窗口，同一 request_id 只执行一次
  // （避免 motion 重复起播）；无 request_id 的直接调用不去重。
  const requestId = typeof command.requestId === 'string' ? command.requestId : '';
  if (requestId) {
    if (handledAvatarRequestIds.includes(requestId)) return;
    handledAvatarRequestIds.push(requestId);
    if (handledAvatarRequestIds.length > HANDLED_REQUEST_IDS_MAX) {
      handledAvatarRequestIds = handledAvatarRequestIds.slice(-HANDLED_REQUEST_IDS_MAX);
    }
  }
  if (companionAvailability.value !== 'ready' || !runtimeInstance) {
    return; // 形象缺席静默丢弃（增强面）
  }
  const avatarId = typeof command.avatarId === 'string' ? command.avatarId : '';
  if (!avatarId || avatarId !== activeAvatarId) {
    debugAvatarAction('形象不匹配', `frame=${avatarId || '(空)'} current=${activeAvatarId || '(无)'}`);
    return;
  }
  const action = typeof command.action === 'string' ? command.action : '';
  if (action === 'clear_expressions') {
    clearCompanionAiExpressions();
    return;
  }
  const capabilityId = typeof command.capabilityId === 'string' ? command.capabilityId : '';
  if (!capabilityId) {
    debugAvatarAction('缺 capability_id', action || '(空 action)');
    return;
  }
  const capability = (runtimeInstance.getCapabilities?.() ?? [])
    .find((item) => item.id === capabilityId);
  if (!capability || capability.supported === false) {
    debugAvatarAction('能力不存在或不支持', capabilityId);
    return;
  }
  if (action === 'expression_on' || action === 'expression_off') {
    if (capability.kind !== 'expression_toggle') {
      debugAvatarAction('能力类型不匹配', capabilityId);
      return;
    }
    if (action === 'expression_on') {
      const revision = ++aiActionRevision;
      void applyAiExpressionOn(capabilityId, revision);
    } else {
      applyAiExpressionOff(capabilityId);
    }
    return;
  }
  if (action === 'motion') {
    if (capability.kind !== 'action') {
      debugAvatarAction('能力类型不匹配', capabilityId);
      return;
    }
    void (async (): Promise<void> => {
      try {
        await runtimeInstance?.playAction?.(capabilityId);
      } catch {
        /* 动作缺席静默（增强面永不连坐对话主干） */
      }
    })();
    return;
  }
  debugAvatarAction('未知 action', action);
}

// ── overlay 常驻形象指令下行（client_kind='pc-overlay'）──────────────────────
// 悬浮小窗是桌面端唯一展示形象的窗口。它常驻一条自己的下行连接，不再依赖主窗聊天页
// 代转，也不要求开启连续语音。handlers 只消费形象帧与打断清 AI 表情，不接 delta/audio/
// done，不调用 attachQueueEnvelope——小窗不会重复渲染聊天文字，也不会播放双份语音。
let overlayStream: StreamConnection | null = null;
let overlayStreamGeneration = 0;
let stopOverlayStreamEpochWatch: (() => void) | null = null;

function closeOverlayStream(): void {
  overlayStreamGeneration += 1;
  overlayStream?.dispose();
  overlayStream = null;
}

/**
 * 启动悬浮小窗常驻形象指令连接（幂等：重复调用不重复建连）。
 * 连接档案切换时自动重建：watch 用默认异步 flush，确保在 cancelProfileActivity
 * 同步执行的 closeAllStreams() 清场之后再建新连接，避免新连接被误杀。
 */
export function startOverlayCompanionStream(): void {
  if (stopOverlayStreamEpochWatch) return;
  const openStream = (): void => {
    closeOverlayStream();
    const generation = overlayStreamGeneration;
    const stream = new StreamConnection({
      onDelta: () => {}, // 必填占位：聊天正文在本连接忽略，不驱动小窗说话态也不上屏
      onAvatarAction: (event) => {
        if (generation !== overlayStreamGeneration) return;
        try {
          notifyCompanionAvatarAction(event);
        } catch {
          /* 形象增强面静默 */
        }
      },
      onEmotion: (event) => {
        if (generation !== overlayStreamGeneration) return;
        try {
          notifyCompanionEmotion(event.label);
        } catch {
          /* 形象增强面静默 */
        }
      },
      onUserActivity: () => {
        if (generation !== overlayStreamGeneration) return;
        try {
          clearCompanionAiExpressions();
        } catch {
          /* 形象增强面静默 */
        }
      },
    }, { capture: false, clientKind: 'pc-overlay' });
    overlayStream = stream;
    stream.connect();
  };
  openStream();
  stopOverlayStreamEpochWatch = watch(connectionEpoch, openStream);
}

/** 停止悬浮小窗常驻形象指令连接并注销档案监听（幂等）。 */
export function stopOverlayCompanionStream(): void {
  stopOverlayStreamEpochWatch?.();
  stopOverlayStreamEpochWatch = null;
  closeOverlayStream();
}
