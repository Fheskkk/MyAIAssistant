<script setup lang="ts">
/**
 * 设置 · MCP 页（settings/mcp）——MCP 服务面板整组平移（接口
 * 行为守恒，自 /settings 单页逐字平移）。
 *
 * MCP 服务面板：GET/POST/PUT/DELETE /mcp/servers + POST
 * /mcp/reload；台账渲染（state 徽标/工具数/启停/删除/行展开工具清单）+ 添加表单
 * （name/command/args 行编辑/env 键值对/confirm 开关）+ 写面后热重扫尾随；
 * 端点缺席 → placeholder-hint 占位（约定：不伪造数据行；探针有度——不重试）。
 */
import { onMounted, ref } from 'vue'
import { apiRequest } from '../../api/client'
import ErrorBanner from '../../components/ErrorBanner.vue'

// ---------------------------------------------------------------- MCP 面板

interface McpTool {
  name: string
  description: string
}

interface McpServerRow {
  name: string
  transport: string
  enabled: boolean
  state: string
  tool_count: number
  error?: string | null
  tools?: McpTool[]
  source?: string
  command?: string | null
}

const mcpServers = ref<McpServerRow[]>([])
const mcpTried = ref(false) // 已探针（缺席占位的触发面——探针前不渲染占位）
const mcpReady = ref(false) // 端点可达（rows 可渲染）
const mcpMutating = ref(false)
const mcpFormError = ref('')
const mcpAddName = ref('')
const mcpAddCommand = ref('')
const mcpAddArgs = ref('')
const mcpAddEnv = ref('')
const mcpAddConfirm = ref(false)
const mcpExpanded = ref('')

async function probeMcp(): Promise<void> {
  try {
    const data = await apiRequest<{ servers?: McpServerRow[] }>('GET', 'mcp/servers')
    mcpServers.value = Array.isArray(data?.servers) ? data.servers : []
    mcpReady.value = true
  } catch {
    // 端点缺席/不可达 → 占位（不伪造数据行）；探针有度：不重试
    mcpReady.value = false
  } finally {
    mcpTried.value = true
  }
}

async function tailReload(): Promise<void> {
  try {
    // 热重扫尾随面（写面后重扫；后端亦有自动尾随——双保险幂等）
    await apiRequest('POST', 'mcp/reload')
  } catch {
    // 尾随失败不阻断列表刷新
  }
}

async function afterMutation(): Promise<void> {
  await tailReload()
  await probeMcp()
}

async function toggleServer(row: McpServerRow): Promise<void> {
  if (mcpMutating.value) return
  mcpMutating.value = true
  mcpFormError.value = ''
  try {
    await apiRequest('PUT', `mcp/servers/${row.name}`, { enabled: !row.enabled })
    await afterMutation()
  } catch (e) {
    mcpFormError.value = e instanceof Error ? e.message : String(e)
  } finally {
    mcpMutating.value = false
  }
}

async function deleteServer(row: McpServerRow): Promise<void> {
  if (mcpMutating.value) return
  mcpMutating.value = true
  mcpFormError.value = ''
  try {
    await apiRequest('DELETE', `mcp/servers/${row.name}`)
    if (mcpExpanded.value === row.name) mcpExpanded.value = ''
    await afterMutation()
  } catch (e) {
    mcpFormError.value = e instanceof Error ? e.message : String(e)
  } finally {
    mcpMutating.value = false
  }
}

async function submitAdd(): Promise<void> {
  const name = mcpAddName.value.trim()
  const command = mcpAddCommand.value.trim()
  if (!name || !command || mcpMutating.value) return
  const args = mcpAddArgs.value
    .split('\n')
    .map((s) => s.trim())
    .filter(Boolean)
  const env: Record<string, string> = {}
  for (const line of mcpAddEnv.value.split('\n')) {
    const t = line.trim()
    const i = t.indexOf('=')
    if (t && i > 0) env[t.slice(0, i).trim()] = t.slice(i + 1).trim()
  }
  mcpMutating.value = true
  mcpFormError.value = ''
  try {
    await apiRequest('POST', 'mcp/servers', {
      name,
      transport: 'stdio',
      command,
      args,
      env,
      enabled: true,
      confirm: mcpAddConfirm.value,
    })
    mcpAddName.value = ''
    mcpAddCommand.value = ''
    mcpAddArgs.value = ''
    mcpAddEnv.value = ''
    mcpAddConfirm.value = false
    await afterMutation()
  } catch (e) {
    mcpFormError.value = e instanceof Error ? e.message : String(e)
  } finally {
    mcpMutating.value = false
  }
}

function transportLabel(transport: string): string {
  if (transport === 'stdio') return '本地程序'
  if (transport === 'http' || transport === 'sse') return '网络服务'
  return ''
}
function stateLabel(state: string): string {
  if (state === 'ok') return '正常'
  if (state === 'error') return '出错'
  if (state === 'disabled') return '已停用'
  return '未知状态'
}

function toggleExpand(name: string): void {
  mcpExpanded.value = mcpExpanded.value === name ? '' : name
}

onMounted(probeMcp)
</script>

<template>
  <div class="settings-page-body settings-board">
    <div class="settings-section settings-card--wide">
      <!-- MCP 服务面板（GET/POST/PUT/DELETE /mcp/servers + POST /mcp/reload；
           端点缺席 → placeholder-hint 占位，不伪造数据行） -->
      <div class="memory-card mb-3" data-testid="mcp-panel">
        <div class="text-sm font-semibold text-slate-200 mb-2">MCP 服务</div>
        <template v-if="mcpTried && mcpReady">
          <div
            v-for="row in mcpServers"
            :key="row.name"
            class="flex flex-wrap items-center gap-3 py-2"
          >
            <span class="text-sm text-slate-200">{{ row.name }}</span>
            <span class="text-xs text-slate-400">{{ transportLabel(row.transport) }}</span>
            <span
              class="text-xs"
              :style="{
                color: row.state === 'ok' ? 'var(--success)' : row.state === 'error' ? 'var(--danger)' : 'var(--text-dim)',
              }"
              >{{ stateLabel(row.state) }}</span
            >
            <span class="text-xs text-slate-400">工具数 {{ row.tool_count }}</span>
            <span v-if="row.error" class="text-xs" style="color: var(--danger)">{{ row.error }}</span>
            <button
              type="button"
              data-testid="mcp-toggle"
              class="send-btn"
              :disabled="mcpMutating"
              @click="toggleServer(row)"
            >
              {{ row.enabled ? '停用' : '启用' }}
            </button>
            <button
              type="button"
              data-testid="mcp-delete"
              class="send-btn"
              :disabled="mcpMutating"
              @click="deleteServer(row)"
            >
              删除
            </button>
            <button
              type="button"
              :data-testid="`mcp-row-expand-${row.name}`"
              class="send-btn"
              @click="toggleExpand(row.name)"
            >
              工具
            </button>
            <div v-if="mcpExpanded === row.name" class="w-full">
              <div v-for="t in row.tools || []" :key="t.name" class="text-xs text-slate-300">
                {{ t.name }}<span v-if="t.description"> — {{ t.description }}</span>
              </div>
              <div v-if="!(row.tools || []).length" class="text-xs text-slate-500">（无工具）</div>
            </div>
          </div>

          <!-- 添加表单：name + command + args（行编辑）+ env 键值对 + confirm 开关 -->
          <div class="flex flex-wrap items-center gap-3 py-2">
            <input
              v-model="mcpAddName"
              data-testid="mcp-add-name"
              type="text"
              placeholder="服务名称（小写字母/数字/下划线）"
              class="model-select"
            />
            <input
              v-model="mcpAddCommand"
              data-testid="mcp-add-command"
              type="text"
              placeholder="启动命令（如 npx）"
              class="model-select"
            />
            <label class="flex items-center gap-1 text-xs text-slate-300">
              <input v-model="mcpAddConfirm" data-testid="mcp-add-confirm" type="checkbox" />
              调用前需要确认
            </label>
            <button
              type="button"
              data-testid="mcp-add-submit"
              class="send-btn"
              :disabled="mcpMutating || !mcpAddName.trim() || !mcpAddCommand.trim()"
              @click="submitAdd"
            >
              添加
            </button>
          </div>
          <div class="flex flex-wrap items-center gap-3 pb-2">
            <textarea
              v-model="mcpAddArgs"
              data-testid="mcp-add-args"
              rows="2"
              placeholder="启动参数（每行一个）"
              class="model-select"
            ></textarea>
            <textarea
              v-model="mcpAddEnv"
              data-testid="mcp-add-env"
              rows="2"
              placeholder="环境变量（每行一个 名称=值）"
              class="model-select"
            ></textarea>
            <ErrorBanner :message="mcpFormError" />
          </div>
        </template>
        <div v-else-if="mcpTried && !mcpReady" class="placeholder-hint">
          MCP 服务管理暂不可用（服务器没有启用这项功能，或暂时连不上）。
        </div>
      </div>
    </div>
  </div>
</template>
