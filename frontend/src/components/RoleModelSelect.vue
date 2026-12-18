<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref } from 'vue'

export interface RoleCandidateGroup {
  provider: string
  models: string[]
}

const props = defineProps<{
  token: string
  modelValue: string
  groups: RoleCandidateGroup[]
  disabled?: boolean
}>()

const emit = defineEmits<{
  choose: [value: string]
  add: []
}>()

const rootEl = ref<HTMLElement | null>(null)
const searchEl = ref<HTMLInputElement | null>(null)
const open = ref(false)
const query = ref('')
const activeIndex = ref(0)

const filteredGroups = computed<RoleCandidateGroup[]>(() => {
  const q = query.value.trim().toLowerCase()
  return props.groups
    .map((group) => ({
      provider: group.provider,
      models: group.models.filter((model) => {
        const full = `${group.provider}/${model}`.toLowerCase()
        return !q || full.includes(q)
      }),
    }))
    .filter((group) => group.models.length > 0)
})

const flatOptions = computed(() =>
  filteredGroups.value.flatMap((group) => group.models.map((model) => `${group.provider}/${model}`)),
)
const resultCount = computed(() => flatOptions.value.length)

async function openDropdown(): Promise<void> {
  if (props.disabled) return
  open.value = true
  activeIndex.value = Math.max(0, flatOptions.value.indexOf(props.modelValue))
  await nextTick()
  searchEl.value?.focus()
}

function closeDropdown(restoreFocus = false): void {
  open.value = false
  query.value = ''
  activeIndex.value = 0
  if (restoreFocus) rootEl.value?.querySelector<HTMLButtonElement>('.dd-btn')?.focus()
}

function toggleDropdown(): void {
  if (open.value) closeDropdown()
  else void openDropdown()
}

function choose(value: string): void {
  if (props.disabled) return
  emit('choose', value)
  closeDropdown(true)
}

function onSearchKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') {
    event.preventDefault()
    closeDropdown(true)
    return
  }
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault()
    const count = flatOptions.value.length
    if (!count) return
    const delta = event.key === 'ArrowDown' ? 1 : -1
    activeIndex.value = (activeIndex.value + delta + count) % count
    return
  }
  if (event.key === 'Enter') {
    event.preventDefault()
    const value = flatOptions.value[activeIndex.value]
    if (value) choose(value)
  }
}

function onDocumentPointerDown(event: PointerEvent): void {
  if (open.value && rootEl.value && !rootEl.value.contains(event.target as Node)) closeDropdown()
}

if (typeof document !== 'undefined') document.addEventListener('pointerdown', onDocumentPointerDown)
onUnmounted(() => {
  if (typeof document !== 'undefined') document.removeEventListener('pointerdown', onDocumentPointerDown)
})
</script>

<template>
  <div ref="rootEl" class="dd" :class="{ open }">
    <button
      type="button"
      class="dd-btn"
      :data-testid="`role-select-${token}`"
      :aria-label="`${token} 绑定`"
      aria-haspopup="listbox"
      :aria-expanded="open ? 'true' : 'false'"
      :disabled="disabled"
      @click="toggleDropdown"
      @keydown.down.prevent="openDropdown"
    >
      <span class="model-color-dot" aria-hidden="true"></span>
      <span class="v">{{ modelValue || '选择 provider/model' }}</span>
      <span class="c">▾</span>
    </button>

    <div v-if="open" class="dd-pop" role="listbox" :aria-label="`${token} 模型候选`">
      <div class="dd-search">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
          <circle cx="11" cy="11" r="8" /><path d="m21 21-4.3-4.3" />
        </svg>
        <input
          ref="searchEl"
          v-model="query"
          :data-testid="`role-search-${token}`"
          placeholder="模糊搜索 · 如 vl、4o、embed…"
          autocomplete="off"
          @keydown="onSearchKeydown"
        />
        <span class="cnt">{{ query ? `${resultCount} 命中` : `${resultCount} 项` }}</span>
      </div>

      <div class="dd-options">
        <template v-for="group in filteredGroups" :key="group.provider">
          <div class="dd-grp">
            <span class="d ok" aria-hidden="true"></span>
            <span>{{ group.provider }}</span>
          </div>
          <button
            v-for="model in group.models"
            :key="`${group.provider}/${model}`"
            type="button"
            class="dd-opt"
            :class="{ cur: `${group.provider}/${model}` === modelValue, active: flatOptions[activeIndex] === `${group.provider}/${model}` }"
            role="option"
            :aria-selected="`${group.provider}/${model}` === modelValue ? 'true' : 'false'"
            @click="choose(`${group.provider}/${model}`)"
          >
            <span class="dd-model-name">{{ model }}</span>
            <span v-if="`${group.provider}/${model}` === modelValue" class="ck">✓</span>
          </button>
        </template>
        <div v-if="!resultCount" class="dd-zero">
          无「{{ query }}」匹配——可换关键词，或先到模型库添加该模型
        </div>
      </div>

      <button type="button" class="dd-add" data-testid="role-add-to-library" @click="emit('add'); closeDropdown(true)">
        ＋ 去模型库添加自定义模型
        <span>在模型库选择已有渠道并填写模型名，入库后即可在此选择</span>
      </button>
    </div>
  </div>
</template>
