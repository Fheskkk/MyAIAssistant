import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest, setApiBase } from '../src/api/client'
import { channelModelsCacheFor, fetchChannelModels } from '../src/stores/modelChannels'
import SpeechServiceCard from '../src/views/settings/SpeechServiceCard.vue'

vi.mock('../src/api/client', async () => {
  const actual = await vi.importActual<typeof import('../src/api/client')>('../src/api/client')
  return { ...actual, apiRequest: vi.fn() }
})

const mockedRequest = vi.mocked(apiRequest)

async function flush(): Promise<void> {
  for (let index = 0; index < 20; index += 1) await Promise.resolve()
}

beforeEach(() => {
  mockedRequest.mockReset()
  setApiBase('http://assistant.test')
})

afterEach(() => {
  setApiBase(undefined)
  document.body.innerHTML = ''
})

describe('渠道模型清单', () => {
  it('按后端 {models:[...]} 的响应读出清单，空串和非字符串项被忽略', async () => {
    mockedRequest.mockResolvedValueOnce({ models: ['qwen-plus', '', 7, 'qwen-max'] })
    const cache = channelModelsCacheFor(undefined)

    await fetchChannelModels(cache, 'dashscope')

    expect(mockedRequest).toHaveBeenCalledWith('GET', 'config/providers/dashscope/models')
    expect(cache.models.dashscope, '渠道模型清单应读出两个有效模型名').toEqual(['qwen-plus', 'qwen-max'])
    expect(cache.state.dashscope).toBe('settled')
  })
})

describe('语音服务卡', () => {
  it('显示后端当前返回的语音渠道、可添加的厂商和合成参数', async () => {
    mockedRequest.mockImplementation(async (_method: string, path: string) => {
      if (path === 'config/speech/providers') {
        return {
          providers: [{
            name: 'dashscope', vendor_ok: true, base_url: 'https://dashscope.example/v1',
            api_key_set: true, env_var: 'DASHSCOPE_API_KEY', source: 'tracked',
          }],
          available_vendors: ['dashscope', 'openai'],
        }
      }
      if (path === 'config/speech/roles') {
        return { roles: { tts: 'dashscope/cosyvoice-v1', asr: 'dashscope/paraformer-v2' } }
      }
      if (path === 'config/speech/params') {
        return { params: { tts: { voice: 'longxiaochun', format: 'mp3', sample_rate: 24000 } } }
      }
      throw new Error(`unexpected path: ${path}`)
    })
    const host = document.createElement('div')
    document.body.appendChild(host)
    const app = createApp(SpeechServiceCard)
    app.mount(host)
    await flush()

    expect(host.textContent, '应显示语音渠道名').toContain('dashscope')
    expect(host.textContent, '应显示密钥已设状态').toContain('密钥已设')
    const field = (label: string): string =>
      (host.querySelector(`input[aria-label="${label}"]`) as HTMLInputElement | null)?.value ?? '(没有这个输入框)'
    expect(field('voice'), '合成参数 voice').toBe('longxiaochun')
    expect(field('format'), '合成参数 format').toBe('mp3')
    expect(field('sample_rate'), '合成参数 sample_rate').toBe('24000')

    const addButton = [...host.querySelectorAll('button')].find((b) => b.textContent?.includes('添加语音渠道'))
    addButton?.dispatchEvent(new Event('click'))
    await flush()
    const vendors = [...host.querySelectorAll('select option')].map((option) => option.textContent?.trim())
    expect(vendors, '厂商下拉应列出后端给出的可添加厂商').toEqual(expect.arrayContaining(['dashscope', 'openai']))

    app.unmount()
  })

  async function mountSpeechCard(): Promise<{ host: HTMLElement; app: ReturnType<typeof createApp> }> {
    mockedRequest.mockImplementation(async (_method: string, path: string) => {
      if (path === 'config/speech/providers') return { providers: [], available_vendors: ['dashscope', 'deepseek'] }
      if (path === 'config/speech/roles') return { roles: { tts: '', asr: 'deepseek/asr' } }
      if (path === 'config/speech/params') return { params: { tts: {} } }
      throw new Error(`unexpected path: ${path}`)
    })
    const host = document.createElement('div')
    document.body.appendChild(host)
    const app = createApp(SpeechServiceCard)
    app.mount(host)
    await flush()
    return { host, app }
  }

  function selectAsrFile(host: HTMLElement, name = 'sample.wav'): void {
    const input = host.querySelector('[data-testid="asr-test-file"]') as HTMLInputElement
    const file = new File([new Uint8Array(2048)], name, { type: 'audio/wav' })
    Object.defineProperty(input, 'files', { value: [file], configurable: true })
    input.dispatchEvent(new Event('change'))
  }

  it('识别测试：选择音频文件调用识别自检接口并展示识别出的文字', async () => {
    const { host, app } = await mountSpeechCard()
    const fetchMock = vi.fn(async () => new Response(
      JSON.stringify({ text: '明天下午三点开会', empty: false }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    ))
    vi.stubGlobal('fetch', fetchMock)
    try {
      selectAsrFile(host)
      await vi.waitFor(() => {
        expect(host.querySelector('[data-testid="asr-test-success"]')?.textContent ?? '').toContain('明天下午三点开会')
      })
      expect(fetchMock).toHaveBeenCalledTimes(1)
      const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
      expect(url).toContain('/config/speech/asr/test')
      expect(String(url)).not.toContain('/audio')
      expect(init.method).toBe('POST')
    } finally {
      vi.unstubAllGlobals()
      app.unmount()
    }
  })

  it('识别测试：密钥错误显示上游真实原因；空结果显示未听清而不混同为失败', async () => {
    const { host, app } = await mountSpeechCard()
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(
        JSON.stringify({ error: 'asr_auth_failed', detail: 'API Key 无效或没有权限，请检查语音识别渠道的密钥' }),
        { status: 502, headers: { 'Content-Type': 'application/json' } },
      ))
      .mockResolvedValueOnce(new Response(
        JSON.stringify({ text: '', empty: true, message: '识别服务已连通，但没有听出有效说话声' }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      ))
    vi.stubGlobal('fetch', fetchMock)
    try {
      selectAsrFile(host)
      await vi.waitFor(() => {
        expect(host.querySelector('[data-testid="asr-test-error"]')?.textContent ?? '').toContain('API Key 无效')
      })
      expect(host.querySelector('[data-testid="asr-test-success"]')).toBeNull()

      selectAsrFile(host)
      await vi.waitFor(() => {
        expect(host.querySelector('[data-testid="asr-test-empty"]')?.textContent ?? '').toContain('没有听出有效说话声')
      })
      expect(host.querySelector('[data-testid="asr-test-error"]'), '空结果属于已连通但未听清，不应残留上一条失败红条').toBeNull()
    } finally {
      vi.unstubAllGlobals()
      app.unmount()
    }
  })

  it('识别测试：现场录一段声音编码为 WAV 后调用自检接口', async () => {
    const track = { stop: vi.fn() }
    vi.stubGlobal('navigator', {
      ...navigator,
      mediaDevices: { getUserMedia: vi.fn(async () => ({ getTracks: () => [track] })) },
    })
    class FakeAudioContext {
      static last: FakeAudioContext | null = null
      destination = {}
      audioFn: ((e: unknown) => void) | null = null
      constructor(_opts?: unknown) { FakeAudioContext.last = this }
      createMediaStreamSource() { return { connect: vi.fn(), disconnect: vi.fn() } }
      createScriptProcessor() {
        const self = this
        return {
          connect: vi.fn(),
          disconnect: vi.fn(),
          set onaudioprocess(fn: ((e: unknown) => void) | null) { self.audioFn = fn },
          get onaudioprocess() { return self.audioFn },
        }
      }
      close() { return Promise.resolve() }
    }
    vi.stubGlobal('AudioContext', FakeAudioContext)
    const fetchMock = vi.fn(async () => new Response(
      JSON.stringify({ text: '现场录音测试成功', empty: false }),
      { status: 200, headers: { 'Content-Type': 'application/json' } },
    ))
    vi.stubGlobal('fetch', fetchMock)
    try {
      const { host, app } = await mountSpeechCard()
      try {
        const btn = host.querySelector('[data-testid="asr-test-record"]') as HTMLButtonElement
        btn.click()
        await vi.waitFor(() => expect(btn.textContent).toContain('停止并识别'))
        FakeAudioContext.last?.audioFn?.({ inputBuffer: { getChannelData: () => new Float32Array(4096).fill(0.3) } })
        FakeAudioContext.last?.audioFn?.({ inputBuffer: { getChannelData: () => new Float32Array(4096).fill(0.3) } })
        btn.click()
        await vi.waitFor(() => {
          expect(host.querySelector('[data-testid="asr-test-success"]')?.textContent ?? '').toContain('现场录音测试成功')
        })
        const init = (fetchMock.mock.calls[0] as unknown[])[1] as RequestInit
        const raw = new TextDecoder('latin1').decode(init.body as Uint8Array)
        expect(raw).toContain('filename="asr-test.wav"')
        expect(raw).toContain('RIFF')
        expect(track.stop).toHaveBeenCalled()
      } finally {
        app.unmount()
      }
    } finally {
      vi.unstubAllGlobals()
    }
  })
})
