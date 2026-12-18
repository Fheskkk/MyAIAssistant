<script setup lang="ts">
/**
 * SaveToGalleryButton ——聊天图片的显式「存入图库」入口。
 *
 * 为什么需要它：聊天里的图片只属于那一轮对话（存在会话消息里，过期/清理后不可
 * 依赖），图库是长期保存 + 可搜索 + 可管理的地方。两者通过这里显式连接：
 * 点击 = `POST /knowledge/libraries/gallery/items`（引用同一个 asset，不复制字节）。
 *
 * 不做：自动把聊天图片塞进图库（产品明确区分两条路）；不改变图片本身的对话行为。
 */
import { ref } from 'vue'
import { referenceGalleryAsset } from '../../api/knowledge'
import { ApiError } from '../../api/client'

const props = defineProps<{ assetId: string }>()

type State = 'idle' | 'saving' | 'saved' | 'exists' | 'error'
const state = ref<State>('idle')
const message = ref('')

const TIP = '聊天里的图片只在这一轮对话里可见；存入图库后会长期保存，可在图库搜索、整理与删除。'

async function save(): Promise<void> {
  if (state.value === 'saving' || !props.assetId) return
  state.value = 'saving'
  message.value = ''
  try {
    await referenceGalleryAsset('gallery', { asset_id: props.assetId })
    state.value = 'saved'
  } catch (error) {
    if (error instanceof ApiError) {
      const code = String(error.body?.error || '')
      if (error.status === 409 || code === 'item_exists') {
        state.value = 'exists'
        message.value = '这张图已经在图库里了'
        return
      }
      if (error.status === 415) {
        state.value = 'error'
        message.value = '暂不支持音视频，请先转成文字或图片'
        return
      }
      state.value = 'error'
      message.value = error.message
      return
    }
    state.value = 'error'
    message.value = '存入图库失败，请稍后重试'
  }
}

function label(): string {
  if (state.value === 'saving') return '存入中…'
  if (state.value === 'saved') return '已存入图库'
  if (state.value === 'exists') return '已在图库'
  return '存入图库'
}
</script>

<template>
  <span class="chat-gallery-save">
    <button
      type="button"
      class="chat-gallery-save-btn"
      :disabled="state === 'saving' || state === 'saved' || state === 'exists'"
      :title="TIP"
      data-testid="chat-save-to-gallery"
      :data-asset-id="assetId"
      @click.stop="save"
    >{{ label() }}</button>
    <span v-if="message" class="chat-gallery-save-msg" role="status">{{ message }}</span>
  </span>
</template>

<style scoped>
.chat-gallery-save {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-top: 4px;
}
.chat-gallery-save-btn {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--border-soft);
  background: transparent;
  color: var(--text-dim);
  cursor: pointer;
}
.chat-gallery-save-btn:hover:not(:disabled) {
  color: var(--accent-warm-ink);
  border-color: var(--accent-warm-ink);
}
.chat-gallery-save-btn:disabled {
  cursor: default;
  color: var(--success);
  border-color: var(--border-dim);
}
.chat-gallery-save-msg {
  font-size: 10px;
  color: var(--text-dim);
}
</style>
