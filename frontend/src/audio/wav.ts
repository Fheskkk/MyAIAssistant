/**
 * wav.ts —— WAV 编码器纯函数。
 *
 * encodeWav(pcm, sampleRate) → Blob（audio/wav）：
 * - 44 字节 RIFF 头：'RIFF'/'WAVE'/'fmt '/'data' 四块标识、PCM=1、mono=1 声道、
 *   采样率透传（编码器只认输入，不做重采样——16kHz/mono 进场由采集侧保证）、
 *   位深 16、字节率 = 采样率×2、块对齐 = 2、data 长度 = 帧数×2（随帧数严格线性）；
 * - 量化：Float32 [-1,1] → int16 小端（低字节在前），|x|>1 裁剪到 ±1（防符号回卷）；
 * - 纯函数零依赖零运行时 import（零 DOM 记号、零 import）。
 * 60s × 16kHz × 2B ≈ 1.9MB，远在后端 10MB 上限内（注记）。
 */

/** 4 字符标识写入（RIFF 头四块：'RIFF'/'WAVE'/'fmt '/'data'） */
function writeTag(view: DataView, offset: number, tag: string): void {
  for (let i = 0; i < 4; i++) {
    view.setUint8(offset + i, tag.charCodeAt(i))
  }
}

export function encodeWav(pcm: Float32Array, sampleRate: number): Blob {
  const frames = pcm.length
  const dataLength = frames * 2
  const buffer = new ArrayBuffer(44 + dataLength)
  const view = new DataView(buffer)
  // ── 44 字节 RIFF 头（字段表冻结）──
  writeTag(view, 0, 'RIFF')
  view.setUint32(4, 36 + dataLength, true) // RIFF chunk size = 36 + data 长度
  writeTag(view, 8, 'WAVE')
  writeTag(view, 12, 'fmt ')
  view.setUint32(16, 16, true) // fmt chunk size = 16（PCM）
  view.setUint16(20, 1, true) // audioFormat = 1（PCM）
  view.setUint16(22, 1, true) // 声道数 = 1（mono）
  view.setUint32(24, sampleRate, true) // 采样率透传
  view.setUint32(28, sampleRate * 2, true) // 字节率 = 采样率 × 声道 × 位深/8
  view.setUint16(32, 2, true) // 块对齐 = 声道 × 位深/8
  view.setUint16(34, 16, true) // 位深 = 16
  writeTag(view, 36, 'data')
  view.setUint32(40, dataLength, true) // data 长度 = 帧数 × 2
  // ── 量化：Float32 [-1,1] → int16 小端，|x|>1 裁剪到 ±1（防符号回卷）──
  let offset = 44
  for (let i = 0; i < frames; i++) {
    const raw = pcm[i]
    const clamped = raw > 1 ? 1 : raw < -1 ? -1 : raw
    view.setInt16(offset, Math.round(clamped * 32767), true)
    offset += 2
  }
  return new Blob([buffer], { type: 'audio/wav' })
}
