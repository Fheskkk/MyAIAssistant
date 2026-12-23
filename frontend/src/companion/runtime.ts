/**
 * src/companion/runtime ——形象渲染运行时。
 *
 * 我是：CompanionRuntime 类——渲染引擎 + Live2D 的唯一封装面，七缝对外：
 * load / dispose / setState / setEmotion / setMouth / lookAt / tap（对外签名稳定）；
 * 另有第八缝 tapAt（命中判定——模型几何唯一持有者，签名只增不改）；
 * 另有第九缝 setZoom（用户缩放倍率——叠加在自动适配基线之上）；
 * 另有第十缝 setPan / panBy / getPan（模型在窗口内平移——与窗口移动解耦）；
 * 另有第十一缝 setHiddenParts（部件显隐——帧前重写 parts.opacities）。
 * 画布适配：默认按模型自然尺寸等比缩进舞台，canvas.fit 布尔值可显式覆盖。
 * 我不是：装载编排（store 负责 503/200 分支与降级落位）、不是状态机（接线）。
 *
 * 模型无关：换皮零代码——一切模型参数名 / 动作组 / 表情映射 /
 * 画布位全部经 descriptor（model_url）驱动，本文件零硬编码
 * 模型路径与 Cubism 标准参数名（descriptor.params 键才是权威）。
 *
 * 渲染库按需异步：两个渲染库包说明符只出现在 load 内的动态
 * 导入位置——静态 import 面（含类型面）零包说明符，第三方类型一律以本文件
 * 的最小结构面（RenderApp/RenderModel）承载——对外零第三方类型泄漏，出厂关闭
 * （/companion/config 503 → store 短路）时本模块整体不被导入，首屏 bundle 零
 * 渲染库体积（build 出独立 chunk）。本文件统一使用分号——动态导入必须与
 * import/export 关键词分属不同语句区。
 *
 * 渲染循环：自管 requestAnimationFrame 循环，30fps 上限（1000/30 节流）
 * + visibilitychange 暂停（pageHidden 门）+ 离开对话页暂停（canvas 从 DOM 摘除
 * 即 isConnected 不真——实例保活不重建，store 持有）；prefers-reduced-motion 命中
 * → 循环不启动，仅渲染单帧静止中性画面。
 *
 *  体验细节（七缝 + tapAt；构造参数与 renderState 只读面只增不改）：
 * ① 自适应帧率两档：静止地板 FLOOR_FPS / 活动满档 ACTIVE_FPS；活动（setState/
 *   setEmotion/setMouth/lookAt/tap 调用面，thinking/speaking 态持续）后保持
 *   HOLD_MS 再衰减回地板。优先级：页隐 > 离页 > reduced-motion > 档位（暂停零帧）。
 * ② 口型互斥：descriptor.params.mouth_params（参数名清单，descriptor 权威）在场 →
 *   setEmotion 装载的表情剔除口型参数 + 每帧 beforeModelUpdate 重写最后一次 setMouth
 *   值（口型优先；setMouth(0)/回 idle 释放钉住，动作组口型动画照常）；键缺席 = 不做口型互斥。
 * ③ settle 窗口：装载后 SETTLE_MS 内几何不锁定，窗口到点重测画布几何并记录一次
 *   （只观测不 resize——拖拽是唯一 resize 驱动；重载重置窗口）。
 * ④ 画质档 canvas.quality（auto 出厂默认 / high / low）：low = 分辨率 1x + 关抗锯齿
 *   + 帧率双档下调；auto = 软件渲染探针命中即 low，否则 settle 后统计掉帧比，连续
 *   两窗超阈值单向降档一次（不回升——零抖动）。
 *   可调键全在 descriptor.canvas（fps/settle_ms/quality）——后端 canvas/params 映射
 *   原样透传，零后端改动。
 *
 * Cubism Core 挂载：index.html 出厂形态零改动
 * ——Core 脚本按需注入：首次 load 时探 window.Live2DCubismCore，缺席则向
 * 客户端产物内置的 <live2d>/live2dcubismcore.min.js（frontend/public/live2d，
 * 构建前由 fetch_live2d_assets.py 下载，随桌面安装包分发；后端不托管该文件）
 * 注入 script 标签并等待，失败/超时 → load 抛错（store 捕获落 unavailable）。
 */
import { joinUrl, currentApiBase } from '../api/client';
import { detectResourceTarget, syncResourceCache, cachedResourceUrl } from './resourceCache';
import { createLocalModelSource } from './localModel';
import { currentConnectionEpoch } from '../stores/connectionEpoch';
import { ExpressionComposer, type ExpressionDefinition } from './expressionComposer';
import { configureClippingMaskMode, type ClippingMaskModel } from './cubismCompatibility';

// ── 自有类型面（对外签名零第三方类型；第三方以最小结构面承载）──────────────

/** descriptor（全键 +  修订 model_url——形状按实测确定） */
export interface CompanionDescriptor {
  id: string;
  display_name: string;
  model_dir: string;
  model_entry: string;
  canvas: { scale: number; x: number; y: number };
  params: Record<string, string>;
  states: Record<string, { group: string; index: number }>;
  emotions: Record<string, string>;
  hit_areas: string[];
  /** 按形象屏蔽的 ArtMesh ID（缺省 = 零改动；每帧模型求值后重写透明度） */
  hidden_drawables?: string[];
  capabilities?: AvatarCapability[];
  emotion_map?: Record<string, string>;
  action_map?: Record<string, string>;
  source?: Record<string, unknown>;
  model_url: string;
  [key: string]: unknown;
}

/** 后端导入器生成的能力项（可选；没有 VTS 配置的形象无此字段）。 */
export interface AvatarCapability {
  id: string;
  kind: 'expression_toggle' | 'action' | 'clear_expressions' | 'idle' | string;
  name: string;
  expression?: string;
  file?: string;
  group?: string;
  index?: number;
  supported?: boolean;
  default_active?: boolean;
  tags?: string[];
}

/** 形象状态四态（经 store 手动缝驱动） */
export type CompanionState = 'idle' | 'thinking' | 'speaking' | 'error';

/** 舞台挂载面（渲染容器子集） */
interface RenderStage {
  addChild: (child: RenderModel) => void;
}

/** 渲染应用最小结构面（本实现消费子集：画布 / 舞台 / 手动渲染 / 释放；resize 为
 *  挂件尺寸拖拽的只增可选面——替身环境缺席即 no-op，既有面零改动） */
interface RenderApp {
  view: HTMLCanvasElement;
  stage: RenderStage;
  renderer: {
    render: (stage: RenderStage) => void;
    resize?: (width: number, height: number) => void;
    /**  运行时降档写入面（pixi 7 Renderer.resolution 可写；缺席即跳过） */
    resolution?: number;
    screen?: { width: number; height: number };
  };
  destroy: (...args: unknown[]) => void;
}

/** 二维位/缩放设置面（x/y 读取为 tapAt 局部坐标换算的只增可选面） */
interface RenderVec {
  set: (x: number, y?: number) => void;
  readonly x?: number;
  readonly y?: number;
}

/** Cubism coreModel 参数写入面（结构化最小面——缺席即 no-op） */
interface CoreParamWriter {
  setParameterValueById?: (id: string, value: number, weight?: number) => void;
  addParameterValueById?: (id: string, value: number, weight?: number) => void;
  /** 参数当前值读取（VTS 栈式表情合成的基线；缺席 = 回退 Add 叠加） */
  getParameterValueById?: (id: string) => number;
}

/** 表情动作参数面（Cubism4 CubismExpressionMotion._parameters 结构子集——口型剔除） */
interface ExpressionMotionFace {
  _parameters?: Array<{ parameterId?: unknown }>;
}

/** internalModel 结构子集（coreModel 写入面 +  帧前事件面 + 表情管理面，全可选） */
interface InternalModelFace {
  coreModel?: CoreParamWriter;
  update?: (dt: number, now: number) => void;
  on?: (event: string, fn: () => void) => unknown;
  off?: (event: string, fn: () => void) => unknown;
  /** Cubism 物理求值面：表情需要在其之前写入（否则物理输入类参数无效） */
  physics?: {
    evaluate?: (model: CoreParamWriter, dt: number) => unknown;
  };
  motionManager?: {
    expressionManager?: {
      expressions?: Array<ExpressionMotionFace | null | undefined>;
      currentExpression?: ExpressionMotionFace | null;
    };
    on?: (event: string, fn: (...args: unknown[]) => void) => unknown;
    off?: (event: string, fn: (...args: unknown[]) => void) => unknown;
    stopAllMotions?: () => void;
  };
}

/** Live2D 模型最小结构面（七缝消费子集：位/缩放/帧更新/动作/表情/释放） */
interface RenderModel {
  scale: RenderVec;
  position: RenderVec;
  /** 模型自然尺寸（自动适配读取；替身环境缺席 = 回落基础缩放 1） */
  readonly width?: number;
  readonly height?: number;
  update: (deltaMs: number) => void;
  motion: (group: string, index?: number) => Promise<boolean>;
  expression: (id?: number | string) => Promise<boolean>;
  internalModel: InternalModelFace;
  destroy: (options?: { children?: boolean; texture?: boolean; baseTexture?: boolean }) => void;
}

// ── 常量 ─────────────────────────────────────────────────────────────────────

/** 渲染循环节流上限：30fps（= 活动满档默认） */
const FRAME_MIN_INTERVAL_MS = 1000 / 30;
/** ① 帧率两档出厂默认：静止地板（15-24 区间 20）/ 活动满档 / 保持窗口 */
const FLOOR_FPS = 20;
const ACTIVE_FPS = 30;
const HOLD_MS = 900;
/** 帧间隔判定容差（RAF 时间戳浮点累加误差——60Hz 下 2 拍 = 33.33 不被误判未到点） */
const FRAME_EPSILON_MS = 1;
/**  ③ settle 窗口出厂默认 */
const SETTLE_MS = 1800;
/**  ④ 低画质档帧率上限（分辨率/帧率双降之帧率面） */
const LOW_FLOOR_FPS = 12;
const LOW_ACTIVE_FPS = 20;
/** auto 掉帧统计：窗长 / 最少帧数 / 掉帧判据（帧间隔 ≥ 2 倍档位间隔）/ 坏窗阈值 / 连续坏窗数 */
const DROP_WINDOW_MS = 4000;
const DROP_WINDOW_MIN_FRAMES = 20;
const DROP_GAP_FACTOR = 2;
const DROP_RATIO_THRESHOLD = 0.25;
const DROP_BAD_WINDOWS = 2;
/** 软件渲染器探针（WEBGL_debug_renderer_info 渲染器串——保守启发式） */
const SOFTWARE_RENDERER_RE = /swiftshader|llvmpipe|softpipe|software|basic render/i;
/** 画布内部分辨率（CSS 面由 .companion-dock-stage 缩放） */
const CANVAS_WIDTH = 280;
const CANVAS_HEIGHT = 340;
/** resize 缝下限（画布物理下限——低于此的拖拽在 dock 层钳制，此为兜底） */
const RESIZE_MIN_SIZE = 120;
/** Cubism Core 脚本注入等待上限 */
const CORE_SCRIPT_TIMEOUT_MS = 8000;

function clamp01(v: number): number {
  return Number.isFinite(v) ? Math.min(1, Math.max(0, v)) : 0;
}

function clamp(v: number, lo: number, hi: number): number {
  return Number.isFinite(v) ? Math.min(hi, Math.max(lo, v)) : 0;
}

// ──  只增类型面：时钟注入 / 渲染选项 / 只读状态 ─────────────────────────

/** 时钟缝（测试注入假 RAF 时钟；缺席项落浏览器原生） */
export interface CompanionClock {
  now: () => number;
  requestFrame: (cb: (now: number) => void) => number;
  cancelFrame: (id: number) => void;
  setTimer: (fn: () => void, ms: number) => unknown;
  clearTimer: (handle: unknown) => void;
}

/** 构造选项（只增：零参构造 = 出厂行为） */
export interface CompanionRuntimeOptions {
  clock?: Partial<CompanionClock>;
  /** 低性能探针注入（缺席 = 软件渲染器串探测） */
  probeLowPerformance?: () => boolean;
}

export type CompanionQualityMode = 'auto' | 'high' | 'low';
export type CompanionFrameTier = 'stopped' | 'static' | 'paused' | 'active' | 'idle';

/** 只读渲染状态面（诊断/测试观测——不驱动任何外部行为） */
export interface CompanionRenderState {
  tier: CompanionFrameTier;
  /** 当前档位帧率（paused/static/stopped = 0） */
  fps: number;
  quality: {
    mode: CompanionQualityMode;
    effective: 'high' | 'low';
    reason: 'config' | 'probe' | 'dropped_frames' | null;
  };
  settled: boolean;
  /** settle 刷新落地的画布几何（窗口前 = null，不锁定） */
  geometry: { width: number; height: number } | null;
  geometryRefreshes: number;
}

interface RenderOptions {
  floorFps: number;
  activeFps: number;
  holdMs: number;
  settleMs: number;
  quality: CompanionQualityMode;
}

function positiveNumber(v: unknown, fallback: number, max = Infinity): number {
  return typeof v === 'number' && Number.isFinite(v) && v > 0 ? Math.min(v, max) : fallback;
}

function nonNegativeNumber(v: unknown, fallback: number): number {
  return typeof v === 'number' && Number.isFinite(v) && v >= 0 ? v : fallback;
}

/** descriptor.canvas 渲染选项（fps/settle_ms/quality 可选；非法值静默回落出厂默认） */
function readRenderOptions(descriptor: CompanionDescriptor): RenderOptions {
  const cv = (descriptor.canvas ?? {}) as Record<string, unknown>;
  const fps = (cv.fps && typeof cv.fps === 'object' ? cv.fps : {}) as Record<string, unknown>;
  const activeFps = positiveNumber(fps.active, ACTIVE_FPS, 60);
  const floorFps = Math.min(positiveNumber(fps.idle, FLOOR_FPS, 60), activeFps);
  const quality = cv.quality === 'high' || cv.quality === 'low' ? cv.quality : 'auto';
  return {
    floorFps,
    activeFps,
    holdMs: nonNegativeNumber(fps.hold_ms, HOLD_MS),
    settleMs: nonNegativeNumber(cv.settle_ms, SETTLE_MS),
    quality,
  };
}

/** descriptor.params.mouth_params（口型参数集；缺席/非法 = null → 不启用口型互斥） */
function readMouthParams(descriptor: CompanionDescriptor | null): Set<string> | null {
  const raw = (descriptor?.params as Record<string, unknown> | undefined)?.mouth_params;
  if (!Array.isArray(raw)) {
    return null;
  }
  const names = raw.filter((n): n is string => typeof n === 'string' && !!n);
  return names.length ? new Set(names) : null;
}

/**
 * 画布自动适配判定：`canvas.fit` 显式布尔值为权威；缺席时默认自动适配——
 * 模型原始尺寸（常见数千像素）与挂件舞台（默认 280×340）无关，强制
 * 按舞台等比缩放，避免 scale=1 时只露出模型透明区域。
 */
function readCanvasFit(descriptor: CompanionDescriptor): boolean {
  const raw = (descriptor.canvas as Record<string, unknown> | undefined)?.fit;
  return typeof raw === 'boolean' ? raw : true;
}

// ── 运行时本体 ───────────────────────────────────────────────────────────────

export class CompanionRuntime {
  private descriptor: CompanionDescriptor | null = null;
  private app: RenderApp | null = null;
  private model: RenderModel | null = null;
  private modelObjectUrl: string | null = null;
  private canvas: HTMLCanvasElement | null = null;
  private disposed = false;
  /** 渲染循环句柄（0 = 未启动；reduce-motion 命中即恒 0） */
  private rafId = 0;
  private lastFrameAt = 0;
  private lastModelAt = 0;
  /** visibilitychange 暂停门（页隐 → 跳帧；实例保活，恢复可见即续帧） */
  private pageHidden = false;
  private onVisibilityChange = (): void => {
    this.pageHidden = document.hidden;
  };

  // ──  内部状态 ──
  private readonly clock: CompanionClock;
  private readonly probeLowPerformance: () => boolean;
  private options: RenderOptions = {
    floorFps: FLOOR_FPS,
    activeFps: ACTIVE_FPS,
    holdMs: HOLD_MS,
    settleMs: SETTLE_MS,
    quality: 'auto',
  };
  private staticFrame = false;
  private state: CompanionState = 'idle';
  /** 最近活动时刻（null = 装载以来无活动） */
  private lastActivityAt: number | null = null;
  private lowQuality = false;
  private qualityReason: CompanionRenderState['quality']['reason'] = null;
  private settleTimer: unknown = null;
  private settled = false;
  private geometry: { width: number; height: number } | null = null;
  private geometryRefreshes = 0;
  /** 画布自动适配（目录型形象默认）：基础缩放按模型自然尺寸 × 舞台尺寸计算 */
  private fitMode = false;
  private baseScale = 1;
  private scaleMultiplier = 1;
  private zoom = 1;
  private stageWidth = CANVAS_WIDTH;
  private stageHeight = CANVAS_HEIGHT;
  private modelNaturalWidth = 0;
  private modelNaturalHeight = 0;
  private canvasOffsetX = 0;
  private canvasOffsetY = 0;
  /** 模型在窗口内的平移量（像素；与窗口移动解耦，按形象记忆） */
  private panX = 0;
  private panY = 0;
  /** 口型优先：最后一次 setMouth 值（mouth_params 在场才消费） */
  private mouthValue: number | null = null;
  /** mouth_params 集（装载时缓存一次——帧前钩子零分配；缺席 = null → 不启用口型互斥） */
  private mouthParams: Set<string> | null = null;
  private mouthHookOwner: InternalModelFace | null = null;
  /** 用户隐藏的部件 id 集（帧前重写 parts.opacities——显隐控制，按形象记忆） */
  private hiddenParts = new Set<string>();
  /** 部件 id → core parts 索引（装载后建立；setHiddenParts 时重建） */
  private partIndexById = new Map<string, number>();
  /** descriptor 指定隐藏的 ArtMesh id 集（每帧模型求值后重写 drawables.opacities） */
  private hiddenDrawables = new Set<string>();
  /** ArtMesh id → core drawables 索引（首次应用时建立） */
  private drawableIndexById = new Map<string, number>();
  /** Cubism 物理求值包装面（表情先于物理写入物理输入参数） */
  private physicsHookOwner: NonNullable<InternalModelFace['physics']> | null = null;
  private physicsHookOriginal: ((model: CoreParamWriter, dt: number) => unknown) | null = null;
  /** 已包装 internalModel.update 的实例（避免重复包装） */
  private hiddenDrawableHookOwner: InternalModelFace | null = null;
  /** VTS 多表情组合器与按需加载缓存（仅 capabilities 模型启用） */
  private expressionComposer: ExpressionComposer | null = null;
  private expressionDefinitions = new Map<string, ExpressionDefinition>();
  private expressionLoading = new Map<string, Promise<boolean>>();
  private expressionRevision = 0;
  private emotionRevision = 0;
  private semanticExpressionId: string | null = null;
  private lastExpressionFrameAt = 0;
  /** 一次性动作代际/单槽；0 = 无在播一次性动作 */
  private actionGeneration = 0;
  private activeActionGeneration = 0;
  private pendingAction: { group: string; index: number; generation: number } | null = null;
  private motionHookOwner: InternalModelFace['motionManager'] | null = null;
  private lastFrameDeltaMs = FRAME_MIN_INTERVAL_MS;
  /** 掉帧统计窗（settle 后启用；暂停重置） */
  private dropPrevAt = 0;
  private dropWindowStart = 0;
  private dropFrames = 0;
  private dropDropped = 0;
  private dropBadStreak = 0;

  private onBeforeModelUpdate = (): void => {
    const now = this.clock.now();
    const delta = this.lastExpressionFrameAt ? now - this.lastExpressionFrameAt : this.lastFrameDeltaMs;
    this.lastExpressionFrameAt = now;
    // 先合成再推进权重：物理求值前的同帧合成复用同一基线，advance 结束时清空。
    this.expressionComposer?.apply(this.coreModel(), this.mouthParams);
    this.expressionComposer?.advance(delta);
    this.applyMouthPriority();
    this.applyHiddenPartOpacities();
  };

  constructor(options: CompanionRuntimeOptions = {}) {
    const c = options.clock ?? {};
    this.clock = {
      now: c.now ?? (() => (typeof performance !== 'undefined' ? performance.now() : Date.now())),
      requestFrame: c.requestFrame ?? ((cb) => requestAnimationFrame(cb)),
      cancelFrame: c.cancelFrame ?? ((id) => cancelAnimationFrame(id)),
      setTimer: c.setTimer ?? ((fn, ms) => setTimeout(fn, ms)),
      clearTimer: c.clearTimer ?? ((h) => clearTimeout(h as ReturnType<typeof setTimeout>)),
    };
    this.probeLowPerformance = options.probeLowPerformance ?? CompanionRuntime.detectSoftwareRenderer;
  }

  /**  只读渲染状态（档位/画质/settle 几何——诊断与测试观测面） */
  get renderState(): Readonly<CompanionRenderState> {
    const tier = this.currentTier(this.clock.now());
    return {
      tier,
      fps: tier === 'active' || tier === 'idle' ? this.tierFps(tier) : 0,
      quality: {
        mode: this.options.quality,
        effective: this.lowQuality ? 'low' : 'high',
        reason: this.qualityReason,
      },
      settled: this.settled,
      geometry: this.geometry ? { ...this.geometry } : null,
      geometryRefreshes: this.geometryRefreshes,
    };
  }

  /** 同步当前形象的本地资源快照；失败/不支持时返回 null，走原网络加载。 */
  private static async prepareCachedResources(
    descriptor: CompanionDescriptor,
    epoch: number,
  ): Promise<{ profileId: string; resources: Map<string, string> } | null> {
    try {
      const target = await detectResourceTarget();
      if (!target || epoch !== currentConnectionEpoch()) return null;
      const resources = await syncResourceCache({
        profileId: target.profileId, serverId: target.serverId,
        avatarId: descriptor.id, epoch, scope: 'model',
      });
      if (!resources || !resources.complete || epoch !== currentConnectionEpoch()) return null;
      return { profileId: target.profileId, resources };
    } catch {
      return null;
    }
  }

  // ── 七缝：load ──────────────────────────────────────────────────────────

  /**
   * 装载模型并启动渲染面。入参 = descriptor 全键（模型无关——逐键透传进渲染参数）；
   * 返回画布 DOM 节点（store 投递给挂件 stage 摆位；测试替身路径返回 undefined ——
   * store 以 instanceof 守卫后挂载）。WebGL 不可用 / Core 缺席 / 模型加载失败 → 抛错
   * （store 捕获落 unavailable， 静默降级）。
   */
  async load(descriptor: CompanionDescriptor): Promise<HTMLCanvasElement | null> {
    this.descriptor = descriptor;
    this.mouthParams = readMouthParams(descriptor);
    this.configureHiddenDrawables();
    this.options = readRenderOptions(descriptor);
    if (CompanionRuntime.detectWebGLFailure()) {
      throw new Error('companion_webgl_unavailable: WebGL 不可用，形象渲染面降级');
    }
    const epoch = currentConnectionEpoch();
    const resourceContext = await CompanionRuntime.prepareCachedResources(descriptor, epoch);
    await CompanionRuntime.ensureCubismCore();
    // 两个渲染库都在此按需动态加载（首屏零体积；类型以结构面承载）
    const pixiModule = await import('pixi.js');
    const ApplicationCtor = pixiModule.Application as unknown as new (
      options: Record<string, unknown>,
    ) => RenderApp;
    const live2dModule = await import('pixi-live2d-display/cubism4');
    const Live2DModelFactory = live2dModule.Live2DModel as unknown as {
      from: (source: string, options?: Record<string, unknown>) => Promise<RenderModel>;
    };
    if (this.disposed) {
      throw new Error('companion_disposed_during_load');
    }

    //  ④ 画质档：low（配置）/ auto + 软件渲染探针命中 → 分辨率 1x + 关抗锯齿
    this.lowQuality = false;
    this.qualityReason = null;
    if (this.options.quality === 'low') {
      this.lowQuality = true;
      this.qualityReason = 'config';
    } else if (this.options.quality === 'auto' && this.safeProbeLowPerformance()) {
      this.lowQuality = true;
      this.qualityReason = 'probe';
    }
    const dpr = Math.min(typeof window !== 'undefined' ? window.devicePixelRatio || 1 : 1, 2);
    const app = new ApplicationCtor({
      width: CANVAS_WIDTH,
      height: CANVAS_HEIGHT,
      backgroundAlpha: 0,
      antialias: !this.lowQuality,
      autoStart: false, // 渲染循环自管（自适应两档 + 三重暂停门）——ticker 不自启
      resolution: this.lowQuality ? 1 : dpr,
    });
    this.app = app;
    const canvas = app.view as HTMLCanvasElement;
    this.canvas = canvas;

    const dir = descriptor.model_url.endsWith('/') ? descriptor.model_url : `${descriptor.model_url}/`;
    const logicalEntry = `${dir.replace(/^\/+/, '')}${descriptor.model_entry}`;
    const modelUrl = joinUrl(currentApiBase(), logicalEntry);
    let localModel: { url: string; revoke: () => void } | null = null;
    let model: RenderModel;
    const entryDirectory = logicalEntry.split('/').slice(0, -1).join('/');
    const referencePrefix = entryDirectory ? `${entryDirectory}/` : '';
    try {
      let source = modelUrl;
      if (resourceContext) {
        const entryUrl = cachedResourceUrl(resourceContext.profileId, logicalEntry);
        if (entryUrl) {
          localModel = await createLocalModelSource({
            entryUrl,
            basePrefix: referencePrefix,
            resources: resourceContext.resources,
          });
          source = localModel.url;
        }
      }
      // autoUpdate:false ——模型帧更新并入自管循环（避免共享 ticker 双循环）
      model = await Live2DModelFactory.from(source, { autoUpdate: false, autoInteract: false });
      if (localModel) this.modelObjectUrl = localModel.url;
      localModel = null; // 延迟动作仍需入口 Blob URL，随 dispose 统一释放
    } catch (error) {
      localModel?.revoke();
      // 本地缓存条目损坏/被清理时不阻断聊天：回退原网络模型链一次。
      if (!resourceContext || this.disposed || currentConnectionEpoch() !== epoch) throw error;
      model = await Live2DModelFactory.from(modelUrl, { autoUpdate: false, autoInteract: false });
    }
    if (this.disposed || currentConnectionEpoch() !== epoch) {
      model.destroy({ children: true, texture: true, baseTexture: true });
      if (this.modelObjectUrl) {
        URL.revokeObjectURL(this.modelObjectUrl);
        this.modelObjectUrl = null;
      }
      throw new Error('companion_disposed_during_load');
    }
    this.model = model;
    configureClippingMaskMode(model as unknown as ClippingMaskModel);
    this.installHiddenDrawableHook();
    app.stage.addChild(model);

    // 画布位参数全经 descriptor（模型无关——canvas.scale/x/y/fit）：
    // 目录型形象默认按舞台等比适配；canvas.scale 在适配模式下作为倍率。
    const cv = descriptor.canvas;
    this.stageWidth = CANVAS_WIDTH;
    this.stageHeight = CANVAS_HEIGHT;
    this.modelNaturalWidth =
      typeof model.width === 'number' && model.width > 0 ? model.width : 0;
    this.modelNaturalHeight =
      typeof model.height === 'number' && model.height > 0 ? model.height : 0;
    this.canvasOffsetX = typeof cv?.x === 'number' ? cv.x : 0;
    this.canvasOffsetY = typeof cv?.y === 'number' ? cv.y : 0;
    this.fitMode = readCanvasFit(descriptor);
    this.scaleMultiplier =
      typeof cv?.scale === 'number' && cv.scale > 0 ? cv.scale : 1;
    this.baseScale = this.fitMode
      ? this.computeFitScale() * this.scaleMultiplier
      : this.scaleMultiplier;
    this.zoom = 1;
    this.panX = 0;
    this.panY = 0;
    this.hiddenParts.clear();
    this.partIndexById.clear();
    this.applyPlacement();

    document.addEventListener('visibilitychange', this.onVisibilityChange);
    this.pageHidden = typeof document !== 'undefined' && document.hidden;
    this.installMouthHook();
    this.installMotionHook();
    await this.initializeCapabilities();
    if (this.disposed) {
      throw new Error('companion_disposed_during_load');
    }

    if (CompanionRuntime.prefersReduceMotion()) {
      // prefers-reduced-motion：循环不启动，单帧静止中性画面
      this.staticFrame = true;
      this.renderStaticFrame();
    } else {
      this.staticFrame = false;
      this.startLoop();
    }
    this.scheduleSettle();
    return canvas;
  }

  // ── 七缝：dispose ───────────────────────────────────────────────────────

  /** 释放 GPU/监听/循环（App 卸载缝——store 在 App unmounted 时调用；幂等） */
  dispose(): void {
    if (this.disposed) {
      return;
    }
    this.disposed = true;
    this.expressionRevision += 1;
    this.emotionRevision += 1;
    this.semanticExpressionId = null;
    this.actionGeneration += 1;
    this.pendingAction = null;
    this.activeActionGeneration = 0;
    this.removeMotionHook();
    this.removePhysicsHook();
    this.expressionComposer?.dispose();
    this.expressionComposer = null;
    this.expressionDefinitions.clear();
    this.expressionLoading.clear();
    if (this.rafId) {
      this.clock.cancelFrame(this.rafId);
      this.rafId = 0;
    }
    this.clearSettleTimer();
    this.removeMouthHook();
    document.removeEventListener('visibilitychange', this.onVisibilityChange);
    try {
      this.model?.destroy({ children: true, texture: true, baseTexture: true });
    } catch {
      /* 模型释放失败不阻断画布释放（GPU 泄漏面兜底） */
    }
    try {
      this.app?.destroy(true, { children: true, texture: true, baseTexture: true });
    } catch {
      /* 画布销毁失败静默（幂等面） */
    }
    this.model = null;
    if (this.modelObjectUrl) URL.revokeObjectURL(this.modelObjectUrl);
    this.modelObjectUrl = null;
    this.app = null;
    this.canvas = null;
    this.descriptor = null;
    this.mouthParams = null;
    this.mouthValue = null;
    this.fitMode = false;
    this.baseScale = 1;
    this.scaleMultiplier = 1;
    this.zoom = 1;
    this.panX = 0;
    this.panY = 0;
    this.hiddenParts.clear();
    this.partIndexById.clear();
    this.hiddenDrawables.clear();
    this.drawableIndexById.clear();
    this.hiddenDrawableHookOwner = null;
    this.modelNaturalWidth = 0;
    this.modelNaturalHeight = 0;
  }

  // ── 七缝：状态 / 情绪 / 唇形 / 视线 / 点触（全经 descriptor 映射）────────

  /** 状态面：descriptor.states[state] → {group,index} → 动作播放（接线缝） */
  setState(state: CompanionState): void {
    this.state = state;
    if (state === 'idle') {
      this.mouthValue = null; // 回到待机：释放口型钉住，动作组自带口型动画照常
    }
    this.markActive();
    if (!this.model) return;
    // 有一次性动作在途时，即使新状态没有映射也停止它；普通状态迁移不打断库待机。
    const hadOneShotAction = this.pendingAction !== null || this.activeActionGeneration !== 0;
    this.actionGeneration += 1;
    this.pendingAction = null;
    this.activeActionGeneration = 0;
    if (hadOneShotAction) this.model.internalModel?.motionManager?.stopAllMotions?.();
    const motion = this.descriptor?.states?.[state];
    if (!motion || typeof motion.group !== 'string' || !motion.group) return;
    void this.model.motion(motion.group, motion.index ?? 0).catch(() => false);
    /* 动作缺席静默：状态机语义不受渲染面牵连 */
  }

  /** 情绪叠加层：优先 emotion_map 的 VTS 能力；否则沿用 emotions 映射。 */
  setEmotion(label: string): void {
    if (!this.model || !label) {
      return;
    }
    const mappedCapability = this.descriptor?.emotion_map?.[label];
    if (label === 'neutral' && this.semanticExpressionId) {
      const previous = this.semanticExpressionId;
      this.semanticExpressionId = null;
      this.emotionRevision += 1;
      void this.toggleExpression(previous, false);
    }
    if (mappedCapability) {
      const revision = ++this.emotionRevision;
      const previous = this.semanticExpressionId;
      this.semanticExpressionId = mappedCapability;
      void (async (): Promise<void> => {
        if (previous && previous !== mappedCapability) {
          await this.toggleExpression(previous, false);
        }
        if (revision !== this.emotionRevision) return;
        const ok = await this.toggleExpression(mappedCapability, true);
        if (!ok && revision === this.emotionRevision) this.semanticExpressionId = null;
      })();
      return;
    }
    const expression = this.descriptor?.emotions?.[label];
    if (!expression) {
      return;
    }
    this.markActive();
    //  ② mouth_params 在场：表情装载前后各剔一次口型参数（零覆盖实时口型）
    this.stripMouthFromExpressions();
    void this.model
      .expression(expression)
      .then((ok) => {
        this.stripMouthFromExpressions();
        return ok;
      })
      .catch(() => false);
    /* 表情缺席静默（零报错口径） */
  }

  /** 当前模型能力（缺席 = 空列表）。 */
  getCapabilities(): AvatarCapability[] {
    return Array.isArray(this.descriptor?.capabilities) ? this.descriptor!.capabilities! : [];
  }

  getActiveExpressions(): string[] {
    return this.expressionComposer?.activeIds ?? [];
  }

  /** 开关一个 VTS 表情；返回是否找到受支持能力。加载失败/过期代际返回 false。 */
  async toggleExpression(id: string, on?: boolean): Promise<boolean> {
    const capability = this.getCapabilities().find(
      (item) => item.id === id && item.kind === 'expression_toggle',
    );
    if (!capability || capability.supported === false || !capability.file) return false;
    if (!this.expressionComposer) this.expressionComposer = new ExpressionComposer();
    const generation = this.expressionRevision;
    const loaded = await this.loadExpression(capability);
    if (!loaded || generation !== this.expressionRevision || this.disposed) return false;
    const changed = this.expressionComposer?.toggle(id, on) ?? false;
    if (changed) {
      this.lastExpressionFrameAt = 0;
      this.markActive();
      this.ensureFrameHook();
      if (this.staticFrame) this.renderStaticFrame();
    }
    return changed;
  }

  clearExpressions(): void {
    this.expressionComposer?.clear();
    this.markActive();
    if (this.staticFrame) this.renderStaticFrame();
  }

  /** 受控动作：单槽新请求替换旧请求；只接受 descriptor 中已导入的 group/index。 */
  async playAction(id: string): Promise<boolean> {
    const capability = this.getCapabilities().find(
      (item) => item.id === id && item.kind === 'action' && item.supported !== false,
    );
    if (
      !this.model || !capability || !capability.group
      || typeof capability.index !== 'number' || capability.index < 0
    ) return false;
    this.installMotionHook();
    const generation = ++this.actionGeneration;
    this.pendingAction = { group: capability.group, index: capability.index, generation };
    this.activeActionGeneration = 0;
    this.model.internalModel?.motionManager?.stopAllMotions?.();
    this.markActive();
    try {
      const started = await this.model.motion(capability.group, capability.index);
      if (!started || generation !== this.actionGeneration) return false;
      // motionStart 可能先于 Promise resolve；若事件尚未到达，则在此认领。
      if (this.pendingAction?.generation === generation) this.pendingAction = null;
      this.activeActionGeneration = generation;
      return true;
    } catch {
      if (generation === this.actionGeneration) {
        this.pendingAction = null;
        this.restoreStateMotion();
      }
      return false;
    }
  }

  /**
   * 唇形 0..1：descriptor.params.mouth_open → coreModel 参数写入（接线缝）。
   * mouth_params 在场时记住末值，每帧 beforeModelUpdate 重写（口型优先——
   * 表情/动作写入之后、模型求值之前）；缺席 = 仅即时写入（不做帧前重写）。
   */
  setMouth(value: number): void {
    const param = this.descriptor?.params?.mouth_open;
    if (!this.model || !param) {
      return;
    }
    this.markActive();
    const v = clamp01(value);
    // 0 = 语音收尾：释放钉住（零值即时写入一次后交还动作组），否则帧前重写末值
    this.mouthValue = v > 0 ? v : null;
    try {
      this.coreModel()?.setParameterValueById?.(param, clamp01(value));
    } catch {
      /* 参数写入失败静默（渲染面永不连坐对话主干） */
    }
  }

  /**
   * 用户缩放倍率缝（只增第九缝）：在自动适配 / descriptor 基础缩放上再乘倍率，
   * 范围 0.5..2.5（非法输入钳制/回落 1）。缩放时平移量按倍率同步（当前取景
   * 中心不漂移）。渲染面缺席 = no-op，永不抛错。
   */
  setZoom(zoom: number): void {
    if (!this.model) {
      return;
    }
    const next = Number.isFinite(zoom) ? Math.min(2.5, Math.max(0.5, zoom)) : 1;
    const ratio = this.zoom > 0 ? next / this.zoom : 1;
    this.zoom = next;
    this.panX *= ratio;
    this.panY *= ratio;
    this.markActive();
    this.applyPlacement();
    if (this.staticFrame) {
      this.renderStaticFrame();
    }
  }

  /**
   * 模型平移缝（只增第十缝）：左键拖动形象时在窗口内移动显示范围（像素）。
   * 平移量越界钳制（至少保留部分模型可见）；渲染面缺席 = no-op，永不抛错。
   */
  setPan(x: number, y: number): void {
    if (!this.model) {
      return;
    }
    this.panX = Number.isFinite(x) ? x : 0;
    this.panY = Number.isFinite(y) ? y : 0;
    this.markActive();
    this.applyPlacement();
    if (this.staticFrame) {
      this.renderStaticFrame();
    }
  }

  /** 相对平移（拖动增量；钳制与落位同 setPan）。 */
  panBy(dx: number, dy: number): void {
    if (!this.model || !Number.isFinite(dx) || !Number.isFinite(dy)) {
      return;
    }
    this.setPan(this.panX + dx, this.panY + dy);
  }

  /** 当前生效的平移量（钳制后；供 store 持久化/测试观测）。 */
  getPan(): { x: number; y: number } {
    return { x: this.panX, y: this.panY };
  }

  /**
   * 部件显隐缝（只增第十一缝）：按部件 id 隐藏/显示图层（帧前重写 parts.opacities）。
   * 空数组 = 全部恢复显示。渲染面缺席 = no-op，永不抛错。
   */
  setHiddenParts(partIds: string[]): void {
    if (!this.model) {
      return;
    }
    this.hiddenParts = new Set(
      Array.isArray(partIds) ? partIds.filter((id) => typeof id === 'string' && !!id) : [],
    );
    this.rebuildPartIndex();
    this.resetPartOpacities();
    this.applyHiddenPartOpacities();
    this.ensureFrameHook();
    this.markActive();
    if (this.staticFrame) {
      this.renderStaticFrame();
    }
  }

  /**
   * 画布尺寸缝（演示期只增——挂件尺寸拖拽）：渲染面分辨率随挂件 stage 尺寸
   * 同步（CSS 画布 100%/100% 拉伸不糊的前提）。自动适配模式下模型基础缩放随
   * 舞台尺寸重算（始终等比完整入画）；固定模式保持既有绝对 scale/x/y 语义。
   * renderer.resize 缺席（替身环境）= no-op。永不抛错。
   */
  resize(width: number, height: number): void {
    if (!this.app || this.disposed) {
      return;
    }
    if (!Number.isFinite(width) || !Number.isFinite(height)) {
      return;
    }
    const nextWidth = Math.max(RESIZE_MIN_SIZE, Math.round(width));
    const nextHeight = Math.max(RESIZE_MIN_SIZE, Math.round(height));
    try {
      this.app.renderer.resize?.(nextWidth, nextHeight);
    } catch {
      /* 渲染面 resize 失败静默（旧画布分辨率继续生效） */
    }
    this.stageWidth = nextWidth;
    this.stageHeight = nextHeight;
    if (this.fitMode) {
      this.baseScale = this.computeFitScale() * this.scaleMultiplier;
      this.applyPlacement();
    }
    if (this.staticFrame) {
      this.renderStaticFrame(); // reduce-motion 无循环：尺寸变化后补一帧静止画面（resize 清空画布）
    }
  }

  /** 自动适配基础缩放：模型自然尺寸等比缩进舞台（任一维先到边界即停）。 */
  private computeFitScale(): number {
    const stageWidth = this.stageWidth > 0 ? this.stageWidth : CANVAS_WIDTH;
    const stageHeight = this.stageHeight > 0 ? this.stageHeight : CANVAS_HEIGHT;
    const modelWidth = this.modelNaturalWidth;
    const modelHeight = this.modelNaturalHeight;
    if (!(modelWidth > 0) || !(modelHeight > 0)) {
      return 1;
    }
    return Math.min(stageWidth / modelWidth, stageHeight / modelHeight);
  }

  /**
   * 落位：缩放 = 基础缩放 × 用户倍率；适配模式居中（descriptor x/y 为偏移），
   * 再叠加用户平移。平移越界钳制——至少保留约 30% 舞台范围可见，防拖丢。
   */
  private applyPlacement(): void {
    const model = this.model;
    if (!model) {
      return;
    }
    const scale = this.baseScale * this.zoom;
    this.clampPan(scale);
    const offsetX = this.canvasOffsetX + this.panX;
    const offsetY = this.canvasOffsetY + this.panY;
    model.scale.set(scale);
    if (this.fitMode && this.modelNaturalWidth > 0 && this.modelNaturalHeight > 0) {
      const width = this.modelNaturalWidth * scale;
      const height = this.modelNaturalHeight * scale;
      model.position.set(
        (this.stageWidth - width) / 2 + offsetX,
        (this.stageHeight - height) / 2 + offsetY,
      );
    } else {
      model.position.set(offsetX, offsetY);
    }
  }

  /** 平移钳制：模型中心最多偏到「模型半宽 + 30% 舞台」处，保证部分可见。 */
  private clampPan(scale: number): void {
    const width = this.modelNaturalWidth * scale;
    const height = this.modelNaturalHeight * scale;
    const maxX = width > 0 ? width / 2 + this.stageWidth * 0.3 : this.stageWidth * 0.5;
    const maxY = height > 0 ? height / 2 + this.stageHeight * 0.3 : this.stageHeight * 0.5;
    this.panX = Math.min(maxX, Math.max(-maxX, this.panX));
    this.panY = Math.min(maxY, Math.max(-maxY, this.panY));
  }

  /** 视线：descriptor.params.angle_x/angle_y ← 归一 (-1..1) × 30°（角度域通用映射） */
  lookAt(x: number, y: number): void {
    const params = this.descriptor?.params;
    if (!this.model || !params) {
      return;
    }
    this.markActive();
    try {
      if (params.angle_x) {
        this.coreModel()?.setParameterValueById?.(params.angle_x, clamp(x, -1, 1) * 30);
      }
      if (params.angle_y) {
        this.coreModel()?.setParameterValueById?.(params.angle_y, clamp(y, -1, 1) * 30);
      }
    } catch {
      /* 同 setMouth——静默 */
    }
  }

  /**
   * 点触：hit_areas 命中动作缝（点亮动作面——签名零改动）。
   * 命中区名 → 模型自带待机组动作重播（descriptor.states.idle 承载「模型自带 motion」
   * ——descriptor 无 hit-area→motion 映射键，以 idle 组承载）；
   * '' 中性哨兵 → idle 相邻动作位（点头/眨眼族中性动作——「未命中 = idle 相邻组
   * 中性动作」）。区名到缝的转达由 store 缘 companionTap(区名|'') 单点触发（零双触发）。
   */
  tap(hitArea: string): void {
    this.markActive();
    this.playIdleMotion(hitArea ? 0 : 1);
  }

  /**
   * 点触命中判定（——接口只增不改）：视口坐标 → 画布局部换算 →
   * 模型自带命中面（渲染库 hitTest，区名经 descriptor.hit_areas 白名单过滤——模型无关）
   * → 回落中心域切分（中央 ±70% 矩形内：上半 = hit_areas[0]、下半 = hit_areas[1]；
   * 域外/画布外 = '' 未命中）。返回命中区名（'' = 未命中）——零副作用（motion 触发
   * 由 store 缘转达），模型几何唯一持有者。
   */
  tapAt(x: number, y: number): string {
    const descriptor = this.descriptor;
    const canvas = this.canvas;
    const model = this.model;
    if (!descriptor || !canvas || !model) {
      return '';
    }
    const areas = Array.isArray(descriptor.hit_areas)
      ? descriptor.hit_areas.filter((a): a is string => typeof a === 'string' && !!a)
      : [];
    if (!areas.length) {
      return '';
    }
    const rect = canvas.getBoundingClientRect();
    if (!(rect.width > 0) || !(rect.height > 0)) {
      return '';
    }
    const px = x - rect.left;
    const py = y - rect.top;
    if (px < 0 || py < 0 || px > rect.width || py > rect.height) {
      return ''; // 画布外 = 未命中（中性动作）
    }
    // 模型自带命中面优先（渲染库 hitTest——局部坐标换算：position/scale 读取缺席按 1 兜底）
    const hitTest = (model as { hitTest?: (lx: number, ly: number) => string[] }).hitTest;
    if (typeof hitTest === 'function') {
      try {
        const sx = typeof model.scale.x === 'number' && model.scale.x !== 0 ? model.scale.x : 1;
        const sy = typeof model.scale.y === 'number' && model.scale.y !== 0 ? model.scale.y : 1;
        const lx = (px - (model.position.x ?? 0)) / sx;
        const ly = (py - (model.position.y ?? 0)) / sy;
        const names = hitTest.call(model, lx, ly);
        const named = Array.isArray(names)
          ? names.find((n) => typeof n === 'string' && areas.includes(n))
          : undefined;
        if (named) {
          return named;
        }
      } catch {
        /* 模型命中面异常 → 回落中心域切分（静默） */
      }
    }
    const inCenterX = Math.abs(px - rect.width / 2) <= rect.width * 0.35;
    const inCenterY = Math.abs(py - rect.height / 2) <= rect.height * 0.35;
    if (!inCenterX || !inCenterY) {
      return '';
    }
    return py < rect.height / 2 ? areas[0] : (areas[1] ?? areas[0]);
  }

  /** idle 组动作播放（indexOffset = 相邻动作位偏移；组缺席/渲染库越界静默） */
  private playIdleMotion(indexOffset: number): void {
    const idle = this.descriptor?.states?.idle;
    if (!this.model || !idle || typeof idle.group !== 'string' || !idle.group) {
      return;
    }
    void this.model.motion(idle.group, (idle.index ?? 0) + indexOffset).catch(() => false);
  }

  // ── 内部：渲染循环（自适应两档 + 三重暂停门）────────────────────────────

  private startLoop(): void {
    if (this.rafId || this.disposed) {
      return;
    }
    this.lastFrameAt = 0;
    const tick = (now: number): void => {
      if (this.disposed) {
        return;
      }
      this.rafId = this.clock.requestFrame(tick);
      // 暂停门三重（优先于档位——暂停零帧）：页隐（visibilitychange 语义）→ 跳帧；
      // canvas 已从 DOM 摘除（离开对话页，实例保活）→ 跳帧；再按当前档位节流。
      const tier = this.currentTier(now);
      if (tier !== 'active' && tier !== 'idle') {
        this.resetDropWindow();
        return;
      }
      const interval = 1000 / this.tierFps(tier);
      if (now - this.lastFrameAt < interval - FRAME_EPSILON_MS) {
        return;
      }
      this.lastFrameAt = now;
      this.sampleDroppedFrame(now, interval);
      this.renderFrame(now);
    };
    this.rafId = this.clock.requestFrame(tick);
  }

  /** 档位判定（矩阵：stopped/static > 页隐 > 离页 > 活动/保持 > 地板） */
  private currentTier(now: number): CompanionFrameTier {
    if (this.disposed || !this.model) {
      return 'stopped';
    }
    if (this.staticFrame) {
      return 'static';
    }
    if (!this.rafId) {
      return 'stopped';
    }
    if (this.pageHidden || (typeof document !== 'undefined' && document.hidden)) {
      return 'paused';
    }
    if (this.canvas && !this.canvas.isConnected) {
      return 'paused';
    }
    if (this.state === 'speaking' || this.state === 'thinking') {
      return 'active';
    }
    if (this.lastActivityAt !== null && now - this.lastActivityAt < this.options.holdMs) {
      return 'active';
    }
    return 'idle';
  }

  private tierFps(tier: 'active' | 'idle'): number {
    const { floorFps, activeFps } = this.options;
    if (this.lowQuality) {
      return tier === 'active' ? Math.min(activeFps, LOW_ACTIVE_FPS) : Math.min(floorFps, LOW_FLOOR_FPS);
    }
    return tier === 'active' ? activeFps : floorFps;
  }

  private markActive(): void {
    this.lastActivityAt = this.clock.now();
  }

  // ── 内部： ④ auto 掉帧统计（settle 后启用；单向降档一次）────────────

  private resetDropWindow(): void {
    this.dropPrevAt = 0;
    this.dropWindowStart = 0;
    this.dropFrames = 0;
    this.dropDropped = 0;
  }

  private sampleDroppedFrame(now: number, interval: number): void {
    if (this.options.quality !== 'auto' || this.lowQuality || !this.settled) {
      return;
    }
    if (!this.dropPrevAt) {
      this.dropPrevAt = now;
      this.dropWindowStart = now;
      return;
    }
    const gap = now - this.dropPrevAt;
    this.dropPrevAt = now;
    this.dropFrames += 1;
    if (gap >= interval * DROP_GAP_FACTOR) {
      this.dropDropped += 1;
    }
    if (now - this.dropWindowStart < DROP_WINDOW_MS || this.dropFrames < DROP_WINDOW_MIN_FRAMES) {
      return;
    }
    const bad = this.dropDropped / this.dropFrames >= DROP_RATIO_THRESHOLD;
    this.dropBadStreak = bad ? this.dropBadStreak + 1 : 0;
    this.dropWindowStart = now;
    this.dropFrames = 0;
    this.dropDropped = 0;
    if (this.dropBadStreak >= DROP_BAD_WINDOWS) {
      this.downgradeQuality();
    }
  }

  /** 运行时降档（单向锁存）：分辨率 1x + 帧率双档下调；抗锯齿为上下文创建期属性，运行时不可改 */
  private downgradeQuality(): void {
    if (this.lowQuality) {
      return;
    }
    this.lowQuality = true;
    this.qualityReason = 'dropped_frames';
    const renderer = this.app?.renderer;
    if (!renderer) {
      return;
    }
    try {
      if (typeof renderer.resolution === 'number' && renderer.resolution !== 1) {
        renderer.resolution = 1;
        const w = renderer.screen?.width ?? CANVAS_WIDTH;
        const h = renderer.screen?.height ?? CANVAS_HEIGHT;
        renderer.resize?.(w, h);
      }
    } catch {
      /* 降档写入失败静默（帧率面已生效） */
    }
  }

  private safeProbeLowPerformance(): boolean {
    try {
      return this.probeLowPerformance() === true;
    } catch {
      return false;
    }
  }

  // ── 内部： ③ settle 窗口 ───────────────────────────────────────────

  private clearSettleTimer(): void {
    if (this.settleTimer !== null) {
      this.clock.clearTimer(this.settleTimer);
      this.settleTimer = null;
    }
  }

  /** 装载（含重载）即重置窗口：窗口内几何不锁定，到点刷新一次 */
  private scheduleSettle(): void {
    this.clearSettleTimer();
    this.settled = false;
    this.geometry = null;
    this.resetDropWindow();
    this.dropBadStreak = 0;
    this.settleTimer = this.clock.setTimer(() => {
      this.settleTimer = null;
      this.settle();
    }, this.options.settleMs);
  }

  private settle(): void {
    if (this.disposed || this.settled) {
      return;
    }
    this.settled = true;
    const canvas = this.canvas;
    if (!canvas) {
      return;
    }
    let rect: { width: number; height: number };
    try {
      rect = canvas.getBoundingClientRect();
    } catch {
      return;
    }
    if (!(rect.width > 0) || !(rect.height > 0)) {
      return; // 未布局（离页/收起）：不锁定，后续拖拽 resize 照常生效
    }
    this.geometry = { width: Math.round(rect.width), height: Math.round(rect.height) };
    this.geometryRefreshes += 1;
    // 只重测记录、不驱动 resize：全屏态（is-fullscreen）CSS 尺寸 ≠ 挂件尺寸，此处改渲染分辨率
    // 会缩小模型且回 dock 不会补 companionResize（双重缩小）——拖拽仍是唯一 resize 驱动
  }

  // ── 内部：VTS 能力加载 / 动作完成 ──────────────────────────────────

  private async initializeCapabilities(): Promise<void> {
    const capabilities = this.getCapabilities();
    const expressions = capabilities.filter(
      (item) => item.kind === 'expression_toggle' && item.supported !== false && item.file,
    );
    if (!expressions.length) return;
    this.expressionComposer = new ExpressionComposer(
      [],
      expressions.filter((item) => item.default_active).map((item) => item.id),
    );
    const defaults = expressions.filter((item) => item.default_active);
    await Promise.all(defaults.map(async (capability) => {
      if (await this.loadExpression(capability)) this.expressionComposer?.toggle(capability.id, true);
    }));
    this.lastExpressionFrameAt = 0;
    this.ensureFrameHook();
  }

  private expressionFileUrl(file: string): string {
    const base = this.descriptor?.model_url ?? '';
    const normalizedBase = base.endsWith('/') ? base : `${base}/`;
    // capability.file 相对形象根；生成入口在 runtime/，不能沿用其 entryDir。
    return joinUrl(currentApiBase(), `${normalizedBase.replace(/^\/+/, '')}${file}`);
  }

  private async loadExpression(capability: AvatarCapability): Promise<boolean> {
    if (this.expressionDefinitions.has(capability.id)) return true;
    const loading = this.expressionLoading.get(capability.id);
    if (loading) return loading;
    const task = (async (): Promise<boolean> => {
      try {
        const response = await fetch(this.expressionFileUrl(capability.file!));
        if (!response.ok) return false;
        const doc = await response.json() as {
          Parameters?: Array<{ Id?: unknown; Value?: unknown; Blend?: unknown }>;
        };
        const parameters = Array.isArray(doc.Parameters) ? doc.Parameters : [];
        const definition: ExpressionDefinition = {
          id: capability.id,
          supported: true,
          parameters: parameters.flatMap((item) => {
            if (typeof item.Id !== 'string' || typeof item.Value !== 'number') return [];
            return [{
              id: item.Id,
              value: item.Value,
              blend: typeof item.Blend === 'string' ? item.Blend : 'Add',
            }];
          }),
        };
        // VTS 兼容：exp3 的 Add / Multiply / Overwrite 均可合成（其余 Blend 拒绝）
        if (definition.parameters.some((item) => !['Add', 'Multiply', 'Overwrite'].includes(item.blend))) {
          return false;
        }
        this.expressionDefinitions.set(capability.id, definition);
        this.expressionComposer?.register(definition);
        return true;
      } catch {
        return false;
      } finally {
        this.expressionLoading.delete(capability.id);
      }
    })();
    this.expressionLoading.set(capability.id, task);
    return task;
  }

  private installMotionHook(): void {
    const manager = this.model?.internalModel?.motionManager;
    if (!manager || typeof manager.on !== 'function') return;
    if (this.motionHookOwner === manager && this.motionStartHandler && this.motionFinishHandler) return;
    const onStart = (group: unknown, index: unknown): void => {
      const pending = this.pendingAction;
      if (
        pending && group === pending.group && index === pending.index
        && pending.generation === this.actionGeneration
      ) {
        this.pendingAction = null;
        this.activeActionGeneration = pending.generation;
      }
    };
    const onFinish = (): void => {
      if (!this.activeActionGeneration) return;
      const generation = this.activeActionGeneration;
      this.activeActionGeneration = 0;
      if (generation === this.actionGeneration) this.restoreStateMotion();
    };
    try {
      manager.on('motionStart', onStart);
      manager.on('motionFinish', onFinish);
      this.motionHookOwner = manager;
      this.motionStartHandler = onStart;
      this.motionFinishHandler = onFinish;
    } catch {
      this.motionHookOwner = null;
    }
  }

  private motionStartHandler: ((...args: unknown[]) => void) | null = null;
  private motionFinishHandler: ((...args: unknown[]) => void) | null = null;

  private removeMotionHook(): void {
    const manager = this.motionHookOwner;
    try {
      if (this.motionStartHandler) manager?.off?.('motionStart', this.motionStartHandler);
      if (this.motionFinishHandler) manager?.off?.('motionFinish', this.motionFinishHandler);
    } catch {
      /* 解绑失败静默 */
    }
    this.motionHookOwner = null;
    this.motionStartHandler = null;
    this.motionFinishHandler = null;
  }

  private restoreStateMotion(): void {
    const motion = this.descriptor?.states?.[this.state];
    if (!this.model || !motion?.group) return;
    void this.model.motion(motion.group, motion.index ?? 0).catch(() => false);
  }

  // ── 内部： ② 口型互斥 ─────────────────────────────────────────────

  private installMouthHook(): void {
    this.removeMouthHook();
    this.mouthValue = null;
    this.ensureFrameHook();
  }

  /** 帧前钩子按需安装：口型参数或隐藏部件任一在场即注册（幂等）。 */
  private ensureFrameHook(): void {
    this.ensurePhysicsHook();
    if (this.mouthHookOwner) {
      return;
    }
    const internal = this.model?.internalModel;
    if (
      !internal
      || (!this.mouthParams && this.hiddenParts.size === 0 && !this.expressionComposer)
      || typeof internal.on !== 'function'
    ) {
      return;
    }
    try {
      internal.on('beforeModelUpdate', this.onBeforeModelUpdate);
      this.mouthHookOwner = internal;
    } catch {
      /* 事件面缺席：口型即时写入照常（不做帧前重写） */
    }
  }

  /**
   * 物理求值前合成表情（幂等）：LeanInput / Clothes1 / Clothes5 等只作为
   * 物理输入的参数必须在 physics.evaluate 之前写入，否则只会影响本帧绘制，
   * 无法驱动物理。beforeModelUpdate 阶段复用同一帧基线，不会重复叠加。
   */
  private ensurePhysicsHook(): void {
    const physics = this.model?.internalModel?.physics;
    if (!physics || typeof physics.evaluate !== 'function') {
      return;
    }
    if (this.physicsHookOwner === physics) {
      return;
    }
    this.removePhysicsHook();
    const original = physics.evaluate;
    physics.evaluate = (model: CoreParamWriter, dt: number): unknown => {
      this.expressionComposer?.apply(this.coreModel() ?? model, this.mouthParams);
      return original.call(physics, model, dt);
    };
    this.physicsHookOwner = physics;
    this.physicsHookOriginal = original;
  }

  private removePhysicsHook(): void {
    if (this.physicsHookOwner && this.physicsHookOriginal) {
      this.physicsHookOwner.evaluate = this.physicsHookOriginal;
    }
    this.physicsHookOwner = null;
    this.physicsHookOriginal = null;
  }

  /** core parts 结构面（CubismModel 内部；缺席/替身环境 = null）。 */
  private coreParts(): { count?: number; ids?: unknown; opacities?: unknown } | null {
    const internal = this.model?.internalModel as unknown as {
      coreModel?: {
        _model?: { parts?: { count?: number; ids?: unknown; opacities?: unknown } };
      };
    } | undefined;
    return internal?.coreModel?._model?.parts ?? null;
  }

  private rebuildPartIndex(): void {
    this.partIndexById.clear();
    const parts = this.coreParts();
    if (!parts || typeof parts.count !== 'number') {
      return;
    }
    const collection = parts.ids as { at?: (index: number) => unknown } | unknown[] | undefined;
    for (let index = 0; index < parts.count; index += 1) {
      const raw =
        collection && typeof (collection as { at?: unknown }).at === 'function'
          ? (collection as { at: (i: number) => unknown }).at(index)
          : (collection as unknown[] | undefined)?.[index];
      const handle = raw as { getString?: () => { s?: string } } | undefined;
      const id =
        typeof raw === 'string' ? raw : (handle?.getString?.().s ?? '');
      if (id) {
        this.partIndexById.set(id, index);
      }
    }
  }

  private resetPartOpacities(): void {
    const opacities = this.coreParts()?.opacities as Record<number, number> | undefined;
    if (!opacities) {
      return;
    }
    for (const index of this.partIndexById.values()) {
      opacities[index] = 1;
    }
  }

  private applyHiddenPartOpacities(): void {
    if (!this.hiddenParts.size || !this.partIndexById.size) {
      return;
    }
    const opacities = this.coreParts()?.opacities as Record<number, number> | undefined;
    if (!opacities) {
      return;
    }
    for (const id of this.hiddenParts) {
      const index = this.partIndexById.get(id);
      if (index !== undefined) {
        opacities[index] = 0;
      }
    }
  }

  /** descriptor.hidden_drawables：按形象配置 ArtMesh 屏蔽集，缺省/畸形值 = 空集。 */
  private configureHiddenDrawables(): void {
    const configured: unknown = this.descriptor?.hidden_drawables;
    this.hiddenDrawables = new Set(
      Array.isArray(configured)
        ? configured.filter((id): id is string => typeof id === 'string' && !!id)
        : [],
    );
    this.drawableIndexById.clear();
  }

  /** Live2DModel.update 只累计时间；在实际渲染内的 Cubism 求值后、draw 前钉住屏蔽值。 */
  private installHiddenDrawableHook(): void {
    const internal = this.model?.internalModel;
    if (
      !internal ||
      !this.hiddenDrawables.size ||
      this.hiddenDrawableHookOwner === internal ||
      typeof internal.update !== 'function'
    ) {
      return;
    }
    const originalUpdate = internal.update;
    internal.update = (dt: number, now: number): void => {
      originalUpdate.call(internal, dt, now);
      this.applyHiddenDrawableOpacities();
    };
    this.hiddenDrawableHookOwner = internal;
  }

  /** core drawables 结构面（模型求值后写透明度；缺席/替身环境 = null）。 */
  private coreDrawables(): { count?: number; ids?: unknown; opacities?: unknown } | null {
    const internal = this.model?.internalModel as unknown as {
      coreModel?: {
        _model?: { drawables?: { count?: number; ids?: unknown; opacities?: unknown } };
      };
    } | undefined;
    return internal?.coreModel?._model?.drawables ?? null;
  }

  private rebuildDrawableIndex(): void {
    this.drawableIndexById.clear();
    const drawables = this.coreDrawables();
    if (!drawables || typeof drawables.count !== 'number') {
      return;
    }
    const collection = drawables.ids as { at?: (index: number) => unknown } | unknown[] | undefined;
    for (let index = 0; index < drawables.count; index += 1) {
      const raw =
        collection && typeof (collection as { at?: unknown }).at === 'function'
          ? (collection as { at: (i: number) => unknown }).at(index)
          : (collection as unknown[] | undefined)?.[index];
      const handle = raw as { getString?: () => { s?: string } } | undefined;
      const id =
        typeof raw === 'string' ? raw : (handle?.getString?.().s ?? '');
      if (id) {
        this.drawableIndexById.set(id, index);
      }
    }
  }

  /** 必须在 coreModel.update 后调用：模型每帧重算网格透明度，此处按配置重新钉住 0。 */
  private applyHiddenDrawableOpacities(): void {
    if (!this.hiddenDrawables.size) {
      return;
    }
    if (!this.drawableIndexById.size) {
      this.rebuildDrawableIndex();
    }
    const opacities = this.coreDrawables()?.opacities as Record<number, number> | undefined;
    if (!opacities) {
      return;
    }
    for (const id of this.hiddenDrawables) {
      const index = this.drawableIndexById.get(id);
      if (index !== undefined) {
        opacities[index] = 0;
      }
    }
  }

  private removeMouthHook(): void {
    const owner = this.mouthHookOwner;
    this.mouthHookOwner = null;
    try {
      owner?.off?.('beforeModelUpdate', this.onBeforeModelUpdate);
    } catch {
      /* 解绑失败静默 */
    }
  }

  /** 帧前口型优先：表情/动作写完、模型求值前重写最后一次 setMouth 值 */
  private applyMouthPriority(): void {
    const param = this.descriptor?.params?.mouth_open;
    if (this.mouthValue === null || !param || !this.mouthParams) {
      return;
    }
    try {
      this.coreModel()?.setParameterValueById?.(param, this.mouthValue);
    } catch {
      /* 静默 */
    }
  }

  /** 已装载表情剔除 mouth_params 参数（结构面缺席即 no-op；幂等） */
  private stripMouthFromExpressions(): void {
    const mouth = this.mouthParams;
    const manager = this.model?.internalModel?.motionManager?.expressionManager;
    if (!mouth || !manager) {
      return;
    }
    const motions = [...(Array.isArray(manager.expressions) ? manager.expressions : []), manager.currentExpression];
    for (const motion of motions) {
      const params = motion?._parameters;
      if (!Array.isArray(params)) {
        continue;
      }
      for (let i = params.length - 1; i >= 0; i -= 1) {
        const id = params[i]?.parameterId;
        if (typeof id === 'string' && mouth.has(id)) {
          params.splice(i, 1);
        }
      }
    }
  }

  private renderFrame(now: number): void {
    const delta = this.lastModelAt ? Math.min(now - this.lastModelAt, 100) : FRAME_MIN_INTERVAL_MS;
    this.lastFrameDeltaMs = delta;
    this.lastModelAt = now;
    try {
      this.model?.update(delta); // dt 单位 = 毫秒（展示层 0.5 契约）
      this.applyHiddenDrawableOpacities();
      const app = this.app;
      if (app) {
        app.renderer.render(app.stage);
      }
    } catch {
      /* 单帧失败静默——下一帧自愈；渲染面永不报错横幅 */
    }
  }

  /** 静止中性帧（reduce-motion）：单帧渲染后循环不启动；表情瞬时到目标权重。 */
  private renderStaticFrame(): void {
    try {
      this.expressionComposer?.advance(Number.POSITIVE_INFINITY);
      this.expressionComposer?.apply(this.coreModel(), this.mouthParams);
      this.applyMouthPriority();
      this.applyHiddenDrawableOpacities();
      const app = this.app;
      if (app) {
        app.renderer.render(app.stage);
      }
    } catch {
      /* 静止帧渲染失败静默 */
    }
  }

  private coreModel(): CoreParamWriter | null {
    const internal = this.model?.internalModel as unknown as { coreModel?: CoreParamWriter } | undefined;
    return internal?.coreModel ?? null;
  }

  /** 低性能盲检（④ auto 档）：WebGL 渲染器串命中软件渲染族 → true；探测不可用 = false */
  static detectSoftwareRenderer(): boolean {
    try {
      const probe = document.createElement('canvas');
      const gl = (probe.getContext('webgl2') ?? probe.getContext('webgl')) as WebGLRenderingContext | null;
      if (!gl) {
        return false;
      }
      const ext = gl.getExtension('WEBGL_debug_renderer_info');
      const name = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
      return typeof name === 'string' && SOFTWARE_RENDERER_RE.test(name);
    } catch {
      return false;
    }
  }

  // ── 内部：环境探针（降级三支判据）────────────────────────────────────────

  /** WebGL 可用性盲检（jsdom / 无 GPU 环境 → true = 失败 → load 抛错降级） */
  static detectWebGLFailure(): boolean {
    try {
      const probe = document.createElement('canvas');
      const gl = probe.getContext('webgl2') ?? probe.getContext('webgl');
      return !gl;
    } catch {
      return true;
    }
  }

  /** prefers-reduced-motion（JS 面承载——CSS media 不停 rAF 循环） */
  static prefersReduceMotion(): boolean {
    try {
      return (
        typeof window.matchMedia === 'function' &&
        window.matchMedia('(prefers-reduced-motion: reduce)').matches
      );
    } catch {
      return false;
    }
  }

  /**
   * Cubism Core 就绪保证（幂等）：探 window.Live2DCubismCore，缺席则按需注入
   * script，加载随桌面客户端静态产物打包的运行库
   * （frontend/public/live2d → dist/live2d；由 fetch_live2d_assets.py 在构建前
   * 下载，后端不托管该文件）。失败/超时 → 抛错（store 捕获落 unavailable），并
   * 清掉本次失败结果以便下次切换形象重新尝试。出厂关闭路径不会走到这里
   * （store 短路，index.html 零改动零注入）。
   */
  private static corePromise: Promise<void> | null = null;
  private static coreSource = '';

  /** 运行库 URL：按 vite base 相对当前文档解析本机包内静态文件。 */
  private static bundledCoreUrl(): string {
    const base = import.meta.env.BASE_URL || './';
    const anchor = typeof location !== 'undefined' ? location.href : 'http://localhost/';
    return new URL(
      `${base.endsWith('/') ? base : `${base}/`}live2d/live2dcubismcore.min.js`,
      anchor,
    ).toString();
  }

  private static ensureCubismCore(): Promise<void> {
    const host = window as unknown as { Live2DCubismCore?: unknown };
    if (host.Live2DCubismCore) {
      return Promise.resolve();
    }
    const source = CompanionRuntime.bundledCoreUrl();
    if (CompanionRuntime.corePromise && CompanionRuntime.coreSource === source) {
      return CompanionRuntime.corePromise;
    }
    CompanionRuntime.coreSource = source;
    const script = document.createElement('script');
    script.src = source;
    script.async = true;
    const pending = new Promise<void>((resolve, reject) => {
      const timer = setTimeout(() => {
        script.remove();
        reject(new Error('companion_core_timeout: Cubism Core 装载超时（运行库未随客户端打包？见 scripts/fetch_live2d_assets.py）'));
      }, CORE_SCRIPT_TIMEOUT_MS);
      script.onload = () => {
        clearTimeout(timer);
        if (!host.Live2DCubismCore) {
          script.remove();
          reject(new Error('companion_core_missing: Cubism Core 脚本无效（运行库未随客户端打包？见 scripts/fetch_live2d_assets.py）'));
          return;
        }
        resolve();
      };
      script.onerror = () => {
        clearTimeout(timer);
        script.remove();
        reject(new Error('companion_core_missing: Cubism Core 脚本加载失败（运行库未随客户端打包？见 scripts/fetch_live2d_assets.py）'));
      };
      document.head.appendChild(script);
    });
    let guarded: Promise<void>;
    guarded = pending.catch((error: unknown) => {
      if (CompanionRuntime.corePromise === guarded) {
        CompanionRuntime.corePromise = null;
        CompanionRuntime.coreSource = '';
      }
      throw error;
    });
    CompanionRuntime.corePromise = guarded;
    return guarded;
  }
}
