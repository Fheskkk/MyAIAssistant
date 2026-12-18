<script setup lang="ts">
/**
 * MemoryView（memory）——记忆页。
 *
 * 普通提炼记忆已退场，本页只做状态与授权，不做对话原文搜索：
 * - 对话原文库说明（收录什么/不收录什么）+ GET /recall/status 的
 *   conversation_index 索引状态（键缺席时明确显示「状态不可用」，不展示 0）；
 * - 知识库列表与详情（KnowledgeLibrariesCard：内置三库 + 自建库的外观、类型、
 *   AI 访问、索引状态、新建/改名/改类型/软删除/恢复/按库重建）；
 * - 知识库 AI 访问授权卡（KnowledgeLibraryAccessCard，与新卡是同一开关）；
 * - 知识资料页签（KnowledgeFilesCard：上传、处理状态、摘要与删除）。
 */
import { onMounted, ref } from 'vue'
import { apiRequest } from '../api/client'
import KnowledgeFilesCard from './settings/KnowledgeFilesCard.vue'
import KnowledgeLibrariesCard from './settings/KnowledgeLibrariesCard.vue'
import KnowledgeLibraryAccessCard from './settings/KnowledgeLibraryAccessCard.vue'

interface ConversationIndexStatus {
  messages?: number
  chunks?: number
  vectors?: number
  missing_vectors?: number
  rejected_vectors?: number
  pending_messages?: boolean
  space_id?: string | null
  embedding_model?: string | null
}

const conversationIndex = ref<ConversationIndexStatus | null>(null)
const conversationIndexLoaded = ref(false)

async function loadConversationIndex(): Promise<void> {
  try {
    const body = await apiRequest<{ conversation_index?: ConversationIndexStatus }>(
      'GET', 'recall/status')
    conversationIndex.value = body?.conversation_index ?? null
  } catch {
    conversationIndex.value = null
  } finally {
    conversationIndexLoaded.value = true
  }
}

onMounted(() => {
  void loadConversationIndex()
})
</script>

<template>
  <div>
    <div class="page-header">
      <div class="page-title">记忆</div>
      <div class="page-desc">
        对话原文、知识库授权与知识资料的状态总览；对话内容由 AI 按需回查原文，本页不提供原文搜索。
      </div>
    </div>

    <div class="px-6 py-4 flex flex-col gap-4">
      <section class="knowledge-card" data-testid="conversation-index-card">
        <div class="text-sm font-semibold text-slate-200">对话原文库</div>
        <div class="text-xs text-slate-500 mt-1">
          会按时间线收录对话中用户与 AI 的正文（含图片描述、语音转写），供 AI 在需要时回查上下文；
          系统兜底回复、工具调用与运行状态不会进入这个原文库。
        </div>
        <div v-if="!conversationIndexLoaded" class="placeholder-hint mt-2">索引状态加载中…</div>
        <div v-else-if="!conversationIndex" class="form-note mt-2" data-testid="conversation-index-unavailable">
          索引状态不可用。
        </div>
        <div v-else class="text-xs text-slate-400 mt-2" data-testid="conversation-index-stats">
          已收录 {{ conversationIndex.messages ?? 0 }} 条消息，切块 {{ conversationIndex.chunks ?? 0 }} 段，
          已生成向量 {{ conversationIndex.vectors ?? 0 }} 个
          <span v-if="conversationIndex.pending_messages">（有新消息尚待处理）</span>
        </div>
      </section>

      <KnowledgeLibrariesCard />

      <KnowledgeLibraryAccessCard />

      <KnowledgeFilesCard />
    </div>
  </div>
</template>
