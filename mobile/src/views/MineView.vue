<script setup lang="ts">
/**
 * 「我的」页：设置、知识库/图库、关于三块。
 *
 * 手机端没有知识库管理页（建库、改设置、按库重建都在电脑端），这里只给说明，
 * 不造一个假的管理界面；图库仍从对话右上角进入，这里作为第二个入口。
 */
import { computed } from 'vue'

import { avatars, brand } from '../stores/brand'
import { settings } from '../stores/settings'

const emit = defineEmits<{
  (event: 'open-settings'): void
  (event: 'open-about'): void
  (event: 'open-gallery'): void
  (event: 'open-memory'): void
}>()

const server = computed(() => settings.serverBase.replace(/^https?:\/\//i, '') || '未连接')
const initial = computed(() => (brand.ai_name || 'AI').slice(0, 1))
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
        <div class="mine-row static" data-testid="mine-knowledge">
          <span class="mine-row-copy">
            <strong>知识库</strong>
            <small>知识库存放在服务器，建库、改设置与按库重建在电脑端管理</small>
          </span>
        </div>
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
