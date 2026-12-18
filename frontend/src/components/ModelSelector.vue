<script setup lang="ts">
/**
 * ModelSelector ——chat 模型选择器（顶栏进 ModelSelector，
 * 设置页 .model-row 复用）。一比一移植 v8 组件骨架（ms-btn/ms-panel/ms-item），
 * 数据面从缺席的 getModels/switchModel 换到既有 GET/PUT /config：
 * - 顶栏形态（默认）：拉取当前绑定，下拉选中即 PUT 全局切换；
 * - 设置页形态（editable）：选中只回填（emit change），提交由调用方统一 PUT
 *   （当前没有调用方使用该形态，顶栏快捷切换面是本组件唯一消费面）。
 * providers 为空 → 面板内占位提示，不炸不请求他端。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { apiRequest } from '../api/client'
import { normalizeConfig } from '../api/normalize'

const props = defineProps<{ editable?: boolean }>()
const emit = defineEmits<{ change: [model: string] }>()

const route = useRoute()
const providers = ref<string[]>([])
const current = ref('')
const open = ref(false)

const currentLabel = computed(() => current.value || '-')
/** 设置页内行内已回显当前绑定——顶栏按钮在设置族路由上不重复回显（去重；同时绑定文本
 *  的首现位置唯一化到设置页行内，避免挂载期时序误读）。设置族路由名都以 settings 开头
 *  （settings-general 等），所以用前缀判定。 */
const showCurrentInButton = computed(() => !String(route.name ?? '').startsWith('settings'))

async function load(): Promise<void> {
  try {
    const view = normalizeConfig(await apiRequest<unknown>('GET', 'config'))
    providers.value = view.providers
    if (view.chat) current.value = view.chat
  } catch {
    /* 拉取失败保持现状（顶栏非关键面，不铺错误横幅） */
  }
}

async function choose(model: string): Promise<void> {
  open.value = false
  if (props.editable) {
    emit('change', model)
    return
  }
  try {
    await apiRequest('PUT', 'config', { roles: { chat: model } })
    current.value = model
    emit('change', model)
  } catch {
    /* 切换失败保持原值（顶栏静默降级） */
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
      <div
        v-for="p in providers"
        :key="p"
        class="ms-item"
        :class="{ active: p === current }"
        @click="choose(p)"
      >
        <span class="font-mono">{{ p }}</span>
        <span v-if="p === current" class="text-accent">✓</span>
      </div>
      <div v-if="!providers.length" class="ms-item placeholder-hint">providers 待后端 /config 返回</div>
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
  min-width: 220px;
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
  text-transform: uppercase;
}
.ms-item {
  display: flex;
  justify-content: space-between;
  padding: 6px 8px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 13px;
  color: var(--text-soft);
}
.ms-item:hover { background: var(--hover-wash); color: var(--text-bright); }
.ms-item.active { color: var(--accent); }
</style>
