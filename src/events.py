"""events.py ——全系统唯一共享契约：Event envelope + 事件 payload schema + 序列化。

我是：纯定义，无 I/O（校验/序列化是纯计算，写盘归 storage/）。我不是：行为
实现——只定义 schema 边界，不理解事件语义（payload 校验与序列化/反序列化
归本模块；事件 ID 规范 = 类型前缀 + UUIDv7）。
"""

import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

# 合法事件类型（演进规则：类型只增不删）。
# session_started 是历史渠道来源声明（单时间线下没有任何第一方生产者；
# 保留类型只为历史行读取容忍）；会话结束已随临时资料作用域一并下线（无写入者、
# 无消费者，历史 session_ended 行读侧按未知事件前向容忍跳过）；intention 事件族四类型把待办/日程/长短期目标
# 归一为同一实体的三种时间尺度。
# configs/event_registry.yaml 与本集合保持一致。
EVENT_TYPES: frozenset[str] = frozenset(
    {
        "message",
        "turn_execution",
        "command",
        "tool_call",
        "tool_result",
        "interactive_action",
        "delivery",
        "reminder",
        "context_compressed",
        "soul_rewritten",
        "session_started",
        "intention_created",
        "intention_updated",
        "intention_completed",
        "intention_cancelled",
        # 定时 LLM 任务事件族（与 intention 彻底分离的独立实体——“安排”板块
        # 只管事项管理与展示，定时任务的创建/改期/取消走这三个类型，不写
        # intention_* 事件，因而不出现在 IntentionView 的任何渲染面）：
        # scheduled_task_created=创建（title/instruction/due_at 必填，recur/
        # max_rounds 可选）；scheduled_task_rescheduled=recur 重算推进 due_at
        # （ScheduledTaskView 唯一合法重算点）；scheduled_task_cancelled=
        # 用户/AI 取消（终态，任务永不物理删除）。
        "scheduled_task_created",
        "scheduled_task_rescheduled",
        "scheduled_task_cancelled",
        # （定时自动化）：llm 档定时任务的执行裁决留痕面
        # （MESSAGE 本体照常落 message(proactive)，本事件只记元数据；幂等键
        # = (schedule_ref, fire_at)）。
        "task_decision",
        # （首棒）：形象模块的情绪信号源——回复落定后由
        # 规则词典粗分类的留痕事实（label 六族白名单 + reply_event_id 指回
        # 本轮 assistant message 事件 id；写者 = adapters 落流钩子闭包，
        # 经 kernel 通用后处理注册面挂渠道无关的回复落账路径，enabled 门控）。
        "companion_emotion",
        # 灵魂改写意图——提炼方案在 soul/*.md 写回之前先落账（append-only outbox：
        # 意图落账 → 文件写回 → soul_rewritten 逐条带 intent_id 销账）；启动时
        # SoulOperations.recover 按账本里仍 pending 的操作（request_id）按记录方案
        # 确定性续做（零 LLM），覆盖写回中途崩溃的窗口。
        "soul_rewrite_intent",
        #：主动性判定留痕——每次判定（含拒绝）
        # 落账 reason code，复盘「为什么这时候说话/为什么没说」+ 节流状态
        # 投影重建源（proactive/state.ThrottleView）+  监测面数据源。
        "proactive_decision",
        # 个人资料摄取账本四类型——ingested/updated
        # 携带整篇提取产物（T0 存整篇，分块只发生在索引层）+ content_time +
        # 触发方式；deleted 是路径消失事实（历史事件不删）；ingest_failed 是
        # 单文件解析/读取失败事实（下轮自动重试，不阻塞其它文件）。
        "ingested",
        "updated",
        "deleted",
        "ingest_failed",
        # 逻辑库事件族：登记表与索引投影按事件重放。
        "library_renamed",
        "library_retired",
        "file_reassigned",
        "library_policy_applied",
        # 知识库/图库生命周期事件族六类：库 CRUD（含 AI 访问/embedding 绑定变更）、
        # 资料新增/移除、逐库重建完成（knowledge-libraries-architecture.md §4.8）。
        # 目录库仍由既有四类库事件驱动，两族并存。
        "knowledge_library_created",
        "knowledge_library_updated",
        "knowledge_library_deleted",
        "knowledge_document_added",
        "knowledge_document_removed",
        "knowledge_index_rebuilt",
        # 后台任务生命周期事实。每次状态推进落一条
        # （queued/running/waiting_for_input/succeeded/failed/cancelled），
        # 任务读模型（PostgreSQL background_tasks）是可重建投影；接受事实先于
        # 202 落账，主对话层据此以「我...」统一交付一次。
        "background_task",
    }
)

# 对话时间线（GET /history）包含的事件类型：普通消息 + 安排变更通知卡片。
# 卡片视图由已落账的 intention_created / intention_cancelled 事件派生（读侧
# 映射，不新增事件类型、不改写历史事件）；分页、游标、total 同口径计入。
TIMELINE_EVENT_TYPES: tuple[str, ...] = (
    "message",
    "intention_created",
    "intention_cancelled",
)

# proactive_decision 的 reason code 六枚（契约面——新增枚举值
# = 契约面改动；events 为单一真值源，proactive/contracts.ReasonCode 逐值对账）。
PROACTIVE_REASON_CODES: frozenset[str] = frozenset(
    {"approved", "cooldown_active", "source_decayed", "quiet_hours",
     "no_fresh_intent", "budget_exhausted"}
)

# companion_emotion 的 label 六族白名单（events 是契约单元
# ——单一真值源在此，companion/emotion.py 同源引用不复制，消费方投影侧校验
# 亦同源。词面进 payload 校验分支见 validate_payload）。
COMPANION_EMOTION_LABELS: frozenset[str] = frozenset(
    {"joy", "tender", "calm", "surprise", "sad", "neutral"}
)


@dataclass
class Event:
    """事件 envelope——六字段签名冻结，只填实现不改签名。

    尾部追加两个可选哈希字段（第 7/8 字段）：存储层写入时盖章，之前为 None。
    None 时序列化省略——六字段行 parse→serialize 字节不变（roundtrip 承诺）。
    """

    event_id: str # "evt_" + UUIDv7，全局唯一
    ts: str                  # ISO 8601，固定北京时区 Asia/Shanghai（aware）
    version: int             # schema 版本，当前 1
    type: str                # EVENT_TYPES 之一
    session_id: str | None   # 来源标记（时间线事件 = TIMELINE_SESSION_ID；历史 ses_* 行/系统级 None 均归属同一时间线）
    payload: dict # 类型专属字段（字段级校验归 validate_payload）
    content_hash: str | None = None  # sha256(六字段紧凑 JSON) hex；写入存储时盖章，之前为 None
    prev_hash: str | None = None     # 前一行的 content_hash；首行与未落账事件为 None

    @property
    def is_unknown(self) -> bool:
        """type 是否在当前 schema 之外——event_from_json 对未知 type 的"标记"。

        派生判定而非落盘状态：不改六字段冻结签名、不污染 payload（T0 原样）、
        不进序列化（asdict/JSON 仍六字段），与模块级 is_unknown_event() 同一真值源。
        构造路径（new_event 白名单校验）不可能产生未知 type；标记只出现在
        event_from_json 读到当前 schema 之外的类型时（前向容忍）。
        """
        return self.type not in EVENT_TYPES


def _uuid7() -> str:
    """RFC 9562 UUIDv7（无标准库实现，自实现）。

    位布局（128bit 大端）：48bit unix_ts_ms | 4bit ver=0b0111 | 12bit rand_a
    | 2bit var=0b10 | 62bit rand_b ——时间戳 48 + 随机 74（12+62）。
    同毫秒碰撞由 74bit 随机位兜底（碰撞概率 ~2^-74），无需去重逻辑（错误与边界）。
    """
    ts_ms = (time.time_ns() // 1_000_000) & ((1 << 48) - 1)
    rand = int.from_bytes(os.urandom(10), "big")  # 80bit 随机池
    rand_a = (rand >> 62) & 0xFFF                 # 高 12bit
    rand_b = rand & ((1 << 62) - 1)               # 低 62bit
    value = (ts_ms << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    return str(uuid.UUID(bytes=value.to_bytes(16, "big")))


def _prefixed_id(prefix: str) -> str:
    """：全系统 ID = 类型前缀 + UUIDv7（Stripe 式自描述防呆）。"""
    return prefix + _uuid7()


def new_event_id() -> str:
    """事件 ID：`evt_` 前缀。"""
    return _prefixed_id("evt_")


def new_session_id() -> str:
    """会话 ID：`ses_` 前缀（单时间线下客户端不再持有身份；保留工厂供历史/终端）。"""
    return _prefixed_id("ses_")


def new_call_id() -> str:
    """工具调用 ID：`call_` 前缀（tool_call/tool_result 按 call_id 配对）。"""
    return _prefixed_id("call_")


def new_intention_id() -> str:
    """意图 ID：`int_` 前缀（延续）。"""
    return _prefixed_id("int_")


def new_task_id() -> str:
    """后台任务 ID：`tsk_` 前缀。"""
    return _prefixed_id("tsk_")


def new_scheduled_task_id() -> str:
    """定时 LLM 任务 ID：`sch_` 前缀（与意图 `int_`/后台任务 `tsk_` 并列的
    独立实体——不沿用 int_，避免"这个 ID 到底是意图还是任务"的持续歧义）。"""
    return _prefixed_id("sch_")


def _now_iso() -> str:
    """ISO 8601 北京时区字符串（固定 Asia/Shanghai，不依赖系统 TZ/代理/容器环境）。"""
    return datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()


def new_event(type: str, session_id: str | None, /, **payload) -> Event:
    """构造事件。类型白名单在构造时校验——错误尽早暴露（错误与边界）。

    ts 取固定北京时区（Asia/Shanghai）aware 的 ISO 字符串（tzinfo 非空；
    由系统时区 astimezone 收敛为固定 Asia/Shanghai）。
    `type` 作为参数名是冻结契约的一部分（与 envelope 字段同名，遮蔽内建仅限函数体）。

     ：_CONSTRUCT_VALIDATED 集合内的类型在构造时同步做 payload 校验
    （字面「intention_id 前缀校验 int_」+ 必填管道的构造侧生效——错误
    尽早暴露与类型白名单同款防呆位）；集合外类型构造面零改动（冻结
    payload 原样进入，字段级校验归写边界 validate_payload）。
    ``type``/``session_id`` 为仅位置参数：payload 自身可以带 ``type`` 键
    （如 knowledge_library_created 的库类型），不与形参冲突。
    """
    if type not in EVENT_TYPES:
        raise ValueError(f"未知事件类型: {type!r}（合法类型: {sorted(EVENT_TYPES)}）")
    if type == "intention_created":
        # （None 省略序列化保 roundtrip——同款）：
        # 四可选键（recur/exec_mode/instruction/max_rounds）显式 None = 未提供，
        # 键不进 payload（缺省行为 = 直通档）。
        for optional in ("recur", "exec_mode", "instruction", "max_rounds"):
            if payload.get(optional) is None:
                payload.pop(optional, None)
    if type == "scheduled_task_created":
        # 同款 None 省略（recur/max_rounds 两可选键）。
        for optional in ("recur", "max_rounds"):
            if payload.get(optional) is None:
                payload.pop(optional, None)
    if type in _CONSTRUCT_VALIDATED:
        validate_payload(type, dict(payload))
    return Event(
        event_id=new_event_id(),
        ts=_now_iso(),
        version=1,
        type=type,
        session_id=session_id,
        payload=dict(payload),
    )


# ---------------------------------------------------------------------------
# ：payload 字段级校验 + 序列化/反序列化。
# 仍是纯定义、无 I/O；校验挂在写边界（事件存储的 append 等），new_event 构造
# 时不做 payload 校验（冻结契约：payload 原样进入）。
# ---------------------------------------------------------------------------

# message 可选 asset_kind 值域（目前唯一合法值 "image"；键缺席 = 语音消息）
MESSAGE_ASSET_KINDS: frozenset[str] = frozenset({"image"})

# message role 白名单（校验规格表；assistant 必含 model 由约束实现）
MESSAGE_ROLES: frozenset[str] = frozenset({"user", "assistant"})

# soul_rewritten file 白名单（灵魂只有这 3 个文件；其它文件名在 payload 校验层即拒绝）
SOUL_WRITABLE_FILES: frozenset[str] = frozenset({"identity.md", "values.md", "relationship.md"})

# tool_result 上限（"result ≤ 8K chars"）。8K = 8000：与
# history_budget(8_000) 的 K=1000 口径同源。
# 此处只拒不截——截断是工具层职责。
TOOL_RESULT_MAX_CHARS: int = 8000

# intention 的 horizon 枚举（待办/日程/长短期目标的三种
# 时间尺度归一；事件侧白名单防呆位）。
INTENTION_HORIZONS: frozenset[str] = frozenset({"year", "month", "week", "today"})

# recur 重复规则白名单（五形态冻结、编译期正则逐字匹配，非法
# 拒绝——不做全量 rrule，红线）：daily | workday | weekly:<N>[,<N>...]
# （N=weekday 0-6）| monthly:<D>（D=1-31）| yearly:<MM-DD>。
_RECURRENCE_RE: "re.Pattern[str]" = re.compile(
    r"^(?:daily|workday"
    r"|weekly:[0-6](?:,[0-6])*"
    r"|monthly:(?:[1-9]|[12][0-9]|3[01])"
    r"|yearly:(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01]))$"
)

# task_decision 的 verdict 值域（接口契约）：skip=跳过 /
# message=产出推送 / degraded=机械降级（双崩/模型失败；skip 必带 reason）。
TASK_VERDICTS: frozenset[str] = frozenset({"skip", "message", "degraded"})

# background_task 的 state 值域。
BACKGROUND_TASK_STATES: frozenset[str] = frozenset({
    "queued", "running", "waiting_for_input", "succeeded", "failed", "cancelled",
})


def is_valid_recurrence(value: object) -> bool:
    """recur 白名单判定（五形态逐字匹配）——校验闸（工具层）与消费侧
    防御共用同一真值源；事件层只加不改保持读侧容忍（不在构造面强制）。"""
    return isinstance(value, str) and bool(_RECURRENCE_RE.fullmatch(value))

# 知识库/图库生命周期事件的闭合枚举（与 configs/event_registry.yaml 注释一致）。
KNOWLEDGE_REMOVED_REASONS: frozenset[str] = frozenset({
    # 统一最近删除（TrashService）：移入回收站与永久清除分开记录，避免混淆。
    "document_trashed", "gallery_trashed", "library_trashed", "trash_purged",
    # 保留的旧/底层硬删除与内容清空语义（PGKnowledgeStore.delete 等原语）。
    "document_deleted", "gallery_purged", "library_deleted", "content_empty",
})
KNOWLEDGE_ASSET_DISPOSITIONS: frozenset[str] = frozenset({
    "purged", "kept", "trashed", "none", "failed",
})

# 构造时做 payload 校验的事件类型集（必填管道/前缀校验的构造侧
# 生效面；集合外类型 冻结契约不变——构造原样进入，校验归写边界）。
_CONSTRUCT_VALIDATED: frozenset[str] = frozenset({
    "intention_created",
    "intention_updated",
    "intention_completed",
    "intention_cancelled",
    # 定时 LLM 任务事件族：task_id 前缀 sch_ 校验、创建必填形态、recur 白名单
    # 在构造侧生效（与 intention 族同款防呆位，但独立校验分支，互不借用）。
    "scheduled_task_created",
    "scheduled_task_rescheduled",
    "scheduled_task_cancelled",
    # task_decision 的 verdict 值域 / skip 条件必填（reason）在构造侧
    # 生效（错误尽早暴露，intention 族同款防呆位）。
    "task_decision",
    # companion_emotion 的 label 六族白名单在构造侧生效（同款防呆位
    # ——落流钩子闭包是唯一写者，构造期即拒出族 label）。
    "companion_emotion",
    # proactive_decision 的 reason code 白名单 / approved 一致性在构造侧生效。
    "proactive_decision",
})

# 事件类型的必填字段（校验规格表"必填"列）。
_REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    'turn_execution': ('turn_ref', 'execution_ref', 'state', 'owner_ref', 'reason', 'evidence_event_ids', 'recovery_of'),
    "message": ("role", "content", "channel"),
    "command": ("name", "args", "result_summary"),
    "tool_call": ("call_id", "tool_name", "args"),
    "tool_result": ("call_id", "ok", "result"),
    "interactive_action": ("action_id", "payload"),
    "delivery": ("message_id", "channel", "card_id"),
    "reminder": ("fire_at", "text", "context", "intention_ref"),
    "context_compressed": ("kept_until", "summary_ref"),
    "soul_rewritten": ("file", "section", "change_summary", "model"),
    # 来源声明的最小事实：session_started 必携渠道（历史行字段）；单时间线下
    # 无第一方生产者，保留类型只供历史事件读取容忍。
    "session_started": ("channel",),
    # intention 事件族。取消用追加 intention_cancelled 事件表达，条目
    # 永不物理删除（守卫）；horizon ∈ {year,month,week,today} 三种时间尺度归一。
    "intention_created": ("intention_id", "title", "horizon"),
    "intention_updated": ("intention_id", "changes"),
    "intention_completed": ("intention_id",),
    "intention_cancelled": ("intention_id", "reason"),
    # 定时 LLM 任务事件族：与 intention 完全独立的实体，task_id 前缀 sch_。
    # created 必填 title/instruction/due_at（首次触发时刻）；recur/max_rounds
    # 为可选键（可选键集校验在 validate_payload 的分支函数里做）。
    # rescheduled 是 ScheduledTaskView 唯一合法重算点（仿 intention_updated
    # 的 recur 重算半边，但写独立事件类型，不污染 intention 视图）。
    # cancelled 终态（条目永不物理删除，同 intention_cancelled 守卫）。
    "scheduled_task_created": ("task_id", "title", "instruction", "due_at"),
    "scheduled_task_rescheduled": ("task_id", "due_at"),
    "scheduled_task_cancelled": ("task_id", "reason"),
    #  一行（接口契约字面序）：llm 档执行裁决的最小留痕——
    # 指向哪个意图、什么裁决、用了几轮；fire_at/reason/summary 为可选键
    # （幂等键 = (intention_ref, fire_at)，skip 必带 reason 见约束列）。
    "task_decision": ("intention_ref", "verdict", "rounds_used"),
    #  一行（字面序）：情绪信号源两键——label ∈ 六族
    # 白名单（COMPANION_EMOTION_LABELS）+ reply_event_id 非空串（指回本轮
    # assistant message 事件 id， 锚点主口径同源）。
    "companion_emotion": ("label", "reply_event_id"),
    # 灵魂改写意图——通过校验的方案原文 + 目标文件改写前/后指纹（续做判定：
    # 前 = 未写回、后 = 已写回、皆非 = 外部改动不覆盖）+ cursor_to（None = 操作类
    # 意图，由 request_id 标识；[日期, 行号] = 事件流位点终点）+ 提炼模型自述。
    "soul_rewrite_intent": ("rewrites", "base_sha", "result_sha", "cursor_to", "model"),
    #  一行：主动性判定留痕两键——approved（放行/拒绝）+ reason_code（六枚
    # 白名单）；source/topic_key/topic_text/score/candidate_ref/decided_at/
    # policy_version/cooldown_until/details/throttle_snapshot 为可选键。
    "proactive_decision": ("approved", "reason_code"),
    # 个人资料摄取账本四行：ingested/updated 的必填键冻结「来源路径 +
    # 原始字节 sha256 + 整篇提取产物 + content_time + 触发方式」；deleted/
    # ingest_failed 至少含来源路径（失败键 error/tags/metadata/mtime 等为可选）。
    "ingested": ("path", "content_hash", "text", "content_time", "trigger"),
    "updated": ("path", "content_hash", "text", "content_time", "trigger"),
    "deleted": ("path",),
    "ingest_failed": ("path",),
    # 库级事件族四行：required 是消费方的最小事实集；
    # optional 键（old_name/reason/paths）由写者按场景补齐。
    "library_renamed": ("library_id", "new_name"),
    "library_retired": ("library_id",),
    "file_reassigned": ("path", "from_library", "to_library"),
    "library_policy_applied": ("library_id", "policy"),
    # 知识库/图库生命周期事件族六行：required 是消费方的最小事实集；
    # optional 键（builtin/description/embedding_space_id/before/after/...）
    # 由写者按场景补齐（形状校验见 validate_payload）。
    "knowledge_library_created": ("library_id", "name", "type"),
    "knowledge_library_updated": ("library_id", "changed_keys"),
    "knowledge_library_deleted": ("library_id", "mode"),
    "knowledge_document_added": ("library_id", "doc_id", "sha256", "modality", "source"),
    "knowledge_document_removed": ("library_id", "doc_id", "reason"),
    "knowledge_index_rebuilt": ("library_id", "space_id", "mode"),
    # 后台任务最小事实——任务 id + 状态；标题/进度/结果等为可选键
    # （状态推进事件按需携带，读模型据此重建）。
    "background_task": ("task_id", "state"),
}


def validate_payload(type: str, payload: dict) -> None:
    """事件 payload 的字段级校验（校验规格表），非法组合抛 ValueError。

    定位：写边界的门禁。未知 payload 键容忍——schema 演进只加不改，
    写侧未来新增键不破旧校验（proactive=True 先例）；未知 type
    拒绝——当前 schema 对未知类型没有任何校验依据，写侧不容猜测（读侧相反，
    event_from_json 前向容忍）。`type` 参数名同 new_event（遮蔽内建仅限函数体，
    冻结契约风格）。
    """
    if type not in EVENT_TYPES:
        raise ValueError(f"未知事件类型: {type!r}（合法类型: {sorted(EVENT_TYPES)}）")
    missing = [key for key in _REQUIRED_FIELDS[type] if key not in payload]
    if missing:
        raise ValueError(f"{type} payload 缺必填字段: {missing}（完整 payload: {payload!r}）")

    if type == 'turn_execution':
        if payload['state'] not in ('started', 'completed', 'cancelled', 'failed', 'abandoned'):
            raise ValueError('invalid_execution_state')
        for key in ('turn_ref', 'execution_ref', 'owner_ref'):
            if not isinstance(payload[key], str) or not payload[key]:
                raise ValueError('invalid_execution_identity')
        if not isinstance(payload['evidence_event_ids'], list) or any(not isinstance(v, str) or not v.startswith('evt_') for v in payload['evidence_event_ids']):
            raise ValueError('invalid_execution_evidence')
        if payload['state'] in ('failed', 'cancelled', 'abandoned') and not payload['reason']:
            raise ValueError('execution_reason_required')
    elif type == "message":
        _validate_message(payload)
    elif type == "tool_call":
        call_id = payload["call_id"]
        if not isinstance(call_id, str) or not call_id.startswith("call_"):
            raise ValueError(
                f"tool_call call_id 必须以 call_ 前缀: {call_id!r}（自描述防呆）"
            )
    elif type == "tool_result":
        result = payload["result"]
        if not isinstance(result, str):
            raise ValueError(
                f"tool_result result 必须是 str（工具返回文本；结构化返回先文本化），"
                f"实际: {result.__class__.__name__}"  # 参数名 type 遮蔽内建，禁用 type()
            )
        if len(result) > TOOL_RESULT_MAX_CHARS:
            raise ValueError(
                f"tool_result result 超限: {len(result)} > {TOOL_RESULT_MAX_CHARS} chars"
                "（此处不截断，工具层已截；arch 工具契约）"
            )
        # 可选 assets 键（生成资产引用，message assets 先例同形态）
        assets = payload.get("assets")
        if assets is not None and (
            not isinstance(assets, list)
            or not all(isinstance(asset, str) and asset.startswith("ast_") for asset in assets)
        ):
            raise ValueError(f"tool_result assets 必须是 ast_ 前缀的 list[str]: {assets!r}")
    elif type == "delivery":
        # 可选 media_assets 键（交付事实：该渠道本轮实际送达的资产引用）。
        # 渲染产物本身不落事件流；这里只留回放所需的引用，未知键容忍的先例下
        # 仍做形状校验，防止损坏引用进入读面。
        media = payload.get("media_assets")
        if media is not None:
            if not isinstance(media, list):
                raise ValueError(f"delivery media_assets 必须是 list: {media!r}")
            for item in media:
                if not isinstance(item, dict):
                    raise ValueError(f"delivery media_assets 条目必须是 dict: {item!r}")
                asset_id = item.get("asset_id")
                if not isinstance(asset_id, str) or not asset_id.startswith("ast_"):
                    raise ValueError(
                        f"delivery media_assets.asset_id 必须是 ast_ 前缀: {asset_id!r}")
                if not isinstance(item.get("format"), str) or not item.get("format"):
                    raise ValueError(
                        f"delivery media_assets.format 必须是非空 str: {item.get('format')!r}")
                if not isinstance(item.get("group_id"), str) or not item.get("group_id"):
                    raise ValueError(
                        f"delivery media_assets.group_id 必须是非空 str: "
                        f"{item.get('group_id')!r}")
                seq = item.get("seq")
                if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
                    raise ValueError(
                        f"delivery media_assets.seq 必须是非负整数: {seq!r}")
    elif type == "reminder":
        fire_at = payload["fire_at"]
        if not isinstance(fire_at, str):
            raise ValueError(f"reminder fire_at 必须是 ISO 8601 字符串，实际: {fire_at!r}")
        try:
            datetime.fromisoformat(fire_at)
        except ValueError:
            raise ValueError(f"reminder fire_at 不是合法 ISO 8601: {fire_at!r}") from None
    elif type == "soul_rewritten":
        if not isinstance(payload["file"], str) or payload["file"] not in SOUL_WRITABLE_FILES:
            raise ValueError(
                f"soul_rewritten file 不在白名单: {payload['file']!r}"
                f"（合法: {sorted(SOUL_WRITABLE_FILES)}）"
            )
    elif type == "soul_rewrite_intent":
        # 意图约束列：rewrites 非空列表、逐条 file 在白名单（与
        # soul_rewritten 同一白名单）；
        # base_sha/result_sha 为 {白名单文件: 指纹} 映射；cursor_to = [日期, 行号]
        # （受控操作写入的意图 cursor_to 为 None，以非空 request_id 标识）。
        rewrites = payload["rewrites"]
        if not isinstance(rewrites, list) or not rewrites:
            raise ValueError('soul_rewrite_intent invalid rewrites')
        for rw in rewrites:
            if not isinstance(rw, dict) or rw.get("file") not in SOUL_WRITABLE_FILES:
                raise ValueError(
                    f"soul_rewrite_intent 改写条目 file 不在白名单: {rw!r}"
                    f"（合法: {sorted(SOUL_WRITABLE_FILES)}）"
                )
        for key in ("base_sha", "result_sha"):
            shas = payload[key]
            if not isinstance(shas, dict) or not set(shas) <= SOUL_WRITABLE_FILES:
                raise ValueError(f"soul_rewrite_intent {key} 必须是白名单文件→指纹映射: {shas!r}")
        cursor_to = payload["cursor_to"]
        operation_only = (cursor_to is None and isinstance(payload.get('request_id'), str)
                          and bool(payload['request_id'].strip()))
        if not operation_only and not (isinstance(cursor_to, list) and len(cursor_to) == 2
                and isinstance(cursor_to[0], str) and isinstance(cursor_to[1], int)):
            raise ValueError(f"soul_rewrite_intent cursor_to 必须是 [日期, 行号]: {cursor_to!r}")
    elif type in ("intention_created", "intention_updated",
                  "intention_completed", "intention_cancelled"):
        # intention 事件族约束列（接口契约）。
        # ① intention_id 前缀 int_ 校验（延续；引用完整性归
        #   全量扫描——悬空引用在投影侧丢弃兜底，写边界防呆在先）。
        # ② created 的 horizon 白名单（三种时间尺度归一，枚举外拒绝）；
        #   updated 的 changes 必为 dict（变更字段集，未知字段读侧容忍——
        #   只加不改演进规则，视图忽略未识字段）。
        intention_id = payload["intention_id"]
        if not isinstance(intention_id, str) or not intention_id.startswith("int_"):
            raise ValueError(
                f"{type} intention_id 必须以 int_ 前缀: {intention_id!r}"
            )
        if type == "intention_created":
            horizon = payload["horizon"]
            if not isinstance(horizon, str) or horizon not in INTENTION_HORIZONS:
                raise ValueError(
                    f"intention_created horizon 非法: {horizon!r}"
                    f"（合法: {sorted(INTENTION_HORIZONS)}）"
                )
        elif type == "intention_updated" and not isinstance(payload["changes"], dict):
            raise ValueError(
                f"intention_updated changes 必须是变更字段集 dict，"
                f"实际: {payload['changes']!r}"
            )
    elif type in ("scheduled_task_created", "scheduled_task_rescheduled",
                  "scheduled_task_cancelled"):
        _validate_scheduled_task(type, payload)
    elif type == "task_decision":
        # task_decision 约束列（接口契约）。
        # ① intention_ref 前缀 int_（intention 提醒）或 sch_（定时 LLM 任务）
        #   校验（自描述防呆延续；引用完整 = 指向存在条目，归 全量扫描）。
        # ② verdict 值域白名单；③ rounds_used 机械计数 int（bool 拒绝——
        #   bool 是 int 子类的防呆）；④ skip 必带 reason（条件必填——
        #   「上周三为什么没叫我」的可回溯面）。
        ref = payload["intention_ref"]
        if not isinstance(ref, str) or not ref.startswith(("int_", "sch_")):
            raise ValueError(
                f"task_decision intention_ref 必须以 int_ 或 sch_ 前缀: {ref!r}"
                "（自描述防呆；引用完整性归 全量扫描）"
            )
        verdict = payload["verdict"]
        if verdict not in TASK_VERDICTS:
            raise ValueError(
                f"task_decision verdict 非法: {verdict!r}（合法: {sorted(TASK_VERDICTS)}）"
            )
        rounds = payload["rounds_used"]
        if isinstance(rounds, bool) or not isinstance(rounds, int):
            raise ValueError(
                f"task_decision rounds_used 必须是 int（机械计数），实际: {rounds!r}"
            )
        if verdict == "skip":
            reason = payload.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(
                    "task_decision verdict=skip 必带 reason（条件必填——"
                    "跳过理由可回溯， 接口契约）"
                )
    elif type == "companion_emotion":
        # 情绪信号源约束列。
        # ① label 六族白名单（大小写敏感精确匹配——"JOY"/"joy " 均出族拒绝）；
        # ② reply_event_id 非空串（指回本轮 assistant message 事件 id——
        #    悬空/空串在写边界即拒，引用完整性对账面）。
        label = payload["label"]
        if not isinstance(label, str) or label not in COMPANION_EMOTION_LABELS:
            raise ValueError(
                f"companion_emotion label 非法: {label!r}"
                f"（合法六族: {sorted(COMPANION_EMOTION_LABELS)}）"
            )
        reply_event_id = payload["reply_event_id"]
        if not isinstance(reply_event_id, str) or not reply_event_id:
            raise ValueError(
                f"companion_emotion reply_event_id 必须是非空字符串，"
                f"实际: {reply_event_id!r}"
            )
    elif type == "proactive_decision":
        _validate_proactive_decision(payload)
    elif type == "background_task":
        task_id = payload["task_id"]
        if not isinstance(task_id, str) or not task_id.startswith("tsk_"):
            raise ValueError(
                f"background_task task_id 必须以 tsk_ 前缀: {task_id!r}"
            )
        state = payload["state"]
        if not isinstance(state, str) or state not in BACKGROUND_TASK_STATES:
            raise ValueError(
                f"background_task state 非法: {state!r}"
                f"（合法: {sorted(BACKGROUND_TASK_STATES)}）"
            )
    elif type in ("ingested", "updated", "deleted", "ingest_failed"):
        # 摄取账本约束列：来源路径必须是非空字符串（相对摄取根
        # POSIX 路径）；其余键（content_hash/text/content_time/trigger 等）
        # 的完整性由 knowledge.ingest 写侧保证，未知键读侧容忍。
        path = payload["path"]
        if not isinstance(path, str) or not path.strip():
            raise ValueError(f"{type} path 必须是非空字符串: {path!r}")
    elif type in ("library_renamed", "library_retired",
                  "library_policy_applied"):
        # 库事件约束列：library_id 非空字符串；rename 的新名非空；
        # policy_applied 的 policy 必须是映射（数值合法性归配置/消费侧，
        # 未知键读侧容忍）。
        library_id = payload["library_id"]
        if not isinstance(library_id, str) or not library_id.strip():
            raise ValueError(
                f"{type} library_id 必须是非空字符串: {library_id!r}"
            )
        if type == "library_renamed":
            new_name = payload["new_name"]
            if not isinstance(new_name, str) or not new_name.strip():
                raise ValueError(
                    f"library_renamed new_name 必须是非空字符串: {new_name!r}"
                )
        if type == "library_policy_applied":
            policy = payload["policy"]
            if not isinstance(policy, dict):
                raise ValueError(
                    f"library_policy_applied policy 必须是映射: {policy!r}"
                )
    elif type in (
        "knowledge_library_created", "knowledge_library_updated",
        "knowledge_library_deleted", "knowledge_document_added",
        "knowledge_document_removed", "knowledge_index_rebuilt",
    ):
        _validate_knowledge_lifecycle(type, payload)
    elif type == "file_reassigned":
        # 换库事实：路径 + 原库非空；允许 to_library 为 null
        # （移出库到无库区域的可重放事实，索引按事件清旧 library_id）。
        for key in ("path", "from_library"):
            value = payload[key]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"file_reassigned {key} 必须是非空字符串: {value!r}"
                )
        to_library = payload["to_library"]
        if to_library is not None and (
            not isinstance(to_library, str) or not to_library.strip()
        ):
            raise ValueError(
                f"file_reassigned to_library 必须是非空字符串或 null: "
                f"{to_library!r}"
            )


def _validate_scheduled_task(type: str, payload: dict) -> None:
    """定时 LLM 任务事件族约束列（与 intention 族并列、互不借用校验）。

    ① task_id 前缀 sch_ 校验（自描述防呆，同 int_/tsk_ 先例）；
    ② created：title/instruction 非空字符串，due_at 合法 ISO 8601，recur
       在场时白名单五形态，max_rounds 在场时必须是 int（bool 拒绝）；
    ③ rescheduled：due_at 合法 ISO 8601（ScheduledTaskView 唯一合法重算点，
       同 intention_updated 的 recur 重算半边）；
    ④ cancelled：reason 非空字符串（终态凭证，条目永不物理删除）。
    """
    task_id = payload["task_id"]
    if not isinstance(task_id, str) or not task_id.startswith("sch_"):
        raise ValueError(
            f"{type} task_id 必须以 sch_ 前缀: {task_id!r}"
        )
    if type == "scheduled_task_created":
        for key in ("title", "instruction"):
            value = payload[key]
            if not isinstance(value, str) or not value.strip():
                raise ValueError(
                    f"scheduled_task_created {key} 必须是非空字符串: {value!r}"
                )
        due_at = payload["due_at"]
        if not isinstance(due_at, str):
            raise ValueError(
                f"scheduled_task_created due_at 必须是 ISO 8601 字符串: {due_at!r}"
            )
        try:
            datetime.fromisoformat(due_at)
        except ValueError:
            raise ValueError(
                f"scheduled_task_created due_at 不是合法 ISO 8601: {due_at!r}"
            ) from None
        if "recur" in payload and payload["recur"] is not None \
                and not is_valid_recurrence(payload["recur"]):
            raise ValueError(
                f"scheduled_task_created recur 非法: {payload['recur']!r}"
                "（白名单五形态：daily / workday / weekly:<N,…>（N=0-6）/ "
                "monthly:<D>（1-31）/ yearly:<MM-DD>）"
            )
        if "max_rounds" in payload and payload["max_rounds"] is not None and (
            isinstance(payload["max_rounds"], bool)
            or not isinstance(payload["max_rounds"], int)
        ):
            raise ValueError(
                f"scheduled_task_created max_rounds 必须是 int: "
                f"{payload['max_rounds']!r}"
            )
    elif type == "scheduled_task_rescheduled":
        due_at = payload["due_at"]
        if not isinstance(due_at, str):
            raise ValueError(
                f"scheduled_task_rescheduled due_at 必须是 ISO 8601 字符串: {due_at!r}"
            )
        try:
            datetime.fromisoformat(due_at)
        except ValueError:
            raise ValueError(
                f"scheduled_task_rescheduled due_at 不是合法 ISO 8601: {due_at!r}"
            ) from None
    elif type == "scheduled_task_cancelled":
        reason = payload["reason"]
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(
                f"scheduled_task_cancelled reason 必须是非空字符串: {reason!r}"
            )


def _validate_knowledge_lifecycle(type: str, payload: dict) -> None:
    """知识库/图库生命周期事件族约束列。

    library_id 恒非空；各事件必填字段形状见分支；可选键在场时校验形态，未知键
    按「只加不改」容忍。payload 只放库/文档标识与安全元数据，绝不包含密钥或
    绝对路径（调用方写侧保证）。"""

    def _non_empty(key: str) -> str:
        value = payload.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"{type} {key} 必须是非空字符串: {value!r}")
        return value

    def _optional_count(key: str) -> None:
        if key not in payload:
            return
        value = payload[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{type} {key} 必须是非负整数: {value!r}")

    _non_empty("library_id")
    if type == "knowledge_library_created":
        _non_empty("name")
        if payload.get("type") not in ("text", "image", "mixed"):
            raise ValueError(
                f"knowledge_library_created type 非法: {payload.get('type')!r}")
        if "builtin" in payload:
            builtin = payload["builtin"]
            # 写侧拒 default（已退役）；读侧历史值（含 builtin='default'）照常容忍。
            if builtin is not None and builtin not in ("diary", "gallery"):
                raise ValueError(
                    f"knowledge_library_created builtin 非法: {builtin!r}")
        if "description" in payload and not isinstance(payload["description"], str):
            raise ValueError(
                f"knowledge_library_created description 必须是字符串: "
                f"{payload['description']!r}")
        if "embedding_space_id" in payload:
            space = payload["embedding_space_id"]
            if space is not None and (
                    not isinstance(space, str) or not space.strip()):
                raise ValueError(
                    f"knowledge_library_created embedding_space_id 非法: {space!r}")
        if "restored" in payload and not isinstance(payload["restored"], bool):
            raise ValueError(
                f"knowledge_library_created restored 必须是布尔: {payload['restored']!r}")
    elif type == "knowledge_library_updated":
        changed = payload.get("changed_keys")
        if not isinstance(changed, list) or not changed or any(
                not isinstance(item, str) or not item.strip() for item in changed):
            raise ValueError(
                f"knowledge_library_updated changed_keys 必须是非空字符串列表: {changed!r}")
        for key in ("before", "after"):
            if key in payload and payload[key] is not None \
                    and not isinstance(payload[key], dict):
                raise ValueError(
                    f"knowledge_library_updated {key} 必须是映射或 null: "
                    f"{payload[key]!r}")
    elif type == "knowledge_library_deleted":
        if payload.get("mode") not in ("trash", "hard"):
            raise ValueError(
                f"knowledge_library_deleted mode 非法: {payload.get('mode')!r}")
        _optional_count("documents_removed")
    elif type == "knowledge_document_added":
        _non_empty("doc_id")
        _non_empty("sha256")
        if payload.get("modality") not in ("text", "image"):
            raise ValueError(
                f"knowledge_document_added modality 非法: {payload.get('modality')!r}")
        _non_empty("source")
        if "filename" in payload and payload["filename"] is not None \
                and not isinstance(payload["filename"], str):
            raise ValueError(
                f"knowledge_document_added filename 必须是字符串或 null: "
                f"{payload['filename']!r}")
        _optional_count("chunk_count")
        if "asset_id" in payload:
            asset = payload["asset_id"]
            if asset is not None and (
                    not isinstance(asset, str) or not asset.strip()):
                raise ValueError(
                    f"knowledge_document_added asset_id 非法: {asset!r}")
        if "restored" in payload and not isinstance(payload["restored"], bool):
            raise ValueError(
                f"knowledge_document_added restored 必须是布尔: {payload['restored']!r}")
    elif type == "knowledge_document_removed":
        _non_empty("doc_id")
        reason = _non_empty("reason")
        if reason not in KNOWLEDGE_REMOVED_REASONS:
            raise ValueError(
                f"knowledge_document_removed reason 非法: {reason!r}"
                f"（合法: {sorted(KNOWLEDGE_REMOVED_REASONS)}）")
        if "asset_disposition" in payload:
            disposition = payload["asset_disposition"]
            if not isinstance(disposition, str) \
                    or disposition not in KNOWLEDGE_ASSET_DISPOSITIONS:
                raise ValueError(
                    f"knowledge_document_removed asset_disposition 非法: "
                    f"{disposition!r}（合法: {sorted(KNOWLEDGE_ASSET_DISPOSITIONS)}）")
    elif type == "knowledge_index_rebuilt":
        _non_empty("space_id")
        if payload.get("mode") not in ("missing", "full"):
            raise ValueError(
                f"knowledge_index_rebuilt mode 非法: {payload.get('mode')!r}")
        _optional_count("chunks")
        _optional_count("vectors")


def _validate_proactive_decision(payload: dict) -> None:
    """proactive_decision 约束列。

    ① approved 布尔；② reason_code ∈ 六枚白名单；③ 一致性：approved ⇔
    reason_code == approved（放行带拒绝码/拒绝带放行码即拒）；④ 可选键在场时
    形态：score 有限数 ∈ [0, 1]、decided_at/cooldown_until 时区感知 ISO、
    source/topic_key/candidate_ref 非空串、policy_version 正整数、details/
    throttle_snapshot 为 dict（收口 gate）。"""
    approved = payload["approved"]
    if not isinstance(approved, bool):
        raise ValueError(f"proactive_decision approved 必须是布尔: {approved!r}")
    code = payload["reason_code"]
    if not isinstance(code, str) or code not in PROACTIVE_REASON_CODES:
        raise ValueError(
            f"proactive_decision reason_code 非法: {code!r}（合法: {sorted(PROACTIVE_REASON_CODES)}）")
    if approved != (code == "approved"):
        raise ValueError(f"proactive_decision approved={approved} 与 reason_code={code!r} 不一致")
    if "score" in payload:
        score = payload["score"]
        if (isinstance(score, bool) or not isinstance(score, (int, float))
                or score != score or not 0 <= score <= 1):
            raise ValueError(f"proactive_decision score 必须是 [0, 1] 内的数: {score!r}")
    for key in ("decided_at", "cooldown_until"):
        if key in payload:
            raw = payload[key]
            try:
                parsed = datetime.fromisoformat(raw) if isinstance(raw, str) else None
            except ValueError:
                parsed = None
            if parsed is None or parsed.tzinfo is None:
                raise ValueError(f"proactive_decision {key} 必须是时区感知 ISO 串: {raw!r}")
    for key in ("source", "topic_key", "candidate_ref"):
        if key in payload and (not isinstance(payload[key], str) or not payload[key]):
            raise ValueError(f"proactive_decision {key} 必须是非空字符串: {payload[key]!r}")
    if "policy_version" in payload:
        pv = payload["policy_version"]
        if isinstance(pv, bool) or not isinstance(pv, int) or pv <= 0:
            raise ValueError(f"proactive_decision policy_version 必须是正整数: {pv!r}")
    for key in ("details", "throttle_snapshot"): #  gate：复盘明细必须是对象
        if key in payload and not isinstance(payload[key], dict):
            raise ValueError(f"proactive_decision {key} 必须是 dict: {payload[key]!r}")


def _validate_message(payload: dict) -> None:
    """message 约束列：role 白名单；assistant 必含 model；可选 assets 逐元素 ast_ 前缀。"""
    role = payload["role"]
    if not isinstance(role, str) or role not in MESSAGE_ROLES:
        raise ValueError(f"message role 非法: {role!r}（合法: {sorted(MESSAGE_ROLES)}）")
    if role == "assistant" and "model" not in payload:
        raise ValueError("message role=assistant 必含 model（供提炼评估，arch）")
    assets = payload.get("assets")
    if assets is not None and (
        not isinstance(assets, list)
        or not all(isinstance(asset, str) and asset.startswith("ast_") for asset in assets)
    ):
        raise ValueError(f"message assets 必须是 ast_ 前缀的 list[str]: {assets!r}")
    # 可选 asset_kind 键（图片/语音渲染区分）——缺省 = 语音；
    # 在场时值域 MESSAGE_ASSET_KINDS 且必携 assets（无资产的种类标记无所指）
    if "asset_kind" in payload:
        kind = payload["asset_kind"]
        if not isinstance(kind, str) or kind not in MESSAGE_ASSET_KINDS:
            raise ValueError(
                f"message asset_kind 非法: {kind!r}（合法: {sorted(MESSAGE_ASSET_KINDS)}）")
        if not assets:
            raise ValueError("message asset_kind 在场必携非空 assets")


def _envelope_six(e: Event) -> dict:
    """六字段 envelope 的固定键序 dict（event_to_json / compute_content_hash 共用真值源）。

    哈希两字段绝不入内（自指免疫：content_hash 计算不依赖哈希字段自身）；
    payload 保持原 dict 序（键序固定承诺）。
    """
    return {
        "event_id": e.event_id,
        "ts": e.ts,
        "version": e.version,
        "type": e.type,
        "session_id": e.session_id,
        "payload": e.payload,
    }


def event_to_json(e: Event) -> str:
    """事件 → 紧凑单行 JSON。

    紧凑 = 无空白分隔符（separators=(",", ":")，Python json 最紧凑表示）；
    键序固定 = envelope 六字段声明序 + payload 保持原 dict 序——同事件两次
    序列化字节一致，roundtrip 后再序列化 = 原行（重放 diff 稳定的基础）。
    纯序列化，不内嵌校验：校验与序列化分列两函数（接口契约），
    未知 type 事件须可再序列化（重放不丢信息，T0 不可篡改）。

    两哈希字段 None 时省略（六字段行字节稳定，roundtrip 承诺保住）；非 None 时
    按固定尾序 content_hash → prev_hash 追加在六字段之后（8 字段形态）。
    """
    obj = _envelope_six(e)
    if e.content_hash is not None:
        obj["content_hash"] = e.content_hash
    if e.prev_hash is not None:
        obj["prev_hash"] = e.prev_hash
    return json.dumps(
        obj,
        ensure_ascii=False,
        separators=(",", ":"),
    )


def compute_content_hash(e: Event) -> str:
    """事件内容指纹（接口契约）：sha256(六字段紧凑 JSON
    的 UTF-8 字节) hex 摘要。

    纯函数（只读六字段，无 I/O 无时钟）：canonical 序列化与 event_to_json
    的 None 态输出同字节（两哈希字段缺席时恰为六字段紧凑 JSON）。
    自指免疫——哈希字段自身取值不参与；
    同一事件两次计算一致，payload 改任一字节即变（幂等/去重键的判别力）。
    hashlib 标准库自实现，零第三方依赖。
    """
    return hashlib.sha256(
        json.dumps(
            _envelope_six(e),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()


def event_from_json(line: str) -> Event:
    """单行 JSON → Event。前向容忍（reader 侧不校验）：

    - 未知 envelope 字段忽略、未知 payload 键原样透传、未知 type 原样保留并
      标记（Event.is_unknown / is_unknown_event，不抛异常）；
    - version/session_id/payload 是当前信封的必填键，缺失即拒绝；
    - 两哈希键在事件写入前可以为 None，序列化时省略；
    - 内容不合法时上抛，异常类型按形态分型：文本不是合法 JSON →
      json.JSONDecodeError（ValueError 的子类）；JSON 值为标量/数组（非对象）→
      ValueError；缺 event_id/ts/type 键 → KeyError（缺键 ≠ 未知键，fail-fast）。
    """
    obj = json.loads(line)
    if not isinstance(obj, dict):
        raise ValueError(
            f"事件行 JSON 值不是对象（标量/数组为损坏形态）: {line[:120]!r}"
        )
    return Event(
        event_id=obj["event_id"],
        ts=obj["ts"],
        version=obj["version"],
        type=obj["type"],
        session_id=obj["session_id"],
        payload=obj["payload"],
        content_hash=obj.get("content_hash"),
        prev_hash=obj.get("prev_hash"),
    )


def is_unknown_event(e: Event) -> bool:
    """事件 type 是否在当前 schema 之外（标记机制的模块级判定入口）。"""
    return e.type not in EVENT_TYPES
