<script setup lang="ts">
/**
 * ModelSelector ——对话模型选择器（顶栏）。
 *
 * A10b：候选只取「对话类」模型（输出含文本、非语音/向量/重排），按渠道分组；
 * 渠道不可用（密钥未设或健康异常）整组置灰。当前绑定 = 角色 chat
 * （GET /config/roles）；选中后走 PUT /config/roles/chat 持久化，与
 * 「设置 → 用途配置 → 主对话」同一份数据，成功后才更新显示；失败给中文提示。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import {
  channelUnavailable,
  isChatCapable,
  library,
  libraryError,
  loadLibrary,
  loadProviders,
  loadRoles,
  modelsOfProvider,
  providers,
  roles,
  rolesError,
  saveRole,
  type LibraryModel,
} from '../stores/modelAdmin'

const props = defineProps<{ editable?: boolean }>()
const emit = defineEmits<{ change: [model: string] }>()

const route = useRoute()
const open = ref(false)
const saving = ref('')
const error = ref('')

const current = computed(() => roles.value.chat ?? '')
/** 读取失败且没有已绑定值时，明确显示「状态不可用」，不把失败伪装成「未选择」。 */
const modelStatusUnknown = computed(
  () => !current.value && Boolean(libraryError.value || rolesError.value),
)
const currentLabel = computed(() =>
  modelStatusUnknown.value ? '状态不可用' : (current.value || '未选择'))
const modelStatusTitle = computed(() =>
  modelStatusUnknown.value
    ? `模型状态不可用：${rolesError.value || libraryError.value}`
    : (current.value || '尚未绑定对话模型'))
/** 设置页内行内已回显当前绑定——顶栏按钮在设置族路由上不重复回显。 */
const showCurrentInButton = computed(() => !String(route.name ?? '').startsWith('settings'))

interface ChatGroup {
  provider: string
  models: LibraryModel[]
  unavailable: boolean
  reason: string
}

/** 按渠道分组的对话类模型；没有渠道台账时退回模型自带 provider，避免整块空掉。 */
const chatGroups = computed<ChatGroup[]>(() => {
  const rows = new Map(providers.value.map((row) => [row.name, row]))
  const names = [...new Set(library.value.map((model) => model.provider))]
  return names
    .map((provider) => {
      const row = rows.get(provider)
      const unavailable = row ? channelUnavailable(row) : false
      const reason = unavailable
        ? (!row?.api_key_set ? '密钥未设' : '渠道异常')
        : ''
      return {
        provider,
        models: modelsOfProvider(provider).filter(isChatCapable),
        unavailable,
        reason,
      }
    })
    .filter((group) => group.models.length > 0)
})

const hasChatModel = computed(() => chatGroups.value.some((group) => !group.unavailable))

async function load(): Promise<void> {
  error.value = ''
  await Promise.all([loadLibrary(), loadRoles(), loadProviders()])
}

async function choose(refValue: string): Promise<void> {
  if (saving.value) return
  open.value = false
  if (props.editable) {
    emit('change', refValue)
    return
  }
  if (refValue === current.value) return
  saving.value = refValue
  error.value = ''
  try {
    await saveRole('chat', refValue)
    emit('change', refValue)
  } catch (e) {
    error.value = `模型没有切换成功：${e instanceof Error ? e.message : String(e)}`
    open.value = true
  } finally {
    saving.value = ''
  }
}

function onDocClick(): void {
  open.value = false
}

onMounted(() => {
  void load()
  document.addEventListener('click', onDocClick)
})
onUnmounted(() => document.removeEventListener('click', onDocClick))

defineExpose({ load })
</script>

<template>
  <div class="model-selector">
    <button type="button" class="ms-btn" :title="modelStatusTitle" @click.stop="open = !open">
      <span class="text-xs text-slate-500">模型</span>
      <span v-if="showCurrentInButton" class="font-mono text-xs" :class="{ 'ms-status-unknown': modelStatusUnknown, 'text-accent': !modelStatusUnknown }">{{ currentLabel }}</span>
      <span class="text-slate-600">▾</span>
    </button>
    <div v-if="open" class="ms-panel" @click.stop>
      <div v-if="error" class="ms-error" role="alert">{{ error }}</div>
      <template v-for="group in chatGroups" :key="group.provider">
        <div class="ms-group-label" :class="{ 'is-off': group.unavailable }">
          <span>{{ group.provider }}</span>
          <span v-if="group.unavailable" class="ms-group-off">{{ group.reason }} · 不可用</span>
        </div>
        <button
          v-for="model in group.models"
          :key="model.ref"
          type="button"
          class="ms-item"
          :class="{ active: model.ref === current, 'is-off': group.unavailable }"
          :disabled="!!saving || group.unavailable"
          :title="group.unavailable ? `${group.provider} ${group.reason}，先到设置里修复渠道` : model.ref"
          @click="choose(model.ref)"
        >
          <span class="font-mono">{{ model.model }}</span>
          <span v-if="model.ref === current" class="text-accent">✓</span>
          <span v-else-if="saving === model.ref" class="text-xs">切换中…</span>
        </button>
      </template>
      <div v-if="!chatGroups.length" class="ms-item placeholder-hint">
        {{ libraryError || rolesError || '还没有对话类模型。请到「设置 · 模型 → 渠道管理」拉取或添加，并确认输出模态含「文本」。' }}
      </div>
      <div v-else-if="!hasChatModel" class="ms-hint">
        对话类模型都在不可用的渠道里。先到「设置 · 模型 → 渠道管理」检查密钥或渠道异常。
      </div>
      <div v-else-if="!current" class="ms-hint">当前还没有绑定对话模型，选一个即可生效。</div>
    </div>
  </div>
</template>

<style scoped>
/* 1:1 移植自 v8 ModelSelector scoped 样式（色值 1:1 落冻结变量族——b 清扫：
 * 描边系 → --select-border/--card-border、hover 提亮 → --btn-hover-border、
 * 面板玻璃 → --card-bg、浮层阴影 → --popover-shadow、亮字系 → 文字族） */
.model-selector { position: relative; }
.ms-btn {
  display: flex;
  align-items: center;
  gap: 6px;
  background: none;
  border: 1px solid var(--select-border);
  border-radius: 6px;
  padding: 4px 10px;
  cursor: pointer;
  transition: border-color var(--dur-fast) var(--ease-soft);
}
.ms-btn:hover { border-color: var(--btn-hover-border); }
.ms-status-unknown { color: var(--warn); }
.ms-panel {
  position: absolute;
  top: 100%;
  left: 0;
  margin-top: 6px;
  background: var(--card-bg);
  border: 1px solid var(--card-border);
  border-radius: 8px;
  padding: 6px;
  min-width: 280px;
  box-shadow: var(--popover-shadow);
  backdrop-filter: blur(18px) saturate(1.10);
  -webkit-backdrop-filter: blur(18px) saturate(1.10);
  z-index: 50;
  max-height: 420px;
  overflow-y: auto;
}
.ms-group-label {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  font-size: 11px;
  color: var(--text-dim);
  padding: 6px 8px 2px;
}
.ms-group-label.is-off { opacity: .72; }
.ms-group-off { font-size: 10px; color: var(--warn); }
.ms-error {
  margin: 4px 6px 6px;
  padding: 6px 8px;
  border: 1px solid var(--danger);
  border-radius: 6px;
  color: var(--text-bright);
  font-size: 12px;
  line-height: 1.5;
  white-space: normal;
}
.ms-hint {
  padding: 6px 8px;
  color: var(--text-dim);
  font-size: 12px;
  white-space: normal;
}
.ms-item {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 6px 8px;
  border: 0;
  border-radius: 6px;
  background: none;
  cursor: pointer;
  font-size: 13px;
  color: var(--text-soft);
  text-align: left;
}
.ms-item:hover { background: var(--hover-wash); color: var(--text-bright); }
.ms-item.active { color: var(--accent); }
.ms-item.is-off { opacity: .45; }
.ms-item:disabled { cursor: not-allowed; }
.ms-item:disabled:hover { background: none; color: var(--text-soft); }
</style>
