/**
 * useAudioCapture ——麦克风 PCM16 帧流采集（/
 *：useVoiceInput 的采集半边拆出，产 512 样本 Int16 帧流）。
 *
 * 双模同形帧流：
 * - worklet（主路）：audioWorklet.addModule(public/audio-capture-worklet.js，相对 base URL——
 *    相对 base 约定) → AudioWorkletNode('audio-capture-processor')，处理器线程内分帧，
 *   port 消息即一帧 Int16Array(512)；
 * - script（降级）：audioWorklet / AudioWorkletNode 缺席或装载失败 → ScriptProcessor(4096)
 *   onaudioprocess（属性形态——测试替身双通道派发中只有属性形态携 inputBuffer），主线程
 *   Float32 → Int16 后重切为同样的 512 样本帧。
 * AudioContext 以 { sampleRate } 构造（16kHz 进场由采集侧保证，不重采样）；全局构造器
 * 运行时取用（测试替身经全局换装命中）。stop 后零新帧并释放麦克风轨。
 */
import { ref, type Ref } from 'vue'

export type CaptureMode = 'worklet' | 'script'

export interface AudioCaptureOptions {
  sampleRate: number
  onFrame: (pcm: Int16Array) => void
}

export interface AudioCapture {
  start(): Promise<void>
  stop(): Promise<void>
  mode: Ref<CaptureMode>
  /** 实际采集采样率（AudioContext.sampleRate；未启动 = 请求值） */
  sampleRate: Ref<number>
}

/** 每帧样本数（16kHz 下 32ms——worklet 处理器同值） */
export const CAPTURE_FRAME_SAMPLES = 512
const WORKLET_FILE = 'audio-capture-worklet.js'
const WORKLET_PROCESSOR = 'audio-capture-processor'
const SCRIPT_BUFFER_SIZE = 4096

function audioContextCtor(): typeof AudioContext | null {
  const g = globalThis as unknown as {
    AudioContext?: typeof AudioContext
    webkitAudioContext?: typeof AudioContext
  }
  return g.AudioContext ?? g.webkitAudioContext ?? null
}

function workletNodeCtor(): typeof AudioWorkletNode | null {
  const g = globalThis as unknown as { AudioWorkletNode?: typeof AudioWorkletNode }
  return typeof g.AudioWorkletNode === 'function' ? g.AudioWorkletNode : null
}

/** worklet 脚本 URL：vite base（'./' 相对产物）以当前文档为锚解析为绝对 URL */
function workletUrl(): string {
  const base = import.meta.env.BASE_URL || '/'
  const anchor = typeof location !== 'undefined' ? location.href : 'http://localhost/'
  return new URL(`${base.endsWith('/') ? base : `${base}/`}${WORKLET_FILE}`, anchor).toString()
}

/** 当前环境是否具备 AudioWorklet 采集能力（ChatView 据此选流式会话 / 整段上传） */
export function audioWorkletSupported(): boolean {
  return workletNodeCtor() !== null && audioContextCtor() !== null
}

function floatToInt16(s: number): number {
  const v = s > 1 ? 1 : s < -1 ? -1 : s
  return Math.round(v * 32767)
}

export function useAudioCapture(opts: AudioCaptureOptions): AudioCapture {
  const mode = ref<CaptureMode>('worklet')
  const sampleRate = ref<number>(opts.sampleRate)
  let media: MediaStream | null = null
  let ctx: AudioContext | null = null
  let source: MediaStreamAudioSourceNode | null = null
  let workletNode: AudioWorkletNode | null = null
  let processor: ScriptProcessorNode | null = null
  let running = false
  /** 启动代际：start 进行中被 stop → 续延作废并释放 */
  let generation = 0
  // script 降级路径的重切缓冲
  let carry = new Int16Array(CAPTURE_FRAME_SAMPLES)
  let carryLen = 0

  function emit(frame: Int16Array): void {
    if (!running) return
    opts.onFrame(frame)
  }

  function onWorkletMessage(ev: MessageEvent): void {
    const data = ev.data as unknown
    if (data instanceof Int16Array) emit(data)
    else if (data instanceof ArrayBuffer) emit(new Int16Array(data))
  }

  function onScriptProcess(ev: AudioProcessingEvent): void {
    if (!running) return
    const input = ev.inputBuffer.getChannelData(0)
    for (let i = 0; i < input.length; i++) {
      carry[carryLen++] = floatToInt16(input[i])
      if (carryLen === CAPTURE_FRAME_SAMPLES) {
        const frame = carry
        carry = new Int16Array(CAPTURE_FRAME_SAMPLES)
        carryLen = 0
        emit(frame)
      }
    }
  }

  async function tryWorklet(c: AudioContext, src: MediaStreamAudioSourceNode): Promise<boolean> {
    const Node = workletNodeCtor()
    const worklet = (c as unknown as { audioWorklet?: AudioWorklet }).audioWorklet
    if (!Node || !worklet || typeof worklet.addModule !== 'function') return false
    try {
      await worklet.addModule(workletUrl())
      const node = new Node(c, WORKLET_PROCESSOR, { numberOfInputs: 1, numberOfOutputs: 1, channelCount: 1 })
      node.port.onmessage = onWorkletMessage
      src.connect(node)
      node.connect(c.destination)
      workletNode = node
      return true
    } catch (e) {
      console.debug('[capture] AudioWorklet 不可用，降级 ScriptProcessor', e)
      return false
    }
  }

  function startScript(c: AudioContext, src: MediaStreamAudioSourceNode): void {
    const proc = c.createScriptProcessor(SCRIPT_BUFFER_SIZE, 1, 1)
    proc.onaudioprocess = onScriptProcess
    src.connect(proc)
    proc.connect(c.destination)
    processor = proc
  }

  function teardown(): void {
    running = false
    if (workletNode) {
      try {
        workletNode.port.postMessage('stop')
      } catch {
        /* 端口已关闭 */
      }
      workletNode.port.onmessage = null
      try {
        workletNode.disconnect()
      } catch {
        /* 拆线失败静默 */
      }
      workletNode = null
    }
    if (processor) {
      processor.onaudioprocess = null
      try {
        processor.disconnect()
      } catch {
        /* 拆线失败静默 */
      }
      processor = null
    }
    if (source) {
      try {
        source.disconnect()
      } catch {
        /* 拆线失败静默 */
      }
      source = null
    }
    if (media) {
      for (const track of media.getTracks()) {
        try {
          track.stop()
        } catch {
          /* 释放失败静默 */
        }
      }
      media = null
    }
    if (ctx) {
      const c = ctx
      ctx = null
      void Promise.resolve(c.close()).catch(() => undefined)
    }
    carry = new Int16Array(CAPTURE_FRAME_SAMPLES)
    carryLen = 0
  }

  /** 申请麦克风 → 建图（worklet 优先，失败降级 script）；失败原样上抛（权限被拒等） */
  async function start(): Promise<void> {
    if (running) return
    const gen = ++generation
    const devices = navigator.mediaDevices
    const Ctor = audioContextCtor()
    if (!devices || typeof devices.getUserMedia !== 'function' || !Ctor) {
      throw new Error('当前环境不支持音频采集')
    }
    const stream = await devices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    })
    if (gen !== generation) {
      for (const t of stream.getTracks()) t.stop()
      return
    }
    media = stream
    const c = new Ctor({ sampleRate: opts.sampleRate })
    ctx = c
    sampleRate.value = c.sampleRate || opts.sampleRate
    const src = c.createMediaStreamSource(stream)
    source = src
    running = true
    const ok = await tryWorklet(c, src)
    if (gen !== generation) {
      teardown() // 装载期间已 stop：补拆迟到建成的节点
      return
    }
    if (ok) {
      mode.value = 'worklet'
    } else {
      mode.value = 'script'
      startScript(c, src)
    }
  }

  async function stop(): Promise<void> {
    generation += 1
    teardown()
  }

  return { start, stop, mode, sampleRate }
}
