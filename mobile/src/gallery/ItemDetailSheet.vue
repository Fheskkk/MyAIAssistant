<script setup lang="ts">
/**
 * ItemDetailSheet ——图库条目详情：看大图、改标题/备注/相册/标签、删除（进最近删除）。
 *
 * 只管一个条目；保存与删除都走 stores/gallery（失败原因原样展示，不吞错）。
 * 画面描述（caption）是服务端给检索用的正文，这里只读展示。
 */
import { computed, ref, watch } from 'vue'

import { loadAssetUrl } from '../api/assets'
import type { GalleryItem } from '../api/gallery'
import { formatBytes, formatDate, sourceLabel, tagNames } from '../gallery/format'
import { gallery, generateCaptionForItem, saveItem } from '../stores/gallery'

const props = defineProps<{ item: GalleryItem | null }>()
const emit = defineEmits<{
  (event: 'close'): void
  (event: 'delete', docId: string): void
}>()

const imageUrl = ref('')
const imageFailed = ref(false)
const title = ref('')
const note = ref('')
const albumId = ref('')
const tagsText = ref('')
const busy = ref(false)
const message = ref('')
const failedState = ref(false)
const captionText = ref('')
const captionPending = ref(false)
const captionBusy = ref(false)

const open = computed(() => props.item !== null)

watch(
  () => props.item,
  async (item) => {
    imageUrl.value = ''
    imageFailed.value = false
    message.value = ''
    failedState.value = false
    captionBusy.value = false
    captionText.value = String(item?.caption_preview || '')
    captionPending.value = Boolean(item?.caption_pending ?? false) || !captionText.value
    if (!item) return
    title.value = String(item.title || '')
    note.value = String(item.note || '')
    albumId.value = String(item.album_id || '')
    tagsText.value = tagNames(item).join(', ')
    const url = await loadAssetUrl(item.asset_id)
    if (props.item !== item) return
    if (url) imageUrl.value = url
    else imageFailed.value = true
  },
  { immediate: true },
)

function splitTags(): string[] {
  return tagsText.value
    .split(/[,，、;；]/)
    .map((name) => name.trim())
    .filter(Boolean)
}

async function save(): Promise<void> {
  const item = props.item
  if (!item || busy.value) return
  busy.value = true
  message.value = ''
  const result = await saveItem(item.doc_id, {
    title: title.value.trim(),
    note: note.value.trim(),
    album_id: albumId.value || null,
    tags: splitTags(),
  })
  busy.value = false
  failedState.value = !result.ok
  message.value = result.ok ? '已保存' : `保存失败：${result.error}`
}

function remove(): void {
  const item = props.item
  if (!item) return
  emit('delete', item.doc_id)
}

async function onGenerateCaption(): Promise<void> {
  const item = props.item
  if (!item || captionBusy.value) return
  captionBusy.value = true
  message.value = ''
  failedState.value = false
  const result = await generateCaptionForItem(item.doc_id)
  captionBusy.value = false
  failedState.value = !result.ok
  if (result.ok) {
    captionText.value = String(result.item?.caption_preview || '')
    captionPending.value = false
    message.value = '画面描述已生成'
  } else {
    message.value = `生成失败：${result.error}`
  }
}
</script>

<template>
  <div v-if="open" class="gallery-sheet-backdrop" @click.self="emit('close')">
    <section class="gallery-sheet detail-sheet" aria-label="图片详情">
      <header class="sheet-head">
        <strong>图片详情</strong>
        <button class="sheet-close" aria-label="关闭详情" @click="emit('close')">✕</button>
      </header>

      <div v-if="item" class="sheet-body">
        <div class="detail-image">
          <img v-if="imageUrl" :src="imageUrl" :alt="item.title || item.filename || '图片'" />
          <span v-else class="detail-image-placeholder">
            {{ imageFailed ? '图片加载失败（原件可能已被清理）' : '图片加载中…' }}
          </span>
        </div>

        <label class="field">
          <span>标题</span>
          <input v-model="title" type="text" maxlength="200" placeholder="给这张图起个名字" />
        </label>
        <label class="field">
          <span>备注（可搜索）</span>
          <textarea v-model="note" rows="3" maxlength="2000" placeholder="例如：2026 夏，青岛"></textarea>
        </label>
        <label class="field">
          <span>相册</span>
          <select v-model="albumId" class="gallery-select">
            <option value="">未整理</option>
            <option v-for="album in gallery.albums" :key="album.album_id" :value="album.album_id">
              {{ album.name }}
            </option>
          </select>
        </label>
        <label class="field">
          <span>标签（用逗号分隔）</span>
          <input
            v-model="tagsText"
            type="text"
            placeholder="例如：海, 旅行"
            data-testid="gallery-detail-tags"
          />
        </label>

        <div v-if="captionText || captionPending" class="detail-caption">
          <span class="detail-caption-title">画面描述（用于检索，只读）</span>
          <p v-if="captionText">{{ captionText }}</p>
          <template v-else>
            <p>暂未生成画面描述，可先用标题、标签、备注、文件名搜索。</p>
            <button
              type="button"
              class="ghost-btn"
              :disabled="captionBusy"
              data-testid="gallery-detail-gen-caption"
              @click="onGenerateCaption"
            >{{ captionBusy ? '正在生成…' : '生成画面描述' }}</button>
          </template>
        </div>

        <dl class="detail-meta">
          <div><dt>来源</dt><dd>{{ sourceLabel(item.source) }}</dd></div>
          <div><dt>存入时间</dt><dd>{{ formatDate(item.created_at) }}</dd></div>
          <div><dt>大小</dt><dd>{{ formatBytes(item.size) }}</dd></div>
          <div v-if="item.width && item.height"><dt>尺寸</dt><dd>{{ item.width }} × {{ item.height }}</dd></div>
        </dl>

        <p v-if="message" class="sheet-warn" :class="{ fail: failedState }" role="status">{{ message }}</p>

        <div class="detail-actions">
          <button class="ghost-btn danger-text" type="button" :disabled="busy" @click="remove">
            删除（移入最近删除）
          </button>
          <button class="warm-btn" type="button" :disabled="busy" @click="save">
            {{ busy ? '保存中…' : '保存' }}
          </button>
        </div>
      </div>
    </section>
  </div>
</template>
