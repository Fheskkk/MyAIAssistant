<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { setThemePreference, themePreference, type ThemePreference } from '../../stores/theme'
import {
  activateCompanionAvatar,
  companionAvailability,
  companionUnavailableReason,
  deactivateCompanionAvatar,
  deleteCompanionAvatar,
  exportCompanionAvatar,
  importCompanionAvatar,
  listCompanionAvatars,
  previewCompanionAvatar,
  type CompanionAvatarSummary,
} from '../../stores/companion'
import { refreshDefaultAvatarStatus } from '../../stores/defaultAvatar'
import { clearResourceCache } from '../../companion/resourceCache'
import { readActiveProfile } from '../../api/base'
import {
  applyAvatarAsAppIcon,
  readOverlayVisible,
  setOverlayVisible,
  subscribeOverlayVisibilityChanged,
} from '../../desktop/bridge'
import type { CompanionDescriptor } from '../../companion/runtime'
import { hasAvatarAttribution, readAvatarAttribution } from '../../companion/attribution'
import { avatars as brandAvatars, brand, loadBrand } from '../../stores/brand'
import DefaultAvatarStatusCard from '../../components/DefaultAvatarStatusCard.vue'
import SettingsBrandAvatarCard from './SettingsBrandAvatarCard.vue'
import SettingsBrandNamesCard from './SettingsBrandNamesCard.vue'

const PREF_OPTIONS: Array<{ key: ThemePreference; label: string; en: string; desc: string }> = [
  { key: 'dawn', label: '薰衣草', en: 'dawn', desc: '薰衣草白瓷 · 日间默认' },
  { key: 'dusk', label: '夜紫', en: 'dusk', desc: '夜紫月雾 · 夜间模式' },
  { key: 'system', label: '跟随系统', en: 'system', desc: '随系统亮暗自动切换' },
]

// ── 形象目录（任务 15：后端 avatars/<id>/avatar.json 是唯一注册权威）──────────
const avatars = ref<CompanionAvatarSummary[]>([])
const activeAvatarId = ref('')
const defaultAvatarId = ref('')
const selected = ref<CompanionDescriptor | null>(null)
const avatarLoading = ref(false)
const avatarError = ref('')
const previewLoading = ref(false)
const previewError = ref('')
const switchingId = ref('')
const switchError = ref('')
const deactivateBusy = ref(false)
const appIconBusy = ref(false)
const appIconError = ref('')

// ── 形象开关（桌面壳：与托盘「显示形象」共用同一可见性状态源）──────────────
const overlayVisible = ref(true)
const overlayVisibilityAvailable = ref(false)
const overlayVisibilityBusy = ref(false)
const overlayVisibilityError = ref('')
let stopOverlayVisibility: (() => void) | null = null
let visibilityDisposed = false

// ── ZIP 导入 / 导出 / 删除（任务 16：服务端安全校验 + 原子发布）────────────
const importInput = ref<HTMLInputElement | null>(null)
const importing = ref(false)
const importError = ref('')
const importNotice = ref('')
const exportingId = ref('')
const exportError = ref('')
const deletingId = ref('')
const deleteConfirmId = ref('')
const deleteError = ref('')

function errText(value: unknown): string {
  return value instanceof Error ? value.message : String(value)
}

const currentAvatar = computed<CompanionAvatarSummary | null>(() => {
  return avatars.value.find((item) => item.id === activeAvatarId.value) ?? null
})

const otherAvatars = computed(() => {
  return avatars.value.filter((item) => item.id !== activeAvatarId.value)
})

const selectedSummary = computed<CompanionAvatarSummary | null>(() => {
  return avatars.value.find((item) => item.id === selected.value?.id) ?? null
})

const selectedCapabilityCounts = computed(() => {
  const capabilities = selected.value?.capabilities ?? []
  return {
    expressions: capabilities.filter((item) => item.kind === 'expression_toggle').length,
    actions: capabilities.filter((item) => item.kind === 'action').length,
    unsupported: capabilities.filter((item) => item.supported === false).length,
  }
})

const selectedImportWarnings = computed<Array<{ name?: unknown; reason?: unknown }>>(() => {
  const warnings = selected.value?.source?.warnings
  return Array.isArray(warnings) ? warnings as Array<{ name?: unknown; reason?: unknown }> : []
})

/** 作者 / 许可 / 来源（avatar.json 可选键或服务端从 LICENSE/SOURCE 解析）。 */
const selectedAttribution = computed(() => readAvatarAttribution(selected.value))
const selectedHasAttribution = computed(() => hasAvatarAttribution(selectedAttribution.value))

async function selectAvatar(id: string): Promise<void> {
  previewLoading.value = true
  previewError.value = ''
  switchError.value = ''
  deleteConfirmId.value = ''
  deleteError.value = ''
  try {
    selected.value = await previewCompanionAvatar(id)
  } catch (error) {
    previewError.value = `预览失败：${errText(error)}`
  } finally {
    previewLoading.value = false
  }
}

function triggerImport(): void {
  if (importing.value) return
  importError.value = ''
  importNotice.value = ''
  importInput.value?.click()
}

async function onImportFile(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  importing.value = true
  importError.value = ''
  importNotice.value = ''
  try {
    const avatar = await importCompanionAvatar(file)
    importNotice.value = `已导入「${avatar.display_name}」；当前形象保持不变，预览确认后再切换。`
    await loadAvatars()
  } catch (error) {
    importError.value = `导入失败（当前形象未变）：${errText(error)}`
  } finally {
    importing.value = false
  }
}

async function exportSelected(): Promise<void> {
  const target = selectedSummary.value
  if (!target || exportingId.value) return
  exportingId.value = target.id
  exportError.value = ''
  try {
    const { blob, filename } = await exportCompanionAvatar(target.id)
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = filename
    anchor.style.display = 'none'
    document.body.appendChild(anchor)
    anchor.click()
    document.body.removeChild(anchor)
    setTimeout(() => URL.revokeObjectURL(url), 0)
  } catch (error) {
    exportError.value = `导出失败：${errText(error)}`
  } finally {
    exportingId.value = ''
  }
}

function requestDelete(id: string): void {
  if (!id || deletingId.value || id === activeAvatarId.value) return
  deleteError.value = ''
  if (deleteConfirmId.value !== id) {
    deleteConfirmId.value = id
    return
  }
  void performDelete(id)
}

async function performDelete(id: string): Promise<void> {
  deletingId.value = id
  deleteConfirmId.value = ''
  deleteError.value = ''
  const isDefault = id === defaultAvatarId.value
  try {
    await deleteCompanionAvatar(id)
    if (isDefault) {
      // 服务端已删除模型并写 removed_by_user；同步清客户端资源缓存与状态卡。
      await clearAvatarResourceCache()
      await refreshDefaultAvatarStatus({ silent: true })
    }
    await loadAvatars()
  } catch (error) {
    deleteError.value = `删除失败：${errText(error)}`
  } finally {
    deletingId.value = ''
  }
}

async function clearAvatarResourceCache(): Promise<void> {
  try {
    const profileId = readActiveProfile()?.id ?? ''
    if (profileId) await clearResourceCache(profileId)
  } catch {
    /* 无桌面壳/缓存不可用时忽略；下次资源同步会按清单收敛 */
  }
}

/** 「去切换形象」：只把预览切到另一个可用形象，仍需用户点「使用此形象」。 */
async function focusOtherAvatar(): Promise<void> {
  const target = otherAvatars.value[0]
  if (target) await selectAvatar(target.id)
}

/** 「关闭虚拟形象」：清空 active_skin 并关闭桌面形象窗口；聊天/语音不受影响。 */
async function closeCompanionAvatar(): Promise<void> {
  if (deactivateBusy.value) return
  deactivateBusy.value = true
  deleteError.value = ''
  try {
    await deactivateCompanionAvatar()
    activeAvatarId.value = ''
    avatars.value = avatars.value.map((item) => ({ ...item, active: false }))
    if (overlayVisibilityAvailable.value) {
      await setOverlayVisible(false)
      overlayVisible.value = false
    }
    await loadAvatars()
  } catch (error) {
    deleteError.value = `关闭形象失败：${errText(error)}`
  } finally {
    deactivateBusy.value = false
  }
}

async function loadAvatars(): Promise<void> {
  avatarLoading.value = true
  avatarError.value = ''
  switchError.value = ''
  try {
    const payload = await listCompanionAvatars()
    avatars.value = payload.avatars
    activeAvatarId.value = payload.active_avatar_id
    defaultAvatarId.value = payload.default_avatar_id ?? ''
    const preferred =
      payload.avatars.find((item) => item.id === payload.active_avatar_id)
      ?? payload.avatars[0]
    if (preferred) {
      await selectAvatar(preferred.id)
    } else {
      selected.value = null
    }
  } catch (error) {
    avatarError.value = `形象列表加载失败：${errText(error)}`
    avatars.value = []
    selected.value = null
  } finally {
    avatarLoading.value = false
  }
}

/**
 * 内置形象下载完成后同步目录列表（只读刷新，不切换当前形象）。
 * 若当前预览项仍在目录里就保持选择，避免打断用户正在看的详情。
 */
async function syncAvatarsAfterDefaultDownload(): Promise<void> {
  try {
    const payload = await listCompanionAvatars()
    avatars.value = payload.avatars
    activeAvatarId.value = payload.active_avatar_id
    defaultAvatarId.value = payload.default_avatar_id ?? ''
    const selectedId = selected.value?.id ?? ''
    if (payload.avatars.some((item) => item.id === selectedId)) return
    const preferred =
      payload.avatars.find((item) => item.id === payload.active_avatar_id)
      ?? payload.avatars[0]
    if (preferred) await selectAvatar(preferred.id)
    else selected.value = null
  } catch {
    /* 列表刷新失败不影响下载完成这一事实；下次刷新可恢复 */
  }
}

async function switchSelected(): Promise<void> {
  const target = selected.value
  if (!target || switchingId.value) return
  if (target.id === activeAvatarId.value) return
  switchingId.value = target.id
  switchError.value = ''
  try {
    const descriptor = await activateCompanionAvatar(target.id)
    selected.value = descriptor
    activeAvatarId.value = descriptor.id
    avatars.value = avatars.value.map((item) => ({
      ...item,
      active: item.id === descriptor.id,
    }))
    // AI 未上传自定义聊天头像时，顶栏/左上角回退到新形象自带的头像。
    void loadBrand()
    // 后端切换成功 ≠ 前端运行时装载成功：资源缺失/运行库/WebGL 失败要明确提示。
    if (companionAvailability.value !== 'ready' && companionUnavailableReason.value) {
      switchError.value = `形象已切换，但加载失败：${companionUnavailableReason.value}`
    }
  } catch (error) {
    switchError.value = `切换失败（已保留当前形象）：${errText(error)}`
  } finally {
    switchingId.value = ''
  }
}

async function initOverlayVisibility(): Promise<void> {
  const visible = await readOverlayVisible()
  // 非桌面壳（浏览器调试）：不渲染开关，避免展示不可用入口。
  if (visible === null) return
  overlayVisibilityAvailable.value = true
  overlayVisible.value = visible
  const stop = await subscribeOverlayVisibilityChanged((next) => {
    overlayVisible.value = next
  })
  if (visibilityDisposed) stop?.()
  else stopOverlayVisibility = stop
}

async function toggleOverlayVisibility(): Promise<void> {
  if (overlayVisibilityBusy.value) return
  overlayVisibilityBusy.value = true
  overlayVisibilityError.value = ''
  try {
    overlayVisible.value = await setOverlayVisible(!overlayVisible.value)
  } catch (error) {
    overlayVisibilityError.value = `切换失败：${errText(error)}`
  } finally {
    overlayVisibilityBusy.value = false
  }
}

async function applyCurrentAvatarAsAppIcon(): Promise<void> {
  const avatarUrl = brandAvatars.value.ai
  if (!avatarUrl || appIconBusy.value) return
  const confirmed = window.confirm(
    `将把「${brand.value.ai_name}」的当前头像设为 APP 图标，保存后 APP 会自动重启。是否继续？`,
  )
  if (!confirmed) return
  appIconBusy.value = true
  appIconError.value = ''
  try {
    await applyAvatarAsAppIcon(avatarUrl)
  } catch (error) {
    appIconError.value = `设置失败，应用未重启：${errText(error)}`
  } finally {
    appIconBusy.value = false
  }
}

onMounted(() => {
  void loadAvatars()
  void initOverlayVisibility()
})

onBeforeUnmount(() => {
  visibilityDisposed = true
  stopOverlayVisibility?.()
  stopOverlayVisibility = null
})
</script>

<template>
  <div class="settings-page-body settings-board">
    <section class="settings-card settings-section">
      <div class="sec-head"><div class="sec-title">主题偏好<span class="sec-sub">三态 · 存本机偏好，切换即时生效</span></div></div>
      <div class="theme-cards" role="radiogroup" aria-label="主题偏好" data-testid="theme-pref-options">
        <button
          v-for="opt in PREF_OPTIONS"
          :key="opt.key"
          type="button"
          role="radio"
          class="theme-card"
          :class="[`theme-card--${opt.key}`, { on: themePreference === opt.key }]"
          :data-testid="`theme-pref-${opt.key}`"
          :aria-checked="themePreference === opt.key ? 'true' : 'false'"
          @click="setThemePreference(opt.key)"
        >
          <span class="tc-prev" aria-hidden="true"><span class="bar b1"></span><span class="bar b2"></span><span class="bar b3"></span><span class="dot"></span></span>
          <span class="tc-name"><span class="rd"></span>{{ opt.label }}<span v-if="opt.en !== 'system'" class="mono">{{ opt.en }}</span></span>
          <span class="tc-sub">{{ opt.desc }}</span>
        </button>
      </div>
      <div class="form-note">「跟随系统」会读取 prefers-color-scheme；显式选择薰衣草或夜紫后，顶栏仍可直接切换。</div>
    </section>

    <SettingsBrandAvatarCard />
    <SettingsBrandNamesCard class="settings-card--wide" />

    <section
      class="settings-card settings-section settings-card--wide settings-card--last"
      data-testid="companion-avatars"
    >
      <div class="sec-head">
        <div class="sec-title">形象<span class="sec-sub">来自当前后端 avatars/ 目录 · 切换无需重启</span></div>
        <div class="avatar-actions">
          <button
            type="button"
            class="btn-sm"
            data-testid="avatar-import"
            :disabled="importing"
            @click="triggerImport"
          >
            {{ importing ? '导入中…' : '导入 ZIP' }}
          </button>
          <input
            ref="importInput"
            type="file"
            accept=".zip,application/zip"
            data-testid="avatar-import-input"
            style="display: none"
            @change="onImportFile"
          />
          <button type="button" class="btn-sm" data-testid="avatar-refresh" :disabled="avatarLoading" @click="loadAvatars">刷新</button>
        </div>
      </div>

      <DefaultAvatarStatusCard @ready="syncAvatarsAfterDefaultDownload" />

      <div v-if="overlayVisibilityAvailable" class="row-toggle" data-testid="avatar-visible-row">
        <div class="tg">
          <div class="tg-label">显示虚拟形象</div>
          <div class="tg-sub">与托盘「显示形象」双向同步；关闭后形象窗口隐藏，可在此或托盘随时重新打开。</div>
        </div>
        <button
          type="button"
          role="switch"
          data-testid="avatar-visible-toggle"
          :aria-checked="overlayVisible ? 'true' : 'false'"
          :aria-label="overlayVisible ? '关闭虚拟形象' : '开启虚拟形象'"
          class="switch"
          :class="{ on: overlayVisible }"
          :disabled="overlayVisibilityBusy"
          @click="toggleOverlayVisibility"
        ><span class="sr-only">{{ overlayVisible ? '已开启' : '已关闭' }}</span></button>
      </div>
      <div v-if="overlayVisibilityError" class="form-note" data-testid="avatar-visible-error">{{ overlayVisibilityError }}</div>

      <div v-if="importing" class="form-note" data-testid="avatar-import-loading">正在校验并导入 ZIP…</div>
      <div v-if="importError" class="form-note" data-testid="avatar-import-error">{{ importError }}</div>
      <div v-else-if="importNotice" class="form-note" data-testid="avatar-import-notice">{{ importNotice }}</div>

      <div v-if="avatarLoading" class="form-note" data-testid="avatar-loading">正在读取形象目录…</div>
      <div v-else-if="avatarError" class="form-note" data-testid="avatar-error">{{ avatarError }}</div>
      <template v-else>
        <div v-if="avatars.length" class="theme-cards" data-testid="avatar-list">
          <button
            v-for="avatar in avatars"
            :key="avatar.id"
            type="button"
            class="theme-card"
            :class="{ on: selected?.id === avatar.id }"
            data-testid="avatar-item"
            :data-avatar-id="avatar.id"
            :aria-pressed="selected?.id === avatar.id ? 'true' : 'false'"
            @click="selectAvatar(avatar.id)"
          >
            <span class="tc-name">{{ avatar.display_name }}</span>
            <span class="tc-sub mono">{{ avatar.id }}</span>
            <span v-if="avatar.id === activeAvatarId" class="tc-sub">当前使用</span>
          </button>
        </div>
        <div v-else class="form-note" data-testid="avatar-empty">
          未发现形象目录——可直接导入原始 VTS 模型 ZIP（含 .vtube.json），也可在后端 avatars/&lt;id&gt;/ 放置模型与 avatar.json 后刷新。
        </div>

        <div v-if="currentAvatar" class="form-note" data-testid="avatar-current">
          当前形象：{{ currentAvatar.display_name }}
        </div>

        <div v-if="previewLoading" class="form-note" data-testid="avatar-preview-loading">正在预览…</div>
        <div v-if="previewError" class="form-note" data-testid="avatar-preview-error">{{ previewError }}</div>
        <div v-if="selected" class="avatar-preview" data-testid="avatar-preview">
          <div class="sec-title">{{ selected.display_name }}</div>
          <div class="form-note">模型入口 {{ selected.model_entry }} · 画布缩放 {{ selected.canvas?.scale ?? 1 }}</div>
          <div class="form-note mono" data-testid="avatar-preview-url">{{ selected.model_url }}</div>
          <div
            v-if="selected.capabilities?.length"
            class="form-note"
            data-testid="avatar-capability-summary"
          >
            已识别 {{ selectedCapabilityCounts.expressions }} 个表情、{{ selectedCapabilityCounts.actions }} 个动作<span v-if="selectedCapabilityCounts.unsupported">；{{ selectedCapabilityCounts.unsupported }} 个表情含暂不支持的混合方式，已在控制面板禁用</span>。
          </div>
          <div
            v-for="(warning, index) in selectedImportWarnings"
            :key="`${String(warning.name)}-${index}`"
            class="form-note"
            data-testid="avatar-import-warning"
          >
            未纳入：{{ warning.name || '未命名项' }}（{{ warning.reason || 'unsupported' }}）
          </div>
          <div class="avatar-attribution" data-testid="avatar-attribution">
            <div class="avatar-attribution-title">作者与许可</div>
            <template v-if="selectedHasAttribution">
              <div
                v-if="selectedAttribution.author"
                class="form-note"
                data-testid="avatar-attribution-author"
              >
                作者：{{ selectedAttribution.author }}
              </div>
              <div
                v-if="selectedAttribution.license"
                class="form-note"
                :class="{ 'attribution-license-text': selectedAttribution.license.length > 120 }"
                data-testid="avatar-attribution-license"
              >
                许可：{{ selectedAttribution.license }}
              </div>
              <div
                v-if="selectedAttribution.licenseUrl"
                class="form-note"
                data-testid="avatar-attribution-license-link"
              >
                许可链接：<a :href="selectedAttribution.licenseUrl" target="_blank" rel="noopener noreferrer">{{ selectedAttribution.licenseUrl }}</a>
              </div>
              <div
                v-if="selectedAttribution.sourceUrl"
                class="form-note"
                data-testid="avatar-attribution-source"
              >
                来源：<a :href="selectedAttribution.sourceUrl" target="_blank" rel="noopener noreferrer">{{ selectedAttribution.sourceLabel || selectedAttribution.sourceUrl }}</a>
              </div>
              <div
                v-else-if="selectedAttribution.sourceLabel"
                class="form-note"
                data-testid="avatar-attribution-source-text"
              >
                来源：{{ selectedAttribution.sourceLabel }}
              </div>
            </template>
            <div v-else class="form-note" data-testid="avatar-attribution-empty">
              该形象未提供作者与许可信息。
            </div>
          </div>
          <button
            type="button"
            class="settings-primary send-btn"
            data-testid="avatar-switch"
            :disabled="switchingId !== '' || selected.id === activeAvatarId"
            @click="switchSelected"
          >
            {{ switchingId === selected.id ? '切换中…' : '使用此形象' }}
          </button>
          <div class="avatar-actions">
            <button
              type="button"
              class="btn-sm"
              data-testid="avatar-export"
              :disabled="exportingId !== ''"
              @click="exportSelected"
            >
              {{ exportingId === selected.id ? '导出中…' : '导出 ZIP' }}
            </button>
            <button
              type="button"
              class="btn-sm"
              data-testid="avatar-delete"
              :disabled="deletingId !== '' || selected.id === activeAvatarId"
              @click="requestDelete(selected.id)"
            >
              {{
                deletingId === selected.id
                  ? '删除中…'
                  : deleteConfirmId === selected.id
                    ? '确认删除'
                    : '删除此形象'
              }}
            </button>
          </div>
          <div v-if="selected.id === activeAvatarId" class="form-note" data-testid="avatar-delete-protected">
            当前使用中的形象不可删除；请先切换到其他形象，或关闭虚拟形象后再删除。
            <div class="avatar-actions">
              <button
                v-if="otherAvatars.length > 0"
                type="button"
                class="btn-sm"
                data-testid="avatar-delete-switch-hint"
                @click="focusOtherAvatar"
              >
                去切换形象
              </button>
              <button
                type="button"
                class="btn-sm"
                data-testid="avatar-deactivate"
                :disabled="deactivateBusy"
                @click="closeCompanionAvatar"
              >
                {{ deactivateBusy ? '关闭中…' : '关闭虚拟形象' }}
              </button>
            </div>
          </div>
          <div v-else-if="deleteConfirmId === selected.id" class="form-note" data-testid="avatar-delete-confirm">
            再次点击「确认删除」将永久移除该形象目录（不可撤销）。
          </div>
          <div v-if="exportError" class="form-note" data-testid="avatar-export-error">{{ exportError }}</div>
          <div v-if="deleteError" class="form-note" data-testid="avatar-delete-error">{{ deleteError }}</div>
        </div>
        <div v-if="switchError" class="form-note" data-testid="avatar-switch-error">{{ switchError }}</div>
      </template>
    </section>

    <section
      v-if="overlayVisibilityAvailable"
      class="settings-card settings-section settings-card--wide"
      data-testid="app-icon-settings"
    >
      <div class="sec-head">
        <div class="sec-title">APP 图标<span class="sec-sub">使用当前 AI 助手头像 · 换头像后自动同步</span></div>
      </div>
      <div class="app-icon-setting">
        <img
          v-if="brandAvatars.ai"
          class="app-icon-preview"
          :src="brandAvatars.ai"
          :alt="`${brand.ai_name}当前头像`"
        />
        <div class="tg">
          <div class="tg-label">{{ brand.ai_name }}的头像</div>
          <div class="tg-sub">更换 AI 头像后会自动更新主窗口、任务栏和托盘图标；此处可手动重新应用并重启 APP。</div>
        </div>
        <button
          type="button"
          class="settings-primary send-btn"
          data-testid="apply-avatar-app-icon"
          :disabled="appIconBusy || !brandAvatars.ai"
          @click="applyCurrentAvatarAsAppIcon"
        >
          {{ appIconBusy ? '正在保存并重启…' : '以头像作为 APP 图标' }}
        </button>
      </div>
      <div v-if="!brandAvatars.ai" class="form-note">当前 AI 助手尚未设置头像，请先更换头像后再使用此功能。</div>
      <div v-if="appIconError" class="form-note err" data-testid="app-icon-error">{{ appIconError }}</div>
    </section>
  </div>
</template>
