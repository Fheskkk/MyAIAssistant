<script setup lang="ts">
/**
 * ImportSheet ——图库导入面板：系统相册多选、拍照、目标相册/标签、逐张进度与重试。
 *
 * 不进图库的两类文件（音视频/非图片/超限）在入队时就被标失败并给出原因
 * （服务端仍会再拦一次，真值以服务端为准）。面板可随时收起，队列继续跑。
 */
import { computed, ref } from 'vue'

import {
  clearFinishedImports,
  enqueueFiles,
  gallery,
  importSummary,
  removeImport,
  retryImport,
} from '../stores/gallery'
import { pickImagesFromSystemPicker } from './share'

defineProps<{ open: boolean }>()
const emit = defineEmits<{ (event: 'close'): void }>()

const albumInput = ref<HTMLInputElement | null>(null)
const cameraInput = ref<HTMLInputElement | null>(null)
const albumId = ref('')
const tagsText = ref('')
const cameraHint = ref('')
const pickHint = ref('')
const albumPicking = ref(false)

const summary = importSummary
const hasTasks = computed(() => summary.value.total > 0)

const STATE_LABEL: Record<string, string> = {
  queued: '等待上传',
  uploading: '上传中…',
  done: '已存入',
  duplicate: '已在图库',
  failed: '失败',
}

function tags(): string[] {
  return tagsText.value
    .split(/[,，、;；]/)
    .map((name) => name.trim())
    .filter(Boolean)
}

function takeFiles(event: Event, fromCamera = false): void {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files ?? [])
  input.value = ''
  if (!files.length) {
    if (fromCamera) {
      cameraHint.value = '已取消拍照。如果相机打不开或提示没有权限：到 系统设置 → 应用 → '
        + 'MyAIAssistant → 权限，允许「相机」后再试。'
    }
    return
  }
  cameraHint.value = ''
  enqueueFiles(files, { ...(albumId.value ? { albumId: albumId.value } : {}), tags: tags() })
}

function enqueuePicked(files: File[]): void {
  if (!files.length) return
  enqueueFiles(files, {
    ...(albumId.value ? { albumId: albumId.value } : {}),
    tags: tags(),
  })
}

async function pickAlbumFiles(): Promise<void> {
  if (albumPicking.value) return
  albumPicking.value = true
  pickHint.value = ''
  try {
    // 优先走系统照片选择器（按相册/图集浏览多选）；返回 null 才回退文件选择，取消（空 files）不再重弹。
    const result = await pickImagesFromSystemPicker()
    if (result !== null) {
      if (result.truncatedCount > 0) {
        pickHint.value = `一次最多导入 100 张，多选的 ${result.truncatedCount} 张未加入。`
      }
      enqueuePicked(result.files)
      return
    }
    albumInput.value?.click()
  } finally {
    albumPicking.value = false
  }
}

function pickCamera(): void {
  cameraInput.value?.click()
}
</script>

<template>
  <div v-if="open" class="gallery-sheet-backdrop" @click.self="emit('close')">
    <section class="gallery-sheet" aria-label="导入图片">
      <header class="sheet-head">
        <strong>导入图片</strong>
        <button class="sheet-close" aria-label="关闭导入面板" @click="emit('close')">✕</button>
      </header>

      <div class="sheet-body">
        <div class="import-actions">
          <button class="warm-btn" type="button" :disabled="albumPicking" @click="pickAlbumFiles">
            {{ albumPicking ? '正在打开相册…' : '从相册选择（可多选）' }}
          </button>
          <button class="ghost-btn" type="button" @click="pickCamera">拍照</button>
        </div>
        <p class="sheet-hint">
          图片会存入服务器图库（每次最多选 100 张）；不会自动出现在对话里。导入后可写备注，或在对话里让 AI 帮你写备注方便以后查找。
        </p>
        <p v-if="pickHint" class="sheet-warn" role="status" data-testid="gallery-pick-hint">
          {{ pickHint }}
        </p>

        <label class="field">
          <span>存到相册（可选）</span>
          <select v-model="albumId" class="gallery-select">
            <option value="">未整理</option>
            <option v-for="album in gallery.albums" :key="album.album_id" :value="album.album_id">
              {{ album.name }}
            </option>
          </select>
        </label>
        <label class="field">
          <span>加标签（可选，用逗号分隔）</span>
          <input v-model="tagsText" type="text" placeholder="例如：旅行, 海边" />
        </label>

        <div v-if="hasTasks" class="import-summary" role="status">
          <span>共 {{ summary.total }} 张</span>
          <span class="ok">已存入 {{ summary.done }}</span>
          <span v-if="summary.active" class="warn">进行中 {{ summary.active }}</span>
          <span v-if="summary.failed" class="fail">失败 {{ summary.failed }}</span>
        </div>

        <ul v-if="hasTasks" class="import-list">
          <li v-for="task in gallery.imports" :key="task.id" class="import-row" :class="task.state">
            <div class="import-row-main">
              <span class="import-name" :title="task.name">{{ task.name }}</span>
              <span class="import-state">{{ STATE_LABEL[task.state] }}</span>
            </div>
            <p v-if="task.error" class="import-error">{{ task.error }}</p>
            <div v-if="task.state === 'failed' || task.state === 'duplicate'" class="import-row-actions">
              <button
                v-if="task.state === 'failed'"
                type="button"
                class="mini-btn"
                @click="retryImport(task.id)"
              >重试这张</button>
              <button type="button" class="mini-btn" @click="removeImport(task.id)">移除</button>
            </div>
          </li>
        </ul>

        <button
          v-if="!summary.active && hasTasks"
          type="button"
          class="ghost-btn full-btn"
          @click="clearFinishedImports"
        >清除已完成/失败的记录</button>

        <p v-if="cameraHint" class="sheet-warn" role="status">{{ cameraHint }}</p>

        <details class="permission-help">
          <summary>相册打不开 / 相机没权限？</summary>
          <p>
            本应用不申请存储权限，选图通过系统选择器完成；拍照由系统相机应用完成。
            如果选择器或相机打不开：到 系统设置 → 应用 → MyAIAssistant → 权限，
            允许「照片和视频 / 相机」。部分国产系统的「仅本次允许」在重启应用后会失效，
            需要重新授权。
          </p>
          <p>
            也支持在微信/相册里选中图片后「分享」到 MyAIAssistant，分享进来的图片
            会直接出现在这里的导入队列。
          </p>
          <p>
            手机相册里加锁或私密的图集按系统规则对第三方应用隐藏，选图界面里不会出现。
            可在手机自带相册解锁后点「分享」发到本应用（部分机型禁止私密相册分享），
            或先在手机相册里移出私密相册再选择。
          </p>
        </details>
      </div>

      <input
        ref="albumInput"
        type="file"
        accept="image/*"
        multiple
        hidden
        data-testid="gallery-album-input"
        @change="takeFiles($event)"
      />
      <input
        ref="cameraInput"
        type="file"
        accept="image/*"
        capture="environment"
        hidden
        data-testid="gallery-camera-input"
        @change="takeFiles($event, true)"
      />
    </section>
  </div>
</template>
