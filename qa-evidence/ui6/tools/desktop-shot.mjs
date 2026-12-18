/**
 * UI6 电脑端版式证据：1440 / 1280 / 940 三档。
 *
 * 页面：灵魂、日记、账本、观测（设置→监测）、历史（对话 + 侧栏时间线 + 查找浮层）。
 * 量测：横向溢出、按钮裁剪、关键状态是否可读。前置：QA Vite 5173 + 假后端 8899 + Chrome 9222。
 */
import fs from 'node:fs'
import http from 'node:http'
import WebSocket from '/workspace/MyAIAssistant-adr2lsh8/frontend/node_modules/ws/index.js'

const CDP = 'http://127.0.0.1:9222'
const APP = 'http://127.0.0.1:5173'
const OUT = '/workspace/MyAIAssistant-adr2lsh8/qa-evidence/ui6'
const WIDTHS = [1440, 1280, 940]
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
fs.mkdirSync(`${OUT}/shots`, { recursive: true })

const list = await new Promise((resolve, reject) => {
  http.get(`${CDP}/json/list`, (res) => {
    let text = ''
    res.on('data', (chunk) => { text += chunk })
    res.on('end', () => resolve(JSON.parse(text)))
  }).on('error', reject)
})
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
async function openRoute(route) {
  // 查询串只用于强制整页重载（hash 变化不会重载，会复用上一页的模块错误态）
  await send('Page.navigate', { url: `${APP}/?qa=${Date.now()}#${route}` })
  await sleep(1800)
}
async function measure(label) {
  return evaluate(`
    const clipped = [...document.querySelectorAll('button, a.btn-sm, input, select')].filter((el) => {
      const r = el.getBoundingClientRect();
      return r.width > 0 && (r.right > window.innerWidth + 1 || r.left < -1);
    }).map((el) => (el.textContent || el.getAttribute('aria-label') || el.tagName).trim().slice(0, 24));
    return {
      label: ${JSON.stringify(label)},
      innerWidth: window.innerWidth,
      scrollWidth: document.documentElement.scrollWidth,
      horizontalOverflow: document.documentElement.scrollWidth > window.innerWidth + 1,
      clipped,
      pageTitle: document.querySelector('.page-title')?.textContent?.trim() ?? '',
      subheadTitle: document.querySelector('.settings-subhead-title')?.textContent?.trim() ?? '',
      sidebarTotal: document.querySelector('[data-testid="sidebar-total"]')?.textContent?.trim() ?? '',
      statusTip: document.querySelector('.side-status-tip')?.textContent?.trim() ?? '',
      stateText: document.querySelector('.page-state, .empty-state, .loading-skeleton')?.textContent?.trim().slice(0, 80) ?? '',
    };
  `)
}

await send('Page.enable')
await send('Runtime.enable')
await send('Network.enable')
await send('Network.setCacheDisabled', { cacheDisabled: true })

const report = {}
for (const width of WIDTHS) {
  await send('Emulation.setDeviceMetricsOverride', {
    width, height: 900, deviceScaleFactor: 1, mobile: false,
  })
  const key = String(width)
  report[key] = {}

  await openRoute('/soul')
  await shot(`pc-${width}-soul`)
  report[key].soul = await measure('soul')

  await openRoute('/diary')
  await shot(`pc-${width}-diary`)
  report[key].diary = await measure('diary')

  await openRoute('/accounting')
  await shot(`pc-${width}-accounting`)
  report[key].accounting = await measure('accounting')

  await openRoute('/settings/monitor')
  await sleep(500)
  await shot(`pc-${width}-monitor`)
  report[key].monitor = await measure('monitor')

  await openRoute('/')
  // 侧栏总数由 /history 异步回填：等真实数字落位再截图，避免截到读取中的状态
  for (let i = 0; i < 20; i += 1) {
    const text = await evaluate(`return document.querySelector('[data-testid="sidebar-total"]')?.textContent?.trim() ?? ''`)
    if (text && text !== '状态不可用') break
    await sleep(200)
  }
  await shot(`pc-${width}-history`)
  const sidebar = await evaluate(`
    const card = document.querySelector('[data-testid="sidebar-timeline"]');
    return {
      hasTimeline: !!card,
      total: document.querySelector('[data-testid="sidebar-total"]')?.textContent?.trim() ?? '',
      hasSearch: !!document.querySelector('[data-testid="sidebar-search"]'),
      dateSeparators: document.body.textContent?.match(/今天|昨天|前天/g)?.length ?? 0,
    };
  `)
  await evaluate(`document.querySelector('[data-testid="sidebar-search"]')?.click()`)
  await sleep(350)
  await evaluate(`
    const input = document.querySelector('[data-testid="message-search-input"]');
    if (input) { input.value = '冰箱'; input.dispatchEvent(new Event('input', { bubbles: true })); }
  `)
  await sleep(700)
  await shot(`pc-${width}-history-search`)
  const search = await evaluate(`
    return {
      open: !!document.querySelector('[data-testid="message-search-input"]'),
      count: document.querySelector('[data-testid="message-search-count"]')?.textContent?.trim() ?? '',
      results: document.querySelectorAll('.search-hit').length,
    };
  `)
  await evaluate(`document.querySelector('.search-close')?.click()`)
  report[key].history = { ...sidebar, search, ...(await measure('history')) }
  report[key].history.search = search
}

fs.writeFileSync(`${OUT}/desktop-measure.json`, JSON.stringify(report, null, 2))
console.log(JSON.stringify(report, null, 2))
socket.close()
