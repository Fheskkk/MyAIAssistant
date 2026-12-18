/** 安卓启动来源：账本 Alias / 桌面小部件与主对话共用同一 WebView 和连接设置。 */
import { Capacitor, registerPlugin } from '@capacitor/core'

export type LaunchRoute = 'chat' | 'accounting'

export interface LaunchIntent {
  route: LaunchRoute
  openRecord: boolean
}

interface LaunchRoutePlugin {
  getInitial(): Promise<{ route?: string; component?: string; openRecord?: boolean }>
  addListener(
    eventName: 'routeChange',
    listener: (event: { route?: string; component?: string; openRecord?: boolean }) => void,
  ): Promise<{ remove: () => Promise<void> | void }>
}

const LaunchRoute = registerPlugin<LaunchRoutePlugin>('LaunchRoute')

export function routeFromLaunchComponent(component: string | null | undefined): LaunchRoute {
  const value = String(component || '')
  return value === '.Accounting' || value.endsWith('.Accounting') ? 'accounting' : 'chat'
}

function normalizeRoute(route: unknown, component: unknown): LaunchRoute {
  if (route === 'accounting') return 'accounting'
  return routeFromLaunchComponent(typeof component === 'string' ? component : '')
}

function normalizeIntent(event: {
  route?: string; component?: string; openRecord?: boolean;
}): LaunchIntent {
  return {
    route: normalizeRoute(event?.route, event?.component),
    openRecord: event?.openRecord === true,
  }
}

export function launchRouteSupported(): boolean {
  return Capacitor.isNativePlatform() && Capacitor.getPlatform() === 'android'
}

export async function getInitialLaunchRoute(): Promise<LaunchIntent> {
  if (!launchRouteSupported()) return { route: 'chat', openRecord: false }
  try {
    const result = await LaunchRoute.getInitial()
    return normalizeIntent(result || {})
  } catch {
    return { route: 'chat', openRecord: false }
  }
}

/** 热启动/已在后台时，Alias 或小部件的 onNewIntent 会触发 routeChange。 */
export async function listenLaunchRoute(
  onChange: (intent: LaunchIntent) => void,
): Promise<() => Promise<void>> {
  if (!launchRouteSupported()) return async () => {}
  try {
    const handle = await LaunchRoute.addListener('routeChange', (event) => {
      onChange(normalizeIntent(event))
    })
    return async () => { await handle.remove() }
  } catch {
    return async () => {}
  }
}
