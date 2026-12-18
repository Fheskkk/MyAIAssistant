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
        try { resolve(JSON.parse(text)) } catch (error) { reject(new Error(text)) }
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

await send('Page.enable')
await send('Runtime.enable')
await send('Network.enable')
await send('Network.setCacheDisabled', { cacheDisabled: true })
await send('Emulation.setDeviceMetricsOverride', {
  width: 1440, height: 1000, deviceScaleFactor: 1, mobile: false,
})
await send('Page.navigate', { url: `${APP}#/settings/connection` })
await sleep(400)
fs.writeFileSync(MODE_FILE, 'rich')
await send('Page.reload', { ignoreCache: true })
await sleep(4200)

const report = {}
report.before = await evaluate(`
  return document.querySelector('.connection-probe, [data-testid="probe-text"]')?.innerText || null
`)
report.click = await evaluate(`
  const buttons = [...document.querySelectorAll('button')]
  const test = buttons.find((btn) => btn.innerText.trim() === '测试')
  if (!test) return 'no-test-button'
  test.click()
  return 'clicked'
`)
await sleep(1500)
report.successText = await evaluate(`
  const cards = [...document.querySelectorAll('.settings-card')]
  const card = cards.find((item) => item.innerText.includes('连接档案'))
  return card ? card.innerText.split('\\n').filter((line) => line.includes('已连接') || line.includes('连接')) .join(' | ') : null
`)
report.successRaw = await evaluate(`
  const cards = [...document.querySelectorAll('.settings-card')]
  const card = cards.find((item) => item.innerText.includes('连接档案'))
  return card ? card.innerText.slice(0, 400).replace(/\\n/g, ' | ') : null
`)

// 失败场景：假后端整体 503
fs.writeFileSync(MODE_FILE, 'failure')
await evaluate(`
  const buttons = [...document.querySelectorAll('button')]
  const test = buttons.find((btn) => btn.innerText.trim() === '测试')
  test.click()
  return 'clicked'
`)
await sleep(1500)
report.failureRaw = await evaluate(`
  const cards = [...document.querySelectorAll('.settings-card')]
  const card = cards.find((item) => item.innerText.includes('连接档案'))
  return card ? card.innerText.slice(0, 400).replace(/\\n/g, ' | ') : null
`)
const shot = await send('Page.captureScreenshot', { format: 'png' })
if (shot.result?.data) {
  fs.writeFileSync('/tmp/ui4-shots/connection-probe-failure.png',
    Buffer.from(shot.result.data, 'base64'))
}
fs.writeFileSync(MODE_FILE, 'rich')
console.log(JSON.stringify(report, null, 2))
socket.close()
