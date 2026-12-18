"""retrieval/rerank.py ——检索 LLM 精排缝（知识库检索使用）。

我是：retrieve 精排缝（reranker=）的 LLM 实现——RRF 融合序的前 N 个候选
（candidates 截断）连同查询成批交给模型，模型回候选编号的相关性序（JSON），
按此重排；未被模型点名的候选按融合序垫后。我不是：召回或过滤——失效过滤仍在
精排之后由 retrieve 统一执行。

为什么要精排（rationale）：向量与 BM25 都按「主题相近」排序，分不出
「喜欢猫」和「讨厌猫」这类语义对立；判别力只能交给读得懂否定/态度的模型。

调用面：LLMClient 协议（chat(ctx) 流式聚合，MockLLMClient 同形）。客户端由装配根
经 make_client(config, "rerank") 构造（R2：budget + timeout 构造面必带——
budgets.roles.rerank > 回退 task_runner 解析值 > 精排出厂克制档）；本模块不传
temperature（R1）、不读模型名（R3）。检索面是同步的（ContextBuilder.build），
精排协程在一次性工作线程里以 asyncio.wait_for(timeout) 运行——墙钟护栏到点即
放弃（线程内协程同步取消），检索绝不因精排卡死。

失败纪律：客户端缺席 → available=False（retrieve 记 rerank: absent，零调用）；
调用异常/超时/回包无一个合法编号 → 抛出（retrieve 记 rerank: error + 日志，融合序
直出）；last_outcome 记最近一次结果（检索状态 rerank: failed_last 的数据源，经
/config/capabilities 的 retrieval 段对外）。

提示词模板（语义占位，模板文本）：候选以 c1..cN
短编号呈现（不外露内部 id；编号映射在本地），每条正文截断 RERANK_SNIPPET_CHARS。
"""

from __future__ import annotations

import asyncio
import json
import re
import threading

from loguru import logger

from src.events import new_event

# 出厂默认（memory.yaml retrieval.rerank_* 可调；代码内同值）
DEFAULT_CANDIDATES = 10   # 送精排的候选上限（融合序截断）
DEFAULT_OVERSAMPLE = 3    # 精排在场时每腿召回 k × oversample（业界常用 3× 粗排比例）
DEFAULT_TIMEOUT = 8.0     # 精排墙钟护栏（秒；同步对话路径，运维可调高）
RERANK_SNIPPET_CHARS = 300

RERANK_SYSTEM_PROMPT = (
    "【记忆精排】你是记忆检索的相关性排序器。下面给出一个查询和若干条候选记忆"
    "（编号 c1、c2……）。请判断每条候选与查询的真实相关程度——注意语义方向："
    "态度、肯定与否定、喜欢与讨厌是不同的事实，只与查询意图一致的记忆才算高度相关。"
    "只输出 JSON 对象 {\"order\": [\"c编号\", ...]}，按相关性从高到低列出候选编号；"
    "与查询无关的候选可以省略。不要输出其他文字。"
)

_ID_TOKEN = re.compile(r"\bc(\d+)\b", re.IGNORECASE)


class _RerankPrompt:
    """translate 的鸭子面（system/history/current）——不跨单元 import kernel 数据类。"""

    def __init__(self, system: str, current) -> None:
        self.system = system
        self.history: list = []
        self.injected: list = []
        self.current = current


def render_user_prompt(query: str, candidates) -> str:
    """查询 + 编号候选 → 用户消息正文（模板，见模块 docstring）。"""
    lines = [f"查询：{query}", "候选："]
    for i, cand in enumerate(candidates, start=1):
        chunk = getattr(cand, "chunk", None)
        text = str(getattr(chunk, "content", "") or "").replace("\n", " ")
        lines.append(f"c{i}. {text[:RERANK_SNIPPET_CHARS]}")
    return "\n".join(lines)


# ------------------------------------------------- 回包 JSON 容错解析（本模块自带，不依赖其他领域模块）


def _strip_code_fence(text: str) -> str:
    """markdown 代码壳剥离：```json … ``` 围栏包裹先剥再解析。"""
    if text.startswith("```"):
        text = "\n".join(
            line for line in text.split("\n") if not line.strip().startswith("```")
        ).strip()
    return text


def _json_slices(text: str) -> list[str]:
    """解析候选切片：原文 → 首个 [ / { 到末个 ] / } 的括号截取（解析失败时兜底）。"""
    slices = [text]
    for opener, closer in (("[", "]"), ("{", "}")):
        start, end = text.find(opener), text.rfind(closer)
        if start != -1 and end > start:
            slices.append(text[start : end + 1])
    return slices


def _escape_inner_quotes(candidate: str) -> str | None:
    """字符串值内未转义 ASCII 双引号的尽力修复重扫（真机形状）。

    缺陷形态（合成示意）："口头禅是"示例短语"。"——候选数组合法
    但字符串值内含裸 `"`，严格 json.loads 必败、括号截取救不了（截出来还是它）。
    语义：字符串内遇 `"` 时，其后（跳过空白）紧跟 JSON 结构字符（, : } ]）判为
    字符串边界，否则判为值内裸引号转义之。尽力兜底：修不动的形态返回 None，
    交还既有的重试 1 次 → 丢弃 + 留原文路径（不新增失败语义）。
    """
    if '"' not in candidate:
        return None
    out: list[str] = []
    in_string = False
    i, n = 0, len(candidate)
    while i < n:
        ch = candidate[i]
        if not in_string:
            if ch == '"':
                in_string = True
            out.append(ch)
            i += 1
        elif ch == "\\":  # 既有转义对原样保留（\" \\ \n …）
            if i + 1 >= n:
                return None  # 尾部悬挂反斜杠：无修复意义
            out.append(ch)
            out.append(candidate[i + 1])
            i += 2
        elif ch == '"':
            j = i + 1
            while j < n and candidate[j] in " \t\r\n":
                j += 1
            if j < n and candidate[j] in ",:}]":
                in_string = False
                out.append(ch)
            else:
                out.append('\\"')  # 值内裸引号 → 转义
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _load_json_tolerant(text: str) -> object | None:
    """严格解析 → 括号截取 → 内层引号修复重扫（逐切片尝试，全败 = None）。"""
    slices = _json_slices(text)
    for candidate in slices:
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    for candidate in slices:
        repaired = _escape_inner_quotes(candidate)
        if repaired is None:
            continue
        try:
            return json.loads(repaired)
        except ValueError:
            continue
    return None


def _as_index(item, n: int) -> int | None:
    if isinstance(item, dict):
        item = item.get("id", item.get("c", item.get("index")))
    if isinstance(item, bool):
        return None
    if isinstance(item, int):
        value = item
    elif isinstance(item, str):
        text = item.strip().lower()
        text = text[1:] if text.startswith("c") else text
        if not text.isdigit():
            return None
        value = int(text)
    else:
        return None
    return value - 1 if 1 <= value <= n else None


def parse_order(raw: str, n: int) -> list[int]:
    """模型回包 → 候选下标序（0 ，去重、越界丢弃）。容忍形态：```json 围栏；
    {"order"|"ids"|"ranking"|"ranked": [...]} 或裸数组；元素
    "c3" / "3" / 3 / {"id": "c3"}；JSON 不可解析时按正文出现序扫 c<数字> 记号。
    一个合法编号都没有 → ValueError（调用方降级融合序）。"""
    text = _strip_code_fence((raw or "").strip())
    data = _load_json_tolerant(text)
    items: list | None = None
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        for key in ("order", "ids", "ranking", "ranked", "result"):
            if isinstance(data.get(key), list):
                items = data[key]
                break
    if items is None:
        items = [f"c{m}" for m in _ID_TOKEN.findall(text)]
    out: list[int] = []
    for item in items:
        idx = _as_index(item, n)
        if idx is not None and idx not in out:
            out.append(idx)
    if not out:
        raise ValueError(f"精排回包无合法候选编号：{text[:120]!r}")
    return out


def _run_bounded(factory, timeout: float):
    """在一次性工作线程里跑协程（asyncio.run + wait_for 护栏）——同步检索面可在
    运行中的事件循环内调用而不嵌套循环。超时 = TimeoutError。"""
    box: dict = {}

    def _target() -> None:
        try:
            box["value"] = asyncio.run(asyncio.wait_for(factory(), timeout))
        except BaseException as exc:  # noqa: BLE001 — 原样带回调用线程
            box["error"] = exc

    worker = threading.Thread(target=_target, name="memory-rerank", daemon=True)
    worker.start()
    worker.join(timeout + 1.0)  # wait_for 到点自取消；+1s 余量只防线程调度抖动
    if worker.is_alive():
        raise TimeoutError(f"精排超时（>{timeout}s）")
    if "error" in box:
        error = box["error"]
        if isinstance(error, asyncio.TimeoutError):
            raise TimeoutError(f"精排超时（>{timeout}s）") from None
        raise error
    return box.get("value")


class LLMReranker:
    """精排器（retrieve 精排缝的可调用对象：reranker(query, candidates) → 重排候选）。

    client 可热换入换出（provider 热载：属性赋值即原子）；None = 缺席。candidates /
    oversample 由 retrieve 读取（截断上限与召回倍数）。"""

    def __init__(self, client=None, *, candidates: int = DEFAULT_CANDIDATES,
                 oversample: int = DEFAULT_OVERSAMPLE, timeout: float = DEFAULT_TIMEOUT) -> None:
        self.client = client
        self.candidates = int(candidates)
        self.oversample = int(oversample)
        self.timeout = float(timeout)
        self.last_outcome: str | None = None  # None 未调用 / "ok" / "error"

    @property
    def available(self) -> bool:
        return self.client is not None

    @property
    def model(self) -> str | None:
        return None if self.client is None else str(getattr(self.client, "model", "") or "")

    async def _complete(self, client, ctx) -> str:
        pieces: list[str] = []
        async for chunk in client.chat(ctx):
            delta = getattr(chunk, "delta", None)
            if isinstance(delta, str) and delta:
                pieces.append(delta)
        return "".join(pieces)

    def __call__(self, query: str, candidates) -> list:
        client = self.client
        if client is None:
            raise RuntimeError("精排客户端缺席")
        items = list(candidates)
        if not items:
            return items
        ctx = _RerankPrompt(
            RERANK_SYSTEM_PROMPT,
            new_event("message", None, role="user", content=render_user_prompt(query, items)),
        )
        try:
            raw = _run_bounded(lambda: self._complete(client, ctx), self.timeout)
            order = parse_order(str(raw or ""), len(items))
        except Exception:
            self.last_outcome = "error"
            raise
        self.last_outcome = "ok"
        ranked = [items[i] for i in order]
        chosen = set(order)
        ranked.extend(c for i, c in enumerate(items) if i not in chosen)
        logger.debug("记忆精排完成：{} 条候选，模型点名 {} 条", len(items), len(order))
        return ranked
