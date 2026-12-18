<script setup lang="ts">
/**
 * 更新横幅（主窗口应用级单例；overlay 形态在 App.vue 侧退场）。
 * 三态展示：available（发现新版，确认后才下载）/ up-to-date / failed；
 * downloading/installing 展示进度，成功路径由壳侧退出重启，无回显。
 */
import {
  dismissUpdater,
  installPendingUpdate,
  manualUpdateCheck,
  updater,
  updaterBannerVisible,
  updaterProgress,
} from '../stores/updater'
</script>

<template>
  <div
    v-if="updaterBannerVisible"
    class="update-banner mx-4 mt-3"
    data-testid="update-banner"
    :data-phase="updater.phase"
    role="status"
  >
    <div class="flex items-start gap-3">
      <div class="flex-1 min-w-0 text-sm">
        <template v-if="updater.phase === 'available'">
          <div class="font-semibold">发现新版本 v{{ updater.version }}</div>
          <div v-if="updater.notes" class="update-notes">{{ updater.notes }}</div>
          <div v-else class="update-notes">确认后下载并安装，应用会自动重启。</div>
        </template>
        <template v-else-if="updater.phase === 'checking'">正在检查更新…</template>
        <template v-else-if="updater.phase === 'up-to-date'">当前已是最新版本。</template>
        <template v-else-if="updater.phase === 'downloading'">
          正在下载更新<template v-if="updaterProgress !== null">（{{ updaterProgress }}%）</template>…
        </template>
        <template v-else-if="updater.phase === 'installing'">正在安装，应用即将自动重启…</template>
        <template v-else-if="updater.phase === 'failed'">
          检查更新失败<template v-if="updater.error">：{{ updater.error }}</template>
        </template>
      </div>
      <div class="flex items-center gap-2 shrink-0">
        <button
          v-if="updater.phase === 'available'"
          type="button"
          class="btn-sm"
          data-testid="update-install"
          @click="installPendingUpdate"
        >
          立即更新
        </button>
        <button
          v-if="updater.phase === 'available'"
          type="button"
          class="btn-sm"
          data-testid="update-dismiss"
          @click="dismissUpdater"
        >
          稍后
        </button>
        <button
          v-if="updater.phase === 'failed'"
          type="button"
          class="btn-sm"
          data-testid="update-retry"
          @click="manualUpdateCheck"
        >
          重试
        </button>
        <button
          v-if="updater.phase === 'up-to-date' || updater.phase === 'failed'"
          type="button"
          class="btn-sm"
          data-testid="update-close"
          @click="dismissUpdater"
        >
          关闭
        </button>
      </div>
    </div>
    <div v-if="updater.phase === 'downloading'" class="update-progress">
      <div class="update-progress-bar" :style="{ width: `${updaterProgress ?? 0}%` }" />
    </div>
  </div>
</template>
