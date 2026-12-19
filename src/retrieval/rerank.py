"""retrieval/rerank.py ——检索重排缝（标准 Rerank 协议；不做聊天模型打分）。

我是：retrieve 精排缝（reranker=）的协议实现——RRF 融合序的前 N 个候选正文连同
查询交给专用重排模型（`llm/rerank.RerankClient`：`POST {base}/rerank` 或
`{base}/v1/rerank`），按上游回的相关性分数降序重排；上游未返回的候选按融合序垫后。
我不是：召回或过滤——失效过滤仍在精排之后由 retrieve 统一执行；也不是聊天模型
打分（旧 LLM 精排已移除：聊天模型永远不是重排模型，也不存在回退到
task_runner/chat 的路径）。

为什么要精排（rationale）：向量与 BM25 都按「主题相近」排序，分不出「喜欢猫」和
「讨厌猫」这类语义对立；交叉编码重排模型直接对 query-文档对打分，判别力更强且
不需要把候选正文交给生成模型。

状态面（管理面透出，不只落日志）：`status()` 恒返回
`{state, model, protocol, reason, last_error, retry_at}`，state ∈
enabled / cooldown / failed_last / unconfigured / off。off = 用户关闭
（`retrieval.rerank: false` 或逐库/设置页开关，另有 RerankGate 兜住）；未绑定
模型、协议未配置、绑定模型类别不符 = unconfigured + reason（明确说明原因，
不回退别的模型）。

失败纪律：调用异常/超时 → 抛出（retrieve 记 rerank: error + 日志，融合序直出），
last_outcome 记 "error"，last_error 记 `{code, message, at}`；随后进入
RERANK_ERROR_COOLDOWN 短冷却（缺省 60s，retry_at 对外可见）——一次配置错误不会
把重排锁死到次日零点。冷却到点自动重试一次（成功即恢复）。

超时：同步检索面（ContextBuilder.build）可能运行在事件循环里——上游调用在一次性
工作线程中执行并以 `join(timeout)` 做墙钟护栏，检索绝不因精排卡死。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

from loguru import logger

from src.llm import health as _health

# 出厂默认（memory.yaml retrieval.rerank_* 可调；代码内同值）
DEFAULT_CANDIDATES = 10   # 送重排的候选上限（融合序截断）
DEFAULT_OVERSAMPLE = 3    # 重排在位时每腿召回 k × oversample（业界常用 3× 粗排比例）
DEFAULT_TIMEOUT = 8.0     # 重排墙钟护栏（秒；同步对话路径，运维可调高）
# 失败后的短冷却：到点自动重试一次（不用 health 的「永久错误等到次日零点」口径）
DEFAULT_ERROR_COOLDOWN = 60.0


class RerankCooldownError(RuntimeError):
    """上次失败后的冷却期内主动短路（零上游请求；retry_at 对外可见）。"""

    code = "cooldown"

    def __init__(self, message: str, *, retry_at: str | None = None) -> None:
        super().__init__(message)
        self.retry_at = retry_at


def _run_bounded(call, timeout: float):
    """在一次性工作线程里跑同步调用并以 join 做墙钟护栏（超时 = TimeoutError）。

    线程是 daemon：超时后上游调用自然收敛，不得阻塞进程退出；检索面立即降级。
    """
    box: dict = {}

    def _target() -> None:
        try:
            box["value"] = call()
        except BaseException as exc:  # noqa: BLE001 — 原样带回调用线程
            box["error"] = exc

    worker = threading.Thread(target=_target, name="retrieval-rerank", daemon=True)
    worker.start()
    worker.join(timeout + 1.0)  # 调用自带 timeout；+1s 余量只防线程调度抖动
    if worker.is_alive():
        raise TimeoutError(f"重排超时（>{timeout}s）")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _error_code(exc: BaseException) -> str:
    """异常 → 管理面错误码（渠道错误码优先；回包解析错误取 code；超时单列）。"""
    if isinstance(exc, TimeoutError):
        return "rerank_timeout"
    for attr in ("error_code", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, str) and value:
            return value
    return "rerank_failed"


class Reranker:
    """重排器（retrieve 精排缝的可调用对象：reranker(query, candidates) → 重排候选）。

    client 可热换入换出（provider 热载：属性赋值即原子）；None = 未配置（reason
    指名原因）。candidates / oversample 由 retrieve 读取（截断上限与召回倍数）。
    """

    def __init__(self, client=None, *, candidates: int = DEFAULT_CANDIDATES,
                 oversample: int = DEFAULT_OVERSAMPLE, timeout: float = DEFAULT_TIMEOUT,
                 reason: str | None = None, bound_model: str | None = None,
                 error_cooldown: float = DEFAULT_ERROR_COOLDOWN) -> None:
        self.client = client
        self.candidates = int(candidates)
        self.oversample = int(oversample)
        self.timeout = float(timeout)
        self.reason = str(reason or "") or None
        # 未配置时仍展示「用户绑了哪个模型」（状态面用；不回退、不臆造可用性）
        self.bound_model = str(bound_model or "") or None
        self.error_cooldown = float(error_cooldown)
        self.last_outcome: str | None = None  # None 未调用 / "ok" / "error"
        self.last_error: dict | None = None
        self._retry_at: float | None = None  # monotonic 截止（错误短冷却）
        self._retry_wall: float | None = None  # 同一截止的墙钟秒（对外展示 retry_at）

    # ---------------------------------------------------------------- 状态面

    @property
    def available(self) -> bool:
        return self.client is not None

    @property
    def model(self) -> str | None:
        if self.client is not None:
            value = getattr(self.client, "model", None)
            return str(value) if value else None
        return self.bound_model

    @property
    def protocol(self) -> str | None:
        return None if self.client is None else getattr(self.client, "protocol", None)

    @property
    def cooldown_seconds(self) -> float:
        """剩余冷却秒数（0 = 不在冷却）。"""
        if self._retry_at is None:
            return 0.0
        return max(0.0, round(self._retry_at - time.monotonic(), 1))

    def state(self) -> str:
        if self.client is None:
            # 用户关掉的是「off」，缺模型/协议是「unconfigured」（两者都不重排）
            return "off" if self.reason == "disabled" else "unconfigured"
        if self.cooldown_seconds > 0:
            return "cooldown"
        if self.last_outcome == "error":
            return "failed_last"
        return "enabled"

    def status(self) -> dict:
        """管理面状态（/config/rerank、/config/capabilities 的数据源）。"""
        retry_at = None
        if self.cooldown_seconds > 0 and self._retry_wall is not None:
            retry_at = datetime.fromtimestamp(self._retry_wall, timezone.utc).replace(
                microsecond=0).isoformat()
        return {
            "state": self.state(),
            "model": self.model,
            "protocol": self.protocol,
            "reason": self.reason if self.client is None else None,
            "last_error": dict(self.last_error) if self.last_error else None,
            "cooldown_seconds": self.cooldown_seconds,
            "retry_at": retry_at,
        }

    def reset_cooldown(self) -> None:
        """清冷却（配置变更/重新绑定后由装配根调用——改对配置即可立刻恢复）。"""
        self._retry_at = None
        self._retry_wall = None
        self.last_error = None

    # ---------------------------------------------------------------- 调用面

    def __call__(self, query: str, candidates) -> list:
        client = self.client
        if client is None:
            raise RuntimeError(self.reason or "重排未配置（未绑定重排模型或协议未配置）")
        items = list(candidates)
        if not items:
            return items
        if self.cooldown_seconds > 0:
            raise RerankCooldownError(
                f"重排冷却中（{self.cooldown_seconds}s 后重试）",
                retry_at=self.status()["retry_at"])
        documents = [str(getattr(getattr(item, "chunk", None), "content", "") or " ").strip()
                     or " " for item in items]
        try:
            # 冷却闸的可见性/恢复节奏由本模块的短冷却负责（error_cooldown）；
            # health 侧照常记录失败（模型健康面展示），这里绕开它的长冷却短路。
            with _health.retry_session():
                pairs = _run_bounded(
                    lambda: client.rerank(query, documents, top_n=len(documents)),
                    self.timeout)
            order = [int(index) for index, _score in pairs]
        except Exception as exc:
            self.last_outcome = "error"
            self.last_error = {
                "code": _error_code(exc),
                "message": str(exc)[:200],
                "at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            }
            self._retry_at = time.monotonic() + self.error_cooldown
            self._retry_wall = time.time() + self.error_cooldown
            raise
        self.last_outcome = "ok"
        self.last_error = None
        self._retry_at = None
        self._retry_wall = None
        chosen = set(order)
        ranked = [items[index] for index in order if 0 <= index < len(items)]
        ranked.extend(item for index, item in enumerate(items) if index not in chosen)
        logger.debug("重排完成：{} 条候选，上游返回 {} 条分数", len(items), len(order))
        return ranked
