/**
 * UI5 安卓截图与量测（headless Chrome + CDP）。
 *
 * 覆盖：360 / 320 宽度下的四页签、账本二级底栏、记忆页、设置冷启动首页、
 * 消息操作行（含发送失败按钮）与左右滑切换。
 * 前置：fake server 8899、mobile/dist 静态服务 4174、Chrome 9222。
 */
import fs from 'node:fs'
import http from 'node:http'
import WebSocket from '/workspace/MyAIAssistant-adr2lsh8/frontend/node_modules/ws/index.js'

const CDP = 'http://127.0.0.1:9222'
const APP = 'http://127.0.0.1:4174/'
const BACKEND = 'http://127.0.0.1:8899'
const TOKEN = 'qa-token'
const OUT = '/workspace/MyAIAssistant-adr2lsh8/qa-evidence/ui6'
const WIDTHS = [360, 320]

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
fs.mkdirSync(`${OUT}/shots`, { recursive: true })

function partitionId(base, token) {
  const input = `${base}\n${token}`
  let hash = 0x811c9dc5
  for (let index = 0; index < input.length; index += 1) {
    hash ^= input.charCodeAt(index)
    hash = Math.imul(hash, 0x01000193)
  }
  return (hash >>> 0).toString(16).padStart(8, '0')
}
const partition = partitionId(BACKEND, TOKEN)

function httpJson(method, path) {
  return new Promise((resolve, reject) => {
    const req = http.request(`${CDP}${path}`, { method }, (res) => {
      let text = ''
      res.on('data', (chunk) => { text += chunk })
      res.on('end', () => {
        try { resolve(JSON.parse(text)) } catch (error) { reject(new Error(`${path}: ${text}`)) }
      })
    })
    req.on('error', reject)
    req.end()
  })
}

const list = await httpJson('GET', '/json/list')
const page = list.find((item) => item.type === 'page')
const socket = new WebSocket(page.webSocketDebuggerUrl, { maxPayload: 256 * 1024 * 1024 })
const pending = new Map()
let nextId = 1
socket.on('message', (raw) => {
  const message = JSON.parse(String(raw))
  if (message.id && pending.has(message.id)) {
    pending.get(message.id)(message)
    pending.delete(message.id)
  }
})
await new Promise((resolve) => socket.on('open', resolve))
const send = (method, params = {}) => new Promise((resolve) => {
  const id = nextId++
  pending.set(id, resolve)
  socket.send(JSON.stringify({ id, method, params }))
})

async function evaluate(expression) {
  const result = await send('Runtime.evaluate', {
    expression: `(() => { ${expression} })()`, returnByValue: true, awaitPromise: true,
  })
  if (result.result?.exceptionDetails) {
    throw new Error(result.result.exceptionDetails.exception?.description || 'evaluate failed')
  }
  return result.result?.result?.value
}

async function shot(name) {
  const result = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false })
  fs.writeFileSync(`${OUT}/shots/${name}.png`, Buffer.from(result.result.data, 'base64'))
}

async function click(selector) {
  await evaluate(`document.querySelector(${JSON.stringify(selector)})?.click()`)
  await sleep(350)
}

async function swipe(fromX, toX, y) {
  await send('Input.dispatchTouchEvent', {
    type: 'touchStart',
    touchPoints: [{ x: fromX, y }],
  })
  await sleep(60)
  await send('Input.dispatchTouchEvent', {
    type: 'touchMove',
    touchPoints: [{ x: Math.round((fromX + toX) / 2), y }],
  })
  await sleep(40)
  await send('Input.dispatchTouchEvent', {
    type: 'touchMove',
    touchPoints: [{ x: toX, y }],
  })
  await sleep(40)
  await send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] })
  await sleep(450)
}

async function seed() {
  await evaluate(`
    localStorage.setItem('CapacitorStorage.mobile.serverBase', ${JSON.stringify(BACKEND)});
    localStorage.setItem('CapacitorStorage.mobile.apiToken', ${JSON.stringify(TOKEN)});
    localStorage.setItem('CapacitorStorage.mobile.launchTab', 'chat');
    localStorage.setItem('CapacitorStorage.mobile.lastSessionId.${partition}', 's1');
    localStorage.setItem('CapacitorStorage.mobile.outbox.${partition}', JSON.stringify([{
      clientMessageId: 'cmid_ui5_failed',
      sessionId: 's1',
      text: '这条消息没有发出去，可以直接点重试。',
      createdAt: '2026-12-19T09:13:00+08:00',
      attempts: 1,
      state: 'failed'
    }]));
  `)
}

await send('Page.enable')
await send('Runtime.enable')
await send('Network.enable')
await send('Network.setCacheDisabled', { cacheDisabled: true })
await send('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 1 })

const report = {}
for (const width of WIDTHS) {
  await send('Emulation.setDeviceMetricsOverride', {
    width, height: 640, deviceScaleFactor: 1, mobile: true,
  })
  await send('Page.navigate', { url: APP })
  await sleep(1200)
  await seed()
  await send('Page.reload', { ignoreCache: true })
  await sleep(2200)

  const base = `mobile-${width}`
  await shot(`${base}-chat`)
  const chatMetrics = await evaluate(`
    const actions = document.querySelector('[data-testid="message-actions"]');
    const retry = document.querySelector('[data-testid="message-retry"]');
    const tabbar = document.querySelector('[data-testid="app-tabbar"]');
    const a = actions?.getBoundingClientRect(); const t = tabbar?.getBoundingClientRect();
    return {
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
      hasActionRow: !!actions,
      hasCopy: !!document.querySelector('[data-testid="message-copy"] svg'),
      hasRetry: !!retry,
      hasDiscard: !!document.querySelector('[data-testid="message-discard"]'),
      actionBottom: a ? Math.round(a.bottom) : null,
      tabbarTop: t ? Math.round(t.top) : null,
      actionObscured: a && t ? a.bottom > t.top : null,
      actionHeight: a ? Math.round(a.height) : null,
    };
  `)

  await click('[data-tab="accounting"]')
  await shot(`${base}-accounting`)
  const accounting = await evaluate(`
    const main = document.querySelector('[data-testid="app-tabbar"]')?.getBoundingClientRect();
    const sub = document.querySelector('.l-tabbar')?.getBoundingClientRect();
    return {
      hasMain: !!main, hasSub: !!sub,
      subTop: sub ? Math.round(sub.top) : null,
      mainTop: main ? Math.round(main.top) : null,
      subHeight: sub ? Math.round(sub.height) : null,
      overlap: sub && main ? sub.bottom > main.top : null,
      scrollWidth: document.documentElement.scrollWidth,
    };
  `)
  // 账本二级页（分类）确认内容不被底栏遮挡
  await click('[aria-label="账本主导航"] button:nth-child(3)')
  await sleep(300)
  const categoriesButton = await evaluate(`
    const nodes = [...document.querySelectorAll('button')];
    const hit = nodes.find((n) => n.textContent?.includes('分类管理'));
    hit?.click();
    return !!hit;
  `)
  if (categoriesButton) {
    await sleep(350)
    await shot(`${base}-accounting-secondary`)
    await click('.l-secondary-page [aria-label="返回"]')
  }

  await click('[data-tab="avatar"]')
  await shot(`${base}-avatar`)
  await click('[data-tab="mine"]')
  await shot(`${base}-mine`)

  await click('[data-testid="mine-memory"]')
  await sleep(500)
  await shot(`${base}-memory`)
  const memory = await evaluate(`
    return {
      hasPage: !!document.querySelector('[data-testid="memory-page"]'),
      stats: [...document.querySelectorAll('.memory-stat')].map((n) => n.textContent?.replace(/\\s+/g, ' ').trim()),
      files: document.querySelectorAll('[data-testid="memory-file-item"]').length,
      hasGalleryEntry: !!document.querySelector('[data-testid="memory-gallery-entry"]'),
      hasDiaryEntry: !!document.querySelector('[data-testid="memory-diary-entry"]'),
      scrollWidth: document.documentElement.scrollWidth,
    };
  `)
  await click('[data-testid="memory-back"], .memory-header .icon-btn')

  await click('[data-testid="mine-settings"]')
  await sleep(400)
  await evaluate(`
    const card = document.querySelector('[data-testid="launch-tab-settings"]');
    card?.scrollIntoView({ block: 'center' });
  `)
  await sleep(300)
  await shot(`${base}-settings-launch`)
  const settings = await evaluate(`
    const select = document.querySelector('[data-testid="launch-tab-settings"] select');
    return {
      hasLaunchCard: !!select,
      options: select ? [...select.options].map((o) => o.textContent?.trim()) : [],
      scrollWidth: document.documentElement.scrollWidth,
    };
  `)
  await click('.settings-header .icon-btn')

  // 左右滑：对话 → 记账 → 对话（真实触摸事件；右侧回滑避开账本行内按钮）
  await click('[data-tab="chat"]')
  const beforeSwipe = await evaluate(
    `return { tabbar: !!document.querySelector('[data-testid="app-tabbar"]'), active: document.querySelector('.app-tab.active')?.getAttribute('data-tab'), settings: !!document.querySelector('.settings-overlay') };`)
  const swipeDebug = { before: beforeSwipe }
  await swipe(width - 50, 50, 300)
  const afterSwipeLeft = await evaluate(
    `return document.querySelector('.app-tab.active')?.getAttribute('data-tab')`)
  swipeDebug.afterLeft = await evaluate(
    `return { tabbar: !!document.querySelector('[data-testid="app-tabbar"]'), active: document.querySelector('.app-tab.active')?.getAttribute('data-tab') };`)
  await swipe(50, width - 50, 500)
  const afterSwipeRight = await evaluate(
    `return document.querySelector('.app-tab.active')?.getAttribute('data-tab')`)
  swipeDebug.afterRight = await evaluate(
    `return { tabbar: !!document.querySelector('[data-testid="app-tabbar"]'), active: document.querySelector('.app-tab.active')?.getAttribute('data-tab') };`)
  report[width] = {
    chatMetrics, accounting, memory, settings,
    swipe: { afterSwipeLeft, afterSwipeRight, debug: swipeDebug },
  }
}

fs.writeFileSync(`${OUT}/mobile-measure.json`, JSON.stringify(report, null, 2))
console.log(JSON.stringify(report, null, 2))
socket.close()
