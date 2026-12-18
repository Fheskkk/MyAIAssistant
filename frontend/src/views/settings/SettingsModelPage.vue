<script setup lang="ts">
/**
 * 设置 · 模型设置（/settings/model）——三面板二级侧栏壳：
 * 渠道管理 / 模型库 / 用途配置。三面板共享 stores/modelAdmin 的渠道台账、
 * 模型库与角色绑定（进页拉取一次，面板切换零重复请求）。
 */
import { onMounted, ref } from 'vue'
import ModelChannelsPanel from './ModelChannelsPanel.vue'
import ModelLibraryPanel from './ModelLibraryPanel.vue'
import ModelPurposesPanel from './ModelPurposesPanel.vue'
import { loadLibrary, loadProviders, loadRoles } from '../../stores/modelAdmin'

type PanelKey = 'channels' | 'library' | 'purposes'

const PANELS: Array<{ key: PanelKey; label: string; icon: string; hint: string }> = [
  { key: 'channels', label: '渠道管理', icon: '⛁', hint: '接入点与拉取' },
  { key: 'library', label: '模型库', icon: '▤', hint: '标签 · 价格' },
  { key: 'purposes', label: '用途配置', icon: '✦', hint: '用途 · 语音' },
]

const panel = ref<PanelKey>('channels')
const libraryProviderFilter = ref('')

function selectPanel(next: PanelKey): void {
  panel.value = next
  if (next === 'library') libraryProviderFilter.value = ''
}

function openLibrary(provider = ''): void {
  libraryProviderFilter.value = provider
  panel.value = 'library'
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
        <ModelChannelsPanel v-if="panel === 'channels'" @open-library="openLibrary" />
        <ModelLibraryPanel
          v-else-if="panel === 'library'"
          :provider-filter="libraryProviderFilter"
          @clear-provider-filter="libraryProviderFilter = ''"
        />
        <ModelPurposesPanel v-else @open-library="openLibrary('')" />
      </div>
    </div>
  </div>
</template>
