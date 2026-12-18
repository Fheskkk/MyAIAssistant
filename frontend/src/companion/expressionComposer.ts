/**
 * VTS 多表情参数合成器。
 *
 * 与 pixi-live2d-display 的单 currentExpression 管理器正交：这里保存多个已加载
 * 表情，在 beforeModelUpdate 阶段把结果直接写入 coreModel。淡出中的表情
 * 保留到权重归零，关闭/清除不会把其他开关一起复位。
 *
 * 合成语义对齐 VTube Studio（官方 Expressions 文档）：
 * - 同一 Live2D 参数被多个激活表情引用时，**最后激活的表情决定参数值**，
 *   而不是把各表情的值累加（累加会让互斥眼型/体型叠出错误形态）；
 * - 参数 ID 集合完全相同的表情（体型1/体型2/默认体型、互斥眼型等）视为
 *   同一组选项：开启其中一个会关闭同组其他项，避免 UI 同时显示多个有效开关；
 * - 关闭最后激活的表情后，参数回退到前一个仍激活的表情；
 * - 全部相关表情关闭后，参数回到动画/物理/默认基线值；
 * - 表情中显式写 0 的参数同样参与合成（互斥清零由此生效）；
 * - 支持 exp3 的 Add / Multiply / Overwrite 三种 Blend。
 *
 * 实现：每个参数维护一条按激活序排列的表情栈，基线取 core 当前参数值
 * （物理求值前 / 模型更新前时 = 动作/物理/姿态求值后的值），自栈底向栈顶按
 * 权重插值——淡入淡出因此天然平滑，且任意时刻只有栈顶表情主导参数。
 * core 缺少 get/set 读取面（测试替身）时回退为旧 Add 叠加行为。
 * 一帧内会在物理求值前和模型更新前各合成一次，基线按帧缓存，避免重复叠加。
 */

export type ExpressionBlend = 'Add' | 'Multiply' | 'Overwrite' | string;

export interface ExpressionParameter {
  id: string;
  value: number;
  blend: ExpressionBlend;
}

export interface ExpressionDefinition {
  id: string;
  parameters: ExpressionParameter[];
  supported: boolean;
}

interface ActiveExpression {
  definition: ExpressionDefinition;
  weight: number;
  target: 0 | 1;
  /** 激活序号（单调递增）：同参数时序号大者优先（VTS 后激活语义） */
  order: number;
}

export interface CoreParameterWriter {
  addParameterValueById?: (id: string, value: number, weight?: number) => void;
  setParameterValueById?: (id: string, value: number, weight?: number) => void;
  getParameterValueById?: (id: string) => number;
}

const FADE_MS = 220;
const SUPPORTED_BLENDS = new Set(['Add', 'Multiply', 'Overwrite']);

export class ExpressionComposer {
  private readonly definitions = new Map<string, ExpressionDefinition>();
  private readonly active = new Map<string, ActiveExpression>();
  private defaults: string[] = [];
  private activationCounter = 0;
  /** 单帧参数基线缓存：物理求值与模型更新前各合成一次时避免 Add/Multiply 叠加两次 */
  private readonly frameBaseline = new Map<string, number>();

  constructor(definitions: ExpressionDefinition[] = [], defaults: string[] = []) {
    for (const definition of definitions) {
      if (definition.supported) this.definitions.set(definition.id, definition);
    }
    this.defaults = [...defaults];
  }

  register(definition: ExpressionDefinition): void {
    if (definition.supported) this.definitions.set(definition.id, definition);
  }

  get activeIds(): string[] {
    return [...this.active.entries()]
      .filter(([, item]) => item.target === 1)
      .map(([id]) => id)
      .sort();
  }

  toggle(id: string, on?: boolean): boolean {
    const definition = this.definitions.get(id);
    if (!definition) return false;
    const shouldOpen = on ?? !this.active.get(id)?.target;
    if (shouldOpen) {
      const current = this.active.get(id);
      if (current?.target === 1) return true;
      // 同参数集合的表情是互斥选项（体型/眼型等开关）：先关掉同组其他项。
      this.closeSiblings(id, definition);
      // 只有从关闭/淡出中重新激活才刷新激活序。
      const order = ++this.activationCounter;
      this.active.set(id, { definition, weight: current?.weight ?? 0, target: 1, order });
    } else if (this.active.has(id)) {
      this.active.get(id)!.target = 0;
    }
    return true;
  }

  /** 参数 ID 集合完全相同的表情视为同一互斥组；不同组合的表情仍可叠加。 */
  private signature(definition: ExpressionDefinition): string {
    if (!definition.parameters.length) return '';
    return [...new Set(definition.parameters.map((item) => item.id))].sort().join('\u0000');
  }

  private closeSiblings(id: string, definition: ExpressionDefinition): void {
    const signature = this.signature(definition);
    if (!signature) return;
    for (const [otherId, item] of this.active) {
      if (otherId === id || item.target === 0) continue;
      if (this.signature(item.definition) === signature) item.target = 0;
    }
  }

  setMany(ids: string[]): void {
    const wanted = new Set(ids);
    for (const id of this.definitions.keys()) {
      if (wanted.has(id)) this.toggle(id, true);
      else if (this.active.has(id)) this.toggle(id, false);
    }
  }

  clear(): void {
    for (const id of [...this.active.keys()]) this.toggle(id, false);
  }

  restoreDefaults(): void {
    this.clear();
    for (const id of this.defaults) this.toggle(id, true);
  }

  /** 按经过毫秒推进淡入淡出；返回是否仍有可见/待移除表情。 */
  advance(deltaMs: number): boolean {
    const step = Math.max(0, Number.isFinite(deltaMs) ? deltaMs : 0) / FADE_MS;
    for (const [id, item] of this.active) {
      const next = item.weight + (item.target === 1 ? step : -step);
      item.weight = item.target === 1 ? Math.min(1, next) : Math.max(0, next);
      if (item.target === 0 && item.weight === 0) this.active.delete(id);
    }
    // 帧结束：下一帧的物理求值/模型更新重新读取动作基线，避免跨帧复用旧值。
    this.frameBaseline.clear();
    return this.active.size > 0;
  }

  /** 将当前权重的表情合成写入 coreModel；调用点必须在 Core update 前。 */
  apply(core: CoreParameterWriter | null, excludedParams?: Set<string> | null): void {
    if (!core) return;
    if (
      typeof core.getParameterValueById === 'function'
      && typeof core.setParameterValueById === 'function'
    ) {
      this.applyVtsStack(core, excludedParams);
      return;
    }
    this.applyLegacyAdd(core, excludedParams);
  }

  /** VTS 栈式合成：基线 = core 当前值；同参数后激活者优先，关闭逐层回退。 */
  private applyVtsStack(
    core: CoreParameterWriter,
    excludedParams?: Set<string> | null,
  ): void {
    const get = core.getParameterValueById!.bind(core);
    const set = core.setParameterValueById!.bind(core);
    // 参数 → 引用它的激活表情项（按激活序升序；weight=0 不参与）
    const byParam = new Map<string, Array<{ order: number; weight: number; parameter: ExpressionParameter }>>();
    for (const item of this.active.values()) {
      if (item.weight <= 0) continue;
      for (const parameter of item.definition.parameters) {
        if (excludedParams?.has(parameter.id)) continue;
        if (!Number.isFinite(parameter.value) || !SUPPORTED_BLENDS.has(parameter.blend)) continue;
        const list = byParam.get(parameter.id) ?? [];
        list.push({ order: item.order, weight: item.weight, parameter });
        byParam.set(parameter.id, list);
      }
    }
    for (const [id, entries] of byParam) {
      entries.sort((a, b) => a.order - b.order);
      let base: number;
      if (this.frameBaseline.has(id)) {
        base = this.frameBaseline.get(id)!;
      } else {
        base = 0;
        try {
          const raw = get(id);
          if (Number.isFinite(raw)) base = raw;
        } catch {
          /* 参数读取失败按 0 基线（参数不存在时 set 同样静默） */
        }
        this.frameBaseline.set(id, base);
      }
      let result = base;
      for (const entry of entries) {
        const value = entry.parameter.value;
        const target = entry.parameter.blend === 'Multiply'
          ? base * value
          : entry.parameter.blend === 'Overwrite'
            ? value
            : base + value;
        result += (target - result) * entry.weight;
      }
      try {
        set(id, result);
      } catch {
        /* 单参数写入失败不拖垮整帧 */
      }
    }
  }

  /** 旧 Add 叠加回退（core 无参数读取面的替身环境）。 */
  private applyLegacyAdd(
    core: CoreParameterWriter,
    excludedParams?: Set<string> | null,
  ): void {
    if (typeof core.addParameterValueById !== 'function') return;
    for (const item of this.active.values()) {
      if (item.weight <= 0) continue;
      for (const parameter of item.definition.parameters) {
        if (parameter.blend !== 'Add' || excludedParams?.has(parameter.id)) continue;
        if (!Number.isFinite(parameter.value)) continue;
        core.addParameterValueById(parameter.id, parameter.value * item.weight);
      }
    }
  }

  dispose(): void {
    this.active.clear();
    this.definitions.clear();
    this.defaults = [];
    this.activationCounter = 0;
  }
}
