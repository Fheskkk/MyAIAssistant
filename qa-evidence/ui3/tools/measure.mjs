import fs from 'node:fs'
import http from 'node:http'
import WebSocket from '/workspace/MyAIAssistant-adr2lsh8/frontend/node_modules/ws/index.js'

const BASE = 'http://127.0.0.1:9222'
const APP = 'http://127.0.0.1:4173/'
const MODE_FILE = '/tmp/ui3-mock/mode.txt'
const OUT_DIR = '/tmp/ui3-shots'
const WIDTHS = [940, 1024, 1280, 1440]

function httpJson(method, path) {
  return new Promise((resolve, reject) => {
    const req = http.request(`${BASE}${path}`, { method }, (res) => {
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

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
fs.writeFileSync(MODE_FILE, 'rich')

const list = await httpJson('GET', '/json/list')
const page = list.find((item) => item.type === 'page')
const socket = new WebSocket(page.webSocketDebuggerUrl, { maxPayload: 64 * 1024 * 1024 })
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
  if (result.result?.exceptionDetails) return { error: result.result.exceptionDetails.text }
  return result.result?.result?.value
}

await send('Page.enable')
await send('Runtime.enable')
await send('Network.enable')
await send('Network.setCacheDisabled', { cacheDisabled: true })
await send('Emulation.setEmulatedMedia', {
  features: [{ name: 'prefers-color-scheme', value: 'light' }],
})

const report = {}
for (const width of WIDTHS) {
  await send('Emulation.setDeviceMetricsOverride', {
    width, height: 1200, deviceScaleFactor: 1, mobile: false,
  })
  await send('Page.navigate', { url: `${APP}#/memory` })
  await sleep(400)
  await send('Page.reload', { ignoreCache: true })
  await sleep(4200)
  const measured = await evaluate(`
    const wrap = document.querySelector('.files-table-wrap')
    const table = document.querySelector('[data-testid="knowledge-files-table"]')
    const rows = [...(table?.querySelectorAll('tbody tr') || [])]
    const lastRow = rows[rows.length - 1]
    const deleteBtn = lastRow?.querySelector('[data-testid="knowledge-delete-request"]')
    const firstHead = table?.querySelector('thead th')
    const firstBody = lastRow?.querySelector('td')
    const wrapRect = wrap?.getBoundingClientRect()
    const btnRect = deleteBtn?.getBoundingClientRect()
    const headRect = firstHead?.getBoundingClientRect()
    const bodyRect = firstBody?.getBoundingClientRect()
    return JSON.stringify({
      viewport: window.innerWidth,
      wrapClient: wrap?.clientWidth,
      wrapScroll: wrap?.scrollWidth,
      overflowX: wrap ? getComputedStyle(wrap).overflowX : null,
      wrapRight: wrapRect ? Math.round(wrapRect.right) : null,
      buttonRight: btnRect ? Math.round(btnRect.right) : null,
      buttonWidth: btnRect ? Math.round(btnRect.width) : null,
      buttonFullyVisible: !!(wrapRect && btnRect && btnRect.right <= wrapRect.right + 0.5
        && btnRect.left >= wrapRect.left - 0.5),
      headX: headRect ? Math.round(headRect.left) : null,
      bodyX: bodyRect ? Math.round(bodyRect.left) : null,
      headW: headRect ? Math.round(headRect.width) : null,
      bodyW: bodyRect ? Math.round(bodyRect.width) : null,
      rows: rows.length,
      docLabel: document.querySelector('[data-testid="stat-documents"]')?.innerText.replace(/\\n/g, ' | '),
      updatedNote: document.querySelector('[data-testid="files-updated-note"]')?.innerText || null,
    })
  `)
  report[width] = measured
  const metrics = await send('Page.getLayoutMetrics')
  const size = metrics.result?.cssContentSize
  const shot = await send('Page.captureScreenshot', {
    format: 'png',
    captureBeyondViewport: true,
    clip: size ? {
      x: 0, y: 0, width: Math.ceil(size.width), height: Math.ceil(size.height), scale: 1,
    } : undefined,
  })
  if (shot.result?.data) {
    fs.writeFileSync(`${OUT_DIR}/memory-width-${width}.png`,
      Buffer.from(shot.result.data, 'base64'))
  }
  console.log(width, measured)
}
fs.writeFileSync(`${OUT_DIR}/width-measure.json`, JSON.stringify(report, null, 2))
socket.close()
