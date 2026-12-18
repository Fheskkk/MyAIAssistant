<script setup lang="ts">
import { ref } from 'vue'

const props = defineProps<{
  title: string
  initialName?: string
  initialEmoji?: string
  count?: number
  isParent?: boolean
  canDelete?: boolean
}>()
const emit = defineEmits<{ close: []; save: [name: string, emoji: string]; delete: [] }>()

const EMOJI_CHOICES = [
  '🍜', '🍲', '☕', '🚇', '🚗', '✈️', '🛒', '🏠', '🎬', '🎮',
  '💊', '📚', '✨', '💰', '🏆', '🧾', '📈', '💼', '🧧', '🎁',
  '🐶', '👕', '💡', '📦',
]
const name = ref(props.initialName || '')
const emoji = ref(props.initialEmoji || '✨')
</script>

<template>
  <div class="l-dialog-wrap" @click.self="emit('close')">
    <section class="l-dialog" role="dialog" aria-modal="true" aria-label="编辑分类">
      <h3 style="margin:0;font-size:16px">{{ title }}</h3>
      <div class="emoji-grid">
        <button
          v-for="choice in EMOJI_CHOICES" :key="choice" type="button"
          :class="{ active: emoji === choice }" @click="emoji = choice"
        >{{ choice }}</button>
      </div>
      <input
        v-model="name" class="l-text-input" maxlength="32"
        placeholder="名称（最多 32 字）" aria-label="分类名称" style="margin-top:12px"
      />
      <p v-if="canDelete && count" class="l-muted" style="font-size:11px;line-height:1.6">
        删除后，该分类<template v-if="isParent">及其二级分类</template>下 {{ count }} 条记录将归入「其它」。
      </p>
      <div style="display:flex;align-items:center;margin-top:14px;gap:6px">
        <button v-if="canDelete" class="l-text-btn danger" @click="emit('delete')">删除</button>
        <span style="flex:1" />
        <button class="l-text-btn" @click="emit('close')">取消</button>
        <button class="l-primary-btn" :disabled="!name.trim()" @click="emit('save', name.trim(), emoji)">保存</button>
      </div>
    </section>
  </div>
</template>

<style scoped>
.emoji-grid { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; }
.emoji-grid button {
  width: 40px; height: 40px; border-radius: 50%; font-size: 19px;
  background: var(--l-surface-variant); border: 2px solid transparent;
}
.emoji-grid button.active { border-color: var(--l-primary); background: var(--l-primary-container); }
</style>
