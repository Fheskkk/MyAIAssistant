<script setup lang="ts">
/**
 * 用途配置面板：为 Agent 的每项职责指定模型（候选 = 渠道里已添加的模型），
 * 选中后展示其模态与价格；语音配置（渠道 / tts-asr / 参数 / 试听）并入本面板。
 *
 * A10b：八项用途统一为「先渠道、再模型」的两级下拉；不再有独立模型库页。
 */
import { computed, onUnmounted, ref } from 'vue'
import RoleModelSelect from '../../components/RoleModelSelect.vue'
import EmbeddingSpacesCard from './EmbeddingSpacesCard.vue'
import SpeechServiceCard from './SpeechServiceCard.vue'
import {
  findLibraryModel,
  healthText,
  library,
  libraryGroups,
  loadRoles,
  priceSummary,
  roles,
  rolesError,
  rolesLoading,
  saveRole as persistRole,
  type LibraryModel,
} from '../../stores/modelAdmin'

const emit = defineEmits<{ 'open-channels': [] }>()

interface PurposeDef {
  token: string
  name: string
  icon: string
  desc: string
}

const PURPOSES: PurposeDef[] = [
  { token: 'chat', name: '主对话', icon: '💬', desc: 'Agent 日常对话的默认模型 · 顶栏快捷切换与此处同源' },
  { token: 'soul_refine', name: '灵魂提炼', icon: '🌙', desc: '从对话与日记中小步演化身份、价值观与关系三份灵魂 · 建议使用强模型' },
  { token: 'compress', name: '压缩', icon: '🗜', desc: '折叠长对话上下文 · 保留关键事实与任务状态' },
  { token: 'injection_guard', name: '守卫', icon: '🛡', desc: '轮内提示注入检测 · 只检测，不替代操作审批' },
  { token: 'task_runner', name: '任务执行', icon: '⚙', desc: '后台任务与定时工作的自主执行模型' },
  { token: 'vision', name: '识图', icon: '👁', desc: '图片理解与截图读取 · 发图能力的前置绑定' },
  { token: 'embedding', name: 'embedding', icon: '🧩', desc: '构建与检索知识库和对话原文的向量 · 更换后需要重嵌' },
  { token: 'rerank', name: 'rerank', icon: '🎯', desc: '检索结果重排序 · 缺席回退任务执行绑定' },
]

interface PurposeRow extends PurposeDef {
  binding: string
  model: LibraryModel | null
}

const busy = ref('')
const errors = ref<Record<string, string>>({})
const ok = ref<Record<string, boolean>>({})
const okTimers = new Map<string, ReturnType<typeof setTimeout>>()

const purposeRows = computed<PurposeRow[]>(() =>
  PURPOSES.map((def) => {
    const binding = roles.value[def.token] ?? ''
    return { ...def, binding, model: findLibraryModel(binding) }
  }),
)

function modelTitle(row: PurposeRow): string {
  return row.model?.model ?? ''
}
function modelProvider(row: PurposeRow): string {
  return row.model?.provider ?? ''
}
function modelPrice(row: PurposeRow): string {
  return row.model ? priceSummary(row.model.price) : ''
}
function modelIn(row: PurposeRow): string {
  return row.model?.input_modalities.join(' + ') ?? ''
}
function modelOut(row: PurposeRow): string {
  return row.model?.output_modalities.join(' + ') ?? ''
}
function modelHealthText(row: PurposeRow): string {
  return row.model ? healthText(row.model.health) : ''
}

function markOk(token: string): void {
  ok.value = { ...ok.value, [token]: true }
  const previous = okTimers.get(token)
  if (previous) clearTimeout(previous)
  okTimers.set(token, setTimeout(() => {
    ok.value = { ...ok.value, [token]: false }
    okTimers.delete(token)
  }, 1800))
}

async function bind(token: string, value: string): Promise<void> {
  if (busy.value) return
  busy.value = token
  errors.value = { ...errors.value, [token]: '' }
  ok.value = { ...ok.value, [token]: false }
  try {
    await persistRole(token, value)
    markOk(token)
  } catch (error) {
    errors.value = {
      ...errors.value,
      [token]: error instanceof Error ? error.message : String(error),
    }
  } finally {
    busy.value = ''
  }
}

onUnmounted(() => {
  for (const timer of okTimers.values()) clearTimeout(timer)
  okTimers.clear()
})
</script>

<template>
  <div class="mm-panel" data-testid="model-purposes-panel">
    <div class="mm-head">
      <div>
        <h2 class="mm-title">用途配置</h2>
        <p class="mm-sub">为 Agent 的每项职责指定模型：先选渠道，再选该渠道的模型；选中后展示模态与价格。</p>
      </div>
      <div class="mm-head-actions">
        <button type="button" class="mm-btn mm-btn--ghost" :disabled="rolesLoading" @click="loadRoles">
          {{ rolesLoading ? '刷新中…' : '刷新' }}
        </button>
      </div>
    </div>

    <div v-if="rolesError" class="mm-banner mm-banner--err" role="alert">
      {{ rolesError }}
      <button type="button" class="mm-btn mm-btn--ghost mm-btn--sm" @click="loadRoles">重试</button>
    </div>
    <div v-if="!library.length" class="mm-banner mm-banner--info">
      还没有可绑定的模型，暂时无法绑定用途。请先到渠道管理拉取或添加模型，再回到这里选择。
      <button type="button" class="mm-link" @click="emit('open-channels')">去渠道管理添加 →</button>
    </div>

    <div class="mm-subhead">Agent 模型用途</div>
    <div class="mm-purpose-list">
      <article
        v-for="row in purposeRows"
        :key="row.token"
        class="mm-card mm-purpose"
        :class="{ 'is-hero': row.token === 'chat' }"
        :data-role="row.token"
      >
        <div class="mm-purpose-top">
          <span class="mm-p-icon" aria-hidden="true">{{ row.icon }}</span>
          <div class="mm-p-main">
            <div class="mm-p-name">
              {{ row.name }}<span class="mm-p-token">{{ row.token }}</span>
              <span v-if="row.token === 'vision'" class="mm-tag is-vision">发图前置</span>
            </div>
            <div class="mm-p-desc">{{ row.desc }}</div>
          </div>
          <div class="mm-p-side">
            <RoleModelSelect
              :token="row.token"
              :model-value="row.binding"
              :groups="libraryGroups"
              :disabled="busy === row.token"
              @choose="bind(row.token, $event)"
              @add="emit('open-channels')"
            />
          </div>
        </div>

        <div v-if="row.model" class="mm-summary">
          <span class="mm-summary-name">{{ modelTitle(row) }}</span>
          <span class="mm-modality">
            <span class="mm-mod">{{ modelIn(row) }}</span>
            <span class="mm-arrow" aria-hidden="true">→</span>
            <span class="mm-mod">{{ modelOut(row) }}</span>
          </span>
          <span class="mm-summary-price">{{ modelPrice(row) }}</span>
          <span class="mm-summary-src">{{ modelProvider(row) }}</span>
        </div>
        <div v-else-if="row.binding" class="mm-summary-empty">
          当前绑定 <span class="mm-mono">{{ row.binding }}</span> 不在渠道模型列表。请先到渠道管理添加该模型后重新选择，或直接改选其他已有模型；重新保存前保留原绑定。
          <button type="button" class="mm-link" @click="emit('open-channels')">去渠道管理</button>
        </div>
        <div v-else class="mm-summary-empty">
          尚未选择模型——点右侧下拉，先选渠道再选模型；候选来自渠道管理里已添加的模型。
        </div>

        <div
          v-if="row.model?.health && row.model.health.status !== 'ok'"
          class="mm-banner mm-banner--err"
          role="alert"
          data-testid="purpose-health-alert"
        >
          该模型当前不可用：{{ modelHealthText(row) }}
        </div>

        <div class="mm-p-status">
          <span v-if="busy === row.token" class="mm-hint">正在保存…</span>
          <span v-else-if="ok[row.token]" class="mm-ok">✓ 已保存</span>
          <span v-else class="mm-hint">{{ row.binding ? `当前：${row.binding}` : '未绑定' }}</span>
          <span v-if="errors[row.token]" class="mm-hint is-danger">{{ errors[row.token] }}</span>
        </div>
      </article>
    </div>

    <div class="mm-subhead">语音配置</div>
    <SpeechServiceCard />

    <div class="mm-subhead">向量空间</div>
    <EmbeddingSpacesCard />
  </div>
</template>
