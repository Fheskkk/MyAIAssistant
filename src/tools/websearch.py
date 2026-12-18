"""tools/websearch.py ——web_search 的双渠道 provider（Tavily 主 + Brave 备）。

错误与边界：web_search 双渠道额度管理在 provider 层
本地追踪——fallback 不浪费失败请求；HTTP client 可注入，执行面可测。

我是：搜索渠道的执行细节（端点/协议/额度状态机）。我不是：注册工具（builtin.py 的
web_search 只是薄胶水）、不是执行边界（registry.py 的 ToolExecutor）。

额度本地追踪（错误与边界）：渠道在配额类失败（HTTP 429/402）后进入本进程
耗尽集合——后续搜索直接走备用渠道，不在已知耗尽的渠道上浪费请求。耗尽状态是进程内
启发式（重启即复位）：真实额度是渠道商侧事实，本地只负责"不浪费"，不假装知道余量。

HTTP 面：构造注入 http 鸭子面（post(url, json=..., timeout=...) /
get(url, params=..., headers=..., timeout=...) → 响应对象带 status_code 与 json()）
——与 httpx.Client 同构，默认懒建 httpx.Client；单测注入假 client 零外网。
"""

from __future__ import annotations

import os

from loguru import logger

_TAVILY_URL = "https://api.tavily.com/search"
_BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
_QUOTA_STATUS = frozenset({429, 402})   # 配额类失败 → 标记渠道耗尽（额度本地追踪）
_HTTP_TIMEOUT_S = 15
_SNIPPET_CHARS = 300

# 进程内 provider 单例（可注入替身；懒建默认实现——main/executor 均可不感知）
_provider: "WebSearchProvider | None" = None


def set_provider(p) -> None:
    """注入 provider（ToolExecutor 装配 / 单测替身入口）。"""
    global _provider
    _provider = p


def get_provider() -> "WebSearchProvider":
    """取当前 provider（未注入则懒建默认实现：httpx + 环境变量密钥）。"""
    global _provider
    if _provider is None:
        _provider = WebSearchProvider()
    return _provider


class WebSearchProvider:
    """Tavily 主 + Brave 备的双渠道搜索（额度本地追踪，fallback 不浪费失败请求）。"""

    def __init__(self, http=None, tavily_key=None, brave_key=None, max_results: int = 5) -> None:
        self._http = http       # 鸭子面：post/get（与 httpx.Client 同构）；None = 懒建默认
        self._client = http     # 懒建后的持有引用（与 _http 同一对象）
        self._keys = {
            "tavily": tavily_key if tavily_key is not None else os.environ.get("TAVILY_API_KEY", ""),
            "brave": brave_key if brave_key is not None else os.environ.get("BRAVE_API_KEY", ""),
        }
        self._max_results = max_results
        self._exhausted: set[str] = set()  # 额度本地追踪：已知耗尽的渠道名

    # ----------------------------------------------------------------- 入口

    def search(self, query: str, max_results: int | None = None) -> str:
        """搜索并返回 LLM 观感文本（tool_result ：str）。双渠道依次降级，
        全部失败/未配置返回说明性文本（不抛异常——降级面归 executor 统一）。"""
        limit = int(max_results or self._max_results)
        if "tavily" not in self._exhausted and self._keys["tavily"]:
            text = self._search_tavily(query, limit)
            if text is not None:
                return text
        if "brave" not in self._exhausted and self._keys["brave"]:
            text = self._search_brave(query, limit)
            if text is not None:
                return text
        if not any(self._keys.values()):
            return ("web_search 未配置：请在环境变量提供 TAVILY_API_KEY（主渠道）"
                    "或 BRAVE_API_KEY（备用渠道）。")
        return "web_search 失败：所有可用搜索渠道均未成功（详见 app 日志）。"

    # -------------------------------------------------------------- 渠道实现

    def _search_tavily(self, query: str, limit: int) -> str | None:
        """Tavily 主渠道：成功返回文本；配额耗尽标记后转备用；其余失败返回 None。"""
        try:
            resp = self._http_client().post(
                _TAVILY_URL,
                json={
                    "api_key": self._keys["tavily"],
                    "query": query,
                    "max_results": limit,
                    "search_depth": "basic",
                },
                timeout=_HTTP_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001 — 网络异常面不设限（降级转备用）
            logger.warning("web_search Tavily 渠道请求失败，转备用渠道：{}", exc)
            return None
        if resp.status_code in _QUOTA_STATUS:
            # 额度本地追踪：标记耗尽，后续调用不再浪费本渠道的请求
            self._exhausted.add("tavily")
            logger.warning("web_search Tavily 配额耗尽（HTTP {}），本进程内转 Brave", resp.status_code)
            return None
        if resp.status_code != 200:
            logger.warning("web_search Tavily 非 200（HTTP {}）", resp.status_code)
            return None
        data = resp.json()
        rows = [
            (str(r.get("title", "")), str(r.get("url", "")),
             str(r.get("content", "") or "")[:_SNIPPET_CHARS])
            for r in (data.get("results") or [])[:limit]
        ]
        return self._format(query, rows, answer=str(data.get("answer") or ""))

    def _search_brave(self, query: str, limit: int) -> str | None:
        """Brave 备用渠道（备也要标记配额——双渠道都耗尽时直接返回失败文本）。"""
        try:
            resp = self._http_client().get(
                _BRAVE_URL,
                params={"q": query, "count": limit},
                headers={
                    "X-Subscription-Token": self._keys["brave"],
                    "Accept": "application/json",
                },
                timeout=_HTTP_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001 — 网络异常面不设限
            logger.warning("web_search Brave 渠道请求失败：{}", exc)
            return None
        if resp.status_code in _QUOTA_STATUS:
            self._exhausted.add("brave")
            logger.warning("web_search Brave 配额耗尽（HTTP {}）", resp.status_code)
            return None
        if resp.status_code != 200:
            logger.warning("web_search Brave 非 200（HTTP {}）", resp.status_code)
            return None
        data = resp.json()
        web = data.get("web") or {}
        rows = [
            (str(r.get("title", "")), str(r.get("url", "")),
             str(r.get("description", "") or "")[:_SNIPPET_CHARS])
            for r in (web.get("results") or [])[:limit]
        ]
        return self._format(query, rows)

    # ---------------------------------------------------------------- 内部

    def _http_client(self):
        """HTTP 鸭子面（注入优先；缺省懒建 httpx.Client——与注入面同构）。"""
        if self._client is None:
            import httpx  # 延迟导入：未触达 web_search 的进程零开销

            self._client = httpx.Client(timeout=_HTTP_TIMEOUT_S)
        return self._client

    @staticmethod
    def _format(query: str, rows: list[tuple[str, str, str]], answer: str = "") -> str:
        """结果 → LLM 观感文本（标题/链接/摘要三行一组）。"""
        if not rows:
            return f"「{query}」无搜索结果。"
        parts = [f"「{query}」搜索结果（{len(rows)} 条）："]
        if answer:
            parts.append(f"摘要：{answer}")
        for i, (title, url, snippet) in enumerate(rows, 1):
            parts.append(f"{i}. {title}\n   {url}\n   {snippet}")
        return "\n".join(parts)
