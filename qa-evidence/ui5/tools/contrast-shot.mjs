/**
 * UI5 账本空态按钮对比度复核（headless Chrome + CDP）。
 *
 * 用 Fetch 域把 /accounting/transactions 拦截成空列表，让 HomeTab 进入真实空态，
 * 截图并量测 .l-primary-btn 的计算色与对比度。360 / 320 各一张。
 * 前置：fake server 8899、mobile/dist 静态服务 4174、Chrome 9222。
 */
import fs from 'node:fs'
import http from 'node:http'
import WebSocket from '/workspace/MyAIAssistant-adr2lsh8/frontend/node_modules/ws/index.js'

const CDP = 'http://127.0.0.1:9222'
const APP = 'http://127.0.0.1:4174/'
const OUT = '/workspace/MyAIAssistant-adr2lsh8/qa-evidence/ui5'
const WIDTHS = [360, 320]
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))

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
const socket = new WebSocket(page.webSocketDebuggerUrl, { maxPayload: 64 * 1024 * 1024 })
const pending = new Map()
let nextId = 1
const send = (method, params = {}) => new Promise((resolve) => {
  const id = nextId++
  pending.set(id, resolve)
  socket.send(JSON.stringify({ id, method, params }))
})
socket.on('message', (raw) => {
  const message = JSON.parse(String(raw))
  if (message.id && pending.has(message.id)) {
    pending.get(message.id)(message)
    pending.delete(message.id)
    return
  }
  if (message.method === 'Fetch.requestPaused') {
    const body = Buffer.from(JSON.stringify({ total: 0, has_more: false, items: [] })).toString('base64')
    void send('Fetch.fulfillRequest', {
      requestId: message.params.requestId,
      responseCode: 200,
      responseHeaders: [
        { name: 'Content-Type', value: 'application/json' },
        { name: 'Access-Control-Allow-Origin', value: '*' },
        { name: 'Access-Control-Allow-Headers', value: '*' },
        { name: 'Access-Control-Allow-Methods', value: 'GET,OPTIONS' },
      ],
      body,
    })
  }
})
await new Promise((resolve) => socket.on('open', resolve))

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

await send('Page.enable')
await send('Runtime.enable')
await send('Network.enable')
await send('Network.setCacheDisabled', { cacheDisabled: true })
await send('Fetch.enable', {
  patterns: [{ urlPattern: '*accounting/transactions*', requestStage: 'Request' }],
})
await send('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 1 })

const report = {}
for (const width of WIDTHS) {
  await send('Emulation.setDeviceMetricsOverride', {
    width, height: 640, deviceScaleFactor: 1, mobile: true,
  })
  await send('Page.navigate', { url: APP })
  await sleep(1000)
  await evaluate(`
    localStorage.setItem('CapacitorStorage.mobile.launchTab', 'accounting');
    location.reload();
  `)
  await sleep(2600)
  await shot(`mobile-${width}-accounting-empty`)
  report[width] = await evaluate(`
    const parse = (value) => {
      const m = value.match(/rgba?\\((\\d+),\\s*(\\d+),\\s*(\\d+)/i);
      return m ? [Number(m[1]), Number(m[2]), Number(m[3])] : null;
    };
    const lum = ([r, g, b]) => {
      const f = (v) => { const s = v / 255; return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4; };
      return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
    };
    const ratio = (a, b) => {
      const [l1, l2] = [lum(a), lum(b)].sort((x, y) => y - x);
      return Math.round(((l1 + 0.05) / (l2 + 0.05)) * 100) / 100;
    };
    const btn = document.querySelector('.l-empty .l-primary-btn');
    if (!btn) return { found: false, text: document.body.textContent.slice(0, 200) };
    const style = getComputedStyle(btn);
    const fg = parse(style.color);
    const bg = parse(style.backgroundColor);
    const rect = btn.getBoundingClientRect();
    return {
      found: true,
      label: btn.textContent.trim(),
      color: style.color,
      background: style.backgroundColor,
      contrast: fg && bg ? ratio(fg, bg) : null,
      width: Math.round(rect.width),
      fullyVisible: rect.left >= 0 && rect.right <= window.innerWidth,
      pageScrollWidth: document.documentElement.scrollWidth,
    };
  `)
}

await send('Fetch.disable')
fs.writeFileSync(`${OUT}/accounting-empty-contrast.json`, JSON.stringify(report, null, 2))
console.log(JSON.stringify(report, null, 2))
socket.close()
