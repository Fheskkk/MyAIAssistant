import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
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
})

afterEach(() => {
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
})
