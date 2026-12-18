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
  if (result.result?.exceptionDetails) {
    return { error: result.result.exceptionDetails.text }
  }
  return result.result?.result?.value
}

async function loadScenario(scenario) {
  fs.writeFileSync(MODE_FILE, scenario)
  await send('Page.navigate', { url: `${APP}#/memory` })
  await sleep(400)
  await send('Page.reload', { ignoreCache: true })
  await sleep(4200)
}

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

// 1) 真实数据态：日记不进表 + 表格行数
await loadScenario('rich')
report.rich = await evaluate(`
  const table = document.querySelector('[data-testid="knowledge-files-table"]')
  return JSON.stringify({
    statMessages: document.querySelector('[data-testid="conversation-index-stats"]')?.innerText,
    statDocs: document.querySelector('[data-testid="stat-documents"]')?.innerText,
    statStorage: document.querySelector('[data-testid="stat-storage-value"]')?.innerText,
    rows: table ? table.querySelectorAll('tbody tr').length : 0,
    hasDiaryDoc: (table?.innerText || '').includes('2026-12-01.md'),
    hasGalleryEntry: !!document.querySelector('[data-testid="gallery-entry"]'),
    hasDiaryEntry: !!document.querySelector('[data-testid="diary-entry"]'),
  })
`)

// 2) 按库筛选：选「笔记」后只剩笔记库的两条
report.filter = await evaluate(`
  const select = document.querySelector('[data-testid="knowledge-list-library-filter"]')
  select.value = 'notes'
  select.dispatchEvent(new Event('change'))
  return 'selected'
`)
await sleep(600)
report.filtered = await evaluate(`
  const rows = [...document.querySelectorAll('[data-testid="knowledge-files-table"] tbody tr')]
  return JSON.stringify({
    rows: rows.length,
    libraries: [...new Set(rows.map((row) => row.children[1]?.innerText.trim()))],
    names: rows.map((row) => row.children[0]?.innerText.trim().split('\\n')[0]),
  })
`)

// 3) 图库入口跳转到既有图库页
report.galleryClick = await evaluate(`
  const link = document.querySelector('[data-testid="gallery-entry"]')
  link.click()
  return 'clicked'
`)
await sleep(1500)
report.gallery = await evaluate(`
  return JSON.stringify({
    hash: location.hash,
    text: (document.body.innerText || '').slice(0, 120).replace(/\\n/g, ' | '),
  })
`)

// 4) 长列表截断与展开
await loadScenario('long')
report.long = await evaluate(`
  return JSON.stringify({
    rows: document.querySelectorAll('[data-testid="knowledge-files-table"] tbody tr').length,
    truncated: document.querySelector('[data-testid="knowledge-files-truncated"]')?.innerText,
  })
`)
await evaluate(`
  document.querySelector('[data-testid="knowledge-files-show-more"]').click()
  return 'more'
`)
await sleep(500)
report.longExpanded = await evaluate(`
  return JSON.stringify({
    rows: document.querySelectorAll('[data-testid="knowledge-files-table"] tbody tr').length,
    truncated: document.querySelector('[data-testid="knowledge-files-truncated"]')?.innerText || null,
  })
`)

// 5) 空态
await loadScenario('empty')
report.empty = await evaluate(`
  return JSON.stringify({
    empty: !!document.querySelector('[data-testid="knowledge-files-empty"]'),
    text: document.querySelector('[data-testid="knowledge-files-empty"]')?.innerText,
  })
`)

fs.writeFileSync('/tmp/ui3-shots/interaction.json', JSON.stringify(report, null, 2))
console.log(JSON.stringify(report, null, 2))
socket.close()
