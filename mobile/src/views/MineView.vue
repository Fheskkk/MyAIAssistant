<script setup lang="ts">
/**
 * 「我的」页：内容（笔记、安排、图库、记忆与知识、知识库）与应用（设置、关于）两块。
 *
 * 知识库页只读（库列表与 AI 可读状态）；建库、改说明、选库仍在电脑端。
 * 图库仍从对话右上角进入，这里作为第二个入口。
 * 「内容」第一行是「<助手名> 的笔记」（AI 自己维护的 Markdown 文档，只读覆盖层），
 * 第二行是「安排」（AI 排好的待办与日程，只读覆盖层）。
 */
import { computed } from 'vue'

import { avatars, brand } from '../stores/brand'
import { settings } from '../stores/settings'
import { notesTitle } from '../core/notesTitle'

const emit = defineEmits<{
  (event: 'open-settings'): void
  (event: 'open-about'): void
  (event: 'open-gallery'): void
  (event: 'open-memory'): void
  (event: 'open-knowledge'): void
  (event: 'open-notes'): void
  (event: 'open-intentions'): void
}>()

const server = computed(() => settings.serverBase.replace(/^https?:\/\//i, '') || '未连接')
const initial = computed(() => (brand.ai_name || 'AI').slice(0, 1))
const notesLabel = computed(() => notesTitle(brand.ai_name))
</script>

<template>
  <div class="mine-page">
    <header class="mine-header">我的</header>

    <main class="mine-body">
      <section class="mine-profile">
        <div class="mine-avatar" aria-hidden="true">
          <img v-if="avatars.ai" :src="avatars.ai" alt="" />
          <span v-else>{{ initial }}</span>
        </div>
        <div class="mine-profile-copy">
          <strong>{{ brand.ai_name }}</strong>
          <small>{{ server }}</small>
        </div>
      </section>

      <h2 class="mine-group">内容</h2>
      <section class="mine-card">
        <button
          class="mine-row"
          type="button"
          data-testid="mine-notes"
          @click="emit('open-notes')"
        >
          <span class="mine-row-copy">
            <strong class="mine-row-title" :title="notesLabel">{{ notesLabel }}</strong>
            <small>AI 自己维护的 Markdown 文档，只读</small>
          </span>
          <span class="mine-row-arrow" aria-hidden="true">›</span>
        </button>
        <button
          class="mine-row"
          type="button"
          data-testid="mine-intentions"
          @click="emit('open-intentions')"
        >
          <span class="mine-row-copy">
            <strong>安排</strong>
            <small>AI 排好的待办与日程，只读查看</small>
          </span>
          <span class="mine-row-arrow" aria-hidden="true">›</span>
        </button>
        <button
          class="mine-row"
          type="button"
          data-testid="mine-gallery"
          @click="emit('open-gallery')"
        >
          <span class="mine-row-copy">
            <strong>图库</strong>
            <small>照片、相册、标签与最近删除</small>
          </span>
          <span class="mine-row-arrow" aria-hidden="true">›</span>
        </button>
        <button
          class="mine-row"
          type="button"
          data-testid="mine-memory"
          @click="emit('open-memory')"
        >
          <span class="mine-row-copy">
            <strong>记忆与知识</strong>
            <small>对话原文索引、知识资料、日记与图库状态</small>
          </span>
          <span class="mine-row-arrow" aria-hidden="true">›</span>
        </button>
        <button
          class="mine-row"
          type="button"
          data-testid="mine-knowledge"
          @click="emit('open-knowledge')"
        >
          <span class="mine-row-copy">
            <strong>知识库</strong>
            <small>查看库列表与 AI 可读状态；建库、改说明在电脑端</small>
          </span>
          <span class="mine-row-arrow" aria-hidden="true">›</span>
        </button>
      </section>

      <h2 class="mine-group">应用</h2>
      <section class="mine-card">
        <button
          class="mine-row"
          type="button"
          data-testid="mine-settings"
          @click="emit('open-settings')"
        >
          <span class="mine-row-copy">
            <strong>设置</strong>
            <small>服务器连接、访问令牌、图标与更新</small>
          </span>
          <span class="mine-row-arrow" aria-hidden="true">›</span>
        </button>
        <button
          class="mine-row"
          type="button"
          data-testid="mine-about"
          @click="emit('open-about')"
        >
          <span class="mine-row-copy">
            <strong>关于</strong>
            <small>版本说明与数据存放位置</small>
          </span>
          <span class="mine-row-arrow" aria-hidden="true">›</span>
        </button>
      </section>
    </main>
  </div>
</template>

<style scoped>
/* 助手名可能很长：入口行标题单行省略，完整名字放 title 提示，不挤掉右侧箭头。 */
.mine-row-title {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
