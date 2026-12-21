"""kernel/guardrails.py ——轮内护栏的确认流模板：propose → 确认 → 配对落账。

我是：高危动作的确认通道——登记提案、配对确认、执行落账。我不是：检测器
（guard 鸭子面归 kernel 持有，本模块不做内容检测）、不是审批者（审批权属于
用户——超时/拒绝 = 放弃不执行，绝不默认放行；"检测与审批分离"）。

确认流模板（propose(场景, 提案) → 用户确认 → 配对落账）：
- propose(scene, proposal) -> proposal_id：登记提案（状态 pending + 超时窗口）。
  场景"开通" = 注册表中有执行器；未开通场景返回「场景未开通」字面（零副作用
  ——无提案登记、无执行器调用）；
- 确认送达双缝（复用 interactive_action 既有机制，不发明新机制）：
  ① 方法缝 confirm(proposal_id, accepted)——终端 y/n 归一化到确认输入
    （"y"/"n" 字符串与 bool 双形态容忍；不可识别字符串按拒绝处理——高危
    动作的失败方向）；
  ② 事件缝 handle_event(interactive_action 事件)——按钮 value 携带
    proposal_id（确认）或 "reject:{proposal_id}"（拒绝），kernel._dispatch
    在 interactive_action 分派前探缝；结构化变体 resolve_event 额外回
    `confirmation{proposal_id,status,transition}`（适配层据此给用户终态回执，
    含 unknown=提案不存在/服务已重启）；
- 配对语义：确认按 proposal_id 配对——不匹配的 id 无效、重复确认幂等无效
  （status 已离 pending 即拒绝再执行）、超时（窗口耗尽）= 放弃不执行；
  显式提交但配对不上的 id 视为已消费（不再折进对话环），由适配层回 unknown；
- 配对确认 → 执行落账：场景注册表查执行器（同步/异步皆容忍），执行结果即
  落账面（如 promote_to_permanent = KB scope 迁移 permanent 的持久效果）。
  本模块零 T0 事件写入（规格无新事件类型，注册表零新增行——reports -9）；
  执行的持久效果由执行器（业务端）落账。
- 观察缝（展示面，不参与裁决）：set_observer(observer) 登记一个回调，提案登记
  与终态（executed/rejected/expired/failed）时各回调一次——适配器据此把确认
  请求推给客户端。回调同步/异步皆容忍、异常吞掉记日志：确认流是事实面，观察
  回调只是展示面，任何观察失败都不改变提案状态与执行结果。窗口耗尽时由后台
  计时器主动标 expired 并回调（没有观察者则不起计时器——惰性超时判定照旧）。

三场景注册表（SCENES， 接口契约）：场景名只注册
不自动开通——本实现仅接通 promote_to_permanent（知识转长期，复用
冻结 promote 语义；web POST /knowledge/files/{doc_id}/promote 路径改经本流）；config_change /
dangerous_op 注册占位（无执行器 → propose 返回「场景未开通」，防模板被未验证
设计撑歪；intention 高危操作经占位面接入）。

双护栏职责矩阵（面）：
  入口 = adapters：验签（入站验证/格式）、信任打标事实源、负空间日志；
  轮内 = kernel：注入检测（guard 只检测不审批）、高危动作确认流（本模块）。

依赖面：零 src.* import（执行器闭包鸭子面注入——kb.promote 由装配根接线，
本模块不 import knowledge 单元）；标准库 time/uuid/asyncio/inspect。
模块顶层面全部不可变常量（口径）；确认状态在实例 dict（作用域内状态，
随实例消亡——进程重启未决提案自然过期，失败方向安全）。
"""

from __future__ import annotations

import asyncio
import inspect
import time
import uuid

from loguru import logger

# 确认场景注册表（接口契约 SCENES 字面；宪法 4 三场景合一）
SCENES = frozenset({
    "promote_to_permanent",
    "config_change",
    "dangerous_op",
})

# 主场景（本实现唯一开通面；executor=/kb= 构造形态的执行器绑定目标）
_PRIMARY_SCENE = "promote_to_permanent"

# 确认超时窗口缺省（错误与边界：5 分钟；配置面 = 构造 timeout 形参）
DEFAULT_CONFIRM_TIMEOUT_SECONDS = 300.0

# 未开通场景的返回文案（字面「场景未开通」；占位语义零副作用）
_SCENE_NOT_OPENED_TEXT = "场景未开通：{scene}（确认流模板占位，执行器未注册）"

# 事件缝拒绝值前缀（interactive_action 按钮 value = "reject:{proposal_id}"）
_REJECT_PREFIX = "reject:"

# 提案状态机（pending → executed / rejected / expired / failed；离 pending 即终态）
_STATUS_PENDING = "pending"
_STATUS_EXECUTED = "executed"
_STATUS_REJECTED = "rejected"
_STATUS_EXPIRED = "expired"
_STATUS_FAILED = "failed"


def _new_proposal_id() -> str:
    """提案身份（前缀防呆精神：prop_ + 随机 hex）。"""
    return f"prop_{uuid.uuid4().hex}"


def _normalize_verdict(value) -> bool:
    """确认输入归一（终端 y/n 归一化面；bool 与字符串双形态容忍）。

    字符串：y/yes/确认/同意/是/true/1 → True；n/no/拒绝/否/false/0 → False；
    不可识别字符串 = False（拒绝方向——高危动作不猜语义，宁可放弃不误执行）。
    """
    if isinstance(value, bool):
        return value
    token = str(value or "").strip().lower()
    if token in ("y", "yes", "true", "1", "确认", "同意", "接受", "是"):
        return True
    return False  # "n"/"no"/"0"/"拒绝"/"否" 与一切不可识别输入：拒绝方向


def parse_confirmation_value(value) -> tuple[str, bool] | None:
    """interactive_action 按钮 value → (proposal_id, accepted)；非确认形态 None。

    形态面（按钮载荷键未冻结，宽容解析）：str = proposal_id（确认）或
    "reject:{proposal_id}"（拒绝）；dict = {"proposal_id"/"value": …,
    "accepted"/"decision": bool} 结构化载荷。解析不出确认语义 = None（调用方
    按普通交互处理，不进确认流）。
    """
    if isinstance(value, dict):
        pid = value.get("proposal_id") or value.get("proposal") or value.get("value")
        if not isinstance(pid, str) or not pid.strip():
            return None
        accepted = value.get("accepted")
        if not isinstance(accepted, bool):
            decision = value.get("decision")
            accepted = decision if isinstance(decision, bool) else True
        pid, flag = pid.strip(), accepted
        if pid.startswith(_REJECT_PREFIX):
            return pid[len(_REJECT_PREFIX):].strip(), False
        return pid, bool(flag)
    if isinstance(value, str):
        token = value.strip()
        if not token:
            return None
        if token.startswith(_REJECT_PREFIX):
            return token[len(_REJECT_PREFIX):].strip(), False
        return token, True
    return None


class ConfirmFlow:
    """高危动作确认流模板（接口契约；kernel 侧装配缝注入）。

    构造形态（鸭子面容忍装配/测试两路）：
    - kb=：知识面注入——自动接通 promote_to_permanent 缺省执行器（闭包调
      kb.promote(session_id)， 冻结 promote 语义；零 import knowledge，
      ）；
    - executor=：单执行器（绑定主场景；多场景开通用 register_executor）；
    - executors=：场景 → 执行器映射（显式批量注册）；
    - timeout=：确认超时窗口秒数（缺省 5 分钟；超时 = 放弃不执行）；
    - observer=：展示面观察回调（提案登记与终态各回调一次；None = 零回调
      零计时器，行为与既有实现等价）。

    确认状态在实例内存（self.proposals，字典公开只读语义——报告 -7 超时
    缝的状态面）；进程重启未决提案自然失效（放弃方向安全）。asyncio 无关
    （纯 dict + time.time 墙钟判定）——propose/confirm 可跨事件循环调用。
    """

    def __init__(self, kb=None, executor=None, executors=None,
                 timeout: float = DEFAULT_CONFIRM_TIMEOUT_SECONDS,
                 observer=None) -> None:
        self._executors: dict[str, object] = {}
        if isinstance(executors, dict):
            self._executors.update(executors)
        if executor is not None and _PRIMARY_SCENE not in self._executors:
            self._executors[_PRIMARY_SCENE] = executor
        if kb is not None:
            self._executors.setdefault(_PRIMARY_SCENE, self._make_promote_executor(kb))
        try:
            self._timeout = max(0.0, float(timeout))
        except (TypeError, ValueError):
            self._timeout = DEFAULT_CONFIRM_TIMEOUT_SECONDS
        self.proposals: dict[str, dict] = {}  # proposal_id → {scene, proposal, deadline, status}
        # 展示面观察缝（可选；None = 零回调零计时器，语义与既有实现逐字节等价）
        self._observer = observer
        self._timers: dict[str, asyncio.Task] = {}

    @staticmethod
    def _make_promote_executor(kb):
        """promote_to_permanent 缺省执行器（kb.promote 鸭子闭包）：提案携带
        session_id → 临时知识全量迁移长期库。"""
        def _promote(proposal):
            prop = proposal if isinstance(proposal, dict) else {}
            sid = str(prop.get("session_id") or "")
            return kb.promote(sid)
        return _promote

    # ------------------------------------------------------------- 提议面

    async def propose(self, scene: str, proposal: dict) -> str:
        """登记高危动作提案 → proposal_id（接口契约）。

        已开通场景（注册表有执行器）返回新 proposal_id（唯一，配对面）；
        注册占位场景返回「场景未开通」字面（零副作用——无登记无调用）；
        注册表外未知场景 = 编程错误（ValueError，尽早暴露）。"""
        scene_name = str(scene or "").strip()
        if scene_name not in SCENES:
            raise ValueError(
                f"未知确认场景：{scene_name!r}（注册表：{sorted(SCENES)}）"
            )
        if scene_name not in self._executors:
            logger.warning("确认场景 {} 未开通（执行器未注册），提案零副作用拒绝", scene_name)
            return _SCENE_NOT_OPENED_TEXT.format(scene=scene_name)
        proposal_id = _new_proposal_id()
        self.proposals[proposal_id] = {
            "scene": scene_name,
            "proposal": dict(proposal or {}),
            "deadline": time.time() + self._timeout,
            "status": _STATUS_PENDING,
        }
        logger.bind(session_id=_proposal_sid(proposal)).info(
            "确认流提案已登记：scene={} proposal_id={}（确认窗口 {:.0f}s）",
            scene_name, proposal_id, self._timeout,
        )
        await self._notify_proposed(proposal_id)
        self._schedule_expiry(proposal_id)
        return proposal_id

    # ------------------------------------------------------------- 确认面

    async def confirm(self, proposal_id: str, accepted) -> bool:
        """确认送达（方法缝；事件缝 handle_event 归一到此）：按 proposal_id
        配对登记提案 → 执行落账。

        配对语义：未知 id 无效（False，零执行）；重复确认
        幂等无效（status 已离 pending）；超时窗口耗尽 = 放弃不执行（高危动作
        的失败方向，不默认放行）；拒绝 = 放弃零落账。仅配对确认执行执行器
        （同步/异步皆容忍），执行失败 status=failed 后原样上抛（人要看见）。"""
        pid = str(proposal_id or "").strip()
        accepted_bool = _normalize_verdict(accepted)
        record = self.proposals.get(pid)
        if record is None:
            logger.warning("确认流：未知 proposal_id，确认无效（零执行）：{!r}", pid)
            return False
        if record.get("status") != _STATUS_PENDING:
            logger.warning(
                "确认流：提案 {} 状态 {!r}（非 pending），重复/过期确认幂等无效",
                pid, record.get("status"),
            )
            return False
        if time.time() > float(record.get("deadline") or 0.0):
            record["status"] = _STATUS_EXPIRED
            self._cancel_timer(pid)
            logger.warning(
                "确认流：提案 {} 确认窗口耗尽（{:.0f}s），放弃不执行（高危动作失败方向）",
                pid, self._timeout,
            )
            await self._notify_resolved(pid)
            return False
        if not accepted_bool:
            record["status"] = _STATUS_REJECTED
            self._cancel_timer(pid)
            logger.bind(session_id=_proposal_sid(record.get("proposal"))).info(
                "确认流：提案 {} 被拒绝，放弃不执行（零执行零落账）", pid
            )
            await self._notify_resolved(pid)
            return False
        scene_name = str(record.get("scene") or "")
        executor = self._executors.get(scene_name)
        if executor is None:  # 注册表被运行期拆空的理论面：按未开通处理
            record["status"] = _STATUS_EXPIRED
            self._cancel_timer(pid)
            logger.warning("确认流：提案 {} 场景 {} 执行器缺席（放弃不执行）", pid, scene_name)
            await self._notify_resolved(pid)
            return False
        record["status"] = "executing"
        try:
            result = executor(record.get("proposal"))
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            record["status"] = _STATUS_FAILED
            self._cancel_timer(pid)
            logger.bind(session_id=_proposal_sid(record.get("proposal"))).error(
                "确认流：提案 {} 执行失败（scene={}）：{!r}", pid, scene_name, exc
            )
            await self._notify_resolved(pid)
            raise
        record["status"] = _STATUS_EXECUTED
        self._cancel_timer(pid)
        logger.bind(session_id=_proposal_sid(record.get("proposal"))).info(
            "确认流：提案 {} 已确认执行落账（scene={}，结果={!r}）", pid, scene_name, result
        )
        await self._notify_resolved(pid)
        return True

    # ------------------------------------------------------------- 事件缝

    async def resolve_event(self, event) -> dict:
        """interactive_action 消费的结构化结果（事件缝；展示面反馈用）。

        返回 `{"consumed": bool, "confirmation": dict | None, "error": BaseException | None}`。
        `confirmation` 只在本事件是「确认提交」时出现：
        `{"proposal_id", "accepted", "status", "transition"}`；`status` ∈
        executed/rejected/expired/failed/unknown，`transition=True` 表示本次调用
        真实推进了状态机（观察缝已推终态帧），False = 无跃迁（重复确认/
        未知提案——调用方若要回执须自行补发）。

        「未知提案」判定只认显式 payload（dict 携 proposal_id）：显式提交但
        id 配对不上 = consumed=True + status=unknown（不再折进对话环，避免把
        失效确认误当用户发言）；普通字符串按钮/非确认形态仍返回 consumed=False。
        执行失败不抛出（status=failed 已回填），异常对象放在 `error` 键。"""
        payload = getattr(event, "payload", None)
        if not isinstance(payload, dict):
            return {"consumed": False, "confirmation": None, "error": None}
        nested = payload.get("payload")
        button = nested if isinstance(nested, dict) else payload
        value = button.get("value")
        parsed = parse_confirmation_value(value)
        explicit = isinstance(value, dict) and (
            "proposal_id" in value or "proposal" in value
        )
        if parsed is None and ("proposal_id" in payload or "proposal" in payload):
            parsed = parse_confirmation_value(payload)
            explicit = True
        if parsed is None:
            return {"consumed": False, "confirmation": None, "error": None}
        pid, accepted = parsed
        record = self.proposals.get(pid)
        if record is None:
            if not explicit:
                return {"consumed": False, "confirmation": None, "error": None}
            return {
                "consumed": True,
                "confirmation": {
                    "proposal_id": pid,
                    "accepted": accepted,
                    "status": "unknown",
                    "transition": False,
                },
                "error": None,
            }
        before = str(record.get("status") or "")
        error = None
        try:
            await self.confirm(pid, accepted)
        except Exception as exc:  # noqa: BLE001 — 失败终态已回填；取消类异常照常上抛
            error = exc
        status = str(record.get("status") or "")
        return {
            "consumed": True,
            "confirmation": {
                "proposal_id": pid,
                "accepted": accepted,
                "status": status,
                "transition": status != before,
            },
            "error": error,
        }

    async def handle_event(self, event) -> bool:
        """interactive_action 消费（布尔事件缝，保持既有调用面）。

        内部走 `resolve_event`；执行失败仍原样上抛（「人要看见」语义不变）。"""
        outcome = await self.resolve_event(event)
        error = outcome.get("error")
        if error is not None:
            raise error
        return bool(outcome.get("consumed"))

    # ------------------------------------------------------------- 观察缝

    def set_observer(self, observer) -> None:
        """展示面观察回调注入（装配层接线；None = 关闭回调与超时计时器）。

        回调签名 observer(event: dict) ——同步/异步皆容忍；event 键：
        {event: "proposed"|"resolved", proposal_id, scene, session_id,
        proposal, status, timeout_s}。异常吞掉只记日志：观察失败不影响提案
        状态机与执行结果。"""
        self._observer = observer

    async def _notify(self, event: dict) -> None:
        observer = self._observer
        if observer is None:
            return
        try:
            outcome = observer(dict(event))
            if inspect.isawaitable(outcome):
                await outcome
        except Exception as exc:  # noqa: BLE001 — 展示面永不连坐确认主路
            logger.warning("确认流观察回调失败（展示面降级，状态与执行不受影响）：{!r}", exc)

    def _snapshot(self, proposal_id: str) -> dict:
        record = self.proposals.get(proposal_id) or {}
        proposal = record.get("proposal")
        return {
            "proposal_id": proposal_id,
            "scene": str(record.get("scene") or ""),
            "session_id": _proposal_sid(proposal),
            "proposal": dict(proposal) if isinstance(proposal, dict) else {},
        }

    async def _notify_proposed(self, proposal_id: str) -> None:
        event = {"event": "proposed", "timeout_s": self._timeout,
                 "status": _STATUS_PENDING, **self._snapshot(proposal_id)}
        await self._notify(event)

    async def _notify_resolved(self, proposal_id: str) -> None:
        record = self.proposals.get(proposal_id) or {}
        event = {"event": "resolved", "status": str(record.get("status") or ""),
                 **self._snapshot(proposal_id)}
        await self._notify(event)

    def _schedule_expiry(self, proposal_id: str) -> None:
        """窗口耗尽兜底：有观察者才起计时器（无观察者 = 惰性判定，既有语义）。"""
        if self._observer is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # 无事件循环（同步调用面）：惰性超时判定照旧
        task = loop.create_task(self._expire_when_due(proposal_id))
        self._timers[proposal_id] = task
        task.add_done_callback(lambda _task: self._timers.pop(proposal_id, None))

    async def _expire_when_due(self, proposal_id: str) -> None:
        record = self.proposals.get(proposal_id)
        if record is None:
            return
        delay = float(record.get("deadline") or 0.0) - time.time()
        if delay > 0:
            await asyncio.sleep(delay)
        if record.get("status") != _STATUS_PENDING:
            return
        record["status"] = _STATUS_EXPIRED
        logger.bind(session_id=_proposal_sid(record.get("proposal"))).warning(
            "确认流：提案 {} 确认窗口耗尽（{:.0f}s），放弃不执行（超时兜底）",
            proposal_id, self._timeout,
        )
        await self._notify_resolved(proposal_id)

    def _cancel_timer(self, proposal_id: str) -> None:
        task = self._timers.pop(proposal_id, None)
        if task is not None and not task.done():
            task.cancel()

    # ------------------------------------------------------------- 注册缝

    def register_executor(self, scene: str, executor) -> None:
        """场景执行器注册（装配缝）：开通场景 = 注册表中有执行器。注册表外
        场景拒绝（ValueError）——占位场景不容绕过规格接通（红线）。"""
        scene_name = str(scene or "").strip()
        if scene_name not in SCENES:
            raise ValueError(
                f"未知确认场景：{scene_name!r}（注册表：{sorted(SCENES)}）"
            )
        self._executors[scene_name] = executor
        logger.info("确认流场景 {} 已开通（执行器已注册）", scene_name)

    def executor_of(self, scene: str):
        """场景执行器查询（诊断/装配自检面；未开通 = None）。"""
        return self._executors.get(str(scene or "").strip())


def _proposal_sid(proposal) -> str | None:
    """提案的会话锚点（日志绑定面；非 dict/缺席 = None）。"""
    if isinstance(proposal, dict):
        sid = proposal.get("session_id")
        if isinstance(sid, str) and sid.strip():
            return sid
    return None
