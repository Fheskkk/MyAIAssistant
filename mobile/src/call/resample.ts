/** 线性 PCM16 重采样；跨输入块保存小数位置，避免块边界丢样本。 */
export class Pcm16Resampler {
  private position = 0

  constructor(
    private readonly inputRate: number,
    private readonly outputRate: number,
  ) {}

  process(input: Int16Array): Int16Array {
    if (this.inputRate === this.outputRate || !input.length) return input
    const ratio = this.inputRate / this.outputRate
    const output: number[] = []
    while (this.position < input.length) {
      const index = Math.floor(this.position)
      const fraction = this.position - index
      const a = input[index] ?? 0
      const b = input[Math.min(index + 1, input.length - 1)] ?? a
      output.push(Math.round(a + (b - a) * fraction))
      this.position += ratio
    }
    // 输入块耗尽后把浮点游标平移到下一块的局部坐标。
    this.position -= input.length
    if (this.position < 0) this.position = 0
    return Int16Array.from(output)
  }
}
