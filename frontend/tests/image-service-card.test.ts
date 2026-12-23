import { createApp } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { apiRequest } from '../src/api/client'
import ImageServiceCard from '../src/views/settings/ImageServiceCard.vue'

vi.mock('../src/api/client', () => ({
  apiRequest: vi.fn(),
}))

const mockedRequest = vi.mocked(apiRequest)
const mountedApps: Array<{ unmount: () => void }> = []

function mountCard(): { host: HTMLElement; app: { unmount: () => void } } {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const app = createApp(ImageServiceCard)
  app.mount(host)
  mountedApps.push(app)
  return { host, app }
}

async function flush(): Promise<void> {
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
  await new Promise((resolve) => setTimeout(resolve, 0))
  for (let index = 0; index < 8; index += 1) await Promise.resolve()
}

const loadedPayload = {
  providers: [
    {
      name: 'bailian',
      vendor: 'bailian_wanx',
      vendor_ok: true,
      base_url: 'https://dashscope.aliyuncs.com/api/v1',
      api_key_set: true,
    },
  ],
  available_vendors: ['bailian_wanx', 'openai_images'],
  binding: 'bailian/wanx2.1-t2i-turbo',
}

beforeEach(() => {
  mockedRequest.mockReset()
})

afterEach(() => {
  for (const app of mountedApps.splice(0)) app.unmount()
  document.body.innerHTML = ''
})

describe('ImageServiceCard', () => {
  it('展示生图渠道与当前绑定，保存新绑定走 /config/image/binding', async () => {
    mockedRequest.mockResolvedValueOnce(loadedPayload)
    const { host } = mountCard()
    await flush()

    expect(host.textContent).toContain('bailian')
    expect(host.textContent).toContain('bailian_wanx')
    expect(host.textContent).toContain('当前绑定：bailian/wanx2.1-t2i-turbo')
    expect(host.textContent).toContain('主对话模型在模型库里的输出勾了「图片」')

    const modelInput = host.querySelector('input[placeholder^="模型名"]') as HTMLInputElement
    modelInput.value = 'wanx-v1'
    modelInput.dispatchEvent(new Event('input'))
    await flush()
    const save = [...host.querySelectorAll('button')].find(
      (button) => button.textContent?.trim() === '保存',
    ) as HTMLButtonElement
    mockedRequest.mockResolvedValueOnce({ binding: 'bailian/wanx-v1', status: 'ok' })
    save.click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith(
      'PUT', 'config/image/binding', { model: 'bailian/wanx-v1' })
    expect(host.textContent).toContain('当前绑定：bailian/wanx-v1')
  })

  it('添加生图渠道提交名称、厂商、地址与密钥', async () => {
    mockedRequest.mockResolvedValueOnce(loadedPayload)
    const { host } = mountCard()
    await flush()

    const add = [...host.querySelectorAll('button')].find(
      (button) => button.textContent?.includes('添加生图渠道'),
    ) as HTMLButtonElement
    add.click()
    await flush()

    const inputs = [...host.querySelectorAll('input')] as HTMLInputElement[]
    const nameInput = inputs.find((input) => input.placeholder.includes('bailian'))!
    const urlInput = inputs.find((input) => input.placeholder.startsWith('https://'))!
    const keyInput = inputs.find((input) => input.type === 'password')!
    const vendorSelect = host.querySelector('select') as HTMLSelectElement
    nameInput.value = 'compat'
    nameInput.dispatchEvent(new Event('input'))
    vendorSelect.value = 'openai_images'
    vendorSelect.dispatchEvent(new Event('change'))
    urlInput.value = 'https://images.test/v1'
    urlInput.dispatchEvent(new Event('input'))
    keyInput.value = 'image-key'
    keyInput.dispatchEvent(new Event('input'))
    await flush()

    mockedRequest.mockResolvedValueOnce({ name: 'compat', status: 'created' })
    mockedRequest.mockResolvedValueOnce(loadedPayload)
    const submit = [...host.querySelectorAll('button')].find(
      (button) => button.textContent?.trim() === '添加渠道',
    ) as HTMLButtonElement
    submit.click()
    await flush()

    expect(mockedRequest).toHaveBeenCalledWith('POST', 'config/image/providers', {
      name: 'compat',
      vendor: 'openai_images',
      base_url: 'https://images.test/v1',
      api_key: 'image-key',
    })
  })
})
