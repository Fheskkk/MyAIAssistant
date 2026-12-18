<script setup lang="ts">
/** PostgreSQL/pgvector、投影与本地资产目录的存储健康卡。 */
import { computed, onMounted, ref } from 'vue'
import { apiRequest } from '../../api/client'
import ErrorBanner from '../../components/ErrorBanner.vue'

interface PostgresHealth {
  status: 'ok' | 'error'
  version?: string
  pgvector?: { installed: boolean; version: string | null }
  error?: string
}
interface ProjectionHealth {
  status: 'ok' | 'lagging' | 'error'
  lag_events?: number
  error?: string
}
interface AssetsHealth {
  status: 'ok' | 'missing' | 'error'
  files?: number
  bytes?: number
  stale_incoming?: number
  trash_files?: number
  duplicate_asset_ids?: string[]
  invalid_names?: string[]
  error?: string
}
interface StorageHealthBody {
  authority: { events: 'postgres'; vectors: 'postgres'; assets: 'filesystem' }
  postgres: PostgresHealth
  projection?: ProjectionHealth
  assets?: AssetsHealth
}

const loading = ref(false)
const error = ref('')
const data = ref<StorageHealthBody | null>(null)

async function reload(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    data.value = await apiRequest<StorageHealthBody>('GET', 'monitor/storage')
  } catch (e) {
    data.value = null
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

// 权威后端固定为：事件 PostgreSQL、向量 pgvector、资产本地文件。
const AUTHORITY_TEXT = 'PostgreSQL / pgvector / 本地文件'

const assetWarning = computed(() => {
  const assets = data.value?.assets
  if (!assets) return ''
  if (assets.duplicate_asset_ids?.length) return `重复资产 ID：${assets.duplicate_asset_ids.join('、')}`
  if (assets.invalid_names?.length) return `异常路径：${assets.invalid_names.join('、')}`
  return ''
})

function statusText(status: 'ok' | 'error'): string {
  return status === 'ok' ? '健康' : '异常'
}

function formatBytes(bytes?: number): string {
  const value = Number(bytes ?? 0)
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`
  return `${(value / 1024 / 1024).toFixed(1)} MB`
}

onMounted(() => {
  void reload()
})

defineExpose({ reload })
</script>

<template>
  <section class="memory-card mb-3" data-testid="monitor-block-storage">
    <div class="text-sm font-semibold text-slate-200 mb-2">存储服务</div>
    <ErrorBanner :message="error" />
    <div v-if="loading && !data" class="loading-skeleton" aria-hidden="true">
      <div class="loading-skeleton-line"></div>
      <div class="loading-skeleton-line"></div>
    </div>
    <template v-else-if="data">
      <div class="storage-grid">
        <div class="storage-service" data-testid="storage-postgres">
          <div class="storage-title">
            <span>PostgreSQL</span>
            <span :class="data.postgres.status === 'ok' ? 'storage-ok' : 'monitor-warn'">
              {{ statusText(data.postgres.status) }}
            </span>
          </div>
          <div v-if="data.postgres.version" class="storage-detail">{{ data.postgres.version }}</div>
          <div v-if="data.postgres.pgvector" class="storage-detail">
            <template v-if="data.postgres.pgvector.installed">pgvector {{ data.postgres.pgvector.version }}</template>
            <template v-else>pgvector 未安装</template>
          </div>
          <div v-if="data.postgres.error" class="monitor-warn storage-detail">健康检查失败</div>
        </div>
        <div v-if="data.projection" class="storage-service" data-testid="storage-projection">
          <div class="storage-title">
            <span>投影滞后</span>
            <span :class="data.projection.status === 'ok' ? 'storage-ok' : 'monitor-warn'">
              {{ data.projection.status === 'ok' ? '健康' : '滞后' }}
            </span>
          </div>
          <div v-if="data.projection.status === 'lagging'" class="storage-detail">
            落后 {{ data.projection.lag_events ?? 0 }} 个事件
          </div>
          <div v-if="data.projection.error" class="monitor-warn storage-detail">检查失败</div>
        </div>
        <div v-if="data.assets" class="storage-service" data-testid="storage-assets">
          <div class="storage-title">
            <span>本地资产目录</span>
            <span :class="data.assets.status === 'ok' ? 'storage-ok' : 'monitor-warn'">
              {{ data.assets.status === 'ok' ? '健康' : '异常' }}
            </span>
          </div>
          <div class="storage-detail">
            {{ data.assets.files ?? 0 }} 个文件 · {{ formatBytes(data.assets.bytes) }}
          </div>
          <div v-if="data.assets.stale_incoming" class="storage-detail">
            未完成临时文件 {{ data.assets.stale_incoming }} 个
          </div>
          <div v-if="assetWarning" class="monitor-warn storage-detail">{{ assetWarning }}</div>
          <div v-if="data.assets.error" class="monitor-warn storage-detail">检查失败</div>
        </div>
      </div>
      <div class="storage-authority">当前权威后端：{{ AUTHORITY_TEXT }}</div>
    </template>
  </section>
</template>

<style scoped>
.storage-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(240px, 1fr));
  gap: 10px;
}
.storage-service {
  border: 1px solid var(--border-soft);
  border-radius: 8px;
  padding: 10px;
}
.storage-title {
  display: flex;
  justify-content: space-between;
  font-size: 13px;
  font-weight: 600;
  color: var(--text-bright);
}
.storage-detail {
  margin-top: 5px;
  font-size: 12px;
  color: var(--text-dim);
  word-break: break-word;
}
.storage-ok {
  color: var(--accent);
}
.monitor-warn {
  color: var(--warn);
}
.storage-authority {
  margin-top: 10px;
  font-size: 12px;
  color: var(--text-dim);
}
</style>
