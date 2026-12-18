import fs from 'node:fs'
import http from 'node:http'
import WebSocket from '/workspace/MyAIAssistant-adr2lsh8/frontend/node_modules/ws/index.js'

const BASE = 'http://127.0.0.1:9222'
const APP = 'http://127.0.0.1:4173/'
const MODE_FILE = '/tmp/ui3-mock/mode.txt'
const OUT_DIR = process.argv[2] || '/tmp/ui3-shots'
const SCENARIOS = (process.argv[3] || 'rich,empty,partial,failure,recall-missing,long').split(',')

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

async function main() {
  fs.mkdirSync(OUT_DIR, { recursive: true })
  const target = await httpJson('PUT', '/json/new?about:blank')
  const socket = new WebSocket(target.webSocketDebuggerUrl, { maxPayload: 256 * 1024 * 1024 })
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

  await send('Page.enable')
  await send('Runtime.enable')
  await send('Network.enable')
  await send('Network.setCacheDisabled', { cacheDisabled: true })
  await send('Emulation.setEmulatedMedia', {
    features: [{ name: 'prefers-color-scheme', value: 'light' }],
  })
  await send('Emulation.setDeviceMetricsOverride', {
    width: 1440, height: 1600, deviceScaleFactor: 1, mobile: false,
  })

  await send('Page.navigate', { url: APP })
  await sleep(2500)
  await send('Runtime.evaluate', {
    expression: `
      (() => {
        const profile = {
          id: 'prf_demo',
          name: '本地演示',
          base_url: 'http://127.0.0.1:8899',
          server_id: 'srv_demo',
          last_used: new Date().toISOString(),
          credential_ref: 'keyring://my-ai-assistant.connection/prf_demo',
        }
        localStorage.setItem('assistant.connectionProfiles', JSON.stringify([profile]))
        localStorage.setItem('assistant.activeProfileId', 'prf_demo')
        localStorage.setItem('assistant-theme', 'dawn')
        return 'seeded'
      })()
    `,
    returnByValue: true,
  })

  for (const scenario of SCENARIOS) {
    fs.writeFileSync(MODE_FILE, scenario)
    await send('Page.navigate', { url: `${APP}#/memory` })
    await sleep(500)
    await send('Page.reload', { ignoreCache: true })
    await sleep(4500)
    const metrics = await send('Page.getLayoutMetrics')
    const size = metrics.result?.cssContentSize
    const shot = await send('Page.captureScreenshot', {
      format: 'png',
      captureBeyondViewport: true,
      clip: size ? {
        x: 0, y: 0, width: Math.ceil(size.width), height: Math.ceil(size.height), scale: 1,
      } : undefined,
    })
    if (!shot.result?.data) {
      console.error(scenario, 'screenshot failed', JSON.stringify(shot).slice(0, 300))
      continue
    }
    const file = `${OUT_DIR}/memory-${scenario}.png`
    fs.writeFileSync(file, Buffer.from(shot.result.data, 'base64'))
    // 同时把关键文案抓出来，作为断言证据（截图之外的文本证据）
    const text = await send('Runtime.evaluate', {
      expression: `JSON.stringify({
        overview: document.querySelector('[data-testid="memory-overview"]')?.innerText || '',
        banner: document.querySelector('[data-testid="memory-partial-failure"]')?.innerText
          || document.querySelector('[data-testid="memory-load-failure"]')?.innerText || '',
        table: document.querySelector('[data-testid="knowledge-files-table"]')?.innerText || '',
        files: document.querySelector('[data-testid="knowledge-files-card"]')?.innerText || '',
      })`,
      returnByValue: true,
    })
    fs.writeFileSync(`${OUT_DIR}/memory-${scenario}.json`, text.result?.result?.value || '{}')
    console.log(scenario, '->', file, size ? `${Math.ceil(size.width)}x${Math.ceil(size.height)}` : '')
  }
  socket.close()
}

main().catch((error) => {
  console.error(error)
  process.exit(1)
})
