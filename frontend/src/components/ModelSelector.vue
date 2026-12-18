<script setup lang="ts">
/**
 * ModelSelector ——对话模型选择器（顶栏）。
 *
 * 候选 = 模型库（GET /config/models）里的渠道/模型条目；当前绑定 = 角色
 * chat（GET /config/roles）。选中后走 PUT /config/roles/chat 持久化
 * 改绑（与设置页同一入口），成功后才更新显示；失败在面板内给出提示，
 * 不静默改坏模型。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import {
  library,
  libraryError,
  libraryGroups,
  loadLibrary,
  loadRoles,
  roles,
  rolesError,
  saveRole,
} from '../stores/modelAdmin'

const props = defineProps<{ editable?: boolean }>()
const emit = defineEmits<{ change: [model: string] }>()

const route = useRoute()
const open = ref(false)
const saving = ref('')
const error = ref('')

const current = computed(() => roles.value.chat ?? '')
const currentLabel = computed(() => current.value || '未选择')
/** 设置页内行内已回显当前绑定——顶栏按钮在设置族路由上不重复回显。 */
const showCurrentInButton = computed(() => !String(route.name ?? '').startsWith('settings'))

async function load(): Promise<void> {
  error.value = ''
  await Promise.all([loadLibrary(), loadRoles()])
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
    <button type="button" class="ms-btn" @click.stop="open = !open">
      <span class="text-xs text-slate-500">模型</span>
      <span v-if="showCurrentInButton" class="font-mono text-xs text-accent">{{ currentLabel }}</span>
      <span class="text-slate-600">▾</span>
    </button>
    <div v-if="open" class="ms-panel" @click.stop>
      <div v-if="error" class="ms-error" role="alert">{{ error }}</div>
      <template v-for="group in libraryGroups" :key="group.provider">
        <div class="ms-group-label">{{ group.provider }}</div>
        <button
          v-for="model in group.models"
          :key="`${group.provider}/${model}`"
          type="button"
          class="ms-item"
          :class="{ active: `${group.provider}/${model}` === current }"
          :disabled="!!saving"
          @click="choose(`${group.provider}/${model}`)"
        >
          <span class="font-mono">{{ model }}</span>
          <span v-if="`${group.provider}/${model}` === current" class="text-accent">✓</span>
          <span v-else-if="saving === `${group.provider}/${model}`" class="text-xs">切换中…</span>
        </button>
      </template>
      <div v-if="!library.length" class="ms-item placeholder-hint">
        {{ libraryError || rolesError || '还没有可用的模型，请到「设置 · 模型」添加' }}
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
.ms-panel {
  position: absolute;
  top: 100%;
  left: 0;
  margin-top: 6px;
  background: var(--card-bg);
  border: 1px solid var(--card-border);
  border-radius: 8px;
  padding: 6px;
  min-width: 260px;
  box-shadow: var(--popover-shadow);
  backdrop-filter: blur(18px) saturate(1.10);
  -webkit-backdrop-filter: blur(18px) saturate(1.10);
  z-index: 50;
  max-height: 420px;
  overflow-y: auto;
}
.ms-group-label {
  font-size: 11px;
  color: var(--text-dim);
  padding: 6px 8px 2px;
}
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
.ms-item:disabled { cursor: progress; opacity: .7; }
</style>
