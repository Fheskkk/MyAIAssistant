<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  activeProfile,
  activeProfileId,
  addProfile,
  connectionIdentityError,
  connectionProfileError,
  deleteProfile,
  ensureConnectionProfiles,
  probeProfile,
  profiles,
  refreshActiveProfileIdentity,
  switchProfile,
  updateProfile,
} from '../../stores/connection'
import type { ConnectionProfile, ProbeReport } from '../../stores/connection'
import {
  clearResourceCache,
  formatResourceBytes,
  resourceCacheAvailable,
  resourceCacheStatus,
  resourceCacheUsage,
  subscribeResourceCache,
  syncResourceCache,
  type CacheStatus,
} from '../../companion/resourceCache'

const draftName = ref('')
const draftAddress = ref('')
const draftToken = ref('')
const showToken = ref(false)
const editingId = ref('')
const saving = ref(false)
const busyId = ref('')
const saveError = ref('')
const probeText = ref('')
const probeTarget = ref('')
const saved = ref(false)
const initialized = ref(false)
const ADDRESS_VALID_RE = /^https?:\/\//i

const formTitle = computed(() => (editingId.value ? '编辑连接档案' : '新增连接档案'))
const activeServerId = computed(() => activeProfile.value?.server_id || '未探测')
const activeCacheProfileId = computed(() => activeProfile.value?.id ?? '')
const activeCacheServerId = computed(() => activeProfile.value?.server_id ?? '')
const cacheAvailable = ref(false)
const cacheStatus = ref<CacheStatus>(resourceCacheStatus(''))
const cacheUsage = ref<number | null>(null)
const cacheBusy = ref(false)
const cacheConfirming = ref(false)
const cacheError = ref('')
const deleteTarget = ref<ConnectionProfile | null>(null)
const deleteBusy = ref(false)
const deleteError = ref('')
let stopCacheSubscription: (() => void) | null = null

function refreshCacheSnapshot(): void {
  const profileId = activeCacheProfileId.value
  cacheStatus.value = resourceCacheStatus(profileId)
  cacheConfirming.value = false
  cacheError.value = ''
  if (!profileId || !cacheAvailable.value) {
    cacheUsage.value = null
    return
  }
  void resourceCacheUsage(profileId).then((value) => {
    if (activeCacheProfileId.value === profileId) cacheUsage.value = value
  })
}

async function resyncCache(): Promise<void> {
  const profileId = activeCacheProfileId.value
  const serverId = activeCacheServerId.value
  if (!profileId || !serverId || cacheBusy.value) return
  cacheBusy.value = true
  cacheError.value = ''
  try {
    // Manual refresh covers shared core + currently used avatar and brand;
    // never download every registered model just because settings opened.
    const manifest = await syncResourceCache({ profileId, serverId, scope: 'brand' })
    if (activeCacheProfileId.value !== profileId) return
    if (manifest?.complete) {
      const cachedAvatars = [...manifest.keys()].filter((path) => path.endsWith('-头像.png'))
      const status = resourceCacheStatus(profileId)
      cacheStatus.value = {
        ...status,
        message: `${status.message}；已检查 ${cachedAvatars.length} 个头像，切换形象时仅同步该形象`,
      }
    }
    cacheUsage.value = await resourceCacheUsage(profileId)
  } finally {
    cacheBusy.value = false
  }
}

async function clearCurrentCache(): Promise<void> {
  const profileId = activeCacheProfileId.value
  if (!profileId || cacheBusy.value) return
  if (!cacheConfirming.value) {
    cacheConfirming.value = true
    return
  }
  cacheBusy.value = true
  cacheError.value = ''
  try {
    const cleared = await clearResourceCache(profileId)
    if (activeCacheProfileId.value !== profileId) return
    if (!cleared) cacheError.value = '清理失败：桌面缓存不可用或文件被占用'
    else cacheUsage.value = 0
  } finally {
    cacheBusy.value = false
    cacheConfirming.value = false
  }
}

watch([activeCacheProfileId, activeCacheServerId], refreshCacheSnapshot)

const probeClass = computed(() => {
  if (probeText.value.startsWith('已连接')) return 'ok'
  if (probeText.value && !probeText.value.startsWith('检测中')) return 'bad'
  return ''
})

function resetForm(): void {
  editingId.value = ''
  draftName.value = ''
  draftAddress.value = ''
  draftToken.value = ''
  saveError.value = ''
  saved.value = false
}

function startCreate(): void {
  resetForm()
}

function startEdit(profile: ConnectionProfile): void {
  editingId.value = profile.id
  draftName.value = profile.name
  draftAddress.value = profile.base_url
  draftToken.value = ''
  saveError.value = ''
  saved.value = false
}

async function onSave(): Promise<void> {
  const address = draftAddress.value.trim()
  if (!address) {
    saveError.value = '服务器地址不能为空：桌面客户端需要 http:// 或 https:// 地址。'
    saved.value = false
    return
  }
  if (!ADDRESS_VALID_RE.test(address)) {
    saveError.value = '服务器地址无效：须以 http:// 或 https:// 开头，未保存。'
    saved.value = false
    return
  }
  saveError.value = ''
  saving.value = true
  try {
    if (editingId.value) {
      await updateProfile(editingId.value, {
        name: draftName.value,
        baseUrl: address,
        token: draftToken.value.trim() || undefined,
      })
    } else {
      await addProfile({
        name: draftName.value,
        baseUrl: address,
        token: draftToken.value.trim() || undefined,
      })
    }
    saved.value = true
    resetForm()
  } catch (error) {
    saveError.value = error instanceof Error ? error.message : '保存失败'
    saved.value = false
  } finally {
    saving.value = false
  }
}

async function onSwitch(profile: ConnectionProfile): Promise<void> {
  if (profile.id === activeProfileId.value) return
  busyId.value = profile.id
  probeText.value = ''
  try {
    await switchProfile(profile.id)
  } catch (error) {
    saveError.value = error instanceof Error ? error.message : '切换失败'
  } finally {
    busyId.value = ''
  }
}

function askDelete(profile: ConnectionProfile): void {
  deleteTarget.value = profile
  deleteError.value = ''
}

function cancelDelete(): void {
  if (deleteBusy.value) return
  deleteTarget.value = null
  deleteError.value = ''
}

async function confirmDelete(): Promise<void> {
  const profile = deleteTarget.value
  if (!profile || deleteBusy.value) return
  deleteBusy.value = true
  deleteError.value = ''
  try {
    await deleteProfile(profile.id)
    if (editingId.value === profile.id) resetForm()
    deleteTarget.value = null
  } catch (error) {
    deleteError.value = error instanceof Error ? error.message : '删除失败'
  } finally {
    deleteBusy.value = false
  }
}

/** 把连接测试报告转成用户能看懂的一句话（成功也说明依据，失败带原因）。 */
function describeProbe(report: ProbeReport): string {
  const status = report.status ? `HTTP ${report.status}` : ''
  if (report.result === 'connected') {
    return status ? `已连接：后端服务可达（${status}）` : '已连接：后端服务可达'
  }
  if (report.result === 'auth-failed') {
    return `令牌错误（${status || 'HTTP 401'}）：请检查访问令牌`
      + (report.reason ? `；服务端说明：${report.reason}` : '')
  }
  // 代理/网关连不上后端：不管代理回的是 500 还是 502，都按「后端不可达」提示，
  // 避免把代理层的 HTTP 500 误当成后端自身报错。
  if (report.upstreamUnreachable) {
    return `后端不可达：代理未能连到后端${status ? `（${status}）` : ''}`
      + `：${report.reason || '请确认后端服务已启动'}`
  }
  const reason = report.reason || '请检查网络与服务器地址'
  return status ? `后端返回错误（${status}）：${reason}` : `后端不可达：${reason}`
}

async function onProbe(profile: ConnectionProfile): Promise<void> {
  busyId.value = profile.id
  probeTarget.value = profile.id
  probeText.value = '检测中…'
  try {
    probeText.value = describeProbe(await probeProfile(profile.id))
  } catch (error) {
    probeText.value = `检测失败：${error instanceof Error ? error.message : '未知错误'}`
  } finally {
    busyId.value = ''
  }
}

async function onRefreshIdentity(): Promise<void> {
  if (!activeProfileId.value) return
  try {
    await refreshActiveProfileIdentity()
  } catch (error) {
    saveError.value = error instanceof Error ? error.message : '身份探测失败'
  }
}

onMounted(async () => {
  cacheAvailable.value = resourceCacheAvailable()
  stopCacheSubscription = subscribeResourceCache((profileId, status) => {
    if (profileId === activeCacheProfileId.value) cacheStatus.value = { ...status }
  })
  await ensureConnectionProfiles()
  initialized.value = true
  refreshCacheSnapshot()
  if (activeProfileId.value) {
    try {
      await refreshActiveProfileIdentity()
    } catch {
      /* 身份探测失败不阻断设置页；错误由 connectionIdentityError 承载 */
    } finally {
      refreshCacheSnapshot()
    }
  }
})

onBeforeUnmount(() => {
  stopCacheSubscription?.()
  stopCacheSubscription = null
})
</script>

<template>
  <div class="settings-page-body settings-board">
    <section class="settings-card settings-section">
      <div class="sec-head">
        <div class="sec-title">连接档案<span class="sec-sub">桌面客户端 ↔ 多个常驻后端</span></div>
      </div>

      <div class="connection-actions" data-testid="connection-profile-list">
        <button type="button" data-testid="connection-profile-add" class="btn-sm" @click="startCreate">新增连接</button>
        <button
          v-if="activeProfile"
          type="button"
          data-testid="connection-identity-refresh"
          class="btn-sm"
          @click="onRefreshIdentity"
        >刷新身份</button>
      </div>

      <p v-if="connectionProfileError" data-testid="connection-profile-error" class="f-hint err">
        {{ connectionProfileError }}
      </p>
      <p v-if="connectionIdentityError" data-testid="connection-identity-error" class="f-hint err">
        {{ connectionIdentityError }}
      </p>
      <p v-if="initialized && !profiles.length" class="f-hint">尚未创建连接档案。新增一个后端地址即可开始。</p>

      <ul v-if="profiles.length" class="connection-profile-list">
        <li
          v-for="profile in profiles"
          :key="profile.id"
          data-testid="connection-profile-item"
          :data-profile-id="profile.id"
          :data-active="profile.id === activeProfileId ? 'true' : 'false'"
          class="connection-profile-row"
        >
          <div class="connection-profile-main">
            <div class="connection-profile-name">
              {{ profile.name }}
              <span
                v-if="profile.id === activeProfileId"
                data-testid="connection-active-badge"
                class="connection-active-badge"
              >当前</span>
            </div>
            <div class="connection-profile-url mono">{{ profile.base_url || '未配置地址' }}</div>
            <div class="connection-profile-identity">
              server_id：
              <span data-testid="connection-server-id">{{ profile.id === activeProfileId ? activeServerId : (profile.server_id || '未探测') }}</span>
            </div>
          </div>
          <div class="connection-profile-actions">
            <button
              type="button"
              data-testid="connection-profile-switch"
              class="btn-sm"
              :disabled="profile.id === activeProfileId || busyId === profile.id"
              @click="onSwitch(profile)"
            >切换</button>
            <button
              type="button"
              data-testid="connection-profile-test"
              class="btn-sm"
              :disabled="busyId === profile.id"
              @click="onProbe(profile)"
            >测试</button>
            <button type="button" data-testid="connection-profile-edit" class="btn-sm" @click="startEdit(profile)">编辑</button>
            <button type="button" data-testid="connection-profile-delete" class="btn-sm" :disabled="busyId === profile.id" @click="askDelete(profile)">删除</button>
          </div>
        </li>
      </ul>
      <p v-if="probeText && probeTarget" data-testid="connection-probe-result" class="dt-testline" :class="probeClass">
        {{ probeText }}
      </p>

      <div
        v-if="cacheAvailable && activeProfile?.id"
        class="connection-cache-card"
        data-testid="resource-cache-panel"
        :data-phase="cacheStatus.phase"
      >
        <div class="connection-cache-main">
          <div class="connection-cache-title">模型与头像缓存（仅当前连接）</div>
          <div class="f-hint" data-testid="resource-cache-status" role="status" aria-live="polite">
            {{ cacheStatus.message || '尚未同步；加载形象时只下载该形象的新增和变化文件。此处“检查更新”仅核对品牌与头像。' }}
          </div>
          <div class="f-hint mono" data-testid="resource-cache-summary">
            占用 {{ cacheUsage === null ? '读取中…' : formatResourceBytes(cacheUsage) }}
            <template v-if="cacheStatus.total">
              · 本次 {{ cacheStatus.total }} 项：{{ cacheStatus.cached }} 项未变化，{{ cacheStatus.downloaded }} 项已下载<template v-if="cacheStatus.failed">，{{ cacheStatus.failed }} 项失败</template>
            </template>
          </div>
          <div v-if="cacheError" class="f-hint err" data-testid="resource-cache-error">{{ cacheError }}</div>
        </div>
        <div class="connection-profile-actions">
          <button
            type="button"
            class="btn-sm"
            data-testid="resource-cache-resync"
            :disabled="cacheBusy || !activeCacheServerId"
            @click="resyncCache"
          >
            {{ cacheBusy ? '检查中…' : '检查更新' }}
          </button>
          <button
            type="button"
            class="btn-sm"
            data-testid="resource-cache-clear"
            :disabled="cacheBusy"
            @click="clearCurrentCache"
          >{{ cacheConfirming ? '再次点击确认清理' : '清理当前连接缓存' }}</button>
        </div>
      </div>
      <p v-else-if="cacheAvailable && initialized && activeProfile" class="f-hint">刷新身份后可管理当前连接的模型与头像缓存。</p>
    </section>

    <section class="settings-card settings-section">
      <div class="sec-head"><div class="sec-title">{{ formTitle }}<span class="sec-sub">令牌只存系统安全存储</span></div></div>
      <div class="f-row">
        <label class="f-label" for="conn-name">档案名称<span class="mono">name</span></label>
        <input id="conn-name" v-model="draftName" data-testid="connection-profile-name" type="text" class="input" placeholder="例如：家里的后端" @input="saved = false" />
      </div>
      <div class="f-row">
        <label class="f-label" for="conn-address">服务器地址<span class="mono">server_address</span></label>
        <input id="conn-address" v-model="draftAddress" data-testid="connection-server-address" type="text" class="input mono" placeholder="http://你的服务器地址:8800" @input="saved = false" />
        <p v-if="saveError" data-testid="connection-address-error" class="f-hint err">{{ saveError }}</p>
        <p v-else class="f-hint">必须填写 http(s) 绝对地址；保存时自动去除尾部斜杠。</p>
      </div>
      <div class="f-row">
        <label class="f-label" for="conn-token">访问令牌<span class="mono">token</span></label>
        <div class="f-ctrl">
          <input
            id="conn-token"
            v-model="draftToken"
            data-testid="connection-api-token"
            :type="showToken ? 'text' : 'password'"
            class="input mono"
            :placeholder="editingId ? '留空 = 保留已存令牌（不可查看）' : '后端开启认证时填写'"
            autocomplete="off"
            @input="saved = false"
          />
          <button type="button" data-testid="connection-token-toggle" class="btn-sm eye" :aria-pressed="showToken ? 'true' : 'false'" @click="showToken = !showToken">{{ showToken ? '隐藏' : '显示' }}</button>
        </div>
        <p class="f-hint">令牌只写入操作系统安全存储（桌面客户端），不进入 localStorage、日志或地址栏。</p>
      </div>
      <div class="connection-actions">
        <button type="button" data-testid="connection-save" class="send-btn settings-primary" :disabled="saving" @click="onSave">
          {{ editingId ? '保存修改' : '新增并保存' }}
        </button>
        <button v-if="editingId" type="button" data-testid="connection-profile-cancel" class="btn-sm" @click="resetForm">取消编辑</button>
        <span v-if="saved" class="rc-saved show">✓ 已保存</span>
      </div>
    </section>

    <!-- 删除连接档案：不可逆操作，必须二次确认 -->
    <div v-if="deleteTarget" class="mm-modal-layer">
      <div class="mm-scrim" @click="cancelDelete"></div>
      <div
        class="mm-modal mm-modal--sm"
        role="dialog"
        aria-modal="true"
        aria-label="删除连接档案"
        data-testid="connection-delete-dialog"
      >
        <div class="mm-modal-head">
          <span class="mm-modal-glyph is-danger" aria-hidden="true">!</span>
          <span class="mm-modal-title">删除连接档案</span>
          <button type="button" class="mm-icon-btn mm-modal-x" aria-label="关闭" @click="cancelDelete">✕</button>
        </div>
        <p class="mm-modal-text">
          确定删除连接档案 <span class="mm-mono">{{ deleteTarget.name }}</span>？该连接在本机保存的服务器地址、访问令牌、草稿和模型/头像缓存会一并删除，且不可恢复。
        </p>
        <div class="mm-hint">只清除这台设备上属于该连接的内容；后端服务器上的数据不受影响。</div>
        <div v-if="deleteError" class="mm-banner mm-banner--err" role="alert" data-testid="connection-delete-error">{{ deleteError }}</div>
        <div class="mm-modal-foot">
          <button type="button" class="mm-btn mm-btn--ghost" :disabled="deleteBusy" data-testid="connection-delete-cancel" @click="cancelDelete">取消</button>
          <button type="button" class="mm-btn mm-btn--danger" :disabled="deleteBusy" data-testid="connection-delete-confirm" @click="confirmDelete">
            {{ deleteBusy ? '删除中…' : '确认删除' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.connection-profile-list {
  list-style: none;
  margin: 12px 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.connection-profile-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 12px;
  border: 1px solid color-mix(in srgb, currentColor 14%, transparent);
  border-radius: 10px;
}
.connection-profile-row[data-active='true'] {
  border-color: color-mix(in srgb, #f59e0b 55%, transparent);
  background: color-mix(in srgb, #f59e0b 7%, transparent);
}
.connection-profile-main {
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.connection-profile-name {
  display: flex;
  align-items: center;
  gap: 8px;
  font-weight: 600;
}
.connection-profile-url,
.connection-profile-identity {
  font-size: 12px;
  opacity: 0.78;
  overflow-wrap: anywhere;
}
.connection-active-badge {
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 600;
  color: #92400e;
  background: #fde68a;
}
.connection-profile-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  flex-shrink: 0;
}
</style>
