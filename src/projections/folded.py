"""projections/folded.py ——FoldedSession：重放事件段 → 内存折叠态。

 我是：f(事件流前缀) 的内存物化——重放
该会话的事件段得到折叠态，kernel 每轮 apply 增量折叠，崩溃重启 = rebuild
全量重放。我不是：压缩决策者（ContextCompressor
的职责，kernel/）——本层只消费 context_compressed 留痕；也不是存储层——
读经 storage/reader。

红线修订（部分反转）：折叠态**运行期零落盘**口径不变——
本类的方法面（仓库根/apply/history_budget/to_dict/from_dict）仍是纯内存
计算，零磁盘写入；"折叠态零落盘"的绝对红线改为"唯一合法物化
点 = 夜间快照写者（clock 03:33 旁路收尾 + main --refine-now 手动档）"，
经 to_dict 序列化进 data/state/session_snapshot.json（storage/state_store
落盘原语）。运行期多点物化仍是违规。

 序列化契约：to_dict() = 纯语义面全量
序列化（session_id/summary/messages/tool_pairs + seen 去重身份集，不含
hydrated 标记等易变运行期字段）；from_dict() = 结构还原，非法结构抛
ValueError（校验逻辑与 storage.read_snapshot 共用同源 validate_folded_entry
——边向：projections→storage 合法、反向非法，校验器必须住在 storage
侧）。messages 条目携带源事件 event_id；去重身份集 _seen 以 seen 键全量
跨快照携带（压缩丢弃条目的身份在 messages 面已不存在，只存于 _seen——
缺它则水合实例对位点前事件再 apply 不幂等，重入队轮重复折叠），_seen 本体
只记本会话产生折叠条目的事件（tool 事件由配对键幂等，不入集——快照水合
的合成回填事件因此不污染身份集）——快照路径水合的实例与全量重放重建的
实例 apply 幂等行为无别。

折叠规则（行为规格，规则内编号即 apply 的分派依据）：
1. message(user/assistant) → append 到 messages
2. tool_call 半条（result=None）→ tool_result 按 call_id 补全
3. context_compressed → 丢弃 kept_until 之前的原始消息，摘要（kind="summary"）
   进 messages 头部；tool_pairs 不清（配对台账独立于历史窗口）
4. apply 幂等：event_id 去重（rebuild 与增量共用同一条折叠函数，增量 ≡ 重放）
5. 跨零点会话：iter_events 按事件库全局顺序（seq）全序重放，不受日期边界影响
6. history_budget 预算制从最新往回装（等额/stop/摘要钉前口径见方法 docstring）；
   可选 pin_event_id 钉住工具轮里正在回答的用户消息（不占预算、必留），本轮较早
   的回忆 / 知识库往返放不下时在返回值里换成折叠副本（不改写条目）
7. 历史轮往返的视图层折叠：消息落账（= 轮边界）时，本会话已落账轮次里截屏往返、
   对话原文回忆往返（conversation_search / conversation_read）与知识库检索 / 续读
   往返（knowledge_search / knowledge_read）的 tool_result 视图折叠为占位 / 索引
   摘要 / 定位行，旗标幂等；tool_pairs 台账与磁盘事件逐字不变

单时间线语义（关键）：一个服务端只有一段折叠上下文——所有 message（含历史
``ses_*``、来源标记 ``timeline`` 与主动消息 ``session_id=None``）与压缩都折入
同一个折叠态；``session_id`` 仅作展示/日志字段，不参与聚合。tool_call/
tool_result 是流级配对事实（tool_pairs 不分 session），messages 里的 tool 条目
只为非控制类、不带 task_ref 的 call 创建（接力任务自己的执行往返留给任务影子
会话，不污染主对话历史）。
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from loguru import logger

from src.common.timeline import TIMELINE_SESSION_ID
from src.events import Event, is_unknown_event
from src.storage.reader import iter_events
from src.storage.state_store import validate_folded_entry


@dataclass
class ToolExchange:
    """一次工具往返（契约记法 {call, result}）。

    result=None 是悬空半条（有 call 无 result——崩溃恢复后由上游补发，
     错误与边界：保留半条，不炸不丢）。孤儿 result（有 result 无
    call）不建条目——由 scan_call_pairing 在流级点名。
    """

    call: dict
    result: dict | None


@dataclass
class FoldedMessage:
    """折叠态历史条目 = messages 的元素 = history_budget 的装箱单元。

    kind 三态（只披露 kind="summary" 标记）：
    - "message"：user/assistant 对话消息，content=正文；
    - "tool"：工具往返**整体**（作为可装箱条目参与预算，
      天然不会被切在中间），content=渲染文本，call_id 指向 tool_pairs 台账；
    - "summary"：压缩摘要，content=summary_ref 正文（正文本身，
      保 T0 可重放），恒居 messages 头部。
    ts = 源事件 ts（压缩边界比较的依据；tool 条目取 call 侧 ts）。

     追加（只加不改）：tool 条目附结构化
    payload（tool_call/tool_result 事件字典）——translate 据此渲染 function
    calling 协议序列（LLM 看得到自己调过什么）；message/
    summary 条目恒 None。
    """

    kind: str
    content: str
    ts: str
    role: str | None = None
    call_id: str | None = None
    tool_call: dict | None = None    # tool_call 事件 payload（call_id/tool_name/args）
    tool_result: dict | None = None  # tool_result 事件 payload（悬空半条为 None）
    event_id: str | None = None # 源事件身份（from_dict 重建 _seen 的依据）
    # 未完成回复：被停止或流中断、但已展示非空文本
    # 按未完成回复落账的 assistant 消息；只对 kind="message" 有意义，其它
    # kind 恒为 False（不是"已知完整"，只是"不适用"）。
    incomplete: bool = False


def _render_tool_content(call: dict, result: dict | None) -> str:
    """工具往返的渲染文本（messages 条目 content 与预算估算的共同来源）。"""
    args_json = json.dumps(call.get("args", {}), ensure_ascii=False, default=str)
    text = f"{call.get('tool_name', '?')}({args_json})"
    if result is not None:
        mark = "→" if result.get("ok", True) else "✗"
        text += f" {mark} {result.get('result', '')}"
    return text


# 截屏往返的折叠旗标与来源标记（与 tools/screencap 的 asset_meta.source
# 同词汇——字符串面防 import 环，projections 不横向依赖 tools）
_SCREEN_CAPTURE_SOURCE = "screen_capture"
_SCREEN_FOLD_FLAG = "folded_screen"


def _is_screen_capture_result(result: dict | None) -> bool:
    """tool_result payload 是否为未折叠的截屏往返（assets + asset_meta.source
    判定；字符串面防跨单元 import）。"""
    if not isinstance(result, dict) or result.get(_SCREEN_FOLD_FLAG):
        return False
    meta = result.get("asset_meta")
    assets = result.get("assets")
    return (isinstance(meta, dict)
            and str(meta.get("source") or "") == _SCREEN_CAPTURE_SOURCE
            and isinstance(assets, list) and bool(assets))


def _screen_capture_fold_text(result: dict) -> str:
    """截屏往返折叠后的存档占位文本（原图 base64 与转写全文不随
    历史重放；资产原件仅在 T0 资产层 + tool_result 磁盘事件逐字保留）。"""
    ids = ", ".join(str(a) for a in (result.get("assets") or [])) or "（引用缺失）"
    return (f"屏幕截图已存档（asset_id: {ids}）；原图与转写全文不随历史重放，"
            "需要重看时可用 look_image 查看对应 asset_id。")


# 对话原文回忆工具往返的折叠：这些常量与 src/tools/recall_tools
# 的 RECALL_TOOL_NAMES、src/recall/types 的 INDEX_SEPARATOR 逐值一致——projections
# 不横向依赖 tools/recall；改动任一边时要同步改另一边。
_RECALL_TOOL_NAMES = frozenset({"conversation_search", "conversation_read"})
_RECALL_INDEX_SEPARATOR = "----"  # 工具输出里索引摘要与正文之间单独成行的分隔
_RECALL_FOLD_FLAG = "folded_recall"
_RECALL_FOLD_NOTE = "（原文已折叠；需要时可用 event_id 再次阅读）"


def _recall_fold_text(result: dict | None, call: dict | None) -> str | None:
    """未折叠的回忆工具往返 → 折叠后的 result 文本；不适用返回 None。

    保留首个单独成行的分隔（`----`）之前的索引摘要（命中/读取范围与 event_id），
    再加一行提示；之后的正文不随历史重放，需要时按 event_id 再读。没有分隔行的
    输出（工具降级说明、未命中提示、错误文本）本就简短，原样保留。"""
    if (not isinstance(call, dict) or call.get("tool_name") not in _RECALL_TOOL_NAMES
            or not isinstance(result, dict) or result.get(_RECALL_FOLD_FLAG)):
        return None
    text = result.get("result")
    if not isinstance(text, str):
        return None
    lines = text.split("\n")
    for index, line in enumerate(lines):
        if line.strip() == _RECALL_INDEX_SEPARATOR:
            head = "\n".join(lines[:index]).rstrip()
            return f"{head}\n{_RECALL_FOLD_NOTE}" if head else _RECALL_FOLD_NOTE
    return None


# 知识库检索/续读往返的折叠：机制同回忆往返。只折叠会产生命中片段/段落正文的
# knowledge_search / knowledge_read（知识库目录 knowledge_libraries 的输出只有
# 库名与说明、没有定位行，本就简短，不参与折叠）；命中头行、续读头行与段落标记的
# 版式来自 src/main 的 _knowledge_search_backend / _render_knowledge_window，
# 同一个测试文件用真实渲染器守住。
_KNOWLEDGE_TOOL_NAMES = frozenset({"knowledge_search", "knowledge_read"})
_KNOWLEDGE_FOLD_FLAG = "folded_knowledge"
_KNOWLEDGE_FOLD_NOTE = "（正文已折叠；需要时可用 knowledge_read 按 位置 再次阅读）"
_KNOWLEDGE_HIT_PREFIX = re.compile(r"\[\d+\] 库=")  # 命中头行：[i] 库=… · 文件=… · 位置=doc_id#seq
_KNOWLEDGE_SEGMENT_MARK = re.compile(r"\[.+#\d+\]")  # 段落标记：[doc_id#seq] 单独成行
_KNOWLEDGE_CAP_LINE = re.compile(r"（已达单次字数上限，只显示到第 \d+ 段）")


def _is_knowledge_locator(tool_name: str, line: str) -> bool:
    """这一行是不是定位行：knowledge_read 的 `[doc_id#seq]` 段落标记，或 knowledge_search 的
    命中头行。正文里碰巧长得像的行只会多留一行，不会丢任何东西。"""
    if tool_name == "knowledge_read":
        return _KNOWLEDGE_SEGMENT_MARK.fullmatch(line) is not None
    if _KNOWLEDGE_HIT_PREFIX.match(line) is None:
        return False
    file_at = line.find(" · 文件=")
    return file_at >= 0 and line.find(" · 位置=", file_at) >= 0


def _knowledge_locator_lines(tool_name: str, lines: list[str]) -> list[str]:
    """knowledge_search / knowledge_read 输出里要保留的行；其余是命中片段 / 段落正文。

    保留第一个定位行之前的非空行（续读头行与"前面/后面还有内容"提示在那里；被注入检测标记
    过的回传视图里，开头的警告行也在那里），加上其后所有定位行；knowledge_read 另保留末尾的
    触顶说明（它说明实际只读到哪一段）。没有定位行返回空列表。"""
    flags = [_is_knowledge_locator(tool_name, line) for line in lines]
    if True not in flags:
        return []
    first = flags.index(True)
    kept = [line for line in lines[:first] if line.strip()]
    kept += [line for line, flag in zip(lines[first:], flags[first:]) if flag]
    if tool_name == "knowledge_read":
        last = next((line for line in reversed(lines) if line.strip()), "")
        if _KNOWLEDGE_CAP_LINE.fullmatch(last):
            kept.append(last)
    return kept


def _knowledge_fold_text(result: dict | None, call: dict | None) -> str | None:
    """未折叠的知识库工具往返 → 折叠后的 result 文本；不适用返回 None。

    保留定位行（见 _knowledge_locator_lines），去掉命中片段 / 段落正文，末尾加一行再读提示：
    需要正文时按「位置」用 knowledge_read 重新读取。没有定位行的输出（未命中、未授权、未接入、
    失败与参数错误说明）本就简短，原样保留；折叠后不比原文短的输出同样原样保留。"""
    if (not isinstance(call, dict) or call.get("tool_name") not in _KNOWLEDGE_TOOL_NAMES
            or not isinstance(result, dict) or result.get(_KNOWLEDGE_FOLD_FLAG)):
        return None
    text = result.get("result")
    if not isinstance(text, str):
        return None
    if len(text) <= len(_KNOWLEDGE_FOLD_NOTE) + 1:
        # 折叠结果 = 定位行 + 换行 + 提示行，至少比提示行长 2 个字；不比提示行长出 1 个字的文本
        # 折不出更短的结果，不必逐行匹配（未命中、未授权、失败说明这类短输出每个轮边界都会重新
        # 走到这里）。
        return None
    kept = _knowledge_locator_lines(call["tool_name"], text.split("\n"))
    if not kept:
        return None
    folded = "\n".join([*kept, _KNOWLEDGE_FOLD_NOTE])
    return folded if len(folded) < len(text) else None


# 往返折叠规则表（折叠旗标, 折叠文本函数）：回忆往返与知识库往返走同一个折叠视图函数。
_EXCHANGE_FOLDS = (
    (_RECALL_FOLD_FLAG, _recall_fold_text),
    (_KNOWLEDGE_FOLD_FLAG, _knowledge_fold_text),
)


def _folded_exchange_view(msg: FoldedMessage) -> tuple[dict, str] | None:
    """未折叠的回忆 / 知识库往返条目 → (折叠后的 tool_result 视图, 折叠后的渲染文本)；不适用返回 None。

    只读：不改 msg 及其 tool_result。轮收尾的就地折叠（_fold_recall_exchanges）与
    history_budget 钉住窗口里的临时折叠副本共用本函数，两处折叠结果不会漂移。"""
    if msg.kind != "tool" or not isinstance(msg.tool_result, dict):
        return None
    for flag, fold_text in _EXCHANGE_FOLDS:
        text = fold_text(msg.tool_result, msg.tool_call)
        if text is not None:
            collapsed = dict(msg.tool_result)
            collapsed[flag] = True
            collapsed["result"] = text
            return collapsed, _render_tool_content(msg.tool_call, collapsed)
    return None


def _ts_before(ts: str, boundary: str) -> bool:
    """ts 是否严格早于 ISO 边界（kept_until 是时间戳语义）。

    边界含于保留侧：ts >= kept_until 的条目保留（kept_until 取两消息 ts
    空隙时含/不含两义收敛）。解析失败降级为字符串
    比较（ts 契约来自 events._now_iso，正常路径恒可解析）。
    """
    try:
        return datetime.fromisoformat(str(ts)) < datetime.fromisoformat(str(boundary))
    except (TypeError, ValueError):
        return str(ts) < str(boundary)


class CallPairingReport(NamedTuple):
    """call_id 配对扫描报告：任一方向的单侧半条都是配对违规。"""

    dangling_calls: frozenset[str]  # 有 call 无 result（悬空，等补发）
    orphan_results: frozenset[str]  # 有 result 无 call（孤儿，流损坏信号）


def scan_call_pairing(events: Iterable[Event]) -> CallPairingReport:
    """全流扫描 tool_call/tool_result 的 call_id 配对（检测入口）。

    纯函数（事件可迭代 → 报告），不分会话——配对是流级事实（同
    FoldedSession.tool_pairs 的台账口径）。 崩溃恢复以 dangling_calls
    定位需重新入队的半条。
    """
    called: set[str] = set()
    resulted: set[str] = set()
    for event in events:
        if is_unknown_event(event):
            continue
        if event.type == "tool_call":
            call_id = event.payload.get("call_id")
            if isinstance(call_id, str):
                called.add(call_id)
        elif event.type == "tool_result":
            call_id = event.payload.get("call_id")
            if isinstance(call_id, str):
                resulted.add(call_id)
    return CallPairingReport(frozenset(called - resulted), frozenset(resulted - called))


class FoldedSession:
    """时间线的内存折叠态（一个服务端唯一一段上下文；重启重放）。

    messages 汇总全部渠道/来源的历史素材（session_id 只是来源标记，不参与
    聚合）；tool_pairs 是流级配对台账（见模块 docstring）。折叠态不落盘不缓存
    （红线）——实例即全部。
    """

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.messages: list[FoldedMessage] = []
        self.tool_pairs: dict[str, ToolExchange] = {}  # call_id → 往返
        self.summary: str | None = None  # 最近一次压缩摘要（正文）
        self._seen: set[str] = set()  # 去重身份集（折叠规则 4）：本会话产生折叠条目
        # 的源事件 event_id（message/context_compressed；内存态，随实例消亡——
        # 序列化镜像 = to_dict 的 seen 键）。

    # ------------------------------------------------------------- 构造路径

    @classmethod
    def rebuild(cls, root: Path, session_id: str | None = None) -> "FoldedSession":
        """全量重放（drop 后重建与线上一致的依据）。

        走 iter_events 全流把全部 message 折入唯一时间线折叠态（session_id
        只是来源标记，不参与聚合）；参数 session_id 仅为旧调用签名保留。
        """
        del session_id
        fs = cls(session_id=TIMELINE_SESSION_ID)
        for event in iter_events(root):
            fs.apply(event)
        return fs

    # ------------------------------------------------------------- 构造路径

    def replace_state(self, other: "FoldedSession") -> None:
        """原地替换全部折叠状态（recover 水合/重建时保持共享引用不变）。"""
        self.session_id = other.session_id
        self.messages = other.messages
        self.tool_pairs = other.tool_pairs
        self.summary = other.summary
        self._seen = other._seen

    # ------------------------------------------------------------- 折叠入口

    def apply(self, event: Event) -> None:
        """运行时增量折叠（kernel 每轮调用）。幂等：event_id 去重（折叠规则 4）。

        _seen 只记**产生折叠条目的本会话事件**（message/context_compressed）的
        event_id：去重身份集须与序列化面可互推（to_dict 的 seen 键全量
        携带——压缩丢弃条目的源事件身份只存于此，跨快照存活的唯一通道）。
        tool_call/tool_result 的折叠幂等由配对键承担（call_id 台账判重 + result
        已补全判定，规则 2），不入身份集——快照水合的流级工具回填（合成事件，
        replay._tool_log_from）因此不污染身份集，快照路径与全量路径的 _seen
        逐元素全等。"""
        if event.event_id in self._seen:
            return
        if is_unknown_event(event):
            return # 前向容忍：未来类型在折叠层同样不断裂
        if event.type == "message":
            # 单时间线：所有 message 都折入同一段上下文（session_id 只是来源标记）
            self._seen.add(event.event_id)
            self.messages.append(
                FoldedMessage(
                    kind="message",
                    content=str(event.payload.get("content", "")),
                    ts=event.ts,
                    role=str(event.payload.get("role", "")),
                    event_id=event.event_id, # 源事件身份入条目（序列化面）
                    incomplete=bool(event.payload.get("incomplete")),
                )
            )
            # 消息落账 = 轮边界——历史轮的截屏往返
            # 折叠为存档占位（当轮进行中的往返在影子会话，不受影响）
            self._fold_screen_capture_exchanges()
            # 同一轮边界，历史轮的回忆与知识库往返折叠为索引摘要 / 定位行
            self._fold_recall_exchanges()
        elif event.type == "tool_call":
            call_id = event.payload.get("call_id")
            if not isinstance(call_id, str) or call_id in self.tool_pairs:
                return  # 配对键幂等：同 call_id 重复 call（崩溃重写残留）不重放半条
            self.tool_pairs[call_id] = ToolExchange(call=dict(event.payload), result=None)
            is_control = event.payload.get("tool_name") in {"dispatch_task", "resolve_delivery"}
            if not is_control and not event.payload.get("task_ref"):
                entry = self._tool_entry(call_id, event.ts)
                entry.event_id = event.event_id # 源事件身份（序列化面）
                self.messages.append(entry)
        elif event.type == "tool_result":
            call_id = event.payload.get("call_id")
            if not isinstance(call_id, str):
                return
            exchange = self.tool_pairs.get(call_id)
            if exchange is not None and exchange.result is None:  # 规则 2：按 call_id 补全
                exchange.result = dict(event.payload)
                self._refresh_tool_entry(call_id)
                if (exchange.call.get("tool_name") == "dispatch_task"
                        and event.payload.get("ok")):
                    try:
                        accepted = json.loads(event.payload.get("result") or "{}")
                    except ValueError:
                        accepted = {}
                    task_id = accepted.get("task_id")
                    if isinstance(task_id, str) and task_id:
                        self._upsert_task_entry(
                            task_id,
                            f"[接力任务 {task_id}：已受理；任务卡与执行过程外置]",
                            event.ts, event.event_id,
                        )
            # 孤儿 result（无 call）：不建条目，scan_call_pairing 流级点名
        elif event.type == "background_task":
            task_id = str(event.payload.get("task_id") or "")
            if task_id:
                state = str(event.payload.get("state") or "unknown")
                delivery = str(event.payload.get("delivery_state") or "pending")
                status = {
                    "delivered": "已交付", "suppressed": "已忽略",
                }.get(delivery, state)
                reference = str(event.payload.get("result_ref") or task_id)
                self._upsert_task_entry(
                    task_id,
                    f"[接力任务 {task_id}：{status}；结果索引 {reference}]",
                    event.ts, event.event_id,
                )
        elif event.type == "context_compressed":
            self._seen.add(event.event_id)
            self._apply_compression(
                kept_until=str(event.payload.get("kept_until", "")),
                summary_ref=str(event.payload.get("summary_ref", "")),
                ts=event.ts,
                event_id=event.event_id, # 源事件身份入摘要条目
            )
        # 其余已知类型（command/delivery/reminder/soul_rewritten/
        # interactive_action）不进折叠态——历史窗口的素材只有对话与工具往返

    # ------------------------------------------------------------- 预算制

    def history_budget(self, budget_tokens: int, *,
                       pin_event_id: str | None = None) -> list[FoldedMessage]:
        """预算制历史窗口（折叠规则 6）：

        - 摘要永远位于 history 最前，**不占预算**（无条件保留——截断
          安全三保障：摘要被挤出 = 兜底失效，契约"永远位于最前"）；
        - 其余条目从最新往回装：等额算装得下（used + cost <= budget）；
        - 首个装不下的条目即**停**（stop，不 skip）——窗口恒为连续后缀，
          不产生历史空洞（skip 会造出"中间缺一块"的假历史）；
        - tool 对是单条目（kind="tool"），切点天然不落对的中间；
        - token 粗估 = content 字符数 // 2（中文近似口径）。

        pin_event_id（keyword-only）：工具轮回传轮钉住「正在
        回答的用户消息」。首轮它由 ctx.current 渲染、不占历史预算；回传轮它已折进影子
        会话成为普通条目，连续几次大体量的回忆 / 知识库结果会把它挤出窗口，模型就不知道自己在
        回答什么。缺省 None，或在非摘要条目里找不到该事件（如交付轮的合成触发事件不入
        影子）= 与不传逐字一致。找到时：
        - 钉住条目必留，**不占预算**（与首轮 ctx.current 同口径）；
        - 先装它之后的本轮往返（新→旧）：整条装得下就整条；装不下但是未折叠的回忆往返
          （conversation_search / conversation_read）或知识库往返（knowledge_search /
          knowledge_read），装它的折叠副本（索引摘要 / 定位行 + 再读提示，与轮收尾折叠
          同一个折叠函数）；副本也装不下即停。副本只存在于返回值里，影子条目、其
          tool_result 与 tool_pairs 都不改写；
        - 再用剩余预算按上面的 stop 语义装它之前的历史；
        - 返回 = 摘要 + 较早历史 + 钉住条目 + 本轮往返窗口（时间序）。
        """
        head = [m for m in self.messages if m.kind == "summary"]  # 至多一条
        rest = [m for m in self.messages if m.kind != "summary"]
        pinned: list[FoldedMessage] = []
        tail: list[FoldedMessage] = []
        used = 0
        pin_at = None
        if pin_event_id is not None:  # 从新往旧找：本轮条目在尾部
            pin_at = next((index for index in range(len(rest) - 1, -1, -1)
                           if rest[index].event_id == pin_event_id), None)
        if pin_at is not None:
            pinned = [rest[pin_at]]
            tail, used = self._pack_pinned_tail(rest[pin_at + 1:], budget_tokens)
            rest = rest[:pin_at]
        window: list[FoldedMessage] = []
        for msg in reversed(rest):
            cost = len(msg.content) // 2
            if used + cost > budget_tokens:
                break  # stop 语义：宁可少带，不留空洞
            window.append(msg)
            used += cost
        window.reverse()  # 往回装，输出保持时间序
        return head + window + pinned + tail

    @staticmethod
    def _pack_pinned_tail(entries: list[FoldedMessage],
                          budget_tokens: int) -> tuple[list[FoldedMessage], int]:
        """钉住条目之后的本轮往返装箱（新→旧）→ (时间序窗口, 已用预算)。

        装法见 history_budget 的 pin_event_id 说明：整条 → 回忆 / 知识库往返的折叠副本 → 停。
        折叠副本用 dataclasses.replace 另建，不触碰传入条目。"""
        window: list[FoldedMessage] = []
        used = 0
        for msg in reversed(entries):
            cost = len(msg.content) // 2
            if used + cost > budget_tokens:
                view = _folded_exchange_view(msg)
                if view is None:
                    break  # 不可折叠：stop 语义，窗口保持连续后缀
                msg = replace(msg, tool_result=view[0], content=view[1])
                cost = len(msg.content) // 2
                if used + cost > budget_tokens:
                    break
            window.append(msg)
            used += cost
        window.reverse()
        return window, used

    # ------------------------------------------------------------- 内部

    def _upsert_task_entry(self, task_id: str, content: str, ts: str, event_id: str) -> None:
        """任务历史只保留一行索引；正文始终从任务存储按需读取。"""
        for message in self.messages:
            if message.kind == "task" and message.call_id == task_id:
                message.content = content
                message.ts = ts
                message.event_id = event_id
                return
        self.messages.append(FoldedMessage(
            kind="task", content=content, ts=ts, call_id=task_id, event_id=event_id,
        ))

    def _tool_entry(self, call_id: str, ts: str) -> FoldedMessage:
        """本会话 tool_call 的历史条目（result 到达后经 _refresh_tool_entry 就地更新）。"""
        exchange = self.tool_pairs[call_id]
        return FoldedMessage(
            kind="tool",
            content=_render_tool_content(exchange.call, exchange.result),
            ts=ts,
            call_id=call_id,
            tool_call=dict(exchange.call), # 结构化 payload（协议序列渲染面）
            tool_result=None,
        )

    def _refresh_tool_entry(self, call_id: str) -> None:
        """result 补全后刷新对应历史条目的渲染文本与 payload（仅本会话的条目存在）。"""
        exchange = self.tool_pairs[call_id]
        for msg in self.messages:
            if msg.kind == "tool" and msg.call_id == call_id:
                msg.content = _render_tool_content(exchange.call, exchange.result)
                msg.tool_result = dict(exchange.result) if exchange.result is not None else None
                return

    def _fold_screen_capture_exchanges(self) -> None:
        """截屏往返的轮收尾折叠：
        本会话已落账轮次的 look_at_screen 往返把 tool_result 视图折叠为存档
        占位（原图 data URL 与转写全文不随历史重放），渲染文本同步刷新。

        时机 = 消息事件 apply（kernel 轮收尾 user→tool→reply 的 reply 落账点
        触发；当轮工具往返尚未折叠时影子会话仍带全文回传模型）。幂等：
        folded_screen 旗标；重放/快照确定性——折叠只依赖 apply 序，to_dict
        序列化折叠后的 payload，快照水合 ≡ 全量重放（快照等价面不变）。
        磁盘 tool_result 事件逐字不受影响（视图层折叠）。"""
        folded = False
        for msg in self.messages:
            if msg.kind != "tool" or not isinstance(msg.tool_result, dict):
                continue
            result = msg.tool_result
            if result.get(_SCREEN_FOLD_FLAG) or not _is_screen_capture_result(result):
                continue
            collapsed = dict(result)
            collapsed[_SCREEN_FOLD_FLAG] = True
            collapsed["result"] = _screen_capture_fold_text(result)
            msg.tool_result = collapsed
            if isinstance(msg.tool_call, dict):
                msg.content = _render_tool_content(msg.tool_call, collapsed)
            folded = True
        if folded:
            logger.debug("折叠：历史轮截屏工具往返已折叠为存档占位（原图仅存 T0 资产层）")

    def _fold_recall_exchanges(self) -> None:
        """回忆与知识库往返的轮收尾折叠（机制同截屏折叠）：
        本会话已落账轮次里 conversation_search / conversation_read
        的 tool_result 视图折叠为索引摘要 + 再读提示，knowledge_search / knowledge_read
        的折叠为命中头行 / 续读头行与段落标记 + 再读提示（原文与正文不随历史重放，避免
        一次检索长期占用历史预算），渲染文本同步刷新。

        时机 = 消息事件 apply（kernel 轮收尾 user→tool→reply 的 reply 落账点触发；
        当轮进行中的往返在影子会话，仍带全文回传模型——当轮不折叠条目；历史窗口放不下
        时由 history_budget 在返回值里临时换成折叠副本，条目本身不改写）。幂等：
        folded_recall / folded_knowledge 旗标；重放/快照确定性——折叠只依赖 apply 序，
        to_dict 序列化折叠后的 payload，快照水合 ≡ 全量重放（快照里尚未折叠的知识库
        往返在下一个轮边界同样折叠）。tool_pairs 台账与磁盘 tool_result 事件逐字不受影响
        （视图层折叠，判别面同截屏折叠）。"""
        folded = False
        for msg in self.messages:
            view = _folded_exchange_view(msg)
            if view is None:
                continue
            msg.tool_result, msg.content = view
            folded = True
        if folded:
            logger.debug("折叠：历史轮回忆与知识库往返已折叠（原文可按 event_id 或 位置 再读）")

    def _apply_compression(self, kept_until: str, summary_ref: str, ts: str,
                           event_id: str | None = None) -> None:
        """折叠规则 3：摘要替换旧史。

        - 旧摘要条目**无条件**被新摘要替换（契约 summary="最近一次"——即便
          新 kept_until 早于旧摘要 ts，最近一次语义优先）；
        - 丢弃 ts < kept_until 的原始条目（消息与 tool 条目同等对待——历史
          窗口的统一时间边界）；tool_pairs 不清（配对台账独立于历史窗口）；
        - 摘要条目 ts = 压缩事件 ts（下一次压缩据此可再次替换它）。
        """
        self.messages = [m for m in self.messages if m.kind != "summary"]
        self.messages = [m for m in self.messages if not _ts_before(m.ts, kept_until)]
        self.messages.insert(0, FoldedMessage(kind="summary", content=summary_ref, ts=ts,
                                              event_id=event_id))
        self.summary = summary_ref

    # ------------------------------------------------- 序列化契约

    def to_dict(self) -> dict:
        """纯语义面全量序列化（冻结面：messages/tool_pairs/summary/
        session_id + seen 去重身份集）——快照物化的唯一出口（夜间写者）。

        seen = _seen 的排序快照：「全量序列化」的本义是行为相关状态一个不漏——
        压缩丢弃条目的源事件身份在 messages 面已不存在，只存于 _seen；缺它则
        水合实例对位点前事件再 apply 不幂等（重入队轮重复折叠，水合
        幂等面失守）。不含任何运行期易变字段——等价折叠态的 to_dict 全等。
        """
        return {
            "session_id": self.session_id,
            "summary": self.summary,
            "seen": sorted(self._seen),
            "messages": [
                {
                    "kind": m.kind,
                    "content": m.content,
                    "ts": m.ts,
                    "role": m.role,
                    "call_id": m.call_id,
                    "tool_call": m.tool_call,
                    "tool_result": m.tool_result,
                    "event_id": m.event_id,
                    "incomplete": m.incomplete,
                }
                for m in self.messages
            ],
            "tool_pairs": {
                call_id: {
                    "call": dict(exchange.call),
                    "result": dict(exchange.result) if exchange.result is not None else None,
                }
                for call_id, exchange in self.tool_pairs.items()
                if not exchange.call.get("task_ref")
                and exchange.call.get("tool_name") not in {"dispatch_task", "resolve_delivery"}
            },
        }

    @classmethod
    def from_dict(cls, data: dict) -> "FoldedSession":
        """序列化还原（冻结面）。结构非法抛 ValueError——校验与
        storage.read_snapshot 共用同源 validate_folded_entry（边向，见模块
        docstring）；校验通过后构造不再失败。

        _seen = seen 键全量还原（含压缩丢弃条目的源事件身份——跨快照幂等的
        承重面）∪ messages 条目 event_id（seen 是可选键，缺席时身份集
        至少覆盖在册条目；只取 kind ∈ {message, summary}——与 apply 的身份集
        语义对齐，tool 条目携带的 call 事件 id 不入集）。水合实例对重投递/
        重入队事件的幂等行为与全量重放实例无别（位点后增量段由 apply
        正常累积）。
        """
        validate_folded_entry(data)
        session = cls(session_id=data["session_id"])
        session.summary = data["summary"]
        session.messages = [
            FoldedMessage(
                kind=item["kind"],
                content=item["content"],
                ts=item["ts"],
                role=item.get("role"),
                call_id=item.get("call_id"),
                tool_call=item.get("tool_call"),
                tool_result=item.get("tool_result"),
                event_id=item["event_id"],
                incomplete=bool(item.get("incomplete", False)),
            )
            for item in data["messages"]
        ]
        session.tool_pairs = {
            call_id: ToolExchange(
                call=dict(pair["call"]),
                result=dict(pair["result"]) if pair.get("result") is not None else None,
            )
            for call_id, pair in data["tool_pairs"].items()
        }
        session._seen = {
            m.event_id
            for m in session.messages
            if m.event_id and m.kind in ("message", "summary")
        } | set(data.get("seen") or [])
        return session
