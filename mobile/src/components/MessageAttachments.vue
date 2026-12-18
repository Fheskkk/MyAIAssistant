<script setup lang="ts">
/**
 * 消息附件：图片缩略图（点开大图查看）与语音条（点击播放/暂停）。
 * 附件字节经 api/assets 带令牌取回；失败时降级为占位文案，不影响文字气泡。
 */
import { computed, ref, watch } from 'vue'

import { loadAssetUrl, playAsset, playingAssetId } from '../api/assets'

const props = defineProps<{
  assets: string[]
  kind?: string
}>()

const urls = ref<Record<string, string>>({})
const failed = ref<Record<string, boolean>>({})
const viewing = ref('')
const audioError = ref('')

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
    if (!isImage.value) return
    for (const assetId of props.assets) void ensureImage(assetId)
  },
  { immediate: true },
)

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
      <button
        v-for="assetId in assets"
        :key="assetId"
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
