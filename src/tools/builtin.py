"""tools/builtin.py ——内置工具实现。

包含 intention 工具族五件、定时 LLM 任务工具族三件、read_file/list_files、
web_search、claude_code，以及知识库目录（knowledge_libraries）与知识检索/
续读（knowledge_search / knowledge_read）。

我是：注册进 REGISTRY 的工具实现本体——描述与实现同文件（防漂移：@tool 装饰点与实现语法同文件）。我不是：注册表与执行边界（registry.py——
白名单判定、8K 截断、异常降级、tool_result 落盘都在边界，工具本体只管干活）。

数据面纪律：工具只 append 自身领域事件，不直接写文件。intention / 定时任务
两个工具族各自经 ToolExecutor 注入的 writer（事件存储）落账，写边界校验与
哈希链全量生效；read_file/list_files 只读。

intention_create/update/complete/cancel/list 执行即 append intention_* 领域事件。
create/update/complete/cancel 全部直接生效落账，不经用户确认（任何时间尺度的
添加与取消都一样）；create/cancel 落账后经运行时面注入的 notice_publisher
推一张通知卡片给在线对话窗口（未挂接/推送失败只记日志，不影响落账）。
intention_create 的
intention_id 由 _prepare_intention_create 在 tool_call 落盘前注入 args，
工具消费注入值，不重复生成。intention_create 不再接受 exec_mode/instruction/
max_rounds——"安排"（待办/日程/目标）与"定时 LLM 任务"是两个完全独立的实体
（006-scheduled-task-decouple），不共用存储，定时任务改走下面这族。

scheduled_task_create/cancel/list 执行即 append scheduled_task_* 领域事件，
task_id 前缀 sch_，与 intention_id 的 int_ 并列、互不借用。create/cancel 都
直接执行，不走确认流，也不推通知卡片。task_id 由 _prepare_scheduled_task_create
在 tool_call 落盘前注入 args，同 intention 族机制。

白名单：read_file/list_files 先经 registry.path_within_whitelist 判定物理根（ToolExecutor
装配时经 bind() 注入解析后的根），再经 registry.resolve_gated_path/list_gated_files
过一道库授权 allow-list（只有 'diary' 已授权时的日记目录与已授权、
未退役的摄取库子树可读；库嵌套时由包含目标的最深登记库决定；access_policy 缺席或
异常一律拒绝，失败关闭；所有拒绝（含路径本身无法解析）用同一句统一文案，已授权区内
读不到也只给一句固定文案，都不带服务器路径，细节只进日志）。

knowledge_search：知识检索的唯一工具。`scope=libraries` 检索长期知识库，
`scope=files` 检索已入库大文件资料（原 file_search 能力合并进来）；后端经
storage/extension 装配槽回调知识库（tools→knowledge 无 import 边；后端缺席 =
降级说明文案，循环不中断）。不再按需注册第二个大文件检索工具。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from datetime import datetime
from pathlib import Path

from loguru import logger

from src.common.timeutil import normalize_due_ts
from src.events import (
    INTENTION_HORIZONS,
    TOOL_RESULT_MAX_CHARS,
    is_unknown_event,
    is_valid_recurrence,
    new_event,
    new_intention_id,
    new_scheduled_task_id,
)
from src.storage import extension as _extension
from src.storage.reader import iter_events
from src.tools import families
from src.tools import registry as registry_unit
from src.tools import websearch
from src.tools.registry import (
    REGISTRY,
    ToolEntry,
    ToolSchema,
    current_session_id,
    current_turn_ref,
    resolve_roots,
    tool,
)

# claude_code 子进程超时（10min）
CLAUDE_CODE_TIMEOUT_S = 600

# 子进程命令前缀（模块常量：真实计时/kill 的单测经 monkeypatch 换成 echo/sleep）
CLAUDE_CMD: tuple[str, ...] = ("claude", "-p")

# list_files 返回条目上限（防巨目录洪泛 result——8K 截断兜底前的第一道闸）
_LIST_FILES_LIMIT = 200

# read_file 在已授权区内读不到（不存在、是目录、名字过长、权限不足……）时对外的固定
# 文案：不带路径、不带异常类型、不区分原因；异常细节只写 warning 日志。
_READ_FAILED_TEXT = "（文件不存在或无法读取）"

# 运行时面（ToolExecutor 装配时 bind 注入；非跨请求持久状态——进程内装配配置，
# 与 storage 的 root 同性质）。工具本体不持有 executor 引用，经此取数据根与白名单根。
_RUNTIME: dict = {}

# bind() access_policy= 的"未提及"哨兵（区分于真值 None——见 bind 文档）。
_UNSET = object()


def bind(root=None, allowed_roots=None, base=None, writer=None, model=None,
         confirm_flow=None, notice_publisher=None, task_service=None,
         task_supervisor=None,
         asset_store=None, access_policy=_UNSET) -> None:
    """ToolExecutor 装配时注入运行时面（数据根 + 已解析白名单根 + 解析基点）。
    重复绑定以最后一次为准（幂等）；实参 None 不覆盖对应槽位（access_policy
    除外，见下）。

    writer=：append 能力面——事件存储鸭子面（append+
    root），"工具 append 领域事件"模式的唯一落账通道（ToolExecutor 构造注入的
    storage 复用；写边界校验/哈希链全量生效）。
    model=：当轮 chat 客户端自述（main 装配在客户端建成后补绑）——
    补偿事件 model 键的真值来源；缺席时回退工具自身执行身份。
    confirm_flow=：确认流实例（kernel 供给——tools 不 import kernel；
    确认流对象只能从合法依赖方向注入；当前没有工具发起提案，保留注入缝）。
    notice_publisher=：意图变更通知卡片发布回调（main 装配注入 web 适配器的
    publish_intention_notice；同步/异步调用皆容忍）。未挂接 = 不发卡片
    （无 web 面时没有可推的连接），落账照常。
    access_policy=：read_file/list_files 的库授权 allow-list
    （LibraryReadGate 鸭子面）。与 allowed_roots/base 同口径——每个 ToolExecutor
    构造都显式传入自己的 access_policy（可能是 None），最后构造的 executor
    决定全局槽位的值；不像其余槽位用 None 表示"不覆盖"（哨兵 _UNSET 才是
    "调用方未提及本参数"，None 是"这个 executor 明确没有访问闸"的真值）。
    roots/base/access_policy 三个槽位只供不经 ToolExecutor.execute 的直接调用
    回落；经 execute 的调用读执行器自己的作用域（_current_roots/
    _current_access_policy），不受这里"最后构造者覆盖"的影响。"""
    if root is not None:
        _RUNTIME["root"] = Path(root)
    if allowed_roots is not None:
        _RUNTIME["roots"] = list(allowed_roots)
    if base is not None:
        _RUNTIME["base"] = Path(base)
    if writer is not None:
        _RUNTIME["writer"] = writer
    if model is not None:
        _RUNTIME["model"] = str(model)
    if confirm_flow is not None:
        _RUNTIME["confirm_flow"] = confirm_flow
    if notice_publisher is not None:
        _RUNTIME["notice_publisher"] = notice_publisher
    if task_service is not None:
        _RUNTIME["task_service"] = task_service
    if task_supervisor is not None:
        _RUNTIME["task_supervisor"] = task_supervisor
    if asset_store is not None:
        _RUNTIME["asset_store"] = asset_store
    if access_policy is not _UNSET:
        _RUNTIME["access_policy"] = access_policy


def runtime_confirm_flow():
    """工具运行时确认流访问缝（kernel 探缝兜底面）：绑定的确认流实例
    （kernel 构造期经 bind 注入）；未绑定 = None（intention 高危工具降级为
    "确认流未接入"文案，宁不动作不落账——高危动作的失败方向）。"""
    return _RUNTIME.get("confirm_flow")


def _current_roots() -> tuple[list[Path], Path | None]:
    """当前白名单根与解析基点。

    经 ToolExecutor.execute 的调用：用正在执行的这个执行器自己的作用域
    （registry.current_file_scope）——不受其它执行器构造顺序影响。不经 execute 的
    直接调用才回落到 _RUNTIME 全局槽位（最后构造的执行器），executor 未装配时
    再按默认根 + cwd 兜底。"""
    scope = registry_unit.current_file_scope()
    if scope is not None:
        return list(scope.roots), scope.base
    roots = _RUNTIME.get("roots")
    base = _RUNTIME.get("base")
    if roots:
        return list(roots), base
    return resolve_roots(base=base), base


def _current_access_policy():
    """当前库授权 allow-list（LibraryReadGate 鸭子面）；未装配 = None——
    read_file/list_files 据此一律拒绝（失败关闭，见 registry.resolve_gated_path）。

    取值口径同 _current_roots：执行期以执行器自己的作用域为准（该执行器没有访问闸
    就是 None，不会回落去借用别的执行器的闸）；只有不经 execute 的直接调用才读
    _RUNTIME 全局槽位。"""
    scope = registry_unit.current_file_scope()
    if scope is not None:
        return scope.access_policy
    return _RUNTIME.get("access_policy")


# ========================================================== intention 工具族


class IntentionRejected(Exception):
    """intention 工具的入参契约拒绝（horizon 非法 / due_at 不可解析 / changes
    形态非法 / recur 非法形态）。以专用类型与普通执行失败分型——
    executor 降级为 ok=false 的 tool_result
    （错误提示回到模型 → 补全重试），循环不中断。"""


def _prepare_intention_create(args: dict) -> dict:
    """intention_id 边界注入（同型：tool_call args 主通道，半条落盘前）——
    工具本体不生成 ID、只消费注入值（事件 intention_id 与 args 注入值一致）。
    due_at 合法时写回 ISO 归一化形态；非法值原样保留，由工具本体拒绝。"""
    iid = args.get("intention_id")
    if not (isinstance(iid, str) and iid.startswith("int_")):
        args["intention_id"] = new_intention_id()
    if args.get("due_at") is not None:
        normalized = normalize_due_ts(args.get("due_at"))
        if normalized is not None:
            args["due_at"] = normalized
    return args


async def _append_intention_event(kind: str, payload: dict):
    """intention 领域事件落账（tool-append 模式：经装配注入的 writer，写边界
    校验/哈希链全量生效）。writer 未接入 = 说明文案路径（调用方兜底）。
    返回落账的 Event（event_id/ts 供通知卡片帧与历史条目对齐）。"""
    writer = _RUNTIME.get("writer")
    if writer is None:
        raise IntentionRejected("（意图落账未接入：执行边界未注入写入口）")
    event = new_event(kind, None, **payload)
    await writer.append(event)
    return event


async def _publish_intention_notice(notice: dict) -> None:
    """意图变更通知卡片（展示面，非裁决面）：落账后经装配注入的 publisher
    推给在线对话窗口（WS 帧 intention_notice）。未挂接 = 不发卡（无 web 面时
    没有可推的连接）；推送失败只记日志——落账已完成，通知失败不连坐工具结果。"""
    publisher = _RUNTIME.get("notice_publisher")
    if publisher is None:
        return
    try:
        result = publisher(dict(notice))
        if asyncio.iscoroutine(result):
            await result
    except Exception as exc:  # noqa: BLE001 — 展示面故障不影响已完成的落账
        logger.bind(intention_id=notice.get("intention_id")).warning(
            "意图变更通知卡片推送失败（落账已完成，仅缺展示）：{!r}", exc,
        )


def _intention_t0_entries(root: Path) -> dict[str, dict]:
    """重放当前 intention_* 事件，供 intention_list 与目标存在性校验使用。"""
    entries: dict[str, dict] = {}
    seen: set[str] = set()
    for event in iter_events(root):
        if is_unknown_event(event) or event.event_id in seen:
            continue
        seen.add(event.event_id)
        kind = event.type
        payload = event.payload
        if kind == "intention_created":
            iid = payload.get("intention_id")
            if isinstance(iid, str) and iid:
                entries[iid] = {
                    "title": payload.get("title"),
                    "horizon": payload.get("horizon"),
                    "status": "open",
                }
        elif kind == "intention_updated":
            iid = payload.get("intention_id")
            changes = payload.get("changes")
            if iid in entries and isinstance(changes, dict):
                for field in ("title", "horizon"):
                    if field in changes:
                        entries[iid][field] = changes[field]
        elif kind in ("intention_completed", "intention_cancelled"):
            iid = payload.get("intention_id")
            entry = entries.get(iid) if isinstance(iid, str) else None
            if entry is not None and entry["status"] == "open":
                entry["status"] = "done" if kind == "intention_completed" else "cancelled"
    return entries


@tool(
    "intention_create",
    "创建一条意图（待办、日程、月度/年度目标的统一形态）。参数：title（意图"
    "描述，必填）；horizon（时间尺度，必填，四选一：today=今日待办 / week=本周"
    "安排 / month=月度目标 / year=年度目标）；due_at（截止时刻，可选，ISO 8601 "
    "绝对时间的本地时区形态）；parent_id（父意图 ID，可选——目标分解链，如把"
    "月度目标拆成本周行动）；recur（重复规则，可选，五选一：daily=每天 / "
    "workday=每个工作日（节假日跳过）/ weekly:<N,…>=每周指定星期（0=周一…6=周日，"
    "如 weekly:1,3,5）/ monthly:<D>=每月某日（如 monthly:31，月尾自动钳到月末）/ "
    "yearly:<MM-DD>=每年某日）。"
    "创建后立即生效（四种时间尺度都一样，不需要用户确认）；完成后对话里会自动"
    "显示一张「已添加安排」通知卡片，你只需用自然口语简短说明结果。"
    "这是事项管理工具，只负责记录与提醒；需要到点自动生成内容、自主判断该不该"
    "通知的定时任务请用 scheduled_task_create，不要把这类需求塞进这里。",
    {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "horizon": {"type": "string",
                        "enum": ["year", "month", "week", "today"]},
            "due_at": {"type": "string"},
            "parent_id": {"type": "string"},
            "recur": {"type": "string"},
        },
        "required": ["title", "horizon"],
    },
    prepare=_prepare_intention_create,
)
async def intention_create(title: str, horizon: str, due_at: str | None = None,
                           parent_id: str | None = None,
                           intention_id: str | None = None,
                           recur: str | None = None) -> str:
    """创建意图（全环：tool_call 半条（prepare 预注入 int_ ID）→ 本体
    append intention_created → tool_result 配对）。

    horizon 白名单校验（year/month/week/today 枚举外拒绝）；due_at 归一化
    （prepare 已归一，此处兜底拒绝自由文本）。四种时间尺度都直接落账，
    不经确认流；落账后推一张「已添加安排」通知卡片（见 _publish_intention_notice）。

     校验闸（工具层落点——事件层只加不改保持读侧容忍）：
    recur 五形态白名单逐字匹配（非法拒绝，结果指名 recur）。拒绝一律
    IntentionRejected → ok=false + 零 intention_created 落账。

    本工具不再接受 exec_mode/instruction/max_rounds（定时 LLM 任务已分离
    到 scheduled_task_create，见 006-scheduled-task-decouple：待办/日程/
    目标与定时任务是完全独立的两个实体，不共用存储，这样"安排"总览页
    （GET /intentions/overview）才不会被定时任务污染）。"""
    if horizon not in INTENTION_HORIZONS:
        raise IntentionRejected(
            f"horizon 非法：{horizon!r}（四选一：year/month/week/today）"
        )
    if due_at is not None and normalize_due_ts(due_at) is None:
        raise IntentionRejected(
            "due_at 不合法：必须是可解析的 ISO 8601 绝对时间（本地时区，如 "
            f"2026-09-03T08:00:00），收到：{due_at!r}"
        )
    if recur is not None and not is_valid_recurrence(recur):
        raise IntentionRejected(
            f"recur 非法：{recur!r}（白名单五形态：daily / workday / "
            "weekly:<N,…>（N=0-6）/ monthly:<D>（1-31）/ yearly:<MM-DD>）"
        )
    iid = intention_id if isinstance(intention_id, str) and intention_id.startswith("int_") \
        else new_intention_id()
    payload: dict = {"intention_id": iid, "title": title, "horizon": horizon}
    if due_at:
        payload["due_at"] = normalize_due_ts(due_at) or due_at
    if parent_id:
        payload["parent_id"] = parent_id  # 写入侧不校验（append-only 不拒事实）
    if recur is not None:
        payload["recur"] = recur
    created_event = await _append_intention_event("intention_created", payload)
    notice: dict = {
        "action": "created",
        "intention_id": iid,
        "title": title,
        "horizon": horizon,
        "event_id": created_event.event_id,
        "ts": created_event.ts,
    }
    if "due_at" in payload:
        notice["due_at"] = payload["due_at"]
    if recur is not None:
        notice["recur"] = recur
    await _publish_intention_notice(notice)
    line = f"已创建意图 {iid}：{title}（horizon={horizon}）"
    if due_at:
        line += f"（截止：{payload['due_at']}）"
    if recur:
        line += f"（重复：{recur}）"
    return line


# ===================================================== 定时 LLM 任务工具族
#
# 与 intention 工具族完全独立的实体（006-scheduled-task-decouple）：定时
# 任务不写 intention_* 事件，不出现在"安排"总览页、今日上下文注入或周复盘
# 素材里——它是到点由任务执行环自主判断该不该产出内容、产出什么的自动化，
# 不是用户要查看管理的事项。task_id 前缀 sch_，与意图 int_ 并列不互通。

# 定时任务 instruction 任务原文上限（与 intention 族曾用的 2K 字符上限
# 同口径，机制延续——超限只拒不截，提示缩写任务原文）。
_SCHEDULED_TASK_INSTRUCTION_MAX_CHARS = 2000


def _prepare_scheduled_task_create(args: dict) -> dict:
    """task_id 边界注入（同型：tool_call args 主通道，半条落盘前）——
    工具本体不生成 ID、只消费注入值。due_at 合法时写回 ISO 归一化形态；
    非法值原样保留，由工具本体拒绝。"""
    tid = args.get("task_id")
    if not (isinstance(tid, str) and tid.startswith("sch_")):
        args["task_id"] = new_scheduled_task_id()
    if args.get("due_at") is not None:
        normalized = normalize_due_ts(args.get("due_at"))
        if normalized is not None:
            args["due_at"] = normalized
    return args


class ScheduledTaskRejected(Exception):
    """定时任务工具的入参契约拒绝（title/instruction 为空、due_at 不可解析、
    recur 非法形态、instruction 超长、max_rounds 类型非法）。以专用类型与
    普通执行失败分型——executor 降级为 ok=false 的 tool_result（错误提示
    回到模型 → 补全重试），循环不中断。"""


async def _append_scheduled_task_event(kind: str, payload: dict) -> None:
    """定时任务领域事件落账（tool-append 模式：经装配注入的 writer，写边界
    校验/哈希链全量生效）。writer 未接入 = 说明文案路径（调用方兜底）。"""
    writer = _RUNTIME.get("writer")
    if writer is None:
        raise ScheduledTaskRejected("（定时任务落账未接入：执行边界未注入写入口）")
    await writer.append(new_event(kind, None, **payload))


@tool(
    "scheduled_task_create",
    "创建一条定时 LLM 任务：到点由受限任务执行环自主判断该不该产出内容、"
    "产出什么，不是简单提醒。参数：title（任务简述，必填，用于日志与降级"
    "通告定位）；instruction（任务原文，必填——你和用户商量好的任务说明，"
    "执行环按它判断与产出，≤2000 字）；due_at（首次触发时刻，必填，ISO 8601 "
    "绝对时间的本地时区形态）；recur（重复规则，可选，五选一：daily=每天 / "
    "workday=每个工作日（节假日跳过）/ weekly:<N,…>=每周指定星期（0=周一…6=周日，"
    "如 weekly:6）/ monthly:<D>=每月某日 / yearly:<MM-DD>=每年某日；不填则只"
    "触发一次）；max_rounds（执行环轮次预算，可选 int，按任务复杂度自估，"
    "机械钳制 [2,16]，缺省 8）。"
    "这是自动化工具：创建前请先和用户确认清楚要不要定期做这件事、多久一次、"
    "内容方向，不要替用户擅自决定。建好后可用 scheduled_task_cancel 取消、"
    "scheduled_task_list 查看。",
    {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "instruction": {"type": "string"},
            "due_at": {"type": "string"},
            "recur": {"type": "string"},
            "max_rounds": {"type": "integer"},
        },
        "required": ["title", "instruction", "due_at"],
    },
    prepare=_prepare_scheduled_task_create,
)
async def scheduled_task_create(title: str, instruction: str, due_at: str,
                                task_id: str | None = None,
                                recur: str | None = None,
                                max_rounds: int | None = None) -> str:
    """创建定时任务（全环：tool_call 半条（prepare 预注入 sch_ ID）→ 本体
    append scheduled_task_created → tool_result 配对）。

    校验闸（工具层落点——事件层只加不改保持读侧容忍）：title/instruction
    非空；due_at 必须可解析；recur 五形态白名单（非法拒绝）；instruction
    >2K chars 截断拒绝（提示缩写）；max_rounds 类型非法拒绝。拒绝一律
    ScheduledTaskRejected → ok=false + 零事件落账。不走确认流（技术性自动化
    开关，不是放弃长期承诺的高危操作，同 intention_create 的 today/week
    半边直接生效）。"""
    if not (isinstance(title, str) and title.strip()):
        raise ScheduledTaskRejected(f"title 必须是非空字符串，收到：{title!r}")
    if not (isinstance(instruction, str) and instruction.strip()):
        raise ScheduledTaskRejected(
            "instruction 必须是非空字符串（任务原文——执行环按它判断与产出），"
            f"收到：{instruction!r}"
        )
    if len(instruction) > _SCHEDULED_TASK_INSTRUCTION_MAX_CHARS:
        raise ScheduledTaskRejected(
            f"instruction 超长（{len(instruction)} > "
            f"{_SCHEDULED_TASK_INSTRUCTION_MAX_CHARS} chars）："
            "创建时截断拒绝——请缩写任务原文后重试"
        )
    normalized_due = normalize_due_ts(due_at)
    if normalized_due is None:
        raise ScheduledTaskRejected(
            "due_at 不合法：必须是可解析的 ISO 8601 绝对时间（本地时区，如 "
            f"2026-09-03T08:00:00），收到：{due_at!r}"
        )
    if recur is not None and not is_valid_recurrence(recur):
        raise ScheduledTaskRejected(
            f"recur 非法：{recur!r}（白名单五形态：daily / workday / "
            "weekly:<N,…>（N=0-6）/ monthly:<D>（1-31）/ yearly:<MM-DD>）"
        )
    if max_rounds is not None and (
        isinstance(max_rounds, bool) or not isinstance(max_rounds, int)
    ):
        raise ScheduledTaskRejected(
            f"max_rounds 必须是 int（执行环轮次预算，机械钳制 [2,16] 缺省 8），"
            f"收到：{max_rounds!r}"
        )
    tid = task_id if isinstance(task_id, str) and task_id.startswith("sch_") \
        else new_scheduled_task_id()
    payload: dict = {
        "task_id": tid, "title": title, "instruction": instruction,
        "due_at": normalized_due,
    }
    if recur is not None:
        payload["recur"] = recur
    if max_rounds is not None:
        payload["max_rounds"] = max_rounds
    await _append_scheduled_task_event("scheduled_task_created", payload)
    line = f"已创建定时任务 {tid}：{title}（首次触发：{normalized_due}）"
    if recur:
        line += f"（重复：{recur}）"
    return line


@tool(
    "scheduled_task_cancel",
    "取消一条定时 LLM 任务（任务保留可见但不再触发，永不物理删除）。"
    "参数：task_id（任务 ID，必填，sch_ 前缀）；reason（取消原因，必填——"
    "随事件留痕可追溯）。",
    {
        "type": "object",
        "properties": {
            "task_id": {"type": "string"},
            "reason": {"type": "string"},
        },
        "required": ["task_id", "reason"],
    },
)
async def scheduled_task_cancel(task_id: str, reason: str) -> str:
    """取消定时任务（直接执行，不走确认流——技术性自动化开关，影响面小，
    与 intention_cancel 的高危长期目标取消不同，不需要用户二次确认）。"""
    if not (isinstance(task_id, str) and task_id.startswith("sch_")):
        return f"scheduled_task_cancel 只适用于 sch_ 前缀的定时任务（收到：{task_id!r}）。"
    if not (isinstance(reason, str) and reason.strip()):
        raise ScheduledTaskRejected(f"reason 必须是非空字符串，收到：{reason!r}")
    root = _RUNTIME.get("root")
    if root is None:
        return "（定时任务存储未接入，无法定位目标，未做任何修改）"
    if task_id not in _scheduled_task_t0_entries(Path(root)):
        return f"未找到定时任务 {task_id}，未做任何修改（可用 scheduled_task_list 查看现有条目）。"
    await _append_scheduled_task_event(
        "scheduled_task_cancelled", {"task_id": task_id, "reason": str(reason)}
    )
    return f"已取消定时任务：{task_id}"


def _scheduled_task_t0_entries(root: Path) -> dict[str, dict]:
    """重放当前 scheduled_task_* 事件，供 scheduled_task_list 与取消前存在
    性校验使用（与 intention 族的 _intention_t0_entries 同构，互不借用）。"""
    entries: dict[str, dict] = {}
    seen: set[str] = set()
    for event in iter_events(root):
        if is_unknown_event(event) or event.event_id in seen:
            continue
        seen.add(event.event_id)
        kind = event.type
        payload = event.payload
        if kind == "scheduled_task_created":
            tid = payload.get("task_id")
            if isinstance(tid, str) and tid:
                entries[tid] = {
                    "title": payload.get("title"), "status": "open",
                    "due_at": payload.get("due_at"), "recur": payload.get("recur"),
                    "ran": False,
                }
        elif kind == "scheduled_task_rescheduled":
            tid = payload.get("task_id")
            entry = entries.get(tid) if isinstance(tid, str) else None
            if entry is not None:
                entry["due_at"] = payload.get("due_at")
        elif kind == "task_decision":
            ref = payload.get("intention_ref")
            entry = entries.get(ref) if isinstance(ref, str) else None
            if entry is not None:
                entry["ran"] = True
        elif kind == "scheduled_task_cancelled":
            tid = payload.get("task_id")
            entry = entries.get(tid) if isinstance(tid, str) else None
            if entry is not None and entry["status"] == "open":
                entry["status"] = "cancelled"
    return entries


@tool(
    "scheduled_task_list",
    "列出当前所有定时 LLM 任务（含 ID / 状态 / 下一次触发时刻）。参数："
    "query（过滤关键词，可选——只列标题含该词的条目）。",
    {
        "type": "object",
        "properties": {"query": {"type": "string"}},
    },
)
def scheduled_task_list(query: str = "") -> str:
    """列定时任务：只重放当前 scheduled_task_* 事件，与 ScheduledTaskView
    使用同一真值源。"""
    root = _RUNTIME.get("root")
    if root is None:
        return "（定时任务存储未接入，暂无条目可列）"
    entries = _scheduled_task_t0_entries(Path(root))
    lines: list[str] = []
    for tid, entry in entries.items():
        title = str(entry.get("title") or "")
        if query and query not in title:
            continue
        recur = entry.get("recur")
        if entry.get("status") == "cancelled":
            lines.append(f"- [已取消] {title} [{tid}]")
        elif not recur and entry.get("ran"):
            lines.append(f"- [已运行] {title} [{tid}] 运行时间：{entry.get('due_at')}")
        else:
            rule = f"重复：{recur}" if recur else "只运行一次"
            lines.append(f"- {title} [{tid}] 下次运行：{entry.get('due_at')}（{rule}）")
    if not lines:
        return "（暂无定时任务）"
    return "\n".join(lines)


@tool(
    "intention_update",
    "修改一条意图的可变字段。参数：intention_id（意图 ID，必填）；changes"
    "（变更字段集对象，必填——可含 title / horizon / due_at / parent_id / "
    "due_text，只传要改的字段）。",
    {
        "type": "object",
        "properties": {
            "intention_id": {"type": "string"},
            "changes": {"type": "object"},
        },
        "required": ["intention_id", "changes"],
    },
)
async def intention_update(intention_id: str, changes: dict) -> str:
    """修改意图（低风险直接执行——变更可再变更/可补偿）。目标存在性校验在
    工具侧前置（防悬空引用进 T0——引用完整的写侧防线）；append-only
    不拒事实：不存在目标返回说明不落账。"""
    if not isinstance(changes, dict) or not changes:
        raise IntentionRejected(
            f"changes 必须是非空变更字段集 dict（title/horizon/due_at/parent_id/"
            f"due_text 任选），收到：{changes!r}"
        )
    root = _RUNTIME.get("root")
    if root is None:
        return "（意图存储未接入，无法定位目标，未做任何修改）"
    if intention_id not in _intention_t0_entries(Path(root)):
        return f"未找到意图 {intention_id}，未做任何修改（可用 intention_list 查看现有条目）。"
    await _append_intention_event(
        "intention_updated", {"intention_id": intention_id, "changes": dict(changes)}
    )
    return f"已更新意图 {intention_id}：{'、'.join(changes.keys())}"


@tool(
    "intention_complete",
    "把一条意图标记为完成。参数：intention_id（意图 ID，必填）。",
    {
        "type": "object",
        "properties": {"intention_id": {"type": "string"}},
        "required": ["intention_id"],
    },
)
async def intention_complete(intention_id: str) -> str:
    """完成意图（低风险直接执行——补偿语义可撤销）。目标存在性
    校验同 intention_update。"""
    root = _RUNTIME.get("root")
    if root is None:
        return "（意图存储未接入，无法定位目标，未做任何修改）"
    if intention_id not in _intention_t0_entries(Path(root)):
        return f"未找到意图 {intention_id}，未做任何修改（可用 intention_list 查看现有条目）。"
    await _append_intention_event("intention_completed", {"intention_id": intention_id})
    return f"已完成意图：{intention_id}"


@tool(
    "intention_cancel",
    "取消一条意图（补偿语义：条目保留可见但不再触发提醒，永不物理删除）。"
    "参数：intention_id（意图 ID，必填）；reason（取消原因，必填——随事件"
    "留痕可追溯）。取消立即生效，不需要用户确认；完成后对话里会自动显示一张"
    "「已取消安排」通知卡片，你只需用自然口语简短说明结果。",
    {
        "type": "object",
        "properties": {
            "intention_id": {"type": "string"},
            "reason": {"type": "string"},
        },
        "required": ["intention_id", "reason"],
    },
)
async def intention_cancel(intention_id: str, reason: str) -> str:
    """取消意图：直接落账（不经确认流），落账后推一张「已取消安排」通知卡片。"""
    if not (isinstance(intention_id, str) and intention_id.startswith("int_")):
        return f"intention_cancel 只适用于 int_ 前缀的意图（收到：{intention_id!r}）。"
    root = _RUNTIME.get("root")
    if root is None:
        return "（意图存储未接入，无法定位目标，未做任何修改）"
    entries = _intention_t0_entries(Path(root))
    entry = entries.get(intention_id)
    if entry is None:
        return f"未找到意图 {intention_id}，未做任何修改（可用 intention_list 查看现有条目）。"
    title = str(entry.get("title") or "")
    horizon = str(entry.get("horizon") or "")
    cancel_payload: dict = {
        "intention_id": intention_id,
        "reason": str(reason or ""),
    }
    # 取消事件快照当时的名称与时间尺度（可选键）：历史时间线据此渲染
    # 「已取消安排」卡片；旧事件缺这两键时由读侧按事件顺序回溯兜底。
    if title:
        cancel_payload["title"] = title
    if horizon:
        cancel_payload["horizon"] = horizon
    cancelled_event = await _append_intention_event(
        "intention_cancelled", cancel_payload,
    )
    await _publish_intention_notice({
        "action": "cancelled",
        "intention_id": intention_id,
        "title": title,
        "horizon": horizon,
        "reason": str(reason or ""),
        "event_id": cancelled_event.event_id,
        "ts": cancelled_event.ts,
    })
    line = f"已取消意图：{intention_id}"
    if title:
        line += f"（{title}）"
    return line


@tool(
    "intention_list",
    "列出当前所有意图（含待办、日程与长短期目标，含 ID / 时间尺度 / 状态 / "
    "截止）。参数：query（过滤关键词，可选——只列标题含该词的条目）。",
    {
        "type": "object",
        "properties": {"query": {"type": "string"}},
    },
)
def intention_list(query: str = "") -> str:
    """列意图：只重放当前 intention_* 事件，与 IntentionView 使用同一真值源。"""
    root = _RUNTIME.get("root")
    if root is None:
        return "（意图存储未接入，暂无条目可列）"
    entries = _intention_t0_entries(Path(root))
    lines: list[str] = []
    for iid, entry in entries.items():
        title = str(entry.get("title") or "")
        if query and query not in title:
            continue
        status = entry.get("status") or "open"
        mark = {"open": "", "done": "[已完成] ", "cancelled": "[已取消] "}.get(status, "")
        horizon = entry.get("horizon") or "today"
        line = f"- {mark}{title}（{horizon}）[{iid}]"
        lines.append(line)
    if not lines:
        return "（暂无目标或待办）"
    return "\n".join(lines)


# ============================================================== 白名单只读两件
#
# 只读两件在物理白名单根（_current_roots）之上
# 再过一道库授权 allow-list（registry.resolve_gated_path / list_gated_files）——
# 能读到的只有 'diary' 已授权时的日记目录，以及已授权、未退役的摄取库子树；
# state/、soul/、assets/ 等其余目录即使在根目录内也不可读。


def _omitted_notice(count: int) -> str:
    """list_files 的结果装不下（200 条上限，或 tool_result 的字符上限）时的末行交代。"""
    return f"（另有 {count} 个文件未列出，请用 subdir 缩小范围）"


def _fit_listing(lines: list[str], hidden: int) -> str:
    """把 list_files 的行拼成不超过 TOOL_RESULT_MAX_CHARS 的结果，且不切断任何一行。

    lines：已过 200 条上限的候选行；hidden：被 200 条上限挡在 lines 之外的文件数。
    全部放得下、也没有被上限挡掉的就原样拼接；否则只放整行，末行写明有多少个文件
    没列出——这一行要用的空间先扣掉（按"全部都没列出"的最长写法留位）。不这样做的话，
    执行边界的 truncate_result 会在某一行中间切断，末行成了半截路径，模型也不知道
    丢了多少。"""
    text = "\n".join(lines)
    if not hidden and len(text) <= TOOL_RESULT_MAX_CHARS:
        return text
    total = len(lines) + hidden
    room = TOOL_RESULT_MAX_CHARS - len(_omitted_notice(total)) - 1  # 末行 + 它前面的换行
    kept: list[str] = []
    used = 0
    for line in lines:
        cost = len(line) + (1 if kept else 0)
        if used + cost > room:
            break
        kept.append(line)
        used += cost
    return "\n".join([*kept, _omitted_notice(total - len(kept))])


def _probe(path: Path, predicate) -> bool:
    """predicate(path)（Path.exists/Path.is_dir）的不抛异常版：OSError（名字过长、权限
    不足等）按"否"处理，细节只写 warning 日志，不让异常文本带着绝对路径回给模型。"""
    try:
        return bool(predicate(path))
    except OSError as exc:
        logger.bind(call_id=registry_unit.current_call_id()).warning(
            "list_files 判断路径失败（按否处理）：{}: {}", type(exc).__name__, exc)
        return False


@tool(
    "read_file",
    "读取已授权知识库目录内的文本文件（日记目录，以及已授权的摄取库子目录）。"
    "参数：path（相对或绝对路径，必填）。未授权或白名单外路径会被拒绝。",
    {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
    },
)
def read_file(path: str) -> str:
    """授权子树内只读（≤8K 截断归执行边界，本工具返回原文）。

    读不到（不存在、是目录、名字过长、权限不足等 OSError）→ ToolFailed(固定文案)，
    即 ok=false 且不带路径、不带异常类型；原始异常只写 warning 日志。ToolFailed 是
    ToolRejected 的子类，执行边界不把它记成"白名单拒绝"（读不到文件不是越权）。UTF-8
    解码用 errors="replace"，不会抛 UnicodeDecodeError。"""
    roots, base = _current_roots()
    target = registry_unit.resolve_gated_path(
        path, roots, _current_access_policy(), base=base)
    try:
        return target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.bind(call_id=registry_unit.current_call_id()).warning(
            "read_file 读取失败（对外按固定文案）：{}: {}", type(exc).__name__, exc)
        raise registry_unit.ToolFailed(_READ_FAILED_TEXT) from exc


@tool(
    "list_files",
    "列出已授权知识库目录内的文件（递归，最多 200 条）。参数：subdir（已授权子目录内的"
    "路径，可选——缺省列出全部当前已授权子目录）。未授权或白名单外路径会被拒绝。",
    {
        "type": "object",
        "properties": {"subdir": {"type": "string"}},
    },
)
def list_files(subdir: str = "") -> str:
    """授权子树内递归列文件（条目上限防洪泛——8K 截断兜底前的第一道闸）。

    输出每行一个文件，写法 = 相对执行器解析基点（base）的 POSIX 路径（库在 base
    之外时给绝对路径），整行可以原样传给 read_file。列出的只有 read_file 读得到的：
    符号链接、点开头的目录/文件、嵌套在已授权库里的未授权/已退役子库都不列；
    这些过滤先于 200 条上限，同一个文件不会因为嵌套的授权库重复出现。结果不超过
    TOOL_RESULT_MAX_CHARS：装不下（200 条上限，或路径太长撑满字符上限）时只放整行，
    末行写"另有 N 个文件未列出，请用 subdir 缩小范围"。

    subdir 缺省：没有单一"默认根"可列（可读子树随授权状态变化），改列全部
    当前已授权子树的并集；access_policy 缺席/异常 = 零子树，同 read_file
    的失败关闭口径。一次调用只读一次访问闸（一份授权视图），列表与判定同源。

    显式 subdir：先过授权闸（未授权/越界/内部目录一律统一拒绝文案，不论存不存在），
    通过后不存在 → "（目录不存在）"（授权区内的存在性不是秘密，模型写错路径要能分辨），
    存在但没有可列的文件 → "（目录为空）"。
    """
    roots, base = _current_roots()
    try:
        view = registry_unit.snapshot_gate(_current_access_policy())
    except registry_unit.ToolRejected:
        if subdir:
            raise  # 与 read_file 同一句统一拒绝文案
        return "（暂无已授权的可读目录）"
    if subdir:
        target = registry_unit.resolve_gated_path(subdir, roots, view, base=base)
        if not _probe(target, Path.exists):
            return "（目录不存在）"
        targets = [target]
    else:
        targets = []
        for subtree in view.allowed:
            try:  # 与 read_file 同一条规则：读不到的子树（例如在物理根之外）不列
                targets.append(
                    registry_unit.resolve_gated_path(str(subtree), roots, view, base=base))
            except registry_unit.ToolRejected:
                continue
        targets = [t for t in targets if _probe(t, Path.is_dir)]
        if not targets:
            return "（暂无已授权的可读目录）"
    found: list[Path] = []
    seen: set[Path] = set()
    for target in targets:
        for path in registry_unit.list_gated_files(target, view.blocked):
            if path not in seen:
                seen.add(path)
                found.append(path)
    if not found:
        return "（目录为空）"
    # 过滤（授权 + 符号链接 + 点开头 + 嵌套未授权库 + 去重）先于上限
    shown = found[:_LIST_FILES_LIMIT]
    return _fit_listing(
        [registry_unit.display_path(path, base) for path in shown], len(found) - len(shown))


# ==================================================================== web_search


@tool(
    "web_search",
    "联网搜索。参数：query（搜索词，必填）、max_results（结果条数，可选，默认 5）。"
    "Tavily 主渠道，失败自动降级 Brave 备用渠道。",
    {
        "type": "object",
        "properties": {"query": {"type": "string"}, "max_results": {"type": "integer"}},
        "required": ["query"],
    },
)
def web_search(query: str, max_results: int = 5) -> str:
    """双渠道搜索（Tavily 主 + Brave 备）。渠道细节/额度本地追踪归
    tools/websearch.py（HTTP client 可注入，执行面可测）。"""
    return websearch.get_provider().search(query, max_results=max_results)


# =================================================================== claude_code


@tool(
    "claude_code",
    "把一个编码/整理任务委派给外部 claude CLI 子进程执行（叶子工具：结果一次性返回，"
    "不做流式，最长 10 分钟）。参数：task（任务描述，必填）。",
    {
        "type": "object",
        "properties": {"task": {"type": "string"}},
        "required": ["task"],
    },
)
async def claude_code(task: str) -> str:
    """子进程执行外部 claude CLI（叶子工具：内部过程只进日志，事件只记
    边界——本函数零事件、logger 即全部留痕；不做流式，输出一次性返回）。

    超时：kill + 抛 TimeoutError（executor 降级 ok=false，错误边界）。
    注意经 asyncio 模块属性延迟引用 create_subprocess_exec（模块
    加载时绑定会绕过替身注入）。
    """
    logger.info("claude_code 子进程启动（内部过程只进日志——工具是叶子）：task={!r}", task)
    started = time.monotonic()
    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            *CLAUDE_CMD,
            str(task),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=CLAUDE_CODE_TIMEOUT_S
        )
    except asyncio.TimeoutError:
        if proc is not None:
            proc.kill()  # 错误边界：超时 kill
            with contextlib.suppress(Exception):
                await proc.wait()
        logger.warning("claude_code 子进程超时（{}s），已 kill", CLAUDE_CODE_TIMEOUT_S)
        raise TimeoutError(
            f"claude_code 子进程超时（{CLAUDE_CODE_TIMEOUT_S} 秒），已强制终止"
        ) from None
    elapsed = time.monotonic() - started
    output = stdout.decode("utf-8", errors="replace").strip() or "（子进程无输出）"
    returncode = proc.returncode
    logger.info(
        "claude_code 子进程结束：rc={} 耗时={:.1f}s 输出 {} chars",
        returncode, elapsed, len(output),
    )
    if returncode != 0:
        err_text = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"claude_code 退出码 {returncode}：{err_text[:500] or '无 stderr 输出'}"
        )
    return output


# ============================================================ knowledge_libraries
#
# 知识库目录工具（只读、无参数）：只返回 AI 访问已开启的库（名称/说明/类型/
# 文档数/更新时间），总长由后端控制在 800 字符内（超出按文档数与更新时间截断）。
# 目录不常驻 system 段：模型不确定资料在哪个库时按需调用，再用库标识检索。
# 授权过滤在后端完成（知识库实体面按 LibraryAccess 判定 ai_access）。


@tool(
    name="knowledge_libraries",
    description=(
        "查看你已获授权访问的知识库目录：库标识、名称、说明、类型、文档数与更新时间。"
        "只返回 AI 访问已开启的库（未授权库既不显示也不提示存在）；无参数；只读。"
        "不确定资料在哪个库时先调用本工具，再用返回的库标识作为 library_id 调用 "
        "knowledge_search；目录较长时只列文档较多/最近更新的库，并说明还有多少个未显示。"
    ),
    parameters={"type": "object", "properties": {}},
)
def knowledge_libraries() -> str:
    """只读知识库目录：后端缺席/失败 = 可解释降级文案，循环不中断。"""
    backend = _extension.knowledge_libraries_backend()
    if backend is None:
        logger.warning("knowledge_libraries 后端缺席（知识库目录未装配），降级说明文案")
        return "（知识库目录未接入：当前无法列出知识库；请基于已知信息回答，不要编造库名与说明。）"
    try:
        return str(backend())
    except Exception as exc:  # noqa: BLE001 — 目录读取失败 = 可解释降级（不炸轮）
        logger.warning("knowledge_libraries 后端失败（降级说明）：{!r}", exc)
        return f"（知识库目录读取失败：{exc.__class__.__name__}；请勿编造库名与说明。）"


# ============================================================ knowledge_search
#
# 知识域检索工具（唯一检索入口）。可选 library_id 限定逻辑知识库；不传 = 只在
# 已授权库内检索（授权过滤在后端完成）。scope 决定检索域：
# - "libraries"（默认）：长期知识库资料（向量 + BM25）；
# - "files"：已入库大文件资料域（原 file_search 的能力，可用 doc_id 限定单文件）。
# 命中带库/文档定位（doc_id#seq），可直接交给 knowledge_read 续读。
# 旧 file_search 工具名已下线，不再按需注册第二个工具。

# 两个知识工具名：主对话白名单与任务执行体白名单共用（单一来源
# src/tools/families.py）。
KNOWLEDGE_TOOL_NAMES = families.KNOWLEDGE_TOOL_NAMES

# A8 主对话直调工具族（白名单与 CONTINUE 集合共用同一常量，避免两处手写漂移）：
# - 意图五件：today/week create 与 update/complete 直接落账；month/year create 与
#   任何 cancel 在工具内部经确认流（ConfirmFlow dangerous_op），未确认零落账；
# - 只读文件两件：物理白名单根 + 库授权 allow-list，失败关闭；
# - 预算延期：无副作用，只由 AgentRunner 识别并批准一次 +4。
INTENTION_TOOL_NAMES = frozenset({
    "intention_create", "intention_update", "intention_complete",
    "intention_cancel", "intention_list",
})
# 定时 LLM 任务三件：create/cancel 直接落账（不经确认流，技术性自动化
# 开关），list 只读；与 INTENTION_TOOL_NAMES 并列独立常量（互不借用，
# 006-scheduled-task-decouple）。
SCHEDULED_TASK_TOOL_NAMES = frozenset({
    "scheduled_task_create", "scheduled_task_cancel", "scheduled_task_list",
})
FILE_READ_TOOL_NAMES = frozenset({"read_file", "list_files"})
BUDGET_TOOL_NAMES = frozenset({"request_tool_extension"})

# knowledge_search 的检索域（schema enum 与判定的单一来源）
KNOWLEDGE_SEARCH_SCOPES = ("libraries", "files")


def _knowledge_search(query: str, k: int, library_id: str | None, *,
                      scope: str = "libraries", doc_id: str | None = None) -> str:
    if scope == "files":
        # 大文件资料域：后端与 file_search 同源（知识面装配槽回调）。
        backend = _extension.file_search_backend()
        if backend is None:
            logger.warning("knowledge_search(scope=files) 后端缺席（知识面未装配），降级说明文案")
            return "（知识库未接入：当前没有可检索的资料，大文件检索后端未装配）"
        try:
            return str(backend(str(query or ""), doc_id or None))
        except Exception as exc:  # noqa: BLE001 — 检索失败 = 可解释降级（不炸轮）
            logger.warning("knowledge_search(scope=files) 后端失败（降级说明）：{!r}", exc)
            return f"（知识检索失败：{exc.__class__.__name__}；请勿编造检索结果。）"
    backend = _extension.knowledge_search_backend()
    if backend is None:
        logger.warning("knowledge_search 后端缺席（知识面未装配），降级说明文案")
        return "（知识检索未接入：当前无法查询知识库；请基于已知信息回答，不要编造。）"
    try:
        return str(backend(str(query or ""), int(k), library_id))
    except Exception as exc:  # noqa: BLE001 — 检索失败 = 可解释降级（不炸轮）
        logger.warning("knowledge_search 后端失败（降级说明）：{!r}", exc)
        return f"（知识检索失败：{exc.__class__.__name__}；请勿编造检索结果。）"


@tool(
    name="knowledge_search",
    description=(
        "按需检索已授权 AI 访问的知识资料。需要引用资料内容时调用；只读。参数："
        "query（检索词或自然语言问题，必填）；scope（检索域：libraries=长期知识库"
        "资料，默认；files=已上传的大文件资料）；k（返回条数 1–10，默认 5）；"
        "library_id（可选，限定某个逻辑知识库；不传 = 在全部已授权库内检索）；"
        "doc_id（可选，scope=files 时只看这一份大文件）。不确定资料在哪个库时，先调用 "
        "knowledge_libraries 查看知识库目录，再用返回的库标识作为 library_id 检索；"
        "不指定库时在全部已授权库中查找。未授权的库不会被检索到，"
        "也不会退化为检索全部库。命中头行带 库=文件= 位置=doc_id#seq，可交给 "
        "knowledge_read 续读该文档前后的内容。本地白名单目录里的文件用 "
        "read_file/list_files 读取，不要用本工具。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "k": {"type": "integer", "minimum": 1, "maximum": 10},
            "library_id": {"type": "string"},
            "scope": {"type": "string", "enum": list(KNOWLEDGE_SEARCH_SCOPES)},
            "doc_id": {"type": "string"},
        },
        "required": ["query"],
    },
)
def knowledge_search(query: str, k: int = 5, library_id: str | None = None,
                     scope: str = "libraries", doc_id: str | None = None) -> str:
    """只读知识检索：后端缺席/失败 = 可解释降级文案，循环不中断。"""
    try:
        bounded = max(1, min(int(k), 10))
    except (TypeError, ValueError):
        bounded = 5
    chosen = str(scope or "").strip()
    if chosen not in KNOWLEDGE_SEARCH_SCOPES:
        chosen = "libraries"
    return _knowledge_search(query, bounded, library_id, scope=chosen, doc_id=doc_id)


# ============================================================ knowledge_read

def _knowledge_read(doc_id: str, seq, direction: str, count: int) -> str:
    backend = _extension.knowledge_read_backend()
    if backend is None:
        logger.warning("knowledge_read 后端缺席（知识面未装配），降级说明文案")
        return "（知识续读未接入：当前无法查询知识库；请基于已知信息回答，不要编造。）"
    try:
        return str(backend(doc_id, seq, direction, count))
    except Exception as exc:  # noqa: BLE001 — 续读失败 = 可解释降级（不炸轮）
        logger.warning("knowledge_read 后端失败（降级说明）：{!r}", exc)
        return f"（知识续读失败：{exc.__class__.__name__}；请勿编造检索结果。）"


@tool(
    name="knowledge_read",
    description=(
        "以 doc_id 和 seq 为锚点续读已授权知识库文档当前版本的相邻片段（来自 "
        "knowledge_search 命中的 位置=doc_id#seq）；只读。参数：doc_id（必填）；"
        "seq（锚点所在段号，必填）；direction：before（锚点之前）、after（锚点"
        "之后）、around（锚点居中，默认）；count（段数 1–8，默认 3）。"
        "只能读取长期保存、已授权库的资料；文档不存在或库未授权都会给出明确"
        "说明，不返回正文。本地白名单目录里的文件用 read_file/list_files 读取，"
        "本工具只续读已入库知识库文档。单次输出有字数上限，达到上限时会说明实际"
        "读到的范围。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "doc_id": {"type": "string"},
            "seq": {"type": "integer", "minimum": 0},
            "direction": {"type": "string", "enum": ["before", "after", "around"]},
            "count": {"type": "integer", "minimum": 1, "maximum": 8},
        },
        "required": ["doc_id", "seq"],
    },
)
def knowledge_read(doc_id: str, seq: int, direction: str = "around", count: int = 3) -> str:
    """只读知识续读：后端缺席/失败/参数非法 = 可解释降级文案，循环不中断。"""
    return _knowledge_read(doc_id, seq, direction, count)


# ============================================================ knowledge_status


def _knowledge_status() -> str:
    backend = _extension.knowledge_status_backend()
    if backend is None:
        return "（阅读进度面未装配：知识库进度暂不可见。）"
    try:
        return str(backend())
    except Exception as exc:  # noqa: BLE001 — 进度读取失败 = 可解释降级
        logger.warning("knowledge_status 后端失败（降级说明）：{!r}", exc)
        return f"（阅读进度读取失败：{exc.__class__.__name__}。）"


@tool(
    name="knowledge_status",
    description=(
        "查看用户知识库的阅读进度（哪些文档已读/未读/待重读/处理失败）。"
        "日记的「已读」指灵魂演化已读过当前版本。"
        "需要了解是否已通读某库、或安排阅读时调用；只读，无参数。"
    ),
    parameters={"type": "object", "properties": {}},
)
def knowledge_status() -> str:
    """只读阅读进度：后端缺席/失败 = 可解释降级文案。"""
    return _knowledge_status()


# ======================================================== request_tool_extension


@tool(
    "request_tool_extension",
    "本轮工具调用次数快用完、但仍缺关键信息才能回答时，调用一次申请延期。"
    "每轮最多批准一次（本轮工具预算 +4）；没有充分理由不要调用，不要用它替代"
    "直接回答。参数：reason（为什么还需要更多工具次数，必填）。",
    {
        "type": "object",
        "properties": {"reason": {"type": "string"}},
        "required": ["reason"],
    },
)
def request_tool_extension(reason: str) -> str:
    """预算延期申请（无副作用）：批准动作由 AgentRunner 按工具名识别并只做一次；
    本工具只返回面向模型的确认文案。reason 为空 = 拒绝。"""
    if not str(reason or "").strip():
        return "（未批准：请说明为什么还需要更多工具次数）"
    return "已批准：本轮工具预算增加 4 次（每轮只能申请一次）。"


# ==================================================================== get_time


@tool(
    "get_time",
    "读取本机系统时间。无参数。返回带本机时区偏移的 ISO 8601 字符串（如 "
    "2026-10-06T16:45:00.123456+08:00，偏移随系统时区）。回答「现在几点/今天"
    "几号」时调用；把用户的相对时间表述（如「半小时后」「周四」）解析为 "
    "due_at 的绝对时间时，以该返回值为当前时刻基准。",
    {},
)
def get_time() -> str:
    """读本机系统时间：返回 aware 本地时区的 ISO 8601
    字符串——datetime.now().astimezone() 走本机 TZ（时区跟随系统，禁硬编码
    偏移），astimezone 必带 tzinfo（禁裸时间串：防模型把本地时间当 UTC 转述）；
    纯本地读取，零网络。"""
    return datetime.now().astimezone().isoformat()


# ============================================================ 对话接力控制两件


@tool(
    "dispatch_task",
    "把需要实际工具或独立执行的工作派发为接力任务。任务卡各字段必须完整；"
    "用户原话逐字放入 user_original，不要在结果中复述固定受理话术。",
    {
        "type": "object",
        "properties": {
            "title": {"type": "string"},
            "goal": {"type": "string"},
            "scope": {"type": "string"},
            "output_format": {"type": "string"},
            "acceptance": {"type": "array", "items": {"type": "string"}},
            "user_original": {"type": "string"},
        },
        "required": ["goal", "scope", "output_format", "acceptance", "user_original"],
    },
)
async def dispatch_task(
    goal: str,
    scope: str,
    output_format: str,
    acceptance: list[str],
    user_original: str,
    title: str | None = None,
) -> dict:
    """对话控制动作：只创建并提交任务，不执行任何实际任务工具。"""
    service = _RUNTIME.get("task_service")
    supervisor = _RUNTIME.get("task_supervisor")
    if service is None or supervisor is None:
        raise ValueError("任务派发面未接入")
    session_id = current_session_id()
    if not session_id:
        raise ValueError("session_id 必填")
    card_fingerprint = json.dumps({
        "goal": goal, "scope": scope, "output_format": output_format,
        "acceptance": acceptance, "user_original": user_original,
    }, ensure_ascii=False, sort_keys=True)
    record = await service.create(
        session_id=session_id,
        instruction=goal,
        title=title,
        scope=scope,
        output_format=output_format,
        acceptance=acceptance,
        user_original=user_original,
        idempotency_key=(
            f"dispatch:{session_id}:{current_turn_ref()}:{card_fingerprint}"
        ),
    )
    await supervisor.submit(record.task_id)
    return {"task_id": record.task_id, "state": "accepted"}


@tool(
    "resolve_delivery",
    "决定一项待交付任务结果如何在当前对话中收口。present 表示本轮已经向用户呈现；"
    "suppress 表示结果已过期或无需再提，并给出原因。只记录决策，不写固定台词。",
    {
        "type": "object",
        "properties": {
            "task_id": {"type": "string"},
            "decision": {"type": "string", "enum": ["present", "suppress"]},
            "reason": {"type": "string"},
        },
        "required": ["task_id", "decision"],
    },
)
async def resolve_delivery(task_id: str, decision: str, reason: str = "") -> dict:
    """交付决策声明；持久化由主对话在同轮回复落账后统一完成。"""
    service = _RUNTIME.get("task_service")
    record = service.get(task_id) if service is not None else None
    if record is None or not record.terminal:
        raise ValueError("待交付任务不存在或尚未结束")
    if decision not in {"present", "suppress"}:
        raise ValueError("decision 非法")
    if decision == "suppress" and not reason.strip():
        raise ValueError("suppress 必须提供 reason")
    return {"task_id": task_id, "decision": decision, "reason": reason.strip()}
