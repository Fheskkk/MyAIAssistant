/**
 * stores/theme ——主题解析与应用（纯端上）。
 *
 * 解析优先级：localStorage 合法值（'dawn'/'dusk'）
 * > prefers-color-scheme（dark → dusk / light → dawn）> 缺省 dawn。
 * 存储值非法/缺席按缺席处理，解析绝不写回纠正；applyTheme 才落持久化。
 *
 * 错误与边界（错误与边界 1/2）：
 * - matchMedia 缺席/调用抛错 → 静默缺省 dawn，零上抛；
 * - localStorage 读写抛错（隐私模式）→ 主题照常应用，持久化静默跳过。
 *
 * 动态取用纪律：localStorage / matchMedia 一律在函数调用时经裸标识符动态访问，
 * 禁止模块顶层捕获引用（测试套件逐例替换全局替身，顶层捕获会漏）。
 * 解析优先级与 index.html 防 FOUC 内联脚本逐字同口径（错误与边界：
 * 双实现同源防漂移——内联脚本无模块环境，两处以规格优先级为准各自覆盖）。
 *
 *  加法增量（既有面签名语义零触碰）：主题偏好三态
 * ThemePreference（'dawn' | 'dusk' | 'system'）+ 只读偏好面 themePreference +
 * setThemePreference（dawn/dusk → applyTheme 显式落偏好；system → 存储键移除 +
 * 按 prefers-color-scheme 解析落属性——解析失败/缺席静默缺省 dawn）+ 偏好面
 * 装配同步 syncThemePreference（stored 合法值 → 该值；缺席/非法 → 'system'——
 * 须先于 applyTheme 调用：applyTheme 会把解析值写入存储，其后 stored 已非缺席面）。
 * 顶栏 toggleTheme 翻转后偏好同步为该显式值（外观页回显随动）。
 */
import { readonly, ref } from 'vue'
import type { Ref } from 'vue'

/** 主题名（冻结二元） */
export type ThemeName = 'dawn' | 'dusk'

/** 主题偏好三态（晨桃 dawn / 夜桃 dusk / 跟随系统 system） */
export type ThemePreference = 'dawn' | 'dusk' | 'system'

/** localStorage 持久化键（冻结） */
export const STORAGE_KEY = 'assistant-theme'

/** 缺省主题（存储缺席 + 系统偏好缺席时的兜底） */
const DEFAULT_THEME: ThemeName = 'dawn'

/** 当前生效主题（applyTheme 同步——顶栏切换钮图标语义的响应式来源） */
export const theme = ref<ThemeName>(DEFAULT_THEME)

function isThemeName(value: unknown): value is ThemeName {
  return value === 'dawn' || value === 'dusk'
}

function isThemePreference(value: unknown): value is ThemePreference {
  return value === 'dawn' || value === 'dusk' || value === 'system'
}

/** 偏好面内嵌 ref（写入面仅 setThemePreference / toggleTheme 同步 / syncThemePreference） */
const themePreferenceInner = ref<ThemePreference>('system')

/** 只读偏好面（——外观页回显来源；顶栏翻转即随动） */
export const themePreference: Readonly<Ref<ThemePreference>> = readonly(themePreferenceInner)

/** 读取持久化主题；缺席/非法/读取抛错 → null（按缺席处理，绝不写回纠正） */
function storedTheme(): ThemeName | null {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    return isThemeName(raw) ? raw : null
  } catch {
    /* 读取抛错（隐私模式/存储缺席）→ 按缺席处理 */
    return null
  }
}

/** 读取持久化偏好；缺席/非法/读取抛错 → null（按缺席处理——首访口径） */
function storedPreference(): ThemePreference | null {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    return isThemePreference(raw) ? raw : null
  } catch {
    /* 读取抛错（隐私模式/存储缺席）→ 按缺席处理 */
    return null
  }
}

/** 系统偏好是否暗色；matchMedia 缺席/调用抛错 → null（静默缺省路径） */
function prefersDark(): boolean | null {
  try {
    if (typeof matchMedia !== 'function') return null
    return matchMedia('(prefers-color-scheme: dark)').matches
  } catch {
    return null
  }
}

/** 首访解析：存储合法值 > 系统偏好（dark→dusk / light→dawn）> 缺省 dawn */
export function resolveInitialTheme(): ThemeName {
  const stored = storedTheme()
  if (stored) return stored
  const dark = prefersDark()
  if (dark === null) return DEFAULT_THEME
  return dark ? 'dusk' : 'dawn'
}

/**
 * 偏好面装配同步（首访解析：stored 合法值 → 该值；缺席/非法 →
 * 'system'）。装配期调用（app.ts boot，先于 applyTheme——见文件头序注）；
 * 模块单例 ref 在多次装配/验收用例间重读权威面。读取抛错（隐私模式）→
 * 按缺席落 'system'，零上抛（既有错误边界口径）。
 */
export function syncThemePreference(): ThemePreference {
  const pref = storedPreference() ?? 'system'
  themePreferenceInner.value = pref
  return pref
}

/** 应用主题：documentElement[data-theme] 落属性 + localStorage 持久化（写抛错静默跳过） */
export function applyTheme(name: ThemeName): void {
  theme.value = name
  if (typeof document !== 'undefined') {
    document.documentElement.dataset.theme = name
  }
  try {
    localStorage.setItem(STORAGE_KEY, name)
  } catch {
    /* 隐私模式写抛错 → 持久化静默跳过，主题照常应用（错误与边界 2） */
  }
}

/**
 * 设置主题偏好（加法面）：
 * - dawn/dusk → applyTheme（既有面：写 data-theme + localStorage 显式偏好）；
 * - system    → 存储键移除 + 按 prefers-color-scheme 解析落 data-theme（dark→dusk /
 *   light→dawn）；解析失败/缺席静默缺省 dawn（既有错误边界口径，零上抛）。
 *   跟随系统不写存储（键保持缺席——「存储键被移除」锚；applyTheme 的
 *   持久化面在此不适用，属性/响应式面就地落定，口径与 applyTheme 同源）。
 * localStorage 移除抛错（隐私模式）→ 持久化面静默跳过，主题照常落定
 * （错误与边界 2 同口径）。
 */
export function setThemePreference(pref: ThemePreference): void {
  themePreferenceInner.value = pref
  if (pref === 'system') {
    try {
      localStorage.removeItem(STORAGE_KEY)
    } catch {
      /* 隐私模式移除抛错 → 持久化静默跳过（错误与边界 2 同口径） */
    }
    const dark = prefersDark()
    const resolved: ThemeName = dark === null ? DEFAULT_THEME : dark ? 'dusk' : 'dawn'
    theme.value = resolved
    if (typeof document !== 'undefined') {
      document.documentElement.dataset.theme = resolved
    }
    return
  }
  applyTheme(pref)
}

/** 翻转主题（dawn ↔ dusk）+ 应用 + 返回新值；当前态未落时先解析。
 *  翻转 = 显式写偏好——偏好面同步为新显式值（外观页回显随动，
 *   ；签名与既有语义不变）。 */
export function toggleTheme(): ThemeName {
  const attr =
    typeof document === 'undefined' ? null : document.documentElement.getAttribute('data-theme')
  const current: ThemeName = isThemeName(attr) ? attr : resolveInitialTheme()
  const next: ThemeName = current === 'dusk' ? 'dawn' : 'dusk'
  applyTheme(next)
  themePreferenceInner.value = next
  return next
}
