<script setup lang="ts">
/**
 * 设置 · 模型设置（/settings/model）——两分区二级侧栏壳：
 * 渠道管理 / 用途配置。模型归属渠道，渠道详情直接列出该渠道的模型；
 * 独立「模型库」页在 A10b 退场。两分区共享 stores/modelAdmin 的渠道台账、
 * 模型与角色绑定（进页拉取一次，分区切换零重复请求）。
 */
import { onMounted, ref } from 'vue'
import ModelChannelsPanel from './ModelChannelsPanel.vue'
import ModelPurposesPanel from './ModelPurposesPanel.vue'
import { loadLibrary, loadProviders, loadRoles } from '../../stores/modelAdmin'

type PanelKey = 'channels' | 'purposes'

const PANELS: Array<{ key: PanelKey; label: string; icon: string; hint: string }> = [
  { key: 'channels', label: '渠道管理', icon: '⛁', hint: '渠道 · 模型' },
  { key: 'purposes', label: '用途配置', icon: '✦', hint: '用途 · 语音' },
]

const panel = ref<PanelKey>('channels')

function selectPanel(next: PanelKey): void {
  panel.value = next
}

/** 渠道里删除被绑定的模型时跳到这里改绑。 */
function openPurposes(): void {
  panel.value = 'purposes'
}

onMounted(() => {
  void loadProviders()
  void loadLibrary()
  void loadRoles()
})
</script>

<template>
  <div class="settings-page-body model-settings-page" data-testid="model-admin-panel">
    <div class="mm-shell">
      <nav class="mm-nav" aria-label="模型设置分区">
        <div class="mm-nav-title">模型设置</div>
        <button
          v-for="item in PANELS"
          :key="item.key"
          type="button"
          class="mm-nav-item"
          :class="{ active: panel === item.key }"
          :aria-current="panel === item.key ? 'page' : undefined"
          @click="selectPanel(item.key)"
        >
          <span class="mm-nav-icon" aria-hidden="true">{{ item.icon }}</span>
          <span class="mm-nav-text">
            <span class="mm-nav-label">{{ item.label }}</span>
            <span class="mm-nav-hint">{{ item.hint }}</span>
          </span>
        </button>
        <div class="mm-nav-foot">模型名 = 调用参数名<br />标签与价格落本机配置</div>
      </nav>

      <div class="mm-main">
        <ModelChannelsPanel v-if="panel === 'channels'" @open-purposes="openPurposes" />
        <ModelPurposesPanel v-else @open-channels="selectPanel('channels')" />
      </div>
    </div>
  </div>
</template>
