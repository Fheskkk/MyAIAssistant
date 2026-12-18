import fs from 'node:fs'
import http from 'node:http'
import WebSocket from '/workspace/MyAIAssistant-adr2lsh8/frontend/node_modules/ws/index.js'

const BASE = 'http://127.0.0.1:9222'
const APP = 'http://127.0.0.1:4173/'
const MODE_FILE = '/tmp/ui3-mock/mode.txt'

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

async function load(scenario, width) {
  fs.writeFileSync(MODE_FILE, scenario)
  await send('Emulation.setDeviceMetricsOverride', {
    width, height: 1200, deviceScaleFactor: 1, mobile: false,
  })
  await send('Page.navigate', { url: `${APP}#/memory` })
  await sleep(400)
  await send('Page.reload', { ignoreCache: true })
  await sleep(4000)
}

await send('Page.enable')
await send('Runtime.enable')
await send('Network.enable')
await send('Network.setCacheDisabled', { cacheDisabled: true })
await send('Emulation.setEmulatedMedia', {
  features: [{ name: 'prefers-color-scheme', value: 'light' }],
})

const report = {}

// 1) 940 窄窗：点开删除确认（三个按钮）也不能裁切
await load('rich', 940)
await evaluate(`
  const rows = [...document.querySelectorAll('[data-testid="knowledge-files-table"] tbody tr')]
  const last = rows[rows.length - 1]
  last.querySelector('[data-testid="knowledge-delete-request"]').click()
  return 'clicked'
`)
await sleep(500)
report.confirmAt940 = await evaluate(`
  const wrap = document.querySelector('.files-table-wrap')
  const wrapRect = wrap.getBoundingClientRect()
  const row = [...document.querySelectorAll('[data-testid="knowledge-files-table"] tbody tr')].pop()
  const buttons = [...row.querySelectorAll('button')].map((btn) => {
    const rect = btn.getBoundingClientRect()
    return { text: btn.innerText.trim(), left: Math.round(rect.left), right: Math.round(rect.right),
             top: Math.round(rect.top) }
  })
  return JSON.stringify({
    wrapLeft: Math.round(wrapRect.left), wrapRight: Math.round(wrapRect.right),
    wrapClient: wrap.clientWidth, wrapScroll: wrap.scrollWidth,
    buttons,
    allInside: buttons.every((btn) => btn.right <= wrapRect.right + 0.5 && btn.left >= wrapRect.left - 0.5),
    rowHeight: Math.round(row.getBoundingClientRect().height),
  })
`)
const shot1 = await send('Page.captureScreenshot', { format: 'png' })
if (shot1.result?.data) {
  fs.writeFileSync('/tmp/ui3-shots/memory-width-940-confirm.png',
    Buffer.from(shot1.result.data, 'base64'))
}

// 2) 旧服务端（无 updated_at）：940 下应出现字段缺失提示
await load('old-server', 940)
report.oldServerAt940 = await evaluate(`
  return JSON.stringify({
    note: document.querySelector('[data-testid="files-updated-note"]')?.innerText || null,
    firstTimeCell: document.querySelector('[data-testid="knowledge-files-table"] tbody tr td.col-time')?.innerText,
  })
`)
const shot2 = await send('Page.captureScreenshot', { format: 'png' })
if (shot2.result?.data) {
  fs.writeFileSync('/tmp/ui3-shots/memory-width-940-oldsrv.png',
    Buffer.from(shot2.result.data, 'base64'))
}

// 3) 新服务端（有 updated_at）：940 下不应出现提示
await load('rich', 940)
report.newServerAt940 = await evaluate(`
  return JSON.stringify({
    note: document.querySelector('[data-testid="files-updated-note"]')?.innerText || null,
    firstTimeCell: document.querySelector('[data-testid="knowledge-files-table"] tbody tr td.col-time')?.innerText,
  })
`)

fs.writeFileSync('/tmp/ui3-shots/narrow-check.json', JSON.stringify(report, null, 2))
console.log(JSON.stringify(report, null, 2))
socket.close()
