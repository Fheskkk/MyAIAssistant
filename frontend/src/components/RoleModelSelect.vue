<script setup lang="ts">
/**
 * RoleModelSelect —— 用途绑定的两级下拉（A10b）。
 *
 * 左列渠道、右列该渠道的模型：打开按当前绑定回显（左列定位渠道、右列勾选模型），
 * 换渠道只重算右列、不提交；两侧共用一个搜索框（渠道名 / 模型名 / 全名），
 * 显示命中数，空态说明原因。样式沿用既有 .dd-* 下拉面板，不使用原生 select。
 */
import { computed, nextTick, onUnmounted, ref } from 'vue'
import type { RoleCandidateGroup } from '../stores/modelAdmin'

const props = defineProps<{
  token: string
  /** 给用户看的用途名称（如「主对话」）；缺省回落 token。 */
  label?: string
  modelValue: string
  groups: RoleCandidateGroup[]
  disabled?: boolean
  /** 候选全空时的说明（如重排只接受分类为「重排」的模型）。 */
  emptyHint?: string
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
/** 左列当前选中的渠道（换渠道只重算右列）。 */
const selectedProvider = ref('')

function providerOf(value: string): string {
  return value.split('/')[0] ?? ''
}

const purposeLabel = computed(() => props.label || props.token)

/** 渠道展示名：优先用户起的名字，没有时回落内部标识。 */
function groupName(group: RoleCandidateGroup | null | undefined): string {
  return group?.displayName || group?.provider || ''
}

/** 下拉按钮上的当前值：渠道名 · 模型名，不显示原始引用串。 */
const selectedText = computed(() => {
  const value = props.modelValue
  if (!value) return '选择渠道与模型'
  const slash = value.indexOf('/')
  if (slash <= 0) return value
  const provider = value.slice(0, slash)
  const model = value.slice(slash + 1)
  const group = props.groups.find((item) => item.provider === provider)
  const name = group ? groupName(group) : provider
  return name === model ? name : `${name} · ${model}`
})

const totalModels = computed(() => props.groups.reduce((sum, group) => sum + group.models.length, 0))

/** 搜索命中后的渠道（渠道名或内部标识命中 → 全量模型；否则只留命中的模型）。 */
const filteredGroups = computed<RoleCandidateGroup[]>(() => {
  const q = query.value.trim().toLowerCase()
  if (!q) return props.groups
  return props.groups
    .map((group) => {
      if (group.provider.toLowerCase().includes(q) || groupName(group).toLowerCase().includes(q)) {
        return group
      }
      return {
        ...group,
        models: group.models.filter((model) => model.toLowerCase().includes(q)),
      }
    })
    .filter((group) => group.models.length > 0)
})

const resultCount = computed(() =>
  filteredGroups.value.reduce((sum, group) => sum + group.models.length, 0),
)

/** 右列 = 选中渠道的命中模型。 */
const currentGroup = computed(() =>
  filteredGroups.value.find((group) => group.provider === selectedProvider.value)
  ?? filteredGroups.value[0]
  ?? null,
)

const rightModels = computed(() => currentGroup.value?.models ?? [])

function groupCount(provider: string): number {
  return props.groups.find((group) => group.provider === provider)?.models.length ?? 0
}

function rightLabel(provider: string, model: string): string {
  return `${provider}/${model}`
}

/** 渠道整组停用，或该模型自身停用 → 不可选（不是可选候选项）。 */
function groupOff(group: RoleCandidateGroup | null | undefined): boolean {
  return group?.disabled === true
}

function modelOff(group: RoleCandidateGroup | null | undefined, model: string): boolean {
  return groupOff(group) || Boolean(group?.disabledModels?.includes(model))
}

function offReason(group: RoleCandidateGroup | null | undefined, model?: string): string {
  if (groupOff(group)) return `渠道「${groupName(group)}」已停用`
  if (group && model && modelOff(group, model)) return `模型「${model}」已停用`
  return ''
}

function firstSelectableIndex(group: RoleCandidateGroup | null | undefined, models: string[]): number {
  const index = models.findIndex((model) => !modelOff(group, model))
  return index < 0 ? 0 : index
}

async function openDropdown(): Promise<void> {
  if (props.disabled) return
  open.value = true
  query.value = ''
  const boundProvider = providerOf(props.modelValue)
  const hasBinding = filteredGroups.value.some((group) =>
    group.models.some((model) => rightLabel(group.provider, model) === props.modelValue))
  selectedProvider.value = hasBinding && boundProvider
    ? boundProvider
    : filteredGroups.value[0]?.provider ?? ''
  activeIndex.value = Math.max(0, rightModels.value.findIndex(
    (model) => rightLabel(currentGroup.value?.provider ?? '', model) === props.modelValue,
  ))
  if (modelOff(currentGroup.value, rightModels.value[activeIndex.value] ?? '')) {
    activeIndex.value = firstSelectableIndex(currentGroup.value, rightModels.value)
  }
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

function pickProvider(provider: string): void {
  selectedProvider.value = provider
  const group = filteredGroups.value.find((item) => item.provider === provider) ?? null
  activeIndex.value = firstSelectableIndex(group, group?.models ?? [])
}

function choose(model: string): void {
  if (props.disabled || !currentGroup.value) return
  if (modelOff(currentGroup.value, model)) return
  emit('choose', rightLabel(currentGroup.value.provider, model))
  closeDropdown(true)
}

function moveActive(delta: number): void {
  const count = rightModels.value.length
  if (!count) return
  let next = activeIndex.value
  for (let step = 0; step < count; step += 1) {
    next = (next + delta + count) % count
    if (!modelOff(currentGroup.value, rightModels.value[next])) {
      activeIndex.value = next
      return
    }
  }
}

function onSearchKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') {
    event.preventDefault()
    closeDropdown(true)
    return
  }
  if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault()
    moveActive(event.key === 'ArrowDown' ? 1 : -1)
    return
  }
  if (event.key === 'Enter') {
    event.preventDefault()
    const model = rightModels.value[activeIndex.value]
    if (model) choose(model)
  }
}

function onDocumentPointerDown(event: PointerEvent): void {
  if (open.value && rootEl.value && !rootEl.value.contains(event.target as Node)) closeDropdown()
}

if (typeof document !== 'undefined') document.addEventListener('pointerdown', onDocumentPointerDown)
onUnmounted(() => {
  if (typeof document !== 'undefined') document.removeEventListener('pointerdown', onDocumentPointerDown)
})

/** 供外部「重新选择」按钮直接展开候选（重排绑定放错类型时用）。 */
defineExpose({ open: openDropdown })
</script>

<template>
  <div ref="rootEl" class="dd dd--roles" :class="{ open }">
    <button
      type="button"
      class="dd-btn"
      :data-testid="`role-select-${token}`"
      :aria-label="`${purposeLabel} 选择模型`"
      aria-haspopup="listbox"
      :aria-expanded="open ? 'true' : 'false'"
      :disabled="disabled"
      @click="toggleDropdown"
      @keydown.down.prevent="openDropdown"
    >
      <span class="model-color-dot" aria-hidden="true"></span>
      <span class="v">{{ selectedText }}</span>
      <span class="c">▾</span>
    </button>

    <div v-if="open" class="dd-pop dd-pop--two">
      <div class="dd-search">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">
          <circle cx="11" cy="11" r="8" /><path d="m21 21-4.3-4.3" />
        </svg>
        <input
          ref="searchEl"
          v-model="query"
          :data-testid="`role-search-${token}`"
          placeholder="搜索渠道或模型"
          autocomplete="off"
          @keydown="onSearchKeydown"
        />
        <span class="cnt">{{ resultCount }} / {{ totalModels }}</span>
      </div>

      <div class="dd-cols">
        <div class="dd-col dd-col--channels" role="group" aria-label="渠道">
          <button
            v-for="group in filteredGroups"
            :key="group.provider"
            type="button"
            class="dd-channel"
            :class="{ cur: group.provider === (currentGroup?.provider ?? ''), 'is-off': groupOff(group) }"
            :data-provider="group.provider"
            :disabled="groupOff(group)"
            :title="groupOff(group) ? offReason(group) : groupName(group)"
            @click="pickProvider(group.provider)"
          >
            <span class="dd-channel-name">{{ groupName(group) }}</span>
            <span v-if="groupOff(group)" class="dd-off-tag">已停用</span>
            <span class="dd-channel-count">{{ groupCount(group.provider) }}</span>
          </button>
          <div v-if="!filteredGroups.length" class="dd-zero">
            {{ query ? '没有匹配的渠道' : (emptyHint || '还没有可用模型，先去渠道管理添加') }}
          </div>
        </div>

        <div
          class="dd-col dd-col--models"
          role="listbox"
          :aria-label="`${purposeLabel}模型候选`"
        >
          <div v-if="currentGroup" class="dd-grp">
            <span class="d ok" aria-hidden="true"></span>
            <span>{{ groupName(currentGroup) }}</span>
            <span class="dd-grp-count">{{ rightModels.length }} 个模型</span>
          </div>
          <button
            v-for="(model, index) in rightModels"
            :key="`${currentGroup?.provider}/${model}`"
            type="button"
            class="dd-opt"
            :class="{
              cur: rightLabel(currentGroup?.provider ?? '', model) === modelValue,
              active: index === activeIndex,
              'is-off': modelOff(currentGroup, model),
            }"
            role="option"
            :aria-selected="rightLabel(currentGroup?.provider ?? '', model) === modelValue ? 'true' : 'false'"
            :aria-disabled="modelOff(currentGroup, model) ? 'true' : undefined"
            :disabled="modelOff(currentGroup, model)"
            :title="modelOff(currentGroup, model) ? `${offReason(currentGroup, model)}，先到渠道管理启用` : model"
            @click="choose(model)"
          >
            <span class="dd-model-name">{{ model }}</span>
            <span v-if="modelOff(currentGroup, model)" class="dd-off-tag">已停用</span>
            <span v-if="rightLabel(currentGroup?.provider ?? '', model) === modelValue" class="ck">✓</span>
          </button>
          <div v-if="!rightModels.length" class="dd-zero">
            {{ query
              ? `这个渠道没有匹配「${query}」的模型`
              : (emptyHint || '这个渠道还没有模型——到渠道管理拉取或添加') }}
          </div>
        </div>
      </div>

      <button type="button" class="dd-add" data-testid="role-add-to-library" @click="emit('add'); closeDropdown(true)">
        ＋ 去渠道管理添加模型
        <span>在渠道详情里拉取或手动添加模型，加入后即可在此选择</span>
      </button>
    </div>
  </div>
</template>
