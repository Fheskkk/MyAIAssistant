/**
 * gallery/tip ——聊天里首次发图的「仅本轮」提示（每台设备一次）。
 *
 * 产品界线：聊天图片只属于那一轮对话，不自动进图库；图库是长期保存。
 * 这条提示只负责把差异讲清楚，不改变任何上传行为。
 */
import { Preferences } from '@capacitor/preferences'

const TIP_KEY = 'mobile.gallery.onlyThisTurnTipSeen'

export const ONLY_THIS_TURN_TIP =
  '图片只在当轮对话里给 TA 看，不会自动进图库。想长期保存，点图片下方的「存入图库」。'

/** 存储不可用（隐私模式/WebView 异常）时返回 false：宁可少提示，也不要每次发图都弹。 */
export async function shouldShowOnlyThisTurnTip(): Promise<boolean> {
  try {
    const result = await Preferences.get({ key: TIP_KEY })
    return !result.value
  } catch {
    return false
  }
}

export async function markOnlyThisTurnTipSeen(): Promise<void> {
  try {
    await Preferences.set({ key: TIP_KEY, value: '1' })
  } catch {
    /* 写入失败：下次可能还会提示一次，不影响功能 */
  }
}
