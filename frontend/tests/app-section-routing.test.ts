import { createApp, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const routeState = vi.hoisted(() => ({
  name: 'chat',
  query: {} as Record<string, string>,
  pushes: [] as string[],
}))

vi.mock('vue-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('vue-router')>()
  return {
    ...actual,
    RouterLink: {
      props: ['to'],
      template: '<a :data-to="to"><slot /></a>',
    },
    RouterView: { template: '<div data-testid="router-view" />' },
    useRoute: () => routeState,
    useRouter: () => ({
      push: (path: string) => {
        routeState.pushes.push(path)
        return Promise.resolve()
      },
    }),
  }
})

vi.mock('../src/stores/app-error', async () => {
  const { ref } = await import('vue')
  return { appError: ref(''), clearAppError: vi.fn() }
})
vi.mock('../src/stores/brand', async () => {
  const { ref } = await import('vue')
  return {
    brand: ref({ ai_name: '小助手', user_name: '用户', app_title: '小助手' }),
    avatars: ref({ ai: null, user: null }),
    loadBrand: vi.fn(async () => {}),
  }
})
vi.mock('../src/stores/companion', () => ({
  disposeCompanion: vi.fn(),
  initCompanion: vi.fn(),
}))
vi.mock('../src/stores/defaultAvatar', () => ({
  disposeDefaultAvatar: vi.fn(),
  ensureDefaultAvatar: vi.fn(),
}))
vi.mock('../src/stores/connection', async () => {
  const { ref } = await import('vue')
  return {
    connectionEpoch: ref(0),
    connectionState: ref('connected'),
    probeConnection: vi.fn(async () => {}),
  }
})
vi.mock('../src/stores/connectionEpoch', async () => {
  const { ref } = await import('vue')
  return {
    connectionEpoch: ref(0),
    currentConnectionEpoch: () => 0,
    isConnectionEpochCurrent: () => true,
  }
})
vi.mock('../src/stores/messageSearch', async () => {
  const { ref } = await import('vue')
  return {
    openMessageSearch: vi.fn(),
    refreshTimelineTotal: vi.fn(async () => {}),
    timelineTotal: ref(3),
    setTimelineTotal: vi.fn(),
  }
})
vi.mock('../src/stores/refineStatus', () => ({ resetRefineStatus: vi.fn() }))
vi.mock('../src/stores/updater', () => ({
  disposeUpdater: vi.fn(),
  initUpdater: vi.fn(),
}))
vi.mock('../src/stores/versionGate', async () => {
  const { ref } = await import('vue')
  return {
    checkVersionCompatibility: vi.fn(async () => {}),
    clientVersion: ref('0.10.0'),
    minimumPcVersion: ref(''),
    resetVersionGate: vi.fn(),
    versionBlocked: ref(false),
  }
})
vi.mock('../src/composables/useAuthenticatedAssets', () => ({ clearAssetCache: vi.fn() }))

vi.mock('../src/components/AppTopbar.vue', () => ({ default: { template: '<div />' } }))
vi.mock('../src/components/CaptureBadge.vue', () => ({ default: { template: '<div />' } }))
vi.mock('../src/components/CompanionDock.vue', () => ({ default: { template: '<div />' } }))
vi.mock('../src/components/DesktopTitlebar.vue', () => ({ default: { template: '<div />' } }))
vi.mock('../src/components/ErrorBanner.vue', () => ({
  default: { props: ['message'], template: '<div>{{ message }}</div>' },
}))
vi.mock('../src/components/MessageSearchPanel.vue', () => ({ default: { template: '<div />' } }))
vi.mock('../src/components/UpdateBanner.vue', () => ({ default: { template: '<div />' } }))

import App from '../src/App.vue'

const apps: Array<ReturnType<typeof createApp>> = []

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
  await nextTick()
}

function mountApp(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(App)
  app.mount(host)
  apps.push(app)
  return host
}

function navItem(host: HTMLElement, label: string): HTMLElement {
  const item = [...host.querySelectorAll<HTMLElement>('.nav-item')]
    .find((node) => node.querySelector('.nav-label')?.textContent === label)
  if (!item) throw new Error(`nav item ${label} not found`)
  return item
}

beforeEach(() => {
  routeState.name = 'chat'
  routeState.query = {}
  routeState.pushes = []
})

afterEach(() => {
  for (const app of apps.splice(0)) app.unmount()
  document.body.innerHTML = ''
})

describe('桌面端侧栏与路由高亮映射', () => {
  it('进入 /intentions 时侧栏高亮「安排」，点击各入口跳对应路径', async () => {
    routeState.name = 'intentions'
    const host = mountApp()
    await flush()

    const active = host.querySelector('.nav-item.active')
    expect(active?.querySelector('.nav-label')?.textContent).toBe('安排')
    expect(active?.getAttribute('aria-current')).toBe('page')

    navItem(host, '记忆').click()
    navItem(host, '安排').click()
    await flush()
    expect(routeState.pushes).toEqual(['/memory', '/intentions'])
    expect(host.querySelectorAll('.nav-item.active')).toHaveLength(1)
  })

  it('对话路由下侧栏仍高亮「对话」', async () => {
    routeState.name = 'chat'
    const host = mountApp()
    await flush()
    expect(host.querySelector('.nav-item.active .nav-label')?.textContent).toBe('对话')
  })

  it('「知识库」在侧栏有独立入口：点击跳 /knowledge，路由为 knowledge 时高亮', async () => {
    routeState.name = 'knowledge'
    const host = mountApp()
    await flush()

    const active = host.querySelector('.nav-item.active')
    expect(active?.querySelector('.nav-label')?.textContent).toBe('知识库')
    expect(active?.getAttribute('aria-current')).toBe('page')

    navItem(host, '知识库').click()
    await flush()
    expect(routeState.pushes).toEqual(['/knowledge'])
  })
})
