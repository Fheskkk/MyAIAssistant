/**
 * blobCompat ——Blob/File.prototype.arrayBuffer 补齐（上传缝的环境对齐面）。
 *
 * 背景（vitest jsdom 环境实测，2026-10-07）：jsdom 的 Blob/File 只实现 slice/size/
 * type 老接口，缺 spec 标准的 arrayBuffer/stream/text 读法。两条连坐：
 * ① 编码器产物 Blob.arrayBuffer 无从读起（本实现上传侧取字节用）；
 * ② Node 内建 fetch 的 multipart 解析器（undici）以 `globalThis.File ??
 *    node:buffer.File` 取 File 构造文件分区、以 isFileLike（instanceof
 *    node:buffer.File 或自持 arrayBuffer/stream 方法 + toStringTag 'File'）断言
 *   ——jsdom File 两条皆不中，任何携文件分区的 multipart 在「handler 读
 *   request.formData()」一步必然 AssertionError（false == true）。
 *
 * 本补丁按 spec 形状补齐 arrayBuffer 读法（经 FileReader——jsdom/浏览器双域原生
 * 在场），Blob 与 File 各自守卫补齐（File 继承链对齐与否不作假设）。compliant
 * 引擎（现代浏览器原生在场）零操作零行为差——生产 no-op。
 *
 * 连带登记：jsdom FormData 直传 fetch 在同环境还会悬死（undici extractBody 对缺
 * stream 的 File 分区永不结算）——上传体改走手搓 multipart 字节体（见
 * useVoiceInput.buildMultipartBody）；wire 形态与标准 multipart 无差（后端
 * FastAPI 与测试桩 request.formData() 同律解析）。
 */

/** 缺口判定（读法缺失 = 环境原型面不完整） */
function needsArrayBufferPolyfill(proto: unknown): boolean {
  return (
    proto !== null &&
    typeof proto === 'object' &&
    !('arrayBuffer' in proto) &&
    typeof FileReader !== 'undefined'
  )
}

function defineArrayBufferPolyfill(target: object): void {
  Object.defineProperty(target, 'arrayBuffer', {
    value: function arrayBuffer(this: Blob): Promise<ArrayBuffer> {
      return new Promise<ArrayBuffer>((resolve, reject) => {
        const reader = new FileReader()
        reader.onload = () => resolve(reader.result as ArrayBuffer)
        reader.onerror = () => reject(reader.error ?? new Error('File read failed'))
        reader.readAsArrayBuffer(this)
      })
    },
    writable: true,
    configurable: true,
  })
}

if (typeof Blob !== 'undefined' && needsArrayBufferPolyfill(Blob.prototype)) {
  defineArrayBufferPolyfill(Blob.prototype)
}
if (typeof File !== 'undefined' && needsArrayBufferPolyfill(File.prototype)) {
  defineArrayBufferPolyfill(File.prototype)
}
