"""retrieval/bm25.py ——关键词召回内核：切词 + 纯 Python BM25 倒排索引。

我是：知识与对话原文各关键词召回腿共用的 BM25 实现（倒排索引 + Okapi
BM25 打分，rank_bm25 算法面，零新依赖）。我不是：领域召回器——知识库过滤、
对话的时间/角色过滤都在各自领域模块里，本模块只认
(doc_id, text)；也不是融合者（RRF 在 retrieval/core）。

切词口径（tokenize）：
- ASCII 字母数字串整词成词并小写（"FastAPI" → "fastapi"）；
- CJK 连续段切字符二元组（"示例城" → 示例/例城）；单字段落为一元组（短查询
  「猫」不至零词）；
- 其余字符（标点/空白/符号）只作切段。
本口径即检索侧唯一切词实现，查询与文档同一函数。

idf 取 Lucene 变体 log(1 + (N - df + 0.5) / (df + 0.5))——恒正（小库里出现于
过半文档的词不至负分倒扣），确定性同分按语料序（文档加入先后）先者在前。

增量：BM25Index 构造即建好；`add` 在尾部追加文档，idf 与 avgdl 惰性重算（下一次
search 才刷新），打分与「同一批文档一次性构建」逐分一致。
"""

from __future__ import annotations

import math
import re

DEFAULT_K1 = 1.5
DEFAULT_B = 0.75

# CJK 统一表意（含扩展 A）+ 兼容表意；假名/谚文按同族处理（字符二元组口径）
_CJK = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af"
_TOKEN_RE = re.compile(rf"[{_CJK}]+|[A-Za-z0-9]+")
_CJK_RE = re.compile(rf"[{_CJK}]")


def tokenize(text) -> list[str]:
    """文本 → 词序列（CJK 字符二元组 + ASCII 小写整词；确定性，保序）。"""
    out: list[str] = []
    for run in _TOKEN_RE.findall(str(text or "")):
        if _CJK_RE.match(run):
            if len(run) == 1:
                out.append(run)
            else:
                out.extend(run[i:i + 2] for i in range(len(run) - 1))
        else:
            out.append(run.lower())
    return out


class BM25Index:
    """倒排索引：docs = [(doc_id, text)]，语料序即 tie-break 序。

    构造期建好后查询只读打分（可并发查询）；`add` 追加文档后查询前会惰性刷新
    idf/avgdl，因此 `add` 与 `search` 不能并发——需要并发增量的调用方自行串行化。
    """

    def __init__(self, docs, k1: float = DEFAULT_K1, b: float = DEFAULT_B) -> None:
        self.k1 = float(k1)
        self.b = float(b)
        self._ids: list[str] = []
        self._lengths: list[int] = []
        self._postings: dict[str, list[tuple[int, int]]] = {}
        self._avgdl = 0.0
        self._idf: dict[str, float] = {}
        self._stale = False
        self.add(docs)
        self._refresh()

    def __len__(self) -> int:
        return len(self._ids)

    def add(self, docs) -> None:
        """追加 [(doc_id, text)]（语料序接在已有文档之后）；idf 与 avgdl 惰性重算。"""
        for doc_id, text in docs:
            tokens = tokenize(text)
            pos = len(self._ids)
            self._ids.append(str(doc_id))
            self._lengths.append(len(tokens))
            counts: dict[str, int] = {}
            for tok in tokens:
                counts[tok] = counts.get(tok, 0) + 1
            for tok, tf in counts.items():
                self._postings.setdefault(tok, []).append((pos, tf))
            self._stale = True

    def _refresh(self) -> None:
        """按当前全部文档重算 avgdl 与各词 idf（add 之后的下一次查询前执行）。"""
        n = len(self._ids)
        self._avgdl = (sum(self._lengths) / n) if n else 0.0
        self._idf = {
            tok: math.log(1.0 + (n - len(post) + 0.5) / (len(post) + 0.5))
            for tok, post in self._postings.items()
        }
        self._stale = False

    def search(self, query, k: int) -> list[tuple[str, float]]:
        """query → [(doc_id, score)]，分降序、同分语料序；只回正分，k 封顶。"""
        if k is None or int(k) <= 0 or not self._ids:
            return []
        if self._stale:
            self._refresh()
        scores: dict[int, float] = {}
        for tok in dict.fromkeys(tokenize(query)):  # 查询词去重（保序）
            post = self._postings.get(tok)
            if not post:
                continue
            idf = self._idf[tok]
            for pos, tf in post:
                norm = 1.0 - self.b + self.b * (self._lengths[pos] / self._avgdl if self._avgdl else 0.0)
                scores[pos] = scores.get(pos, 0.0) + idf * tf * (self.k1 + 1.0) / (tf + self.k1 * norm)
        ranked = sorted((p for p, s in scores.items() if s > 0.0), key=lambda p: (-scores[p], p))
        return [(self._ids[p], scores[p]) for p in ranked[: int(k)]]
