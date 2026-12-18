/**
 * core/ids ——客户端唯一 id（幂等键/本地条目键）。
 * 后端白名单：[A-Za-z0-9_-]{1,128}；UUID 与回退形态均满足。
 */

export function newClientMessageId(): string {
  const cryptoObj = typeof crypto !== 'undefined' ? crypto : undefined
  if (cryptoObj && typeof cryptoObj.randomUUID === 'function') return cryptoObj.randomUUID()
  return `c_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`
}
