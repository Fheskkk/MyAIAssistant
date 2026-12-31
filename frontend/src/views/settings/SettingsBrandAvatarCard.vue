<script setup lang="ts">
/**
 * 聊天头像设置：AI 助手与用户各一张 PNG，保存到后端 brand/ 目录。
 * 保存/移除后重新 loadBrand，顶栏、左上角与聊天消息头像同步刷新。
 */
import { computed, onBeforeUnmount, ref } from 'vue'
import {
  deleteBrandAvatar,
  uploadBrandAvatar,
  type BrandAvatarRole,
} from '../../api/brand'
import { syncAvatarAsAppIcon } from '../../desktop/bridge'
import { avatars, brand, loadBrand } from '../../stores/brand'

const MAX_BYTES = 8 * 1024 * 1024
const fileInput = ref<HTMLInputElement | null>(null)
const pendingRole = ref<BrandAvatarRole>('ai')
const selectedRole = ref<BrandAvatarRole | null>(null)
const selectedFile = ref<File | null>(null)
const selectedPreview = ref('')
const busy = ref<Record<BrandAvatarRole, boolean>>({ ai: false, user: false })
const notice = ref('')
const error = ref('')

const rows = computed(() => [
  {
    role: 'ai' as const,
    title: 'AI 助手头像',
    name: brand.value.ai_name,
    current: avatars.value.ai,
    custom: brand.value.ai_avatar_custom === true,
  },
  {
    role: 'user' as const,
    title: '用户头像',
    name: brand.value.user_name,
    current: avatars.value.user,
    custom: brand.value.user_avatar_custom === true,
  },
])

function errText(value: unknown): string {
  return value instanceof Error ? value.message : String(value)
}

function avatarFor(role: BrandAvatarRole): string | null {
  if (selectedRole.value === role && selectedPreview.value) return selectedPreview.value
  return role === 'ai' ? avatars.value.ai : avatars.value.user
}

function canSave(role: BrandAvatarRole): boolean {
  return selectedRole.value === role && !!selectedFile.value && !busy.value[role]
}

function pick(role: BrandAvatarRole): void {
  if (busy.value[role]) return
  pendingRole.value = role
  fileInput.value?.click()
}

function clearSelection(): void {
  if (selectedPreview.value) URL.revokeObjectURL(selectedPreview.value)
  selectedRole.value = null
  selectedFile.value = null
  selectedPreview.value = ''
}

function onFileChange(event: Event): void {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  notice.value = ''
  error.value = ''
  if (!file) return
  if (file.type !== 'image/png') {
    error.value = '请选择 PNG 格式的图片'
    return
  }
  if (file.size > MAX_BYTES) {
    error.value = `图片不能超过 ${MAX_BYTES / (1024 * 1024)} MB`
    return
  }
  clearSelection()
  selectedRole.value = pendingRole.value
  selectedFile.value = file
  selectedPreview.value = URL.createObjectURL(file)
}

async function save(role: BrandAvatarRole): Promise<void> {
  if (!canSave(role) || !selectedFile.value) return
  busy.value[role] = true
  notice.value = ''
  error.value = ''
  try {
    await uploadBrandAvatar(role, selectedFile.value)
    await loadBrand()
    if (role === 'ai' && avatars.value.ai) {
      // 运行中窗口与托盘的图标跟随 AI 头像自动更新（没有用户开关）；失败不阻断头像保存。
      void syncAvatarAsAppIcon(avatars.value.ai)
    }
    notice.value = `${role === 'ai' ? 'AI 助手' : '用户'}头像已更新`
    clearSelection()
  } catch (failure) {
    error.value = `保存失败：${errText(failure)}`
  } finally {
    busy.value[role] = false
  }
}

async function remove(role: BrandAvatarRole): Promise<void> {
  if (busy.value[role]) return
  if (!window.confirm('移除后将恢复默认头像，是否继续？')) return
  busy.value[role] = true
  notice.value = ''
  error.value = ''
  try {
    await deleteBrandAvatar(role)
    await loadBrand()
    if (role === 'ai' && avatars.value.ai) {
      void syncAvatarAsAppIcon(avatars.value.ai)
    }
    notice.value = `${role === 'ai' ? 'AI 助手' : '用户'}头像已恢复默认`
    if (selectedRole.value === role) clearSelection()
  } catch (failure) {
    error.value = `移除失败：${errText(failure)}`
  } finally {
    busy.value[role] = false
  }
}

onBeforeUnmount(() => {
  if (selectedPreview.value) URL.revokeObjectURL(selectedPreview.value)
})
</script>

<template>
  <section class="settings-card settings-section" data-testid="brand-avatar-settings">
    <div class="sec-head">
      <div class="sec-title">
        聊天头像<span class="sec-sub">AI 与用户各一张 · PNG · 保存后立即同步</span>
      </div>
    </div>

    <div
      v-for="item in rows"
      :key="item.role"
      class="brand-avatar-row"
      :data-testid="`brand-avatar-row-${item.role}`"
    >
      <img
        v-if="avatarFor(item.role)"
        class="brand-avatar-preview"
        :src="avatarFor(item.role) ?? ''"
        alt=""
      />
      <div v-else class="brand-avatar-preview brand-avatar-preview--empty" aria-hidden="true">
        {{ item.name.slice(0, 1) || '?' }}
      </div>
      <div class="tg">
        <div class="tg-label">
          {{ item.title }}<span class="brand-avatar-name">{{ item.name }}</span>
        </div>
        <div class="tg-sub">
          {{
            item.role === 'ai'
              ? '用于对话消息、客户端左上角与客户端图标；未设置时使用初始默认头像。'
              : '用于对话中的用户消息；未设置时使用初始默认头像。'
          }}
        </div>
      </div>
      <div class="avatar-actions">
        <button
          type="button"
          class="btn-sm"
          :data-testid="`brand-avatar-pick-${item.role}`"
          :disabled="busy[item.role]"
          @click="pick(item.role)"
        >选择 PNG</button>
        <button
          type="button"
          class="settings-primary send-btn"
          :data-testid="`brand-avatar-save-${item.role}`"
          :disabled="!canSave(item.role)"
          @click="save(item.role)"
        >{{ busy[item.role] ? '保存中…' : '保存' }}</button>
        <button
          v-if="item.custom"
          type="button"
          class="btn-sm"
          :data-testid="`brand-avatar-remove-${item.role}`"
          :disabled="busy[item.role]"
          @click="remove(item.role)"
        >移除</button>
      </div>
    </div>

    <input
      ref="fileInput"
      type="file"
      accept="image/png"
      data-testid="brand-avatar-file-input"
      class="brand-avatar-input"
      @change="onFileChange"
    />
    <div v-if="selectedFile" class="form-note" data-testid="brand-avatar-selected">
      已选择：{{ selectedFile.name }}（保存后生效）
    </div>
    <div v-if="notice" class="form-note" data-testid="brand-avatar-notice">{{ notice }}</div>
    <div v-if="error" class="form-note err" data-testid="brand-avatar-error">{{ error }}</div>
  </section>
</template>
