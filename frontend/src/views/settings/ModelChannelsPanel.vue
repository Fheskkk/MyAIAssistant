<script setup lang="ts">
/**
 * 渠道管理面板：渠道台账（地址/密钥状态/已入库模型数/余额），
 * 支持添加渠道（走拉取向导）、编辑、删除、拉取模型与余额探测。
 */
import { computed, ref } from 'vue'
import { apiRequest } from '../../api/client'
import ChannelPullDialog from './ChannelPullDialog.vue'
import {
  balanceBusy,
  balances,
  fetchBalance,
  healthText,
  library,
  libraryCountOf,
  loadLibrary,
  loadProviders,
  providers,
  providersError,
  providersLoading,
  type ModelHealth,
  type ModelProviderRow,
} from '../../stores/modelAdmin'

const emit = defineEmits<{ 'open-library': [provider: string] }>()

const pullOpen = ref(false)
const pullProvider = ref<ModelProviderRow | null>(null)
const copied = ref('')

const editOpen = ref(false)
const editName = ref('')
const editBaseUrl = ref('')
const editApiKey = ref('')
const editShowKey = ref(false)
const editBusy = ref(false)
const editError = ref('')

const deleteTarget = ref('')
const deleteBusy = ref(false)
const deleteError = ref('')

const totalModels = computed(() => library.value.length)

function libraryCount(provider: string): number {
  return libraryCountOf(provider)
}

function channelErrors(row: ModelProviderRow): ModelHealth[] {
  return row.health?.errors ?? []
}

function errorModelName(err: ModelHealth): string {
  return err.model && err.model !== '*' ? err.model : '渠道'
}

function balanceText(name: string): string {
  const info = balances.value[name]
  if (!info) return '余额未查询'
  if (!info.available) return info.note || '未获取到余额'
  if (typeof info.balance === 'number') {
    const currency = info.currency ? `${info.currency} ` : ''
    return `余额 ${currency}${info.balance.toFixed(2)}`
  }
  if (typeof info.limit === 'number') {
    const currency = info.currency ? `${info.currency} ` : ''
    return `额度上限 ${currency}${info.limit.toFixed(2)}`
  }
  return '已获取余额'
}

async function refresh(): Promise<void> {
  await Promise.all([loadProviders(), loadLibrary()])
}

function openAdd(): void {
  pullProvider.value = null
  pullOpen.value = true
}

function openPull(row: ModelProviderRow): void {
  pullProvider.value = row
  pullOpen.value = true
}

function closePull(): void {
  pullOpen.value = false
  pullProvider.value = null
  void refresh()
}

function onPullSaved(): void {
  pullOpen.value = false
  pullProvider.value = null
  void refresh()
}

function openEdit(row: ModelProviderRow): void {
  editName.value = row.name
  editBaseUrl.value = row.base_url
  editApiKey.value = ''
  editShowKey.value = false
  editError.value = ''
  editOpen.value = true
}

function closeEdit(): void {
  if (!editBusy.value) editOpen.value = false
}

async function saveEdit(): Promise<void> {
  if (editBusy.value) return
  editError.value = ''
  const baseUrl = editBaseUrl.value.trim()
  if (!/^https?:\/\//.test(baseUrl)) {
    editError.value = 'Base URL 需要以 http(s):// 开头。'
    return
  }
  editBusy.value = true
  try {
    const body: Record<string, string> = { base_url: baseUrl }
    if (editApiKey.value.trim()) body.api_key = editApiKey.value.trim()
    await apiRequest('PUT', `config/providers/${encodeURIComponent(editName.value)}`, body)
    editOpen.value = false
    await loadProviders()
  } catch (error) {
    editError.value = error instanceof Error ? error.message : String(error)
  } finally {
    editBusy.value = false
  }
}

function askDelete(name: string): void {
  deleteTarget.value = name
  deleteError.value = ''
}

function cancelDelete(): void {
  if (!deleteBusy.value) deleteTarget.value = ''
  deleteError.value = ''
}

async function confirmDelete(): Promise<void> {
  if (deleteBusy.value || !deleteTarget.value) return
  deleteBusy.value = true
  deleteError.value = ''
  try {
    await apiRequest('DELETE', `config/providers/${encodeURIComponent(deleteTarget.value)}`)
    deleteTarget.value = ''
    await refresh()
  } catch (error) {
    deleteError.value = error instanceof Error ? error.message : String(error)
  } finally {
    deleteBusy.value = false
  }
}

async function copyUrl(row: ModelProviderRow): Promise<void> {
  if (!row.base_url) return
  try {
    await navigator.clipboard.writeText(row.base_url)
  } catch {
    const input = document.createElement('textarea')
    input.value = row.base_url
    document.body.appendChild(input)
    input.select()
    document.execCommand('copy')
    input.remove()
  }
  copied.value = row.name
  setTimeout(() => {
    if (copied.value === row.name) copied.value = ''
  }, 1200)
}
</script>

<template>
  <div class="mm-panel" data-testid="model-channels-panel">
    <div class="mm-head">
      <div>
        <h2 class="mm-title">渠道管理</h2>
        <p class="mm-sub">接入 OpenAI 兼容渠道，统一管理地址、密钥与已入库模型。</p>
      </div>
      <div class="mm-head-actions">
        <button type="button" class="mm-btn mm-btn--ghost" :disabled="providersLoading" @click="refresh">
          {{ providersLoading ? '刷新中…' : '刷新' }}
        </button>
        <button type="button" class="mm-btn mm-btn--primary" data-testid="channel-add" @click="openAdd">
          ＋ 添加渠道
        </button>
      </div>
    </div>

    <div v-if="providersLoading" class="mm-card mm-empty">
      <div class="mm-empty-title">正在读取渠道…</div>
    </div>
    <div v-else-if="providersError" class="mm-card mm-empty">
      <div class="mm-empty-title">渠道面板暂不可达</div>
      <div class="mm-empty-sub">{{ providersError }}</div>
      <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="refresh">重试</button>
    </div>
    <div v-else-if="!providers.length" class="mm-card mm-empty">
      <div class="mm-empty-icon" aria-hidden="true">⛁</div>
      <div class="mm-empty-title">从接入第一个渠道开始</div>
      <div class="mm-empty-sub">添加渠道 → 拉取模型 → 勾选入库并补全标签/价格 → 在用途配置里绑定。</div>
      <div class="mm-empty-flow">
        <span class="mm-flow-step"><b>1</b>添加渠道</span>
        <span class="mm-flow-arrow">→</span>
        <span class="mm-flow-step"><b>2</b>勾选模型入库</span>
        <span class="mm-flow-arrow">→</span>
        <span class="mm-flow-step"><b>3</b>绑定用途</span>
      </div>
      <button type="button" class="mm-btn mm-btn--primary" @click="openAdd">＋ 添加第一个渠道</button>
      <div class="mm-hint" style="margin-top: 10px">完整密钥仅存本机环境配置，界面只显示设置状态。</div>
    </div>

    <div v-else class="mm-ch-list" data-testid="model-channel-list">
      <div class="mm-list-caption">
        <span>{{ providers.length }} 个渠道 · 模型库 {{ totalModels }} 个模型</span>
        <span class="mm-hint">拉取只得到候选，勾选后才写入模型库</span>
      </div>
      <article v-for="row in providers" :key="row.name" class="mm-ch-row" data-testid="model-channel-row">
        <div class="mm-ch-name">
          <span class="mm-ch-avatar">{{ row.name.slice(0, 1).toUpperCase() }}</span>
          <div class="mm-ch-name-main">
            <div class="mm-ch-name-line">
              <span class="mm-ch-title">{{ row.name }}</span>
              <span class="mm-tag" :class="row.source === 'tracked' ? 'is-text' : 'is-other'">
                {{ row.source === 'tracked' ? '出厂预置' : '本机自建' }}
              </span>
            </div>
            <div class="mm-ch-url" :title="row.base_url">{{ row.base_url }}</div>
          </div>
        </div>

        <div class="mm-ch-models">
          <button type="button" class="mm-link" @click="emit('open-library', row.name)">
            {{ libraryCount(row.name) }} 个模型
          </button>
          <span class="mm-dim">已入库</span>
        </div>

        <div class="mm-ch-status">
          <span class="mm-status">
            <i class="mm-dot" :class="row.api_key_set ? 'is-ok' : 'is-warn'"></i>
            {{ row.api_key_set ? '密钥已设' : '密钥未设' }}
          </span>
          <span class="mm-ch-balance" :class="{ 'mm-dim': !balances[row.name] }">
            {{ balanceText(row.name) }}
          </span>
          <span v-if="channelErrors(row).length" class="mm-status is-danger">
            <i class="mm-dot is-bad"></i>渠道异常
          </span>
        </div>

        <div class="mm-ch-actions">
          <button type="button" class="mm-icon-btn" title="拉取模型" aria-label="拉取模型" @click="openPull(row)">⭳</button>
          <button
            type="button"
            class="mm-icon-btn"
            title="查询余额"
            aria-label="查询余额"
            :disabled="balanceBusy === row.name"
            @click="fetchBalance(row.name)"
          >{{ balanceBusy === row.name ? '…' : '¥' }}</button>
          <button type="button" class="mm-icon-btn" title="复制地址" aria-label="复制地址" @click="copyUrl(row)">
            {{ copied === row.name ? '✓' : '⧉' }}
          </button>
          <button type="button" class="mm-icon-btn" title="编辑" aria-label="编辑" @click="openEdit(row)">✎</button>
          <button type="button" class="mm-icon-btn is-danger" title="删除" aria-label="删除" @click="askDelete(row.name)">🗑</button>
        </div>

        <div v-if="channelErrors(row).length" class="mm-ch-health">
          <div class="mm-banner mm-banner--err" role="alert" data-testid="channel-health-alert">
            <div v-for="err in channelErrors(row)" :key="`${err.model}-${err.error_code}`">
              <b>{{ errorModelName(err) }}</b>：{{ healthText(err) }}
            </div>
          </div>
        </div>
      </article>
    </div>

    <ChannelPullDialog
      v-if="pullOpen"
      :provider="pullProvider"
      @close="closePull"
      @saved="onPullSaved"
    />

    <!-- 编辑渠道 -->
    <div v-if="editOpen" class="mm-modal-layer">
      <div class="mm-scrim" @click="closeEdit"></div>
      <div class="mm-modal mm-modal--sm" role="dialog" aria-modal="true" aria-label="编辑渠道">
        <div class="mm-modal-head">
          <span class="mm-modal-glyph" aria-hidden="true">✎</span>
          <span class="mm-modal-title">编辑渠道 · {{ editName }}</span>
          <button type="button" class="mm-icon-btn mm-modal-x" aria-label="关闭" @click="closeEdit">✕</button>
        </div>
        <div class="mm-field">
          <label class="mm-label">Base URL<em>*</em></label>
          <input v-model="editBaseUrl" class="mm-input mm-input--mono" autocomplete="off" spellcheck="false" />
        </div>
        <div class="mm-field">
          <label class="mm-label">API Key</label>
          <div class="mm-input-row">
            <input
              v-model="editApiKey"
              class="mm-input mm-input--mono"
              :type="editShowKey ? 'text' : 'password'"
              placeholder="留空 = 保留旧密钥"
              autocomplete="new-password"
            />
            <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="editShowKey = !editShowKey">
              {{ editShowKey ? '隐藏' : '显示' }}
            </button>
          </div>
          <div class="mm-hint">渠道名创建后锁定；密钥不回显，留空表示不修改。</div>
        </div>
        <div v-if="editError" class="mm-banner mm-banner--err" role="alert">{{ editError }}</div>
        <div class="mm-modal-foot">
          <button type="button" class="mm-btn mm-btn--ghost" :disabled="editBusy" @click="closeEdit">取消</button>
          <button type="button" class="mm-btn mm-btn--primary" :disabled="editBusy" @click="saveEdit">
            {{ editBusy ? '保存中…' : '保存' }}
          </button>
        </div>
      </div>
    </div>

    <!-- 删除渠道 -->
    <div v-if="deleteTarget" class="mm-modal-layer">
      <div class="mm-scrim" @click="cancelDelete"></div>
      <div class="mm-modal mm-modal--sm" role="dialog" aria-modal="true" aria-label="删除渠道">
        <div class="mm-modal-head">
          <span class="mm-modal-glyph is-danger" aria-hidden="true">!</span>
          <span class="mm-modal-title">删除渠道</span>
          <button type="button" class="mm-icon-btn mm-modal-x" aria-label="关闭" @click="cancelDelete">✕</button>
        </div>
        <p class="mm-modal-text">
          确定删除渠道 <span class="mm-mono">{{ deleteTarget }}</span>？该渠道下的 {{ libraryCount(deleteTarget) }} 个模型库条目会一并移除。
        </p>
        <div class="mm-hint">仍被用途配置引用的渠道会被后端拒绝删除——请先改绑引用角色。</div>
        <div v-if="deleteError" class="mm-banner mm-banner--err" role="alert">{{ deleteError }}</div>
        <div class="mm-modal-foot">
          <button type="button" class="mm-btn mm-btn--ghost" :disabled="deleteBusy" @click="cancelDelete">取消</button>
          <button type="button" class="mm-btn mm-btn--danger" :disabled="deleteBusy" @click="confirmDelete">
            {{ deleteBusy ? '删除中…' : '确认删除' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>
