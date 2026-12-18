import { createApp, h } from 'vue'
import { afterEach, describe, expect, it } from 'vitest'

import VoiceInterruptButton from '../src/components/VoiceInterruptButton.vue'
import { parseStreamFrame } from '../src/ws/stream'

function mountButton(props: { visible: boolean; pending: boolean }) {
  const host = document.createElement('div')
  document.body.appendChild(host)
  const events: string[] = []
  const app = createApp({
    render: () =>
      h(VoiceInterruptButton, {
        ...props,
        onInterrupt: () => events.push('interrupt'),
      }),
  })
  app.mount(host)
  return { host, app, events }
}

afterEach(() => {
  document.body.innerHTML = ''
})

describe('语音插话入口', () => {
  it('可见时可点击并发出一次打断，不提前声称已取消', () => {
    const { host, events } = mountButton({ visible: true, pending: false })
    const button = host.querySelector('[data-testid="chat-interrupt-speech"]') as HTMLButtonElement
    expect(button).toBeTruthy()
    expect(button.disabled).toBe(false)
    expect(host.textContent).not.toContain('已打断')

    button.click()
    expect(events).toEqual(['interrupt'])
  })

  it('等待服务端确认时禁用并显示「打断中…」', () => {
    const { host } = mountButton({ visible: true, pending: true })
    const button = host.querySelector('[data-testid="chat-interrupt-speech"]') as HTMLButtonElement
    expect(button.disabled).toBe(true)
    expect(host.textContent).toContain('打断中')
    expect(host.textContent).not.toContain('已打断')
  })

  it('未在播放时不渲染入口', () => {
    const { host } = mountButton({ visible: false, pending: false })
    expect(host.querySelector('[data-testid="chat-interrupt-speech"]')).toBeNull()
  })
})

describe('音频帧代次字段', () => {
  it('audio_chunk / audio / audio_done 帧带出 speech_id 与代次 generation', () => {
    const chunk = parseStreamFrame(
      JSON.stringify({
        type: 'audio_chunk',
        speech_id: 'spk_1',
        generation: 4,
        seq: 0,
        sample_rate: 16000,
        channels: 1,
        encoding: 'pcm16',
      }),
    )
    expect(chunk.audioChunk).toMatchObject({
      speechId: 'spk_1',
      generation: 4,
      seq: 0,
    })

    const done = parseStreamFrame(
      JSON.stringify({ type: 'audio_done', speech_id: 'spk_1', generation: 4, seq: 0 }),
    )
    expect(done.audioDone).toMatchObject({ speechId: 'spk_1', generation: 4 })

    const audio = parseStreamFrame(
      JSON.stringify({ type: 'audio', asset_id: 'ast_1', speech_id: 'spk_1',
        generation: 4, seq: 0 }),
    )
    expect(audio.audio).toMatchObject({ assetId: 'ast_1', speechId: 'spk_1',
      generation: 4, seq: 0 })
  })

  it('没带 speech_id 的 audio 帧整帧忽略，聊天里不会冒出孤立的语音条', () => {
    const parsed = parseStreamFrame(JSON.stringify({ type: 'audio', asset_id: 'ast_1', seq: 0 }))
    expect(parsed).toEqual({})
  })
})
