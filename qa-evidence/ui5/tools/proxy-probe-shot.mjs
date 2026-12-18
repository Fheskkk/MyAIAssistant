/**
 * P2 端到端复核：通过 QA 的 Vite 代理（4176）指向已停的后端（8898），
 * 在真实界面点「测试连接」，确认显示「后端不可达」而不是「后端返回错误」。
 */
import fs from 'node:fs'
import http from 'node:http'
import WebSocket from '/workspace/MyAIAssistant-adr2lsh8/frontend/node_modules/ws/index.js'

const OUT = '/workspace/MyAIAssistant-adr2lsh8/qa-evidence/ui5'
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms))
const list = await new Promise((resolve, reject) => {
  http.get('http://127.0.0.1:9222/json/list', (res) => {
    let text = ''
    res.on('data', (chunk) => { text += chunk })
    res.on('end', () => resolve(JSON.parse(text)))
  }).on('error', reject)
})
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
  if (result.result?.exceptionDetails) {
    throw new Error(result.result.exceptionDetails.exception?.description || 'evaluate failed')
  }
  return result.result?.result?.value
}

await send('Page.enable')
await send('Runtime.enable')
await send('Emulation.setDeviceMetricsOverride', {
  width: 1280, height: 900, deviceScaleFactor: 1, mobile: false,
})
await send('Page.navigate', { url: 'http://127.0.0.1:4176/#/settings/connection' })
await sleep(3000)
await evaluate(`document.querySelector('[data-testid="connection-profile-test"]')?.click()`)
await sleep(1200)
const result = await evaluate(`
  const el = document.querySelector('[data-testid="connection-probe-result"]');
  return { text: el?.textContent?.trim() ?? '', hasProfile: !!document.querySelector('[data-testid="connection-profile-test"]') };
`)
const shot = await send('Page.captureScreenshot', { format: 'png', captureBeyondViewport: false })
fs.writeFileSync(`${OUT}/shots/pc-proxy-unreachable.png`, Buffer.from(shot.result.data, 'base64'))
console.log(JSON.stringify(result, null, 2))
socket.close()
