/** 麦克风采集：AudioWorklet 优先，失败时降级 ScriptProcessor；统一产出 512 样本帧。 */

import { ref, type Ref } from 'vue'
import { Pcm16Resampler } from './resample'

export const CAPTURE_FRAME_SAMPLES = 512
const WORKLET_FILE = 'audio-capture-worklet.js'
const WORKLET_PROCESSOR = 'audio-capture-processor'
const SCRIPT_BUFFER_SIZE = 4096

export interface AudioCaptureOptions {
  sampleRate: number
  onFrame: (pcm: Int16Array) => void
}

export interface AudioCapture {
  start(): Promise<void>
  stop(): Promise<void>
  sampleRate: Ref<number>
}

function audioContextCtor(): typeof AudioContext | null {
  const global = globalThis as unknown as {
    AudioContext?: typeof AudioContext
    webkitAudioContext?: typeof AudioContext
  }
  return global.AudioContext ?? global.webkitAudioContext ?? null
}

function workletNodeCtor(): typeof AudioWorkletNode | null {
  const global = globalThis as unknown as { AudioWorkletNode?: typeof AudioWorkletNode }
  return typeof global.AudioWorkletNode === 'function' ? global.AudioWorkletNode : null
}

export function audioWorkletSupported(): boolean {
  return workletNodeCtor() !== null && audioContextCtor() !== null
}

function workletUrl(): string {
  const base = import.meta.env.BASE_URL || '/'
  const anchor = typeof location !== 'undefined' ? location.href : 'http://localhost/'
  return new URL(`${base.endsWith('/') ? base : `${base}/`}${WORKLET_FILE}`, anchor).toString()
}

function floatToInt16(value: number): number {
  const clamped = value > 1 ? 1 : value < -1 ? -1 : value
  return Math.round(clamped * 32767)
}

export function useAudioCapture(options: AudioCaptureOptions): AudioCapture {
  const sampleRate = ref(options.sampleRate)
  let media: MediaStream | null = null
  let context: AudioContext | null = null
  let source: MediaStreamAudioSourceNode | null = null
  let worklet: AudioWorkletNode | null = null
  let processor: ScriptProcessorNode | null = null
  let running = false
  let generation = 0
  let carry = new Int16Array(CAPTURE_FRAME_SAMPLES)
  let carryLength = 0
  let scriptPcm = new Int16Array(SCRIPT_BUFFER_SIZE)
  let scriptLength = 0
  let resampler: Pcm16Resampler | null = null

  function emitSamples(samples: Int16Array): void {
    if (!running) return
    let offset = 0
    while (offset < samples.length) {
      const count = Math.min(CAPTURE_FRAME_SAMPLES - carryLength, samples.length - offset)
      carry.set(samples.subarray(offset, offset + count), carryLength)
      carryLength += count
      offset += count
      if (carryLength === CAPTURE_FRAME_SAMPLES) {
        const frame = carry
        carry = new Int16Array(CAPTURE_FRAME_SAMPLES)
        carryLength = 0
        options.onFrame(frame)
      }
    }
  }

  function emit(frame: Int16Array): void {
    if (!running) return
    emitSamples(resampler ? resampler.process(frame) : frame)
  }

  function onWorkletMessage(event: MessageEvent): void {
    const data = event.data as unknown
    if (data instanceof Int16Array) emit(data)
    else if (data instanceof ArrayBuffer) emit(new Int16Array(data))
  }

  function onScriptProcess(event: AudioProcessingEvent): void {
    if (!running) return
    const input = event.inputBuffer.getChannelData(0)
    if (input.length > scriptPcm.length) scriptPcm = new Int16Array(input.length)
    for (let i = 0; i < input.length; i++) scriptPcm[scriptLength++] = floatToInt16(input[i])
    const frame = scriptPcm.slice(0, scriptLength)
    scriptLength = 0
    emit(frame)
  }

  async function tryWorklet(audio: AudioContext, input: MediaStreamAudioSourceNode): Promise<boolean> {
    const Node = workletNodeCtor()
    const module = audio.audioWorklet
    if (!Node || !module || typeof module.addModule !== 'function') return false
    try {
      await module.addModule(workletUrl())
      const node = new Node(audio, WORKLET_PROCESSOR, {
        numberOfInputs: 1,
        numberOfOutputs: 1,
        channelCount: 1,
      })
      node.port.onmessage = onWorkletMessage
      input.connect(node)
      node.connect(audio.destination)
      worklet = node
      return true
    } catch {
      return false
    }
  }

  function startScript(audio: AudioContext, input: MediaStreamAudioSourceNode): void {
    const node = audio.createScriptProcessor(SCRIPT_BUFFER_SIZE, 1, 1)
    node.onaudioprocess = onScriptProcess
    input.connect(node)
    node.connect(audio.destination)
    processor = node
  }

  function teardown(): void {
    running = false
    if (worklet) {
      try {
        worklet.port.postMessage('stop')
      } catch { /* 端口已关闭 */ }
      worklet.port.onmessage = null
      try { worklet.disconnect() } catch { /* 已断开 */ }
      worklet = null
    }
    if (processor) {
      processor.onaudioprocess = null
      try { processor.disconnect() } catch { /* 已断开 */ }
      processor = null
    }
    if (source) {
      try { source.disconnect() } catch { /* 已断开 */ }
      source = null
    }
    if (media) {
      for (const track of media.getTracks()) {
        try { track.stop() } catch { /* 已停止 */ }
      }
      media = null
    }
    if (context) {
      const old = context
      context = null
      void old.close().catch(() => undefined)
    }
    carry = new Int16Array(CAPTURE_FRAME_SAMPLES)
    carryLength = 0
    scriptLength = 0
    resampler = null
  }

  async function start(): Promise<void> {
    if (running) return
    const current = ++generation
    const devices = navigator.mediaDevices
    const Ctor = audioContextCtor()
    if (!devices || typeof devices.getUserMedia !== 'function' || !Ctor) {
      throw new Error('当前 WebView 不支持麦克风采集')
    }
    const stream = await devices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    })
    if (current !== generation) {
      for (const track of stream.getTracks()) track.stop()
      return
    }
    media = stream
    const audio = new Ctor({ sampleRate: options.sampleRate })
    context = audio
    sampleRate.value = audio.sampleRate || options.sampleRate
    resampler = new Pcm16Resampler(sampleRate.value, options.sampleRate)
    source = audio.createMediaStreamSource(stream)
    running = true
    const installed = await tryWorklet(audio, source)
    if (current !== generation) {
      teardown()
      return
    }
    if (!installed) startScript(audio, source)
  }

  async function stop(): Promise<void> {
    generation += 1
    teardown()
  }

  return { start, stop, sampleRate }
}
