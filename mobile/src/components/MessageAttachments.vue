<script setup lang="ts">
/**
 * 消息附件：图片缩略图（点开大图查看）与语音条（点击播放/暂停）。
 * 附件字节经 api/assets 带令牌取回；失败时降级为占位文案，不影响文字气泡。
 *
 * 图片下方额外提供「存入图库」：聊天图片只属于当轮对话（不自动进图库），
 * 点按才引用同一个 asset 进图库（不复制字节）。音视频按 415 文案拒绝。
 */
import { computed, ref, watch } from 'vue'

import { loadAssetUrl, playAsset, playingAssetId } from '../api/assets'
import { ApiError } from '../api/client'
import { referenceGalleryAsset } from '../api/gallery'
import { UNSUPPORTED_MEDIA_TEXT } from '../gallery/format'

const props = defineProps<{
  assets: string[]
  kind?: string
}>()

const urls = ref<Record<string, string>>({})
const failed = ref<Record<string, boolean>>({})
const viewing = ref('')
const audioError = ref('')
type SaveState = 'idle' | 'saving' | 'saved' | 'exists' | 'error'
const saveStates = ref<Record<string, SaveState>>({})
const saveMessages = ref<Record<string, string>>({})

const isImage = computed(() => props.kind === 'image')
const signature = computed(() => props.assets.join('|'))

async function ensureImage(assetId: string): Promise<void> {
  if (!assetId || urls.value[assetId] || failed.value[assetId]) return
  const url = await loadAssetUrl(assetId)
  if (url) urls.value = { ...urls.value, [assetId]: url }
  else failed.value = { ...failed.value, [assetId]: true }
}

watch(
  signature,
  () => {
    viewing.value = ''
    audioError.value = ''
    urls.value = {}
    failed.value = {}
    saveStates.value = {}
    saveMessages.value = {}
    if (!isImage.value) return
    for (const assetId of props.assets) void ensureImage(assetId)
  },
  { immediate: true },
)

function saveLabel(assetId: string): string {
  switch (saveStates.value[assetId]) {
    case 'saving': return '存入中…'
    case 'saved': return '已存入图库'
    case 'exists': return '已在图库'
    default: return '存入图库'
  }
}

async function saveToGallery(assetId: string): Promise<void> {
  const state = saveStates.value[assetId]
  if (!assetId || state === 'saving' || state === 'saved' || state === 'exists') return
  saveStates.value = { ...saveStates.value, [assetId]: 'saving' }
  saveMessages.value = { ...saveMessages.value, [assetId]: '' }
  try {
    await referenceGalleryAsset(assetId)
    saveStates.value = { ...saveStates.value, [assetId]: 'saved' }
  } catch (error) {
    const apiError = error instanceof ApiError ? error : null
    if (apiError && (apiError.status === 409 || apiError.code === 'item_exists')) {
      saveStates.value = { ...saveStates.value, [assetId]: 'exists' }
      saveMessages.value = { ...saveMessages.value, [assetId]: '这张图已经在图库里了' }
      return
    }
    saveStates.value = { ...saveStates.value, [assetId]: 'error' }
    saveMessages.value = {
      ...saveMessages.value,
      [assetId]: apiError && apiError.status === 415
        ? UNSUPPORTED_MEDIA_TEXT
        : (apiError?.detail || apiError?.message || '存入图库失败，请稍后再试'),
    }
  }
}

async function onPlay(assetId: string): Promise<void> {
  audioError.value = ''
  const ok = await playAsset(assetId)
  if (!ok) audioError.value = '无法播放，请稍后再试'
}

function openImage(assetId: string): void {
  if (urls.value[assetId]) viewing.value = assetId
}
</script>

<template>
  <div v-if="assets.length" class="attachments">
    <template v-if="isImage">
      <div v-for="assetId in assets" :key="assetId" class="attach-item">
        <button
          type="button"
          class="attach-image"
          :aria-label="urls[assetId] ? '查看图片' : '图片加载中'"
          @click="openImage(assetId)"
        >
          <img v-if="urls[assetId]" :src="urls[assetId]" alt="图片消息" />
          <span v-else class="attach-placeholder">
            {{ failed[assetId] ? '图片加载失败' : '图片加载中…' }}
          </span>
        </button>
        <span class="chat-gallery-save">
          <button
            type="button"
            class="save-gallery-btn"
            data-testid="chat-save-to-gallery"
            :data-asset-id="assetId"
            :disabled="saveStates[assetId] === 'saving'
              || saveStates[assetId] === 'saved'
              || saveStates[assetId] === 'exists'"
            @click.stop="saveToGallery(assetId)"
          >{{ saveLabel(assetId) }}</button>
          <span v-if="saveMessages[assetId]" class="save-gallery-msg">{{ saveMessages[assetId] }}</span>
        </span>
      </div>
    </template>
    <template v-else>
      <button
        v-for="assetId in assets"
        :key="assetId"
        type="button"
        class="voice-bar"
        :class="{ playing: playingAssetId === assetId }"
        @click="onPlay(assetId)"
      >
        <span class="voice-icon" aria-hidden="true">{{ playingAssetId === assetId ? '⏸' : '▶' }}</span>
        <span class="voice-wave" aria-hidden="true">▮▮▮▮▮</span>
        <span class="voice-label">{{ playingAssetId === assetId ? '播放中' : '语音消息' }}</span>
      </button>
      <span v-if="audioError" class="attach-error">{{ audioError }}</span>
    </template>
  </div>

  <div v-if="viewing" class="image-viewer" @click="viewing = ''">
    <img :src="urls[viewing]" alt="查看图片" />
  </div>
</template>
