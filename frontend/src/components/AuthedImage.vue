<script setup lang="ts">
/**
 * AuthedImage ——需要认证的图片渲染。
 *
 * 后端图片（/assets/{id}、生成图、工具图、用户头像）不能直接用原地址：
 * Tauri 里相对地址会指向壳自身，且资产读面要 Authorization。组件照语音消息
 * 的做法带认证头取回 Blob，再以 Blob 地址渲染；失败时才回退原地址。
 */
import { onUnmounted, ref, watch } from 'vue'
import { cachedAssetUrl, loadAssetUrl } from '../composables/useAuthenticatedAssets'

const props = withDefaults(defineProps<{
  src: string
  alt?: string
}>(), {
  alt: '',
})

const emit = defineEmits<{ error: [] }>()
defineOptions({ inheritAttrs: false })

const resolved = ref('')
const failed = ref(false)
let requestId = 0

function isHttpUrl(url: string): boolean {
  return /^https?:\/\//i.test(url)
}

async function resolve(url: string): Promise<void> {
  const id = ++requestId
  failed.value = false
  if (!url) {
    resolved.value = ''
    return
  }
  const cached = cachedAssetUrl(url)
  if (cached) {
    resolved.value = cached
    return
  }
  if (!isHttpUrl(url)) {
    resolved.value = url
    return
  }
  // 先不渲染直连地址，避免 401 的破图闪现；取回 Blob 后再显示。
  resolved.value = ''
  const next = await loadAssetUrl(url)
  if (id !== requestId) return
  resolved.value = next
}

function onImgError(): void {
  failed.value = true
  emit('error')
}

watch(() => props.src, (url) => { void resolve(url) }, { immediate: true })
onUnmounted(() => { requestId += 1 })
</script>

<template>
  <span class="authed-image">
    <img
      v-if="resolved && !failed"
      v-bind="$attrs"
      :src="resolved"
      :alt="alt"
      @error="onImgError"
    />
    <span
      v-else-if="failed"
      class="authed-image-failed"
      role="img"
      :aria-label="alt || '图片加载失败'"
      title="图片暂时无法显示"
    >🖼</span>
  </span>
</template>

<style scoped>
.authed-image {
  /* 包装层不参与布局：img 仍按父级选择器（.msg-avatar img 等）取 100% 尺寸 */
  display: contents;
}
.authed-image-failed {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 72px;
  min-height: 32px;
  padding: 6px 10px;
  border: 1px dashed var(--border-soft);
  border-radius: 6px;
  color: var(--text-dim);
  font-size: 11px;
}
</style>
