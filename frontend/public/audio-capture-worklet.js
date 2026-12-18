/**
 * audio-capture-worklet.js ——麦克风采集 AudioWorkletProcessor。
 *
 * 经典脚本形态（无 import/export）：经 vite public/ 直出，useAudioCapture 以相对 base 的
 * URL 调 audioWorklet.addModule 装载。渲染量子（128 样本）Float32 → Int16（[-1,1] 截断、
 * ×32767 取整）累积，满 512 样本（16kHz 下 32ms）经 port.postMessage 发一帧 Int16Array
 * （转移所有权，零拷贝）。主线程 postMessage('stop') → 停止产帧。只采第 0 输入第 0 声道；
 * 输出不写（静音），节点仅为被渲染图拉动。
 */
const FRAME_SAMPLES = 512

class AudioCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super()
    this.frame = new Int16Array(FRAME_SAMPLES)
    this.filled = 0
    this.stopped = false
    this.port.onmessage = (event) => {
      if (event && event.data === 'stop') this.stopped = true
    }
  }

  process(inputs) {
    if (this.stopped) return false
    const input = inputs && inputs[0]
    const channel = input && input[0]
    if (!channel) return true
    for (let i = 0; i < channel.length; i++) {
      let s = channel[i]
      if (s > 1) s = 1
      else if (s < -1) s = -1
      this.frame[this.filled++] = Math.round(s * 32767)
      if (this.filled === FRAME_SAMPLES) {
        const out = this.frame
        this.port.postMessage(out, [out.buffer])
        this.frame = new Int16Array(FRAME_SAMPLES)
        this.filled = 0
      }
    }
    return true
  }
}

registerProcessor('audio-capture-processor', AudioCaptureProcessor)
