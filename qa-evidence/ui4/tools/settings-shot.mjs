import fs from 'node:fs'
import http from 'node:http'
import WebSocket from '/workspace/MyAIAssistant-adr2lsh8/frontend/node_modules/ws/index.js'

const BASE = 'http://127.0.0.1:9222'
const APP = 'http://127.0.0.1:4173/'
const OUT = '/tmp/ui4-shots'
const WIDTHS = [1440, 1280, 940]
const PAGES = ['general', 'appearance', 'model', 'mcp', 'monitor', 'connection']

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
fs.mkdirSync(OUT, { recursive: true })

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

// 先种连接档案（指向本机假后端）
await send('Emulation.setDeviceMetricsOverride', {
  width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false,
})
await send('Page.navigate', { url: APP })
await sleep(2200)
await evaluate(`
  localStorage.setItem('assistant.connectionProfiles', JSON.stringify([{
    id: 'prf_demo', name: '本地演示', base_url: 'http://127.0.0.1:8899',
    server_id: 'srv_demo', last_used: new Date().toISOString(),
    credential_ref: 'keyring://my-ai-assistant.connection/prf_demo',
  }]))
  localStorage.setItem('assistant.activeProfileId', 'prf_demo')
  localStorage.setItem('assistant-theme', 'dawn')
  return 'seeded'
`)

const report = {}
for (const width of WIDTHS) {
  for (const name of PAGES) {
    await send('Emulation.setDeviceMetricsOverride', {
      width, height: 1000, deviceScaleFactor: 1, mobile: false,
    })
    await send('Page.navigate', { url: `${APP}#/settings/${name}` })
    await sleep(400)
    await send('Page.reload', { ignoreCache: true })
    await sleep(4200)
    const measured = await evaluate(`
      const board = document.querySelector('.settings-board')
      const style = board ? getComputedStyle(board) : null
      const cols = style ? style.gridTemplateColumns.split(' ').filter(Boolean).length : 0
      const cards = [...document.querySelectorAll('.settings-board > *')]
      const overflowing = cards.filter((el) => {
        const rect = el.getBoundingClientRect()
        return rect.right > window.innerWidth + 0.5 || rect.left < -0.5
      }).length
      const clippedButtons = [...document.querySelectorAll('.settings-page button, .settings-page a.btn-sm')]
        .filter((btn) => {
          const rect = btn.getBoundingClientRect()
          const parent = btn.closest('.settings-card, .memory-card, .settings-board')
          const parentRect = parent ? parent.getBoundingClientRect() : null
          return rect.right > window.innerWidth + 0.5
            || (parentRect && rect.right > parentRect.right + 0.5)
        })
        .map((btn) => btn.innerText.trim().slice(0, 10))
      return JSON.stringify({
        viewport: window.innerWidth,
        pageTitle: document.querySelector('.settings-head-title, .page-title')?.innerText || '',
        cols,
        cards: cards.length,
        overflowingCards: overflowing,
        clippedButtons,
        docScrollWidth: document.documentElement.scrollWidth,
        bodyScrollWidth: document.body.scrollWidth,
        hasHorizontalOverflow: document.documentElement.scrollWidth > window.innerWidth + 1,
        text: (document.body.innerText || '').replace(/\\s+/g, ' ').slice(0, 220),
      })
    `)
    report[`${name}-${width}`] = measured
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
      fs.writeFileSync(`${OUT}/settings-${name}-${width}.png`,
        Buffer.from(shot.result.data, 'base64'))
    }
    console.log(name, width, measured)
  }
}
fs.writeFileSync(`${OUT}/settings-measure.json`, JSON.stringify(report, null, 2))
socket.close()
