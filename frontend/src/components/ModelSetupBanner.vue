<script setup lang="ts">
/**
 * ModelSetupBanner ——「模型未配置」提示条（桌面对话页顶部）。
 *
 * - ready=false：必需项（缺对话/向量）逐行醒目标注。缺对话模型用阻断样式
 *   （发送被禁用），缺向量模型只警告「记忆/知识库暂不可用」；
 * - 可选项（optional:true，如重排、识图）默认收成一条紧凑摘要
 *   「另有 N 项可选能力未配置（重排、识图）」，点击展开再逐项查看/配置，
 *   避免首次启动同屏四行；
 * - 每项都有一枚按钮，直接跳到「设置 · 模型设置 · 用途配置」里对应的用途卡；
 * - 正常文档流（不 absolute/fixed）：不遮挡消息与输入框，窄窗自动换行；
 * - ready=null / 状态接口失败：不显示阻断条，最多一行「状态不可用」。
 */
import { computed, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { SETUP_ROLE_LABELS, missingRoles, type SetupStatusItem } from '../api/setupStatus'
import { activeProfileId } from '../stores/connection'
import { setupStatus, setupStatusUnavailable } from '../stores/setupStatus'

const router = useRouter()

interface SetupRow {
  role: string
  label: string
  text: string
  action: string
  /** optional:true（服务端标记的可选项）→ 次级样式。 */
  optional: boolean
  /** 缺对话模型 = 唯一阻断项。 */
  blocking: boolean
  /** 绑定渠道/模型被用户显式停用（code=provider_disabled / model_disabled）。 */
  disabled: boolean
}

const ROW_TEXT: Record<string, { text: string; action: string }> = {
  chat: { text: '暂时不能发送消息，先在设置中配置对话模型。', action: '去配置对话模型' },
  // 向量 / 重排模型是配置托管项：改绑只能改配置文件 + 重启，按钮只跳到状态卡
  embedding: {
    text: '记忆和知识库暂不可用，聊天不受影响。在 models.yaml 或 models.local.yaml 的 roles.embedding 绑定向量模型后重启服务。',
    action: '查看向量模型状态',
  },
  rerank: {
    text: '检索按普通排序，不影响对话。可在 models.yaml 或 models.local.yaml 的 roles.rerank 绑定重排模型后重启。',
    action: '查看重排状态',
  },
  vision: { text: '暂时不能发送图片。', action: '去配置识图模型' },
}

const DISABLED_ROW_TEXT: Record<string, string> = {
  chat: '暂时不能发送消息',
  embedding: '记忆和知识库暂不可用，聊天不受影响',
  rerank: '检索按普通排序，不影响对话',
  vision: '暂时不能发送图片',
}

function isDisabledItem(item: SetupStatusItem | undefined): boolean {
  return item?.code === 'provider_disabled' || item?.code === 'model_disabled'
}

const rows = computed<SetupRow[]>(() => {
  const status = setupStatus.value
  if (!status || status.ready !== false) return []
  const byRole = new Map<string, SetupStatusItem>()
  for (const item of status.missing) byRole.set(item.role, item)
  return missingRoles(status).map((role) => {
    const item = byRole.get(role)
    const label = SETUP_ROLE_LABELS[role] || item?.label || role
    const copy = ROW_TEXT[role]
    const disabled = isDisabledItem(item)
    const reason = '绑定的渠道或模型已停用'
    return {
      role,
      label,
      text: disabled
        ? `${reason}，${DISABLED_ROW_TEXT[role] ?? '这项能力暂不可用'}。`
        : (copy?.text ?? '这项能力暂不可用。'),
      action: disabled ? '去启用或改绑' : (copy?.action ?? `去配置${label}`),
      // optional 且不在 required_missing 里 = 纯可选项，只做次级提示
      optional: item?.optional === true && !status.requiredMissing.includes(role),
      blocking: role === 'chat',
      disabled,
    }
  })
})

const blocking = computed(() => rows.value.some((row) => row.blocking))
/** 必需项逐行展示（缺对话/向量）。 */
const requiredRows = computed(() => rows.value.filter((row) => !row.optional))
/** 可选项默认折叠成一条摘要，点开再看。 */
const optionalRows = computed(() => rows.value.filter((row) => row.optional))
const optionalExpanded = ref(false)
const optionalNames = computed(() => (
  optionalRows.value.map((row) => row.label.replace(/模型$/, '')).join('、')
))
// 缺的可选能力集合变了（修好或新增）就回到默认折叠，避免保留过期展开态
watch(
  () => optionalRows.value.map((row) => row.role).join(','),
  () => { optionalExpanded.value = false },
)
const headline = computed(() => {
  // 标题只列必需项（required_missing 口径）；可选项只在摘要里提示
  if (requiredRows.value.length) {
    if (requiredRows.value.every((row) => row.disabled)) return '必需模型已停用'
    if (requiredRows.value.some((row) => row.disabled)) return '必需模型尚未就绪'
    return `还没有配置${requiredRows.value.map((row) => row.label).join('、')}`
  }
  if (!rows.value.length) return ''
  return optionalRows.value.some((row) => row.disabled)
    ? '部分可选能力未配置或已停用'
    : '部分可选能力还没有配置'
})
const optionalSummarySuffix = computed(() => (
  optionalRows.value.some((row) => row.disabled) ? '项可选能力未配置或已停用' : '项可选能力未配置'
))

/** 未知/接口失败：仅在已配置连接档案时给一行非阻塞说明（避免首次启动的噪声）。 */
const showUnavailable = computed(
  () => !rows.value.length && setupStatusUnavailable.value && Boolean(activeProfileId.value),
)

function openRoleSettings(role: string): void {
  void router.push({ path: '/settings/model', query: { panel: 'purposes', role } })
}
</script>

<template>
  <div
    v-if="rows.length"
    class="model-setup-banner"
    :class="{ 'is-blocking': blocking }"
    :role="blocking ? 'alert' : 'status'"
    data-testid="setup-status-banner"
  >
    <p class="setup-headline">{{ headline }}</p>
    <ul v-if="requiredRows.length" class="setup-rows">
      <li
        v-for="row in requiredRows"
        :key="row.role"
        class="setup-row"
        :class="{ 'is-optional': row.optional, 'is-blocking-row': row.blocking }"
        :data-role="row.role"
        :data-testid="`setup-status-${row.role}`"
      >
        <span class="setup-row-text">
          <span class="setup-row-label">{{ row.label }}</span>：{{ row.text }}
        </span>
        <button
          type="button"
          class="setup-action"
          :data-testid="`setup-action-${row.role}`"
          @click="openRoleSettings(row.role)"
        >
          {{ row.action }}
        </button>
      </li>
    </ul>
    <!-- 可选项：默认一条摘要，点开才展开逐项（首次启动不再同屏四行） -->
    <div v-if="optionalRows.length" class="setup-optional">
      <button
        type="button"
        class="setup-optional-summary"
        data-testid="setup-optional-summary"
        :aria-expanded="optionalExpanded"
        @click="optionalExpanded = !optionalExpanded"
      >
        <span class="setup-optional-text">
          另有 {{ optionalRows.length }} {{ optionalSummarySuffix }}（{{ optionalNames }}）
        </span>
        <span class="setup-optional-toggle">{{ optionalExpanded ? '收起' : '展开' }}</span>
      </button>
      <ul v-if="optionalExpanded" class="setup-optional-list" data-testid="setup-optional-list">
        <li
          v-for="row in optionalRows"
          :key="row.role"
          class="setup-row is-optional"
          :data-role="row.role"
          :data-testid="`setup-status-${row.role}`"
        >
          <span class="setup-row-text">
            <span class="setup-row-label">{{ row.label }}</span>：{{ row.text }}
          </span>
          <button
            type="button"
            class="setup-action"
            :data-testid="`setup-action-${row.role}`"
            @click="openRoleSettings(row.role)"
          >
            {{ row.action }}
          </button>
        </li>
      </ul>
    </div>
  </div>
  <p
    v-else-if="showUnavailable"
    class="setup-unavailable"
    role="status"
    data-testid="setup-status-unavailable"
  >
    配置状态不可用，聊天不受影响。
  </p>
</template>

<style scoped>
.model-setup-banner {
  margin: 10px 20px 0;
  padding: 10px 12px;
  min-width: 0;
  border: 1px solid var(--chip-warn-border);
  border-radius: var(--radius-md);
  background: var(--event-reminder-bg);
  color: var(--text-soft);
  font-size: 13px;
}
.model-setup-banner.is-blocking {
  border-color: var(--danger);
  background: var(--glass-bg);
  backdrop-filter: blur(18px) saturate(1.10);
}
.setup-headline {
  margin: 0 0 6px;
  font-weight: 600;
  color: var(--warn);
  overflow-wrap: anywhere;
}
.model-setup-banner.is-blocking .setup-headline { color: var(--danger); }
.setup-rows {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.setup-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 12px;
  min-width: 0;
}
.setup-row-text {
  flex: 1 1 220px;
  min-width: 0;
  overflow-wrap: anywhere;
  line-height: 1.55;
}
.setup-row-label { color: var(--text-body); }
.setup-row.is-blocking-row .setup-row-label { color: var(--danger); font-weight: 600; }
.setup-row.is-optional .setup-row-text {
  color: var(--text-dim);
  font-size: 12px;
}
.setup-action {
  flex: none;
  padding: 4px 12px;
  border-radius: 99px;
  border: 1px solid var(--chip-accent-border);
  background: var(--chip-accent-bg);
  color: var(--chip-accent-text);
  font-family: inherit;
  font-size: 12px;
  cursor: pointer;
  transition: background var(--dur-fast) var(--ease-soft), border-color var(--dur-fast) var(--ease-soft);
}
.setup-action:hover { background: var(--chip-accent-bg-hover); }
.setup-row.is-optional .setup-action {
  border-color: var(--border-soft);
  background: transparent;
  color: var(--text-dim);
}
.setup-row.is-optional .setup-action:hover { color: var(--text-soft); }
/* 可选项摘要：一条紧凑行，点开才展开列表 */
.setup-optional { margin-top: 6px; min-width: 0; }
.setup-optional-summary {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 8px;
  width: 100%;
  min-width: 0;
  padding: 2px 0;
  border: 0;
  background: transparent;
  color: var(--text-dim);
  font-family: inherit;
  font-size: 12px;
  text-align: left;
  cursor: pointer;
}
.setup-optional-summary:hover { color: var(--text-soft); }
.setup-optional-text {
  flex: 1 1 220px;
  min-width: 0;
  overflow-wrap: anywhere;
  line-height: 1.5;
}
.setup-optional-toggle { flex: none; color: var(--chip-accent-text); }
.setup-optional-list {
  margin: 6px 0 0;
  padding: 0 0 0 8px;
  list-style: none;
  border-left: 2px solid var(--border-soft);
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.setup-unavailable {
  margin: 8px 20px 0;
  font-size: 12px;
  color: var(--text-dim);
}
</style>
