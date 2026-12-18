/** 桌面小部件桥：只发布当前月金额，不接触服务器令牌。 */
import { Capacitor, registerPlugin } from '@capacitor/core'

interface LedgerWidgetPlugin {
  publish(options: { month: string; expenseMinor: string; incomeMinor: string }): Promise<void>
  refresh(): Promise<void>
}

const LedgerWidget = registerPlugin<LedgerWidgetPlugin>('LedgerWidget')

export async function publishMonthToWidget(
  month: string, expenseMinor: number, incomeMinor: number,
): Promise<void> {
  if (!Capacitor.isNativePlatform()) return
  try {
    await LedgerWidget.publish({
      month,
      expenseMinor: String(expenseMinor),
      incomeMinor: String(incomeMinor),
    })
  } catch {
    /* 小部件插件不可用或发布失败时不影响账本 */
  }
}
