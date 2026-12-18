import { createApp, nextTick } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { setApiBase } from '../src/api/client'
import { BRAND_FALLBACK, brand, loadBrand } from '../src/stores/brand'
import { connectionEpoch } from '../src/stores/connectionEpoch'
import SettingsBrandNamesCard from '../src/views/settings/SettingsBrandNamesCard.vue'

/**
 * 名称设置卡走真实线路：真实 putBrandNames / apiRequest 与真实品牌 store，只桩 fetch。
 * 后端的名称错误体是扁平的（src/adapters/web/_brand_admin.py）：
 *   400 {error:'invalid_name', field, reason}
 *   409 {error:'names_revision_conflict', current_revision}
 * 卡里的提示必须能从这种真实应答里读出来；直接给 ApiError 塞 detail 的写法在真实
 * 线路上不存在，不能代表它。
 */

const JSON_HEADERS = { 'content-type': 'application/json' }

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status, headers: JSON_HEADERS })
}

/** GET /config/brand 的正常应答：names_revision 是服务端当前的名称记录版本号。 */
function brandConfig(revision: number): Response {
  return json({
    ai_name: '小助手', user_name: '测试用户', app_title: '小助手',
    ai_avatar_url: null, user_avatar_url: null, ai_avatar_version: '', user_avatar_version: '',
    names_revision: revision, names_state: 'ok',
  })
}

/** GET /brand.json 的正常应答（loadBrand 的第一个网络读取，它前面几步没有超时）。 */
function defaultBrandJson(): Response {
  return json({ ai_name: '小助手', user_name: '测试用户', app_title: '小助手' })
}

// 桩后端：记录 PUT /config/brand/names 收到的请求体并按队列应答；GET /config/brand 与
// GET /brand.json 可挂起/失败
let puts: Array<Record<string, unknown>> = []
let putReplies: Array<() => Response> = []
let configBrand: (signal?: AbortSignal) => Response | Promise<Response> = () => brandConfig(5)
let configBrandCalls = 0
let brandJson: () => Response | Promise<Response> = defaultBrandJson
let brandJsonCalls = 0

/** 挂起直到请求被中止：真实 fetch 的行为（超时中止后以 AbortError 拒绝，不会自己返回）。 */
function hangUntilAborted(signal?: AbortSignal): Promise<Response> {
  return new Promise<Response>((_resolve, reject) => {
    signal?.addEventListener('abort', () => reject(new DOMException('The operation was aborted.', 'AbortError')))
  })
}

function installBackend(): void {
  puts = []
  putReplies = []
  configBrand = () => brandConfig(5)
  configBrandCalls = 0
  brandJson = defaultBrandJson
  brandJsonCalls = 0
  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input)
    const method = init?.method ?? 'GET'
    if (method === 'PUT' && url.endsWith('/config/brand/names')) {
      puts.push(JSON.parse(String(init?.body)) as Record<string, unknown>)
      return (putReplies.shift() ?? (() => brandConfig(6)))()
    }
    if (method === 'GET' && url.endsWith('/config/brand')) {
      configBrandCalls += 1
      return configBrand(init?.signal ?? undefined)
    }
    if (url.endsWith('/brand.json')) {
      brandJsonCalls += 1
      return brandJson()
    }
    return new Response('missing', { status: 404 })
  }))
}

let mounted: ReturnType<typeof createApp> | null = null

function mount(): HTMLElement {
  const host = document.createElement('div')
  document.body.appendChild(host)
  mounted = createApp(SettingsBrandNamesCard)
  mounted.mount(host)
  return host
}

function errorText(host: HTMLElement): string | null {
  return host.querySelector('[data-testid="brand-name-error"]')?.textContent?.trim() ?? null
}

function noticeText(host: HTMLElement): string | null {
  return host.querySelector('[data-testid="brand-name-notice"]')?.textContent?.trim() ?? null
}

/** 假时钟下一步步推进 0 ms（让微任务跑完），直到条件成立：waitFor 在假时钟下会自己推进时钟，会冲淡计时。 */
async function advanceUntil(done: () => boolean): Promise<void> {
  for (let step = 0; step < 50 && !done(); step += 1) await vi.advanceTimersByTimeAsync(0)
}

/** PUT /config/brand/names 成功的应答（与 GET /config/brand 同形态）：服务端落账（规整）后的 AI 名。 */
function savedNames(aiName: string, revision: number): Response {
  return json({
    ai_name: aiName, user_name: '测试用户', app_title: aiName,
    ai_avatar_url: null, user_avatar_url: null, ai_avatar_version: '', user_avatar_version: '',
    names_revision: revision, names_state: 'ok',
  })
}

/** 改 AI 名（触发 input：之后外部刷新不再覆盖用户已编辑的内容）并点保存。 */
async function renameAndSave(host: HTMLElement, name = '新名字'): Promise<void> {
  const input = host.querySelector('[data-testid="brand-name-ai-input"]') as HTMLInputElement
  input.value = name
  input.dispatchEvent(new Event('input'))
  await nextTick()
  clickSave(host)
}

function clickSave(host: HTMLElement): void {
  ;(host.querySelector('[data-testid="brand-name-save"]') as HTMLButtonElement).click()
}

function aiInputOf(host: HTMLElement): HTMLInputElement {
  return host.querySelector('[data-testid="brand-name-ai-input"]') as HTMLInputElement
}

function userInputOf(host: HTMLElement): HTMLInputElement {
  return host.querySelector('[data-testid="brand-name-user-input"]') as HTMLInputElement
}

function saveButtonOf(host: HTMLElement): HTMLButtonElement {
  return host.querySelector('[data-testid="brand-name-save"]') as HTMLButtonElement
}

/** 在 AI 名输入框里输入（触发 input）：之后外部刷新不再覆盖已编辑的内容。 */
async function typeAiName(host: HTMLElement, name: string): Promise<void> {
  const input = aiInputOf(host)
  input.value = name
  input.dispatchEvent(new Event('input'))
  await nextTick()
}

beforeEach(() => {
  setApiBase('http://backend.test')
  installBackend()
  brand.value = { ai_name: '小助手', user_name: '测试用户', app_title: '小助手', names_revision: 3, names_state: 'ok' }
})

afterEach(() => {
  mounted?.unmount()
  mounted = null
  document.body.innerHTML = ''
  setApiBase(undefined)
  connectionEpoch.value = 0
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe('名称设置卡 · 真实线路上的 400 提示', () => {
  // [后端 reason, 后端 field, 期望提示]：reason 取自 src/brand/names.py 的 NameValidationError
  const REASONS: Array<[string, string | null, string]> = [
    ['not_string', 'ai_name', 'AI 名必须是文本。'],
    ['empty', 'user_name', '用户名不能为空。'],
    ['too_long', 'ai_name', 'AI 名长度超过 32 个字符。'],
    ['forbidden_character', 'user_name', '用户名含有不允许的字符（换行、控制字符、花括号、/ 或 \\）。'],
    ['reserved', 'ai_name', 'AI 名不能是“.”或“..”。'],
    ['same_as_ai_name', 'user_name', 'AI 名与用户名不能相同。'],
    ['empty_request', null, '请至少填写一个名称。'],
    ['某个以后才新增的原因码', 'ai_name', 'AI 名格式不符合要求。'],
  ]

  it.each(REASONS)('invalid_name / %s：按字段与原因给出中文提示，不刷新品牌', async (reason, field, expected) => {
    putReplies.push(() => json({ error: 'invalid_name', field, reason }, 400))
    const host = mount()

    await renameAndSave(host)

    await vi.waitFor(() => expect(errorText(host)).toBe(expected), { timeout: 2000 })
    expect(configBrandCalls).toBe(0)
  })

  it('400 invalid_content（请求体形状有误）不是名称问题：提示请求格式，不说名称格式不符', async () => {
    putReplies.push(() => json({ error: 'invalid_content' }, 400))
    const host = mount()

    await renameAndSave(host)

    await vi.waitFor(() => expect(errorText(host)).toBe('请求格式有误，请刷新后重试。'), { timeout: 2000 })
  })

  it('400 但应答体读不出来（网关的 HTML 页）：同样提示请求格式有误', async () => {
    putReplies.push(() => new Response('<html>bad request</html>', {
      status: 400, headers: { 'content-type': 'text/html' },
    }))
    const host = mount()

    await renameAndSave(host)

    await vi.waitFor(() => expect(errorText(host)).toBe('请求格式有误，请刷新后重试。'), { timeout: 2000 })
  })
})

describe('名称设置卡 · 保存遇到版本冲突（409）', () => {
  const CONFLICT_MESSAGE = '名称已被其他地方修改，请确认后重试。'

  function conflict(): Response {
    return json({ error: 'names_revision_conflict', current_revision: 5 }, 409)
  }

  it('刷新读到了版本号：以刷新读到的为准（它更新），409 应答体里的只补缺口', async () => {
    putReplies.push(conflict) // 应答体说当前是 5
    configBrand = () => brandConfig(7) // 之后又有人改过，刷新读到的是 7
    const host = mount()

    await renameAndSave(host)

    await vi.waitFor(() => expect(errorText(host)).toBe(CONFLICT_MESSAGE), { timeout: 2000 })
    expect(brand.value.names_revision).toBe(7)

    putReplies.push(() => brandConfig(8))
    clickSave(host)
    await vi.waitFor(() => expect(puts).toHaveLength(2), { timeout: 2000 })
    expect(puts[1].expected_revision).toBe(7)
  })

  // ── 重新读取品牌信息（loadBrand）前面几步（brand.json、形象配置、头像探测）都是没有超时的
  //    裸 fetch：挂死的不是名称请求，保存键也不能一直忙着 ──

})

describe('名称设置卡 · 保存成功后刷新品牌信息', () => {
  // 保存成功后卡等品牌 store 重新读完（loadBrand）才提示「已保存」，顶栏与聊天里的名字、头像随之
  // 更新；但 loadBrand 前面几步（brand.json、形象配置、头像探测）是没有超时的裸 fetch，挂死时
  // 保存键不能一直忙着，成功的保存也不能一直没有提示
  const SAVED_MESSAGE = '已保存。'

  it('刷新在 5 秒内读完：提示等到它读完才出现，5 秒的等待上限计时器随之清掉，不留残余', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    putReplies.push(() => savedNames('新名字', 4))
    let releaseBrandJson: () => void = () => {}
    brandJson = () => new Promise<Response>((resolve) => {
      releaseBrandJson = () => resolve(defaultBrandJson())
    })
    const host = mount()
    const saveButton = host.querySelector('[data-testid="brand-name-save"]') as HTMLButtonElement

    await renameAndSave(host)
    await advanceUntil(() => brandJsonCalls > 0)
    await vi.advanceTimersByTimeAsync(3000) // 读得慢，但没到 5 秒：还在等它读完
    expect(saveButton.disabled).toBe(true)
    expect(noticeText(host)).toBeNull()

    releaseBrandJson()
    await advanceUntil(() => brand.value.names_revision === 5) // 后台补拉版本号的请求也已读完（它自己的超时计时器同样清掉）
    await advanceUntil(() => noticeText(host) !== null)
    expect(noticeText(host)).toBe(SAVED_MESSAGE)
    expect(saveButton.disabled).toBe(false)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('补拉版本号的请求（GET /config/brand）挂起：保存成功后不等它，提示照常出现', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    putReplies.push(() => savedNames('新名字', 4))
    configBrand = hangUntilAborted // 只有它挂死；brand.json 等品牌主链路正常
    const host = mount()
    const saveButton = host.querySelector('[data-testid="brand-name-save"]') as HTMLButtonElement

    await renameAndSave(host)
    // 每一步只推进 0 ms：任何一个 5 秒的计时器（等待上限、补拉请求自己的超时）都没有到点
    await advanceUntil(() => noticeText(host) !== null)

    expect(noticeText(host)).toBe(SAVED_MESSAGE)
    expect(saveButton.disabled).toBe(false)
    expect(configBrandCalls).toBe(1) // 补拉请求在后台挂着，没有人等它
  })

  // ── 等待刷新期间连接档案被切换：保存成功的应答属于旧后端，不能写进新连接的输入框，也不能提示
  //    「已保存」（409 分支同样检查，见上一组）；输入框改为跟随新连接的品牌 store ──

  function newConnectionBrand(): Response {
    return json({ ai_name: '新后端的名字', user_name: '新后端的用户', app_title: '新后端的名字' })
  }

  it.each([
    ['连接代次变了', () => { connectionEpoch.value += 1 }],
    ['后端地址变了', () => setApiBase('http://other.test')],
  ] as Array<[string, () => void]>)('等待刷新期间连接档案被切换（%s）：旧后端的应答不写进输入框、不提示「已保存」，输入框跟随新连接的品牌信息', async (_what, switchProfile) => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    putReplies.push(() => savedNames('旧后端的新名字', 4))
    // 旧连接的品牌读取（第一次 brand.json）一直挂着；新连接的读取立刻读完
    brandJson = () => (brandJsonCalls === 1 ? new Promise<Response>(() => {}) : newConnectionBrand())
    const host = mount()

    await renameAndSave(host, '旧后端的新名字')
    await advanceUntil(() => brandJsonCalls === 1)
    await vi.advanceTimersByTimeAsync(2000)
    switchProfile()
    void loadBrand() // App.vue 的 watch(connectionEpoch) 在真实应用里做的事：按新连接重新读取品牌
    await advanceUntil(() => brand.value.ai_name === '新后端的名字')

    await vi.advanceTimersByTimeAsync(3000) // 满 5 秒：旧后端那次读取仍没有结果，不再等
    await advanceUntil(() => !saveButtonOf(host).disabled)
    await nextTick()
    expect(noticeText(host)).toBeNull()
    expect(errorText(host)).toBeNull()
    expect(aiInputOf(host).value).toBe('新后端的名字')
    expect(userInputOf(host).value).toBe('新后端的用户')
  })

  it('等待刷新期间连接档案被切换、到点时新连接的品牌读取还没读完：输入框不留旧后端的应答，读完后跟随新连接', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    putReplies.push(() => savedNames('旧后端的新名字', 4))
    let releaseNewBrand: () => void = () => {}
    brandJson = () => (brandJsonCalls === 1
      ? new Promise<Response>(() => {})
      : new Promise<Response>((resolve) => { releaseNewBrand = () => resolve(newConnectionBrand()) }))
    const host = mount()

    await renameAndSave(host, '旧后端的新名字')
    await advanceUntil(() => brandJsonCalls === 1)
    await vi.advanceTimersByTimeAsync(2000)
    setApiBase('http://other.test')
    void loadBrand()
    await advanceUntil(() => brandJsonCalls === 2)

    await vi.advanceTimersByTimeAsync(3000) // 满 5 秒：新连接的读取也还没有结果
    await advanceUntil(() => !saveButtonOf(host).disabled)
    await nextTick()
    expect(noticeText(host)).toBeNull()
    expect(aiInputOf(host).value).toBe(brand.value.ai_name) // 跟随 store（新连接的读取还没落地：回退名字）
    expect(aiInputOf(host).value).not.toBe('旧后端的新名字')

    releaseNewBrand()
    await advanceUntil(() => brand.value.ai_name === '新后端的名字')
    await nextTick()
    expect(aiInputOf(host).value).toBe('新后端的名字') // 输入框已放开，之后跟随 store
  })
})

describe('名称设置卡 · 保存期间的输入框', () => {
  // 保存期间（含保存之后等品牌 store 重新读完的那段）输入框锁住，也不跟随品牌 store：loadBrand 一开始
  // 就把 store 整体重置成回退名字，没编辑过的输入框会跟着显示回退名字
  const CONFLICT_MESSAGE = '名称已被其他地方修改，请确认后重试。'

  it('保存期间两个输入框都不可编辑，到点后恢复：等待中的输入不会被到点写回的落账名字悄悄覆盖', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    putReplies.push(() => savedNames('新名字', 4))
    brandJson = () => new Promise<Response>(() => {})
    const host = mount()
    expect(aiInputOf(host).disabled).toBe(false)

    await renameAndSave(host)
    await advanceUntil(() => brandJsonCalls > 0)
    await vi.advanceTimersByTimeAsync(2000)
    expect(aiInputOf(host).disabled).toBe(true)
    expect(userInputOf(host).disabled).toBe(true)

    await vi.advanceTimersByTimeAsync(3000)
    await advanceUntil(() => noticeText(host) !== null)
    await nextTick()
    expect(aiInputOf(host).disabled).toBe(false)
    expect(userInputOf(host).disabled).toBe(false)
    expect(aiInputOf(host).value).toBe('新名字')
  })

  // ── 保存失败：回到保存之前的状态（编辑过的继续保留文字，没编辑过的继续跟随品牌 store） ──

  it.each([
    ['没改内容', false],
    ['改过内容', true],
  ] as Array<[string, boolean]>)('%s就保存、被拒绝（400）：输入框重新可用，且保持保存之前的跟随状态', async (_what, edited) => {
    putReplies.push(() => json({ error: 'invalid_name', field: 'ai_name', reason: 'empty' }, 400))
    const host = mount()

    if (edited) await renameAndSave(host, '被拒绝的名字')
    else clickSave(host)
    await vi.waitFor(() => expect(errorText(host)).toBe('AI 名不能为空。'), { timeout: 2000 })
    await nextTick()
    expect(aiInputOf(host).disabled).toBe(false)

    brand.value = { ...brand.value, ai_name: '别处读到的名字' } // 品牌 store 之后又变了（例如切换了连接）
    await nextTick()
    expect(aiInputOf(host).value).toBe(edited ? '被拒绝的名字' : '别处读到的名字')
  })

  function foundElsewhere(): Response {
    return json({ ai_name: '别处改的名字', user_name: '测试用户', app_title: '别处改的名字' })
  }

})
