import { ref, shallowRef } from 'vue'
import type { Ref, ShallowRef } from 'vue'

/**
 * stores/useAsyncResource ——轻量异步资源状态（stores/ 组合式状态面；
 * 红线"不引状态管理重框架"，Pinia 亦不引——四视图状态就地自持，仅此共享面）。
 * error 驱动 error-banner（可读错误态，不白屏不静默）；
 * 失败面 data 置空（不渲染脏数据）。
 */
export function useAsyncResource<T>(loader: () => Promise<T>): {
  data: ShallowRef<T | null>
  loading: Ref<boolean>
  error: Ref<string>
  load: () => Promise<void>
} {
  const data = shallowRef<T | null>(null)
  const loading = ref(false)
  const error = ref('')

  async function load(): Promise<void> {
    loading.value = true
    error.value = ''
    try {
      data.value = await loader()
    } catch (e) {
      data.value = null
      error.value = e instanceof Error ? e.message : String(e)
    } finally {
      loading.value = false
    }
  }

  return { data, loading, error, load }
}
