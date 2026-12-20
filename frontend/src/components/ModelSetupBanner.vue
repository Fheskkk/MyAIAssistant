<script setup lang="ts">
/**
 * ModelSetupBanner ——「模型未配置」提示条（桌面对话页顶部）。
 *
 * - ready=false：按 required_missing/missing 列出缺的角色。缺对话模型用醒目
 *   阻断样式（发送被禁用），缺向量模型只警告「记忆/知识库暂不可用」，重排/识图
 *   等 optional 项用次级样式；
 * - 每项都有一枚按钮，直接跳到「设置 · 模型设置 · 用途配置」里对应的用途卡；
 * - 正常文档流（不 absolute/fixed）：不遮挡消息与输入框，窄窗自动换行；
 * - ready=null / 状态接口失败：不显示阻断条，最多一行「状态不可用」。
 */
import { computed } from 'vue'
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
}

const ROW_TEXT: Record<string, { text: string; action: string }> = {
  chat: { text: '暂时不能发送消息，先在设置中配置对话模型。', action: '去配置对话模型' },
  embedding: { text: '记忆和知识库暂不可用，聊天不受影响。', action: '去配置向量模型' },
  rerank: { text: '检索按普通排序，不影响对话。', action: '去配置重排模型' },
  vision: { text: '暂时不能发送图片。', action: '去配置识图模型' },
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
    return {
      role,
      label,
      text: copy?.text ?? '这项能力暂不可用。',
      action: copy?.action ?? `去配置${label}`,
      // optional 且不在 required_missing 里 = 纯可选项，只做次级提示
      optional: item?.optional === true && !status.requiredMissing.includes(role),
      blocking: role === 'chat',
    }
  })
})

const blocking = computed(() => rows.value.some((row) => row.blocking))
const headline = computed(() => {
  // 标题只列必需项（required_missing 口径）；可选项只在下面用次级样式提示
  const required = rows.value.filter((row) => !row.optional)
  if (required.length) return `还没有配置${required.map((row) => row.label).join('、')}`
  return rows.value.length ? '部分可选能力还没有配置' : ''
})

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
    <ul class="setup-rows">
      <li
        v-for="row in rows"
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
.setup-unavailable {
  margin: 8px 20px 0;
  font-size: 12px;
  color: var(--text-dim);
}
</style>
