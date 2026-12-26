<script setup lang="ts">
/** 账本根：明细 / 统计 / 我的 + 二级页与记一笔；连接设置复用宿主。 */
import { computed, nextTick, onActivated, onDeactivated, onMounted, onUnmounted, ref, watch } from 'vue'
import { App as CapacitorApp } from '@capacitor/app'
import type { PluginListenerHandle } from '@capacitor/core'
import '../accounting/ledger.css'
import {
  monthSummary, refreshAccountingData, reloadAll, resetAccountingView,
} from '../stores/accounting'
import { currentMonth } from '../accounting/format'
import { ensureHomeVisible, refreshHome, resetHomeState } from '../accounting/home'
import { publishMonthToWidget } from '../accounting/widget'
import { readLockEnabled, unlockLedger } from '../accounting/lock'
import HomeTab from '../accounting/pages/HomeTab.vue'
import StatsTab from '../accounting/pages/StatsTab.vue'
import MineTab from '../accounting/pages/MineTab.vue'
import CategoriesPage from '../accounting/pages/CategoriesPage.vue'
import DayDetailPage from '../accounting/pages/DayDetailPage.vue'
import RecordPage from '../accounting/pages/RecordPage.vue'

const props = defineProps<{ openRecordRequest?: boolean }>()
const emit = defineEmits<{
  close: []
  openRecordConsumed: []
}>()

type Tab = 'home' | 'stats' | 'mine'
const tab = ref<Tab>('home')
const subpage = ref<'categories' | 'day' | null>(null)
const dayDate = ref('')
const showRecord = ref(false)
const recordId = ref<string | null>(null)
const lockEnabled = ref(false)
const locked = ref(false)
const lockBusy = ref(false)
const lockHint = ref('')
const homeRef = ref<InstanceType<typeof HomeTab> | null>(null)
const tabbarVisible = computed(() => !subpage.value && !showRecord.value)
let backHandle: PluginListenerHandle | null = null
let appStateHandle: PluginListenerHandle | null = null
let resumeInFlight: Promise<void> | null = null
let disposed = false
/** KeepAlive 首次挂载会紧接着触发 onActivated，首次加载已在 onMounted 做，不重复拉。 */
let skipInitialActivated = true

function openCreate(): void {
  recordId.value = null
  showRecord.value = true
}

function openEdit(id: string): void {
  recordId.value = id
  showRecord.value = true
}

function closeRecord(): void {
  showRecord.value = false
  recordId.value = null
}

async function onSaved(date: string, isCreate: boolean): Promise<void> {
  closeRecord()
  tab.value = 'home'
  subpage.value = null
  if (isCreate) {
    await ensureHomeVisible(date)
    await refreshHome()
    await nextTick()
    homeRef.value?.locate(date)
  } else {
    await refreshHome()
  }
}

function openDay(date: string): void {
  dayDate.value = date
  subpage.value = 'day'
}

async function unlock(): Promise<void> {
  lockBusy.value = true
  lockHint.value = ''
  const result = await unlockLedger()
  if (result === 'unlocked' || result === 'unavailable') {
    locked.value = false
    if (result === 'unavailable') lockHint.value = '设备未设置锁屏，应用锁已放行'
    await reloadAll()
  } else {
    lockHint.value = '未完成身份验证'
  }
  lockBusy.value = false
}

/**
 * App 从后台切回前台：开着应用锁走原有锁定/解锁流程（解锁后子页重新挂载取数）；
 * 未开应用锁且未锁定则直接重拉账本数据，避免首次断网失败后只能退出重进。
 */
function onAppResume(): Promise<void> {
  if (resumeInFlight) return resumeInFlight
  const request = (async () => {
    const enabled = await readLockEnabled()
    lockEnabled.value = enabled
    if (locked.value || lockBusy.value) return
    if (enabled) {
      locked.value = true
      await unlock()
      return
    }
    await refreshAccountingData()
  })().finally(() => {
    if (resumeInFlight === request) resumeInFlight = null
  })
  resumeInFlight = request
  return request
}

async function onVisibility(): Promise<void> {
  if (document.visibilityState !== 'visible') return
  await onAppResume()
}

watch(monthSummary, (value) => {
  if (value) {
    void publishMonthToWidget(
      currentMonth(), value.expense_total_minor, value.income_total_minor,
    )
  }
})

watch(() => props.openRecordRequest, (requested) => {
  if (requested) {
    tab.value = 'home'
    subpage.value = null
    openCreate()
    emit('openRecordConsumed')
  }
})

/** 页签缓存后，只有账本可见时才占用系统返回键。 */
function registerBack(): void {
  if (backHandle) return
  CapacitorApp.addListener('backButton', () => {
    if (showRecord.value) closeRecord()
    else if (homeRef.value?.closeOverlay()) return
    else if (subpage.value) subpage.value = null
    else if (tab.value !== 'home') tab.value = 'home'
    else emit('close')
  }).then((handle) => { backHandle = handle }).catch(() => {})
}

function unregisterBack(): void {
  void backHandle?.remove()
  backHandle = null
}

onMounted(async () => {
  document.addEventListener('visibilitychange', onVisibility)
  CapacitorApp.addListener('appStateChange', ({ isActive }) => {
    if (isActive) void onAppResume()
  }).then((handle) => {
    if (disposed) void handle.remove()
    else appStateHandle = handle
  }).catch(() => {})
  lockEnabled.value = await readLockEnabled()
  if (lockEnabled.value) {
    locked.value = true
    await unlock()
  } else {
    await reloadAll()
  }
  registerBack()
  if (props.openRecordRequest) {
    openCreate()
    emit('openRecordConsumed')
  }
})

onActivated(() => {
  registerBack()
  if (skipInitialActivated) {
    skipInitialActivated = false
    return
  }
  if (!locked.value && !lockBusy.value && !lockEnabled.value) void refreshAccountingData()
})

onDeactivated(() => {
  unregisterBack()
})

onUnmounted(() => {
  disposed = true
  document.removeEventListener('visibilitychange', onVisibility)
  void appStateHandle?.remove()
  appStateHandle = null
  unregisterBack()
  resetHomeState()
  resetAccountingView()
})
</script>

<template>
  <div class="ledger-root">
    <template v-if="!locked">
      <HomeTab
        v-show="tab === 'home' && !subpage" ref="homeRef"
        @add="openCreate" @edit="openEdit"
      />
      <StatsTab v-show="tab === 'stats' && !subpage" @open-day="openDay" />
      <MineTab
        v-show="tab === 'mine' && !subpage"
        @categories="subpage = 'categories'"
        @imported="homeRef?.refresh()"
      />

      <CategoriesPage v-if="subpage === 'categories'" class="l-secondary-page" @back="subpage = null" />
      <DayDetailPage
        v-if="subpage === 'day'" class="l-secondary-page" :date="dayDate"
        @back="subpage = null" @edit="openEdit"
      />

      <nav v-if="tabbarVisible" class="l-tabbar" aria-label="账本主导航">
        <button :class="{ active: tab === 'home' }" @click="tab = 'home'">
          <span class="tab-icon">☷</span><span>明细</span>
        </button>
        <button :class="{ active: tab === 'stats' }" @click="tab = 'stats'">
          <span class="tab-icon">◔</span><span>统计</span>
        </button>
        <button :class="{ active: tab === 'mine' }" @click="tab = 'mine'">
          <span class="tab-icon">◉</span><span>我的</span>
        </button>
      </nav>

      <RecordPage
        v-if="showRecord" :record-id="recordId"
        @close="closeRecord" @saved="onSaved"
      />
    </template>

    <section v-else class="lock-gate">
      <span class="lock-emoji">🔒</span>
      <h1>账本已锁定</h1>
      <p>验证身份后查看收支</p>
      <button class="l-primary-btn" :disabled="lockBusy" @click="unlock">
        {{ lockBusy ? '等待验证…' : '解锁' }}
      </button>
      <small v-if="lockHint">{{ lockHint }}</small>
    </section>
  </div>
</template>

<style scoped>
.lock-gate {
  flex: 1; display: flex; flex-direction: column; align-items: center;
  justify-content: center; gap: 10px; padding: 32px; text-align: center;
}
.lock-emoji { font-size: 52px; }
.lock-gate h1 { margin: 6px 0 0; font-size: 20px; }
.lock-gate p { margin: 0 0 18px; color: var(--l-sub); font-size: 13px; }
.lock-gate small { color: var(--l-faint); font-size: 12px; }
</style>
