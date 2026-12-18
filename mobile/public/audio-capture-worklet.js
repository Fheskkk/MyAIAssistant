/** 与桌面端一致：512 样本 Int16 帧，16 kHz 下约 32 ms。 */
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
      let sample = channel[i]
      if (sample > 1) sample = 1
      else if (sample < -1) sample = -1
      this.frame[this.filled++] = Math.round(sample * 32767)
      if (this.filled === FRAME_SAMPLES) {
        const frame = this.frame
        this.port.postMessage(frame, [frame.buffer])
        this.frame = new Int16Array(FRAME_SAMPLES)
        this.filled = 0
      }
    }
    return true
  }
}

registerProcessor('audio-capture-processor', AudioCaptureProcessor)
