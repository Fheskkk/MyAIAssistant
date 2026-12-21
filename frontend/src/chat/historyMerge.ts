/**
 * chat/historyMerge ——会话历史与服务端快照的增量合并（跨端同步核心）。
 *
 * 场景：PC 与手机共用同一后端会话。手机发言/回复期间 PC 可能断线，
 * WS 断线不重放（后端语义），本地转录必须靠 GET /history 快照补齐。
 *
 * 合并规则（只增不改，唯二的就地升级）：
 * 1. 本地已提交条目（有 eventId）按 event_id 去重，不重复追加；
 * 2. 本地乐观条目（有 clientMessageId、无 eventId）与快照中同幂等键的
 *    用户消息配对 → 就地升级（补 eventId/权威内容），不产生第二条气泡；
 * 3. 其余快照条目按服务端升序插入：流式气泡在场时插在它之前（保持
 *    "用户消息在回复之前"的时序）；若插入的是 assistant 且时间戳不早于
 *    占位气泡创建时刻 → 该轮已收尾（断线期间，或被停止/中断后按已展示
 *    文字落账），权威消息替换本地残片（防"段落重复"）；更早的缺失消息
 *    仍走插入分支。占位气泡有两种：流式中的（streaming）与停止/中断后
 *    待对账的（awaitingReconcile：不再流式，但仍是权威回复原地升级的
 *    目标）；候选不止一个时认领「时间戳不晚于该消息的最近一个」，待对账
 *    的气泡不作为插入锚点。
 *    待对账气泡与本地已完成回复（localReply）优先按位置认领，与时间戳无关（客户端与
 *    服务端时钟差几秒，时间戳规则就会漏认或错配）：它正前方的本地用户条目（event_id
 *    或 client_message_id）在快照里对得上时，认领那条用户消息之后、下一条用户消息之前
 *    （位置 = 快照里的先后，即服务端落账顺序）、尚未在窗里的 assistant 消息：主动消息
 *    （proactive）不算回复，优先取带 incomplete 的第一条（被停止/中断落账的回复；
 *    排在它前面的接力投递等不顶替它），没有 incomplete 的才取第一条。配对未知时依次
 *    回退到按快照位置：无键本地用户按内容/角色在快照里找到对应 user 后取其后第一条
 *    回复；前面最近的已落账本地条目（event_id/client_message_id）在快照里定位后取其后
 *    尚未认领的 assistant；都没有时取快照最后一条 user 之后的回复。仍无法配对才回退到
 *    上面的时间戳规则（localReply 同样纳入时间戳目标）。流式中的气泡一直走时间戳规则。
 *    原地升级时沿用占位气泡上只存在于本地的部分（工具调用卡、知识引用：/history
 *    没有它们）。
 *    紧跟在被认领回复之后的失败提示（execution_failed：后面某一轮模型调用失败、前面几轮
 *    已展示过文字时，后端在落账未完成回复之后紧接着落的提示；没有任何流式帧带它，只会来自
 *    快照）一并就位在它后面：取回复之后连续的 execution_failed 消息，遇到别的消息（含下一条
 *    用户消息）为止，已经在窗里的不重复。待对账的与流式中的占位气泡都一样：run_state 帧随
 *    断线丢失时，失败的那一轮仍标着流式，认领它时同样要带上，否则整段合并会把失败提示追加
 *    到末尾，排在之后本地发的消息后面。整段合并里它不再另行追加到末尾；
 * 4. 给出 snapshotSeq 时：标记序号小于它、且没有任何消息认领的待对账气泡，
 *    说明这份快照（在停止之后才发出）里这一轮没有落账回复，清除标记，
 *    收口为普通气泡。没给序号的合并不会收口任何气泡；
 * 5. claimOnly 时只做认领（第 3 条的替换与第 4 条的收口），不追加、不插入、
 *    不配对乐观条目：给不负责整段会话合并的窗口用。唯一的例外是随认领就位的失败提示
 *    （第 3 条）：它不经任何流式帧，窗口里没有现成的气泡，不放就永远看不到。
 *
 * 返回新数组（不原地修改传入的 transcript；条目对象按需浅拷贝）。
 * 纯函数，无框架依赖，便于单测覆盖。
 */

export interface MergeEntryShape {
  role: 'user' | 'assistant' | 'system'
  content: string
  timestamp: string
  eventId?: string
  clientMessageId?: string
  streaming?: boolean
  /** 停止/中断后等待服务端快照对账的占位气泡：已不再流式，但仍是权威回复原地升级的
   *  目标。值 = 标记时刻的历史快照序号；只有序号更大的快照才能确认「这一轮没有
   *  落账回复」。注意 0 是合法值，判断一律用 !== undefined。 */
  awaitingReconcile?: number
  /** 未完成回复标记：被停止/中断时按已展示文字落账的回复。 */
  incomplete?: boolean
  /** 本地流式完成、尚无 event_id 的回复：只按位置配对升级，不参与时间戳顶替。 */
  localReply?: boolean
  /** 只存在于本地的部分（/history 不返回）：占位气泡被权威回复原地升级时沿用。 */
  toolCalls?: unknown[]
  citations?: unknown[]
}

export interface ServerHistoryMessage {
  role?: string
  content?: string
  ts?: string
  event_id?: string
  client_message_id?: string
  incomplete?: boolean
  /** 主动消息（提醒等，不是对用户消息的回复）：后端的消息视图每条都带这个布尔键。 */
  proactive?: boolean
  /** 模型调用失败后落账的失败提示：消息视图只在为 true 时带这个键。 */
  execution_failed?: boolean
}

function tsValue(ts: string | undefined): number {
  if (!ts) return Number.NaN
  const parsed = Date.parse(ts)
  return Number.isNaN(parsed) ? Number.NaN : parsed
}

/** 可被权威回复原地升级的占位气泡：无 eventId，且仍在流式、待对账或本地已完成回复。 */
function isReconcileTarget(item: MergeEntryShape): boolean {
  return !item.eventId && (
    item.streaming === true || item.awaitingReconcile !== undefined || item.localReply === true
  )
}

/** 本地条目在快照里的配对键：event_id 或 client_message_id（缺哪个就是空串）。 */
interface PairingKey {
  eventId: string
  clientMessageId: string
}

function pairingKeyOf(item: MergeEntryShape): PairingKey | null {
  const eventId = item.eventId ?? ''
  const clientMessageId = item.clientMessageId ?? ''
  return eventId || clientMessageId ? { eventId, clientMessageId } : null
}

function isSameMessage(key: PairingKey, message: ServerHistoryMessage): boolean {
  return (key.eventId !== '' && key.eventId === (message.event_id ?? ''))
    || (key.clientMessageId !== '' && key.clientMessageId === (message.client_message_id ?? ''))
}

/**
 * 待对账占位气泡所属回合的用户消息键：它前面最近的本地用户条目（跳过已落账的历史
 * assistant 条目）。中间隔着本地才有的 assistant 气泡（无 eventId）时，那条用户条目
 * 属于更早的回合（例如他端回合的用户消息没来得及上屏），配对不可信，按未知处理。
 */
function pairedUserKey(working: MergeEntryShape[], index: number): PairingKey | null {
  for (let cursor = index - 1; cursor >= 0; cursor -= 1) {
    const item = working[cursor]
    if (item.role === 'user') return pairingKeyOf(item)
    if (item.role === 'assistant' && !item.eventId) return null
  }
  return null
}

/**
 * 用户消息之后、下一条用户消息之前这一段里，这一轮的回复（没有 = null）。候选是尚未在窗里、
 * 不是主动消息（proactive：提醒之类，不是回复）的 assistant 消息。被停止/中断的回合落账的
 * 回复带 incomplete，所以优先取段内第一条带 incomplete 的：排在它前面的别的 assistant 消息
 * （用户的回合在等全局回合锁期间落账的接力投递等）不顶替它。段内没有 incomplete 的才取第一条
 * 候选（停止与正常收尾赛跑、失败提示）。
 */
function firstReplyAfter(
  messages: ServerHistoryMessage[],
  userIndex: number,
  knownEventIds: Set<string>,
  claimed: Set<ServerHistoryMessage> = new Set(),
): ServerHistoryMessage | null {
  let first: ServerHistoryMessage | null = null
  for (let cursor = userIndex + 1; cursor < messages.length; cursor += 1) {
    const message = messages[cursor]
    if (message.role === 'user') break
    if (message.role !== 'assistant' || message.proactive === true) continue
    if (message.event_id && knownEventIds.has(message.event_id)) continue
    if (claimed.has(message)) continue
    if (message.incomplete === true) return message
    if (!first) first = message
  }
  return first
}

/** 快照里紧接在 anchorIndex 之后、尚未跨过下一条用户消息的未认领 assistant 回复。
 *  遇到下一条 user 即停止（不跨用户去认领更早回合/旧回复）；主动消息与已知消息跳过。 */
function firstUnclaimedAssistantAfter(
  messages: ServerHistoryMessage[],
  anchorIndex: number,
  knownEventIds: Set<string>,
  claimed: Set<ServerHistoryMessage>,
): ServerHistoryMessage | null {
  for (let cursor = anchorIndex + 1; cursor < messages.length; cursor += 1) {
    const message = messages[cursor]
    if (message.role === 'user') break
    if (message.role !== 'assistant' || message.proactive === true) continue
    if (message.event_id && knownEventIds.has(message.event_id)) continue
    if (claimed.has(message)) continue
    return message
  }
  return null
}

/** 占位气泡之前最近一条本地用户消息是否带配对键（event_id/client_message_id）。 */
function precedingUserHasKey<T extends MergeEntryShape>(working: T[], index: number): boolean {
  const user = nearestPrecedingUser(working, index)
  return user !== null && pairingKeyOf(user) !== null
}

/** 本地占位气泡前方最近的用户条目（跨过已落账历史 assistant；遇到本地 assistant 即停）。 */
function nearestPrecedingUser<T extends MergeEntryShape>(working: T[], index: number): T | null {
  for (let cursor = index - 1; cursor >= 0; cursor -= 1) {
    const item = working[cursor]
    if (item.role === 'user') return item
    if (item.role === 'assistant' && !item.eventId) return null
  }
  return null
}

/** 占位气泡与更早的已落账条目之间是否隔着本地才有的 assistant 气泡（配对不可信）。 */
function hasLocalAssistantBarrier<T extends MergeEntryShape>(working: T[], index: number): boolean {
  for (let cursor = index - 1; cursor >= 0; cursor -= 1) {
    const item = working[cursor]
    if (item.role === 'assistant' && !item.eventId) return true
    if (item.role === 'user') return false
  }
  return false
}

/**
 * 紧跟在 messages[replyIndex]（被占位气泡认领的回复）之后的失败提示：连续的 execution_failed
 * 的 assistant 消息，遇到别的消息（别的 assistant 消息、下一条用户消息）就停；已经在窗里的
 * （按 event_id）不再取，避免重复。
 */
function failureNoticesAfter(
  messages: ServerHistoryMessage[],
  replyIndex: number,
  knownEventIds: Set<string>,
): ServerHistoryMessage[] {
  const notices: ServerHistoryMessage[] = []
  for (let cursor = replyIndex + 1; cursor < messages.length; cursor += 1) {
    const message = messages[cursor]
    if (message.role !== 'assistant' || message.execution_failed !== true) break
    if (message.event_id && knownEventIds.has(message.event_id)) continue
    notices.push(message)
  }
  return notices
}

/**
 * 配对已知的待对账占位气泡 → 它在这份快照里应认领的那条回复（null = 这一轮在快照里
 * 没有回复）。配对未知的气泡不在表里：它们走时间戳规则。
 */
function expectedReplies<T extends MergeEntryShape>(
  working: T[],
  messages: ServerHistoryMessage[],
  knownEventIds: Set<string>,
): Map<T, ServerHistoryMessage | null> {
  const expected = new Map<T, ServerHistoryMessage | null>()
  const claimed = new Set<ServerHistoryMessage>()
  const claim = (item: T, reply: ServerHistoryMessage | null): void => {
    expected.set(item, reply)
    if (reply) claimed.add(reply)
  }
  working.forEach((item, index) => {
    if (item.eventId) return
    if (item.awaitingReconcile === undefined && item.localReply !== true) return
    const key = pairedUserKey(working, index)
    if (key) {
      const userIndex = messages.findIndex(
        (message) => message.role === 'user' && isSameMessage(key, message),
      )
      if (userIndex >= 0) {
        const reply = firstReplyAfter(messages, userIndex, knownEventIds, claimed)
        if (reply !== null) {
          claim(item, reply)
          return
        }
        // 该用户之后先出现他端新用户（firstReplyAfter 遇 user 停止）返回 null：
        // 已完成回复（localReply）不能就此认领 null，继续走快照位置兜底；
        // 只有待对账气泡才保留「这一轮没有回复」的 null 结论。
        if (!(item.localReply === true && item.awaitingReconcile === undefined)) {
          claim(item, null)
          return
        }
      }
      // 带键用户不在快照里或无直接回复：继续尝试按内容/位置配对，最后回退时间戳规则
    }
    const barrier = hasLocalAssistantBarrier(working, index)
    // 最近的已落账本地条目作为快照位置锚点（跨过本地才有的占位条目；
    // 中间隔着本地 assistant 气泡时配对不可信，不按位置猜）
    let anchorIndex = -1
    if (!barrier) {
      for (let cursor = index - 1; cursor >= 0; cursor -= 1) {
        const anchorKey = pairingKeyOf(working[cursor])
        if (!anchorKey) continue
        const found = messages.findIndex((message) => isSameMessage(anchorKey, message))
        if (found >= 0) {
          anchorIndex = found
          break
        }
      }
    }
    // 无键本地用户：按角色+内容在快照里定位对应的用户消息（取锚点之后最后一条匹配）
    const localUser = nearestPrecedingUser(working, index)
    if (localUser && localUser.content) {
      let userIndex = -1
      for (let cursor = messages.length - 1; cursor > anchorIndex; cursor -= 1) {
        const message = messages[cursor]
        if (message.role !== 'user') continue
        if (message.event_id && knownEventIds.has(message.event_id)) continue
        if ((message.content ?? '') === localUser.content) {
          userIndex = cursor
          break
        }
      }
      if (userIndex >= 0) {
        const reply = firstReplyAfter(messages, userIndex, knownEventIds, claimed)
        if (reply !== null) {
          claim(item, reply)
          return
        }
        if (!(item.localReply === true && item.awaitingReconcile === undefined)) {
          claim(item, null)
          return
        }
      }
    }
    if (anchorIndex >= 0) {
      // 锚点之后不能跨过下一条用户消息认领旧回复；先看紧邻的 assistant，
      // 没有则取锚点之后最后一条未认领用户消息的回复（他端新回合）。
      const direct = firstUnclaimedAssistantAfter(
        messages, anchorIndex, knownEventIds, claimed)
      if (direct !== null) {
        claim(item, direct)
        return
      }
      let lastUserAfterAnchor = -1
      for (let cursor = messages.length - 1; cursor > anchorIndex; cursor -= 1) {
        const message = messages[cursor]
        if (message.role !== 'user') continue
        if (message.event_id && knownEventIds.has(message.event_id)) continue
        lastUserAfterAnchor = cursor
        break
      }
      if (lastUserAfterAnchor >= 0) {
        const reply = firstReplyAfter(
          messages, lastUserAfterAnchor, knownEventIds, claimed)
        if (reply !== null) {
          claim(item, reply)
          return
        }
      }
      if (item.awaitingReconcile !== undefined) expected.set(item, null)
      return
    }
    // 无任何本地锚点（如全新窗口只看到他端流式）：认领快照最后一条用户消息的回复
    if (!barrier) {
      let lastUserIndex = -1
      for (let cursor = messages.length - 1; cursor >= 0; cursor -= 1) {
        if (messages[cursor].role === 'user') {
          lastUserIndex = cursor
          break
        }
      }
      if (lastUserIndex >= 0) {
        const reply = firstReplyAfter(messages, lastUserIndex, knownEventIds, claimed)
        if (reply !== null) {
          claim(item, reply)
          return
        }
        if (!(item.localReply === true && item.awaitingReconcile === undefined)) {
          claim(item, null)
          return
        }
      }
    }
    // 快照里连用户消息都没有：不写入 expected，交给时间戳规则兜底
  })
  return expected
}

/**
 * 权威 assistant 消息所属的占位气泡（-1 = 没有）。先看位置：配对已知的待对账气泡只认
 * 它那条回复；再按时间戳：不晚于该消息的最近一个候选（流式气泡，以及配对未知的待对账
 * 气泡）。
 */
function reconcileTargetIndex<T extends MergeEntryShape>(
  working: T[],
  entry: T,
  message: ServerHistoryMessage,
  expected: Map<T, ServerHistoryMessage | null>,
): number {
  if (entry.role !== 'assistant') return -1
  if (expected.size > 0) {
    for (let index = working.length - 1; index >= 0; index -= 1) {
      if (expected.get(working[index]) === message) return index
    }
  }
  const entryTs = tsValue(entry.timestamp)
  if (Number.isNaN(entryTs)) return -1
  for (let index = working.length - 1; index >= 0; index -= 1) {
    const item = working[index]
    if (!isReconcileTarget(item) || expected.has(item)) continue
    // 已完成本地回复前面有带键用户、但该用户不在本快照里时，快照里的无关 assistant
    // 消息不能按时间戳顶替它（正常完成路径的既有回归）。
    if (item.localReply === true && item.awaitingReconcile === undefined
        && precedingUserHasKey(working, index)) continue
    const itemTs = tsValue(item.timestamp)
    if (!Number.isNaN(itemTs) && itemTs <= entryTs) return index
  }
  return -1
}

/** 占位气泡上只存在于本地的部分（工具调用卡、知识引用；/history 没有它们）：升级后沿用，
 *  权威条目自己带了就用它自己的。 */
function carryLocalParts<T extends MergeEntryShape>(upgraded: T, placeholder: MergeEntryShape): T {
  const toolCalls = !upgraded.toolCalls?.length && placeholder.toolCalls?.length
    ? placeholder.toolCalls
    : undefined
  const citations = !upgraded.citations?.length && placeholder.citations?.length
    ? placeholder.citations
    : undefined
  return {
    ...upgraded,
    ...(toolCalls ? { toolCalls } : {}),
    ...(citations ? { citations } : {}),
  }
}

export interface MergeOptions {
  /** 这份快照的序号（见 MergeEntryShape.awaitingReconcile）；没给 = 不收口任何气泡。 */
  snapshotSeq?: number
  /** 只认领占位气泡：不追加、不插入快照里的其他消息，也不配对乐观条目。给不负责
   *  整段全局时间线合并的窗口用——全局快照是整段历史，整段合并会把窗口
   *  之外更早的消息追加到末尾。 */
  claimOnly?: boolean
}

export function mergeServerHistory<T extends MergeEntryShape>(
  transcript: T[],
  messages: ServerHistoryMessage[],
  toEntry: (message: ServerHistoryMessage) => T,
  options: MergeOptions = {},
): { entries: T[]; changed: boolean; settledStreaming: boolean } {
  const { snapshotSeq, claimOnly = false } = options
  let working = transcript.slice()
  let changed = false
  let settledStreaming = false
  const knownEventIds = new Set<string>()
  for (const entry of working) {
    if (entry.eventId) knownEventIds.add(entry.eventId)
  }
  // 配对已知的待对账气泡 → 它在这份快照里的那条回复（循环开始前一次算定）
  const expected = expectedReplies(working, messages, knownEventIds)

  for (const message of messages) {
    const eventId = message.event_id ?? ''
    if (eventId && knownEventIds.has(eventId)) continue
    // 乐观条目就地升级：本地幂等键 = 服务端同键事实（PC 自己或重试落定的消息）
    const clientMessageId = message.client_message_id ?? ''
    if (clientMessageId && !claimOnly) {
      const index = working.findIndex(
        (entry) => !entry.eventId && entry.clientMessageId === clientMessageId,
      )
      if (index >= 0) {
        working[index] = {
          ...working[index],
          eventId: eventId || undefined,
          content: message.content ?? working[index].content,
          timestamp: message.ts || working[index].timestamp,
        }
        if (eventId) knownEventIds.add(eventId)
        changed = true
        continue
      }
    }
    // 无键本地用户条目（如旧上传路径或只含本地内容的用户气泡）：按角色+内容
    // 在快照里配对升级，避免与随后按位置认领回复的 localReply 各占一个气泡。
    if (message.role === 'user' && !claimOnly) {
      const index = working.findIndex(
        (entry) => !entry.eventId && !entry.clientMessageId && entry.role === 'user'
          && entry.content === (message.content ?? ''),
      )
      if (index >= 0) {
        working[index] = {
          ...working[index],
          eventId: eventId || undefined,
          content: message.content ?? working[index].content,
          timestamp: message.ts || working[index].timestamp,
        }
        if (eventId) knownEventIds.add(eventId)
        changed = true
        continue
      }
    }
    const entry = toEntry(message)
    const targetIndex = reconcileTargetIndex(working, entry, message, expected)
    if (targetIndex < 0 && claimOnly) continue
    if (entry.eventId) knownEventIds.add(entry.eventId)
    if (targetIndex >= 0) {
      // 该轮已收尾（断线期间，或被停止/中断后落账）：权威消息替换残片（不再追加
      // 第二条气泡）。只有活的流式气泡才意味着「运行态尚未收口」；待对账的气泡
      // 所属那一轮早已结束，不得借它改写当前运行态。
      const placeholder = working[targetIndex]
      if (placeholder.streaming) settledStreaming = true
      working[targetIndex] = carryLocalParts({ ...entry, streaming: false }, placeholder)
      // 紧跟在被认领回复之后的失败提示（模型调用失败的那一轮）：就位在它后面。待对账的与流式中
      // 的占位气泡一样处理：run_state 帧随断线丢失时，失败的那一轮仍标着流式，不带上的话失败提示
      // 会被追加到末尾，排到之后本地发的消息后面。记入已知 event_id：循环走到它时不再追加到
      // 末尾（整段合并），已在窗里的也不会重复（failureNoticesAfter 已排除）
      const notices = failureNoticesAfter(messages, messages.indexOf(message), knownEventIds)
      for (const notice of notices) {
        if (notice.event_id) knownEventIds.add(notice.event_id)
      }
      working.splice(targetIndex + 1, 0, ...notices.map((notice) => toEntry(notice)))
    } else {
      // 他端新消息插在本地未落账的回复占位之前（流式中的气泡；或没有本地用户
      // 前导的他端回合 localReply），保持「用户提问在前、回答在后」的会话顺序。
      // 待对账气泡不作为插入锚点（既有语义）。
      const placeholderIndex = working.findIndex(
        (item, index) => !item.eventId && (
          item.streaming === true
          || (item.localReply === true && working[index - 1]?.role !== 'user')
        ),
      )
      if (placeholderIndex >= 0) working.splice(placeholderIndex, 0, entry)
      else working.push(entry)
    }
    changed = true
  }
  if (snapshotSeq !== undefined) {
    // 这份快照发出时停止已经发生，却没有任何消息认领这些气泡：这一轮没有落账回复
    for (let index = 0; index < working.length; index += 1) {
      const item = working[index]
      if (item.eventId || item.awaitingReconcile === undefined) continue
      if (item.awaitingReconcile >= snapshotSeq) continue
      working[index] = { ...item, awaitingReconcile: undefined }
      changed = true
    }
  }
  return { entries: working, changed, settledStreaming }
}
