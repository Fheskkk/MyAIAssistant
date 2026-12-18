<script setup lang="ts">
/**
 * CompanionPartsPanelView —— 独立「形象控制」面板窗口（右侧紧贴形象窗口）。
 *
 * VTS 式简化：只暴露模型作者在 VTS 中配好的表情与动作热键，导入即用；
 * 没有逐部件（ArtMesh/Parts）显隐开关——部件状态由模型参数与表情驱动。
 * 面板本身不加载模型：overlay 负责能力目录与激活态，经 Tauri 事件下发快照；
 * 面板只做点选/清除，并把命令发回 overlay。无桥（Web/测试）时静默空态。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import {
  publishCompanionAction,
  publishCompanionExpressionToggle,
  publishCompanionExpressionsClear,
  requestCompanionPartsSnapshot,
  subscribeCompanionPartsSnapshot,
  type CompanionPartsSnapshot,
} from '../overlay/parts-bridge'
import { closeOverlayPartsPanel } from '../overlay/window-actions'

const EMPTY_SNAPSHOT: CompanionPartsSnapshot = {
  displayName: '',
  parts: [],
  loading: true,
  error: '',
  capabilities: [],
  activeExpressions: [],
  actionBusyId: '',
  capabilityError: '',
}

const snapshot = ref<CompanionPartsSnapshot>({ ...EMPTY_SNAPSHOT })
const expressions = computed(() =>
  snapshot.value.capabilities.filter((item) => item.kind === 'expression_toggle'),
)
const actions = computed(() =>
  snapshot.value.capabilities.filter((item) => item.kind === 'action'),
)
const activeExpressionSet = computed(() => new Set(snapshot.value.activeExpressions))

let unsubscribe: (() => void) | null = null
let retryTimer: ReturnType<typeof setInterval> | null = null
let retryStopTimer: ReturnType<typeof setTimeout> | null = null

function stopRetry(): void {
  if (retryTimer !== null) {
    clearInterval(retryTimer)
    retryTimer = null
  }
  if (retryStopTimer !== null) {
    clearTimeout(retryStopTimer)
    retryStopTimer = null
  }
}

function toggleExpression(id: string): void {
  if (!id) return
  const next = new Set(snapshot.value.activeExpressions)
  if (next.has(id)) next.delete(id)
  else next.add(id)
  snapshot.value = { ...snapshot.value, activeExpressions: [...next] }
  publishCompanionExpressionToggle(id)
}

function clearExpressions(): void {
  snapshot.value = { ...snapshot.value, activeExpressions: [] }
  publishCompanionExpressionsClear()
}

function playAction(id: string): void {
  if (!id || snapshot.value.actionBusyId) return
  snapshot.value = { ...snapshot.value, actionBusyId: id }
  publishCompanionAction(id)
}

function closePanel(): void {
  closeOverlayPartsPanel()
}

function onPanelFocus(): void {
  requestCompanionPartsSnapshot()
}

onMounted(() => {
  window.addEventListener('focus', onPanelFocus)
  void subscribeCompanionPartsSnapshot((value) => {
    snapshot.value = value
    if (value.displayName || value.error) stopRetry()
  }).then((unsub) => {
    unsubscribe = unsub
  })
  requestCompanionPartsSnapshot()
  retryTimer = setInterval(() => requestCompanionPartsSnapshot(), 1500)
  retryStopTimer = setTimeout(() => stopRetry(), 10000)
})

onUnmounted(() => {
  window.removeEventListener('focus', onPanelFocus)
  stopRetry()
  unsubscribe?.()
  unsubscribe = null
})
</script>

<template>
  <div class="companion-parts-window" data-testid="companion-parts-window">
    <header class="companion-parts-window-head">
      <div class="companion-parts-window-title">
        <strong>形象控制</strong>
        <span v-if="snapshot.displayName" class="companion-parts-window-name">
          {{ snapshot.displayName }}
        </span>
      </div>
      <button
        type="button"
        class="companion-parts-close"
        aria-label="关闭形象控制"
        @click="closePanel"
      >
        ×
      </button>
    </header>
    <div v-if="expressions.length" class="companion-capability-section">
      <div class="companion-capability-head">
        <strong>表情</strong>
        <button type="button" class="btn-sm" @click="clearExpressions">清除表情</button>
      </div>
      <div class="companion-capability-grid" data-testid="companion-expressions">
        <button
          v-for="item in expressions"
          :key="item.id"
          type="button"
          class="companion-capability-chip"
          :class="{ on: activeExpressionSet.has(item.id) }"
          :disabled="!item.supported"
          :title="item.supported ? item.id : '该表情含暂不支持的 Blend'"
          :data-capability-id="item.id"
          :aria-pressed="activeExpressionSet.has(item.id)"
          @click="toggleExpression(item.id)"
        >{{ item.name }}</button>
      </div>
    </div>
    <div v-if="actions.length" class="companion-capability-section">
      <div class="companion-capability-head"><strong>动作</strong></div>
      <div class="companion-capability-grid" data-testid="companion-actions">
        <button
          v-for="item in actions"
          :key="item.id"
          type="button"
          class="companion-capability-chip companion-action-chip"
          :disabled="!item.supported || !!snapshot.actionBusyId"
          :data-capability-id="item.id"
          @click="playAction(item.id)"
        >{{ snapshot.actionBusyId === item.id ? '播放中…' : item.name }}</button>
      </div>
    </div>
    <div v-if="snapshot.capabilityError" class="companion-parts-note">{{ snapshot.capabilityError }}</div>
    <div v-if="snapshot.error" class="companion-parts-note">{{ snapshot.error }}</div>
    <div
      v-else-if="!expressions.length && !actions.length && !snapshot.displayName"
      class="companion-parts-note"
    >
      正在等待形象窗口…
    </div>
    <div
      v-else-if="!expressions.length && !actions.length"
      class="companion-parts-note"
    >
      当前形象没有可切换的表情或动作。
    </div>
    <p class="companion-parts-note">表情与动作来自模型自带的 VTS 配置，同组表情互斥，重叠效果后开的优先。</p>
  </div>
</template>
