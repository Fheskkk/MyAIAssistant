<script setup lang="ts">
/**
 * 生图服务卡（「设置 · 模型设置 · 用途配置」页内，与语音服务卡同型）：
 * - 生图渠道台账（注册表内厂商 bailian_wanx / openai_images 可增删改）；
 * - 生图模型绑定（generate: provider/model）；
 * - 主对话模型自带生图（模型库输出含「图片」）时不使用这里的工具，由主模型直接出图。
 */
import { onMounted, onUnmounted, ref } from 'vue'
import { apiRequest } from '../../api/client'

interface ImageProviderRow {
  name: string
  vendor: string
  vendor_ok: boolean
  base_url: string
  api_key_set: boolean
  env_var?: string
  source?: string
}

const providers = ref<ImageProviderRow[]>([])
const availableVendors = ref<string[]>([])
const binding = ref('')
const loading = ref(false)
const failed = ref(false)
const error = ref('')

const formOpen = ref(false)
const formMode = ref<'add' | 'edit'>('add')
const formName = ref('')
const formVendor = ref('')
const formBaseUrl = ref('')
const formApiKey = ref('')
const formBusy = ref(false)
const formError = ref('')

const deleteTarget = ref('')
const deleteBusy = ref(false)
const deleteError = ref('')

const bindProvider = ref('')
const bindModel = ref('')
const bindBusy = ref(false)
const bindError = ref('')
const bindOk = ref(false)

/** 生图厂商名称（界面显示中文，不直接露出厂商键）。 */
const VENDOR_LABELS: Record<string, string> = {
  bailian_wanx: '百炼万相',
  openai_images: 'OpenAI 生图',
}
function vendorLabel(vendor: string): string {
  return VENDOR_LABELS[vendor] ?? vendor
}
function bindingLabel(value: string): string {
  const split = splitRef(value)
  return split.provider && split.model ? `${split.provider} · ${split.model}` : (value || '')
}

function errText(value: unknown): string {
  return value instanceof Error ? value.message : String(value)
}

function splitRef(value: string): { provider: string; model: string } {
  const slash = value.indexOf('/')
  if (slash <= 0) return { provider: '', model: value }
  return { provider: value.slice(0, slash), model: value.slice(slash + 1) }
}

async function loadProviders(): Promise<void> {
  loading.value = true
  failed.value = false
  error.value = ''
  try {
    const data = await apiRequest<unknown>('GET', 'config/image/providers')
    const rows: ImageProviderRow[] = []
    const raw = (data as { providers?: unknown } | null)?.providers
    if (Array.isArray(raw)) {
      for (const item of raw) {
        if (!item || typeof item !== 'object') continue
        const rec = item as Record<string, unknown>
        if (typeof rec.name !== 'string' || !rec.name) continue
        rows.push({
          name: rec.name,
          vendor: typeof rec.vendor === 'string' ? rec.vendor : '',
          vendor_ok: rec.vendor_ok === true,
          base_url: typeof rec.base_url === 'string' ? rec.base_url : '',
          api_key_set: rec.api_key_set === true,
          env_var: typeof rec.env_var === 'string' ? rec.env_var : undefined,
          source: typeof rec.source === 'string' ? rec.source : undefined,
        })
      }
    }
    providers.value = rows
    const vendors = (data as { available_vendors?: unknown } | null)?.available_vendors
    availableVendors.value = Array.isArray(vendors)
      ? vendors.filter((item): item is string => typeof item === 'string' && item.length > 0)
      : []
    const current = (data as { binding?: unknown } | null)?.binding
    binding.value = typeof current === 'string' ? current : ''
    const split = splitRef(binding.value)
    bindProvider.value = split.provider
    bindModel.value = split.model
    bindError.value = ''
  } catch (err) {
    failed.value = true
    error.value = errText(err)
  } finally {
    loading.value = false
  }
}

function openAdd(): void {
  formMode.value = 'add'
  formName.value = ''
  formVendor.value = ''
  formBaseUrl.value = ''
  formApiKey.value = ''
  formError.value = ''
  formOpen.value = true
}

function openEdit(row: ImageProviderRow): void {
  if (!row.vendor_ok) return
  formMode.value = 'edit'
  formName.value = row.name
  formVendor.value = row.vendor
  formBaseUrl.value = row.base_url
  formApiKey.value = ''
  formError.value = ''
  formOpen.value = true
}

async function submitForm(): Promise<void> {
  if (formBusy.value) return
  formError.value = ''
  const name = formName.value.trim()
  const vendor = formVendor.value.trim()
  const baseUrl = formBaseUrl.value.trim()
  if (!/^[a-z0-9_]+$/.test(name)) {
    formError.value = '渠道代号只能用小写字母、数字和下划线。'
    return
  }
  if (formMode.value === 'add' && !vendor) {
    formError.value = '请选择生图厂商。'
    return
  }
  if (!/^https?:\/\//.test(baseUrl)) {
    formError.value = '接口地址需要以 http:// 或 https:// 开头。'
    return
  }
  if (formMode.value === 'add' && !formApiKey.value.trim()) {
    formError.value = '请填写密钥。'
    return
  }
  formBusy.value = true
  try {
    if (formMode.value === 'add') {
      await apiRequest('POST', 'config/image/providers', {
        name,
        vendor,
        base_url: baseUrl,
        api_key: formApiKey.value.trim(),
      })
    } else {
      const body: Record<string, string> = { base_url: baseUrl }
      if (formApiKey.value.trim()) body.api_key = formApiKey.value.trim()
      await apiRequest('PUT', `config/image/providers/${encodeURIComponent(name)}`, body)
    }
    formOpen.value = false
    await loadProviders()
  } catch (err) {
    formError.value = errText(err)
  } finally {
    formBusy.value = false
  }
}

async function confirmDelete(): Promise<void> {
  if (deleteBusy.value || !deleteTarget.value) return
  deleteBusy.value = true
  deleteError.value = ''
  try {
    await apiRequest('DELETE', `config/image/providers/${encodeURIComponent(deleteTarget.value)}`)
    deleteTarget.value = ''
    await loadProviders()
  } catch (err) {
    deleteError.value = errText(err)
  } finally {
    deleteBusy.value = false
  }
}

async function saveBinding(): Promise<void> {
  if (bindBusy.value) return
  const provider = bindProvider.value.trim()
  const model = bindModel.value.trim()
  bindError.value = ''
  bindOk.value = false
  if (!provider || !model) {
    bindError.value = '请选择生图渠道并填写模型名。'
    return
  }
  bindBusy.value = true
  try {
    await apiRequest('PUT', 'config/image/binding', { model: `${provider}/${model}` })
    binding.value = `${provider}/${model}`
    bindOk.value = true
  } catch (err) {
    bindError.value = errText(err)
  } finally {
    bindBusy.value = false
  }
}

async function clearBinding(): Promise<void> {
  if (bindBusy.value) return
  bindBusy.value = true
  bindError.value = ''
  bindOk.value = false
  try {
    await apiRequest('PUT', 'config/image/binding', { model: '' })
    binding.value = ''
    bindProvider.value = ''
    bindModel.value = ''
  } catch (err) {
    bindError.value = errText(err)
  } finally {
    bindBusy.value = false
  }
}

function onKeydown(event: KeyboardEvent): void {
  if (event.key === 'Escape') {
    formOpen.value = false
    deleteTarget.value = ''
  }
}

onMounted(() => {
  document.addEventListener('keydown', onKeydown)
  void loadProviders()
})
onUnmounted(() => {
  document.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <section class="mm-card mm-speech-card" data-testid="image-admin-panel">
    <div class="mm-sec-head">
      <div>
        <div class="mm-sec-title">
          生图服务<span class="mm-sec-sub">生图渠道 · 生图模型绑定</span>
        </div>
      </div>
      <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" :disabled="loading" @click="loadProviders">刷新渠道</button>
    </div>

    <div v-if="loading" class="mm-hint">正在读取生图渠道…</div>
    <div v-else-if="failed" class="mm-banner mm-banner--err">
      暂时读不到生图渠道：{{ error }}
      <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="loadProviders">重试</button>
    </div>
    <template v-else>
      <div v-if="providers.length" class="mm-speech-list">
        <div v-for="row in providers" :key="row.name" class="mm-speech-row">
          <span class="mm-speech-name">{{ row.name }}</span>
          <span class="mm-tag" :class="row.vendor_ok ? 'is-text' : 'is-warn'">{{ vendorLabel(row.vendor) }}</span>
          <span class="mm-speech-url" :title="row.base_url">{{ row.base_url }}</span>
          <span class="mm-status"><i class="mm-dot" :class="row.api_key_set ? 'is-ok' : 'is-warn'"></i>{{ row.api_key_set ? '密钥已设' : '密钥未设' }}</span>
          <div class="mm-row-actions">
            <button type="button" class="mm-icon-btn" title="编辑" :disabled="!row.vendor_ok" @click="openEdit(row)">✎</button>
            <button type="button" class="mm-icon-btn is-danger" title="删除" :disabled="!row.vendor_ok" @click="deleteTarget = row.name; deleteError = ''">🗑</button>
          </div>
        </div>
      </div>
      <div v-else class="mm-hint">还没有生图渠道——点击「添加生图渠道」接入。</div>

      <div class="mm-speech-actions">
        <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="openAdd">＋ 添加生图渠道</button>
      </div>

      <div v-if="formOpen" class="mm-inline-form">
        <div class="mm-form-grid">
          <div class="mm-field">
            <label class="mm-label">渠道代号</label>
            <input
              v-model="formName"
              class="mm-input mm-input--mono"
              placeholder="如 bailian（小写字母/数字/下划线）"
              autocomplete="off"
              :disabled="formMode === 'edit'"
            />
          </div>
          <div class="mm-field">
            <label class="mm-label">厂商</label>
            <select v-model="formVendor" class="mm-input mm-input--select" :disabled="formMode === 'edit'">
              <option value="" disabled>选择厂商…</option>
              <option v-for="vendor in availableVendors" :key="vendor" :value="vendor">{{ vendorLabel(vendor) }}</option>
            </select>
          </div>
        </div>
        <div class="mm-field">
          <label class="mm-label">接口地址</label>
          <input
            v-model="formBaseUrl"
            class="mm-input mm-input--mono"
            :placeholder="formVendor === 'bailian_wanx' ? 'https://dashscope.aliyuncs.com/api/v1' : 'https://…/v1'"
            autocomplete="off"
          />
        </div>
        <div class="mm-field">
          <label class="mm-label">密钥</label>
          <input
            v-model="formApiKey"
            class="mm-input mm-input--mono"
            type="password"
            :placeholder="formMode === 'edit' ? '留空 = 保留旧密钥' : '生图渠道密钥'"
            autocomplete="new-password"
          />
        </div>
        <div v-if="formError" class="mm-banner mm-banner--err">{{ formError }}</div>
        <div class="mm-inline-foot">
          <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" :disabled="formBusy" @click="formOpen = false">取消</button>
          <button type="button" class="mm-btn mm-btn--primary mm-btn--sm" :disabled="formBusy" @click="submitForm">
            {{ formBusy ? '保存中…' : formMode === 'add' ? '添加渠道' : '保存修改' }}
          </button>
        </div>
      </div>

      <div v-if="deleteTarget" class="mm-banner mm-banner--warn">
        确认删除生图渠道 {{ deleteTarget }}？被生图绑定引用的渠道需要先解除绑定。
        <div class="mm-banner-actions">
          <button type="button" class="mm-btn mm-btn--danger mm-btn--sm" :disabled="deleteBusy" @click="confirmDelete">
            {{ deleteBusy ? '删除中…' : '确认删除' }}
          </button>
          <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="deleteTarget = ''">取消</button>
        </div>
        <div v-if="deleteError" class="mm-hint is-danger">{{ deleteError }}</div>
      </div>

      <div class="mm-divider"></div>
      <div class="mm-form-sec-title">生图模型绑定</div>
      <div class="mm-speech-bind">
        <div class="mm-bind-row">
          <span class="mm-bind-label">生图模型</span>
          <select v-model="bindProvider" class="mm-input mm-input--select mm-input--small">
            <option value="">选择渠道…</option>
            <option v-for="row in providers" :key="row.name" :value="row.name">{{ row.name }}</option>
          </select>
          <input v-model="bindModel" class="mm-input mm-input--mono mm-input--small" placeholder="模型名（如 wanx2.1-t2i-turbo）" autocomplete="off" />
          <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" :disabled="bindBusy" @click="saveBinding">保存</button>
          <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" :disabled="bindBusy || !binding" @click="clearBinding">解除绑定</button>
          <span v-if="bindOk" class="mm-ok">✓ 已保存</span>
        </div>
        <div v-if="binding" class="mm-hint">当前使用：{{ bindingLabel(binding) }}</div>
        <div v-if="bindError" class="mm-hint is-danger">{{ bindError }}</div>
        <div class="mm-hint">
          配好渠道和生图模型后，AI 可在对话里调用生图工具出图。如果主对话模型本身支持直接出图（在它的「可输出」里勾了「图片」），
          会由主对话模型直接出图，不再使用这里的生图工具。
        </div>
      </div>
    </template>
  </section>
</template>
