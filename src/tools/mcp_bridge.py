"""tools/mcp_bridge.py ——MCP 通用桥接模块（外部能力接入）。

我是：外部 MCP 生态的通用桥——配置驱动的 server 声明 → 工具发现（discover）→
以 `mcp__<server>__<tool>` 前缀名注册进 src.tools.registry 的全局注册表（对话轮
下一轮即见，零重启）→ 调用期透传（call_tool）与结果归一。我不是：执行边界
（registry.ToolExecutor 的白名单/截断/tool_result 落盘面零改动——桥只往注册表
放条目）、不是 web 管理端点（adapters/web 经鸭子面调本模块）、不是领域工具的
组织架构（桥是单向入口：外部能力进来；intention_* 等事件流写入端永不 MCP 化）。

设计要点（顶注）：
- 注册即下一回合可用：discover() 幂等——同名 server 全量替换其工具集，
  enabled=false 即摘除（_registered 台账差分清理）；工具注册进全局注册表后
  对话轮下一轮即见（零重启）。
- 自主执行环白名单硬编码不含 MCP（构造性隔离）：本模块零触碰
  task_runner.AUTONOMOUS_TOOL_WHITELIST——注册只进全局注册表，受限环的
  executor 白名单不含 `mcp__*` 即硬拒（第三方 server 不可信面零渗透）。
- ⑤server 级 confirm: true 走 ConfirmFlow：闸只在桥分发层挂接（_dispatch）——
  未确认不执行（transport 零触达），提案登记交注入的 confirm_flow（鸭子面，
  同步/异步双形态容忍；场景用注册表占位 dangerous_op——真实 ConfirmFlow 对
  占位场景返回「场景未开通」零副作用文案，桥侧容忍后照旧 fail-closed 拒绝）；
  确认流既有路径零改动（红线）。
- ⑥只做 stdio 传输（缺省 transport_factory = 官方 mcp SDK stdio client，
  懒导入——依赖缺席/未触达零开销）；SSE / 自动重启 / 富媒体结果全登记。

安全面（红线）：
- env 值 `${VAR}` 在 discover 时环境展开；缺席变量 → 该 server state=error
  指名缺哪个变量（不崩）；**值永不进日志/事件流**（日志只出现变量名与
  server 名，不出现展开值）。
- 工具描述（不可信文本）截断至 1K chars 才进提示词（护栏），截断事实进日志；
- 非文本调用结果统一 `[非文本结果：type=...]` 占位（富媒体）——原始负载
  零透传；
- API 写面（add/update/delete_server）只写 `mcp.local.yaml` 覆盖层，tracked
  `configs/mcp.yaml` 永不改写（本机差异只进覆盖层，配置约定）。

离线测试纪律：transport_factory 注入缝——单测注入假
transport（鸭子面 connect/list_tools/call_tool 三异步方法），CI 零子进程
零网络零真 server；缺省 SDK transport 只在真实装配（main）触达。

配置装载（优先级：显式参数 > 环境变量 > local 覆盖 > tracked 默认）：
tracked 路径 = env `ASSISTANT_MCP_YAML`（族）> env `ASSISTANT_CONFIG_DIR`
（族）下 `mcp.yaml` > 包锚定 `configs/mcp.yaml`；覆盖层恒与 tracked
同目录 `mcp.local.yaml`。
"""

from __future__ import annotations

import asyncio
import inspect
import os
import re
from pathlib import Path

import yaml
from loguru import logger

from src.common import config_io as _config_io
from src.common import config_sources as _config_sources
from src.common import config_version as _config_version
from src.common import paths as _paths
from src.tools import registry as _registry

# discover() 产物形态（接口契约字面名 ToolSpec）：与注册表 schema 同构
# （name/description/parameters 三字段，接口冻结）——别名而非新结构
# （契约唯一：跨模块数据结构不另造，口径同源）。
ToolSpec = _registry.ToolSchema

# server 标识与工具前缀（^[a-z0-9_]+$ / mcp__<server>__<tool>）
SERVER_NAME_RE = re.compile(r"^[a-z0-9_]+$")
TOOL_PREFIX = "mcp__"
# 描述消毒上限（1K chars 口径与 history_budget 的 K=1000 同源）
DESC_MAX_CHARS = 1024
# confirm 闸场景名（gate）：用确认流注册表占位场景 dangerous_op——
# 真实 ConfirmFlow 对注册占位场景返回「场景未开通」零副作用文案（不抛、无登记），
# ConfirmFlow 既有路径零改动（kernel/guardrails.py SCENES 注册表外场景故意抛
# ValueError，桥不新增场景——红线：「确认流既有路径零改动」）
_CONFIRM_SCENE = "dangerous_op"
# 当前唯一支持的传输
SUPPORTED_TRANSPORTS = frozenset({"stdio"})

# 环境变量引用形态（密钥只写 ${ENV_VAR} 引用——整值引用面）
_ENV_REF_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")

# POST/PUT 写面必填与白名单键（错误与边界：缺 name/command → 400 指名）
_REQUIRED_FIELDS = ("name", "command")
_DECL_KEYS = ("name", "transport", "command", "args", "env", "enabled",
              "confirm", "timeout_s")

# ----------------------------------------------------------------- 配置装载面

# 环境变量候选族（与测试 seed_mcp_configs 同表：文件级 > 目录级 > 包锚定）
_MCP_FILE_ENV_CANDIDATES = ("ASSISTANT_MCP_YAML",)
_CONFIG_DIR_ENV_CANDIDATES = ("ASSISTANT_CONFIG_DIR",)
_TRACKED_NAME = "mcp.yaml"
_OVERLAY_NAME = "mcp.local.yaml"
# 包锚定默认：configs（收口：取自 common/paths 单点）
_DEFAULT_CONFIG_DIR = _paths.TRACKED_CONFIG_DIR


def config_paths() -> tuple[Path, Path]:
    """(tracked, overlay) 配置路径解析（装载优先级见模块 docstring；单点选择口径
    src/common/config_sources——启动预检/体检同源）。"""
    src = _config_sources.mcp(default_dir=_DEFAULT_CONFIG_DIR)
    return src.tracked, src.local


def _read_server_list(path: Path) -> list[dict]:
    """单个 yaml 的 servers 列表读取（缺席/坏文件 = 空表降级，启动绿面）。"""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        return []
    except Exception as exc:  # noqa: BLE001 — 配置坏 = 降级空表（覆盖层同权）
        logger.warning("MCP 配置读取失败（降级为空表）：{}：{!r}", path, exc)
        return []
    if not isinstance(raw, dict):
        return []
    try:
        _config_version.ensure_supported(raw, path)
    except _config_version.ConfigVersionError as exc:  # 未来版本 = 拒绝该文件（降级空表，启动绿）
        logger.error("MCP 配置版本不受支持，拒绝装载该文件：{}", exc)
        return []
    servers = raw.get("servers")
    if not isinstance(servers, list):
        return []
    return [dict(item) for item in servers if isinstance(item, dict)]


def load_server_configs() -> list[dict]:
    """tracked + 覆盖层合并视图（配置约定同款：local > tracked 同名覆盖）。

    覆盖层条目 `deleted: true` = 影删标记（DELETE 对 tracked 声明的手术面——
    写面不碰 tracked，删除以覆盖层影条目表达）。返回合并后的 server 声明列表
    （保持 tracked 先序、local 追加序）。"""
    tracked_path, overlay_path = config_paths()
    merged: dict[str, dict] = {}
    order: list[str] = []
    for path in (tracked_path, overlay_path):
        for decl in _read_server_list(path):
            name = str(decl.get("name") or "").strip()
            if not name:
                continue
            if decl.get("deleted"):
                merged.pop(name, None)
                if name in order:
                    order.remove(name)
                continue
            if name not in merged:
                order.append(name)
            merged[name] = decl
    return [merged[name] for name in order]


def load_server_views() -> tuple[list[dict], dict[str, str]]:
    """合并声明 + 来源标注（GET 合并视图的 source 面：local/tracked）。"""
    tracked_path, overlay_path = config_paths()
    sources: dict[str, str] = {}
    merged: dict[str, dict] = {}
    order: list[str] = []
    for path, source in ((tracked_path, "tracked"), (overlay_path, "local")):
        for decl in _read_server_list(path):
            name = str(decl.get("name") or "").strip()
            if not name:
                continue
            if decl.get("deleted"):
                merged.pop(name, None)
                sources.pop(name, None)
                if name in order:
                    order.remove(name)
                continue
            if name not in merged:
                order.append(name)
            merged[name] = decl
            sources[name] = source
    return [merged[name] for name in order], dict(sources)


def _write_overlay(decls: list[dict], overlay_path: Path) -> None:
    """覆盖层写回（写面唯一落盘点：mcp.local.yaml；tracked 永不触碰）。

    name 置首键 + sort_keys=False（测试断言：被拒声明零落盘、文本序可对账）；
    落盘经 common/config_io 原子写面（同目录 tmp + fsync + os.replace，
    父目录惰性创建、新建 0600 / 已存在权限位沿用——单一写面）。"""
    doc = {"servers": [dict(d) for d in decls]}
    _config_io.write_yaml_doc(overlay_path, doc)


def _read_overlay_list(overlay_path: Path) -> list[dict]:
    return _read_server_list(overlay_path)


class McpConfigError(Exception):
    """API 写面校验拒绝（携带 HTTP 状态码语义，web 层直译响应）。"""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class McpEnvMissingError(Exception):
    """env `${VAR}` 引用的环境变量缺席（state=error 摘要面；只指名不泄值）。"""


# ----------------------------------------------------------------- 结果归一


def _normalize_result(value) -> str:
    """调用结果 → LLM 观感文本（统一口径：非文本一律占位，富媒体）。"""
    if isinstance(value, str):
        return value
    type_name = type(value).__name__
    if isinstance(value, dict):
        hinted = value.get("type")
        if isinstance(hinted, str) and hinted:
            type_name = hinted
    return f"[非文本结果：type={type_name}]"


# ------------------------------------------------------------- 分发闭包载体


class _BoundMcpTool:
    """绑定 (bridge, server, tool) 的分发闭包载体（注册表 fn 面）。

    只捕(server, tool) 名——transport/confirm/timeout 在调用期经 bridge 的
    当前台账解析（热重扫替换 transport 后旧闭包零悬挂）；实例不带 __name__，
    ToolExecutor 的实现解析缝（entry.fn → 模块属性回查）静态盲区安全——
    回查落空即原样使用本闭包，绑定态零丢失。"""

    def __init__(self, bridge: "McpBridge", server: str, tool: str) -> None:
        self._bridge = bridge
        self._server = server
        self._tool = tool

    async def __call__(self, **kwargs) -> str:
        return await self._bridge.dispatch(self._server, self._tool, kwargs)


# ----------------------------------------------------------------- 桥本体


class McpBridge:
    """MCP 通用桥（McpBridge(servers, transport_factory=None)）。

    servers：server 声明列表（configs/mcp.yaml 接口契约键面：name/transport/
    command/args/env/enabled/confirm/timeout_s）；transport_factory：注入缝——
    缺省 = 官方 mcp SDK stdio client（懒导入，依赖缺席 → 该 server state=error
    启动绿）；executor / confirm_flow：装配根注入缝（executor 仅为持有留档——
    注册机械面 = 全局注册表写入，ToolExecutor 读即见；confirm_flow 是 confirm
    闸的提案登记面）。

    实例构造即登记为进程活动桥（get_active_bridge 定位面——web 感官经
    kernel/assembly 取；adapters → tools 无直接边）。
    """

    def __init__(self, servers: list[dict], transport_factory=None,
                 executor=None, confirm_flow=None) -> None:
        self._servers = [dict(s) for s in (servers or [])]
        self._transport_factory = transport_factory
        self._executor = executor # 装配持有（ToolExecutor 形态）
        self._confirm_flow = confirm_flow  # confirm 闸提案登记面（鸭子面）
        # 运行时台账（discover 维护；status/view_servers 消费）
        self._state: dict[str, dict] = {}      # name → {state, error, tool_count}
        self._meta: dict[str, dict] = {}       # name → {confirm, timeout_s}
        self._transports: dict[str, object] = {}  # name → 已连接 transport
        self._entries: dict[str, "_registry.ToolEntry"] = {}   # 全名 → 注册条目
        self._specs_by_server: dict[str, list[ToolSpec]] = {}  # name → ToolSpec 列表
        self._registered_names: dict[str, list[str]] = {}      # name → 全名列表（差分摘除台账）

        global _ACTIVE_BRIDGE
        _ACTIVE_BRIDGE = self

    # ----------------------------------------------------------- 发现与注册

    async def discover(self, servers: list[dict] | None = None) -> list[ToolSpec]:
        """工具发现 + 注册（幂等重扫：同名 server 全量替换、enabled=false 摘除）。

        显式 servers 参 = 热重扫注入缝（reload/校验面共用）；缺省扫当前声明。
        单 server 失败（不可达/握手失败/缺 env/工厂缺席）→ 跳过 + 台账记
        error（含摘要）+ 其余 server 照常（隔离不连坐）——启动绿语义。
        返回本轮成功注册的 ToolSpec 列表。
        """
        if servers is not None:
            self._servers = [dict(s) for s in servers]
        state: dict[str, dict] = {}
        meta: dict[str, dict] = {}
        transports: dict[str, object] = {}
        entries: dict[str, _registry.ToolEntry] = {}
        specs_by_server: dict[str, list[ToolSpec]] = {}
        registered: dict[str, list[str]] = {}
        specs: list[ToolSpec] = []
        seen: set[str] = set()

        for raw in self._servers:
            transport = None
            decl = dict(raw)
            name = str(decl.get("name") or "").strip()
            if not name:
                logger.warning("MCP server 声明缺 name，跳过（不写台账）")
                continue
            if not bool(decl.get("enabled", True)):
                # enabled=false：摘除（不在 registered 差分面内）+ 台账 disabled
                state[name] = {"state": "disabled", "error": None, "tool_count": 0}
                continue
            if name in seen:
                # 命名冲突（同名 server）：后声明者拒 + 日志，先声明者不连坐
                logger.warning("MCP server 名重复冲突（后声明者跳过）：{}", name)
                continue
            seen.add(name)
            meta[name] = {
                "confirm": bool(decl.get("confirm", False)),
                "timeout_s": _as_timeout(decl.get("timeout_s")),
            }
            try:
                cfg = _expand_env(decl)
                transport = self._make_transport(cfg)
                timeout = meta[name]["timeout_s"]
                await asyncio.wait_for(transport.connect(), timeout=timeout)
                tools = await asyncio.wait_for(transport.list_tools(),
                                               timeout=timeout)
            except Exception as exc:  # noqa: BLE001 — 单 server 失败面不设限（隔离不连坐）
                if transport is not None:
                    # 半开连接回收（gate 同泄漏类：connect 过半失败——
                    # 如 list_tools 超时——子进程可能已存活；fail-close 容错）
                    try:
                        await transport.close()
                    except Exception as close_exc:  # noqa: BLE001 — 回收失败只记日志
                        logger.bind(server=name).warning(
                            "MCP 失败 transport 回收失败（忽略）：{}：{!r}",
                            name, close_exc)
                state[name] = {"state": "error", "error": str(exc), "tool_count": 0}
                logger.warning("MCP server 发现失败，跳过（state=error 启动绿）：{}：{!r}",
                               name, exc)
                continue
            server_specs, server_names = self._register_server_tools(
                name, tools or [], transport, entries, specs_by_server)
            transports[name] = transport
            registered[name] = server_names
            specs.extend(server_specs)
            state[name] = {"state": "ok", "error": None,
                           "tool_count": len(server_specs)}
            logger.info("MCP server 发现完成：{}（工具 {} 只）", name,
                        len(server_specs))

        # 差分摘除：本轮不在册的旧注册（enabled=false / 失败 / 移除的 server）
        self._prune_stale(registered)
        # 旧 transport 回收（gate）：被替换/摘除 server 的旧连接
        # close（不重启 ≠ 不回收——stdio 子进程随 close 收敛，fail-close 容错）
        await self._close_retired_transports(transports)
        self._state = state
        self._meta = meta
        self._transports = transports
        self._entries = entries
        self._specs_by_server = specs_by_server
        self._registered_names = registered
        return specs

    def _register_server_tools(self, server: str, tools: list,
                               transport, entries: dict,
                               specs_by_server: dict) -> tuple[list[ToolSpec], list[str]]:
        """单 server 的工具条目 → ToolSpec 注册（前缀名 / 描述消毒 / 撞名拒绝）。"""
        owned_prev = set(self._entries)
        server_specs: list[ToolSpec] = []
        names: list[str] = []
        for item in tools:
            if not isinstance(item, dict):
                item = {"name": str(getattr(item, "name", "") or "")}
            tool = str(item.get("name") or "").strip()
            if not tool:
                continue
            full = f"{TOOL_PREFIX}{server}__{tool}"
            if full in _registry.REGISTRY and full not in owned_prev:
                # 命名冲突（撞内建/跨 server 撞名——前缀面下理论不可达，护栏照挂）：
                # 拒绝注册该工具 + 日志，其余工具不受影响
                logger.warning("MCP 工具名冲突，拒绝注册（其余工具不受影响）：{}", full)
                continue
            description = str(item.get("description") or "")
            if len(description) > DESC_MAX_CHARS:
                logger.warning("MCP 工具描述超长已截断（>{} chars，不可信文本护栏）：{}",
                               DESC_MAX_CHARS, full)
                description = description[:DESC_MAX_CHARS]
            schema = item.get("inputSchema")
            spec = ToolSpec(name=full, description=description,
                            parameters=dict(schema) if isinstance(schema, dict) else {})
            entry = _registry.ToolEntry(
                schema=spec,
                fn=_BoundMcpTool(self, server, tool),
            )
            _registry.REGISTRY[full] = entry
            entries[full] = entry
            server_specs.append(spec)
            names.append(full)
        specs_by_server[server] = server_specs
        return server_specs, names

    def _prune_stale(self, registered: dict[str, list[str]]) -> None:
        """旧注册差分清理（重扫幂等半边：不在本轮在册集的全名从注册表摘除）。"""
        for server, old_names in self._registered_names.items():
            keep = set(registered.get(server, ()))
            for full in old_names:
                if full not in keep:
                    _registry.REGISTRY.pop(full, None)

    async def _close_retired_transports(self, new_transports: dict) -> None:
        """退役 transport 回收（gate）：本轮台账里被替换（同名换新
        连接）或摘除（enabled=false / 移除 / 发现失败）的旧 transport 逐个
        close——真实 stdio 下即回收子进程。fail-close 容错：单台回收失败只
        warning，不影响本轮发现结果（失败方向 = 连接不再可用，绝不复用）。"""
        for name, old in self._transports.items():
            if new_transports.get(name) is old:
                continue  # 同实例复用（幂等重扫未退役）：零动作
            try:
                await old.close()
                logger.bind(server=name).info("MCP 旧 transport 已回收：{}", name)
            except Exception as exc:  # noqa: BLE001 — 回收失败面不设限（不阻塞发现）
                logger.bind(server=name).warning(
                    "MCP 旧 transport 回收失败（忽略）：{}：{!r}", name, exc)

    def register_into(self, executor) -> int:
        """注册缝（register_specs 首选面）：当前 entries 幂等重写进注册表。

        discover 已写全局注册表——本方法是「发现后补挂」的显式面（重扫后由
        调用方驱动；幂等，返回条目数）。"""
        for full, entry in self._entries.items():
            _registry.REGISTRY[full] = entry
        return len(self._entries)

    # ----------------------------------------------------------- confirm 闸与调用

    async def dispatch(self, server: str, tool: str, args: dict) -> str:
        """调用期透传（桥分发层；confirm 闸在此挂接， 红线字面）。"""
        meta = self._meta.get(server, {})
        if meta.get("confirm"):
            flow = self._confirm_flow
            if flow is not None and callable(getattr(flow, "propose", None)):
                proposal = {"server": server, "tool": tool,
                            "args": dict(args or {})}
                try:
                    outcome = flow.propose(_CONFIRM_SCENE, proposal)
                    if inspect.isawaitable(outcome):
                        outcome = await outcome
                except ValueError as exc:
                    # 场景表漂移容错（gate）：登记面异常不当控制流——
                    # fail-closed 方向不变（异常 ≠ 放行，照旧拒绝执行）
                    outcome = f"确认提案登记失败：{exc}"
                    logger.bind(server=server, tool=tool).warning(
                        "MCP confirm 闸：propose 异常（fail-closed 照旧拒绝）：{!r}",
                        exc,
                    )
                logger.bind(server=server, tool=tool).info(
                    "MCP confirm 闸：提案登记结果（proposal={!r}），未确认不执行",
                    outcome,
                )
            raise _registry.ToolRejected(
                f"该 server 配置了 confirm: true，本工具被确认闸拦截（未执行）："
                f"{server}/{tool}。确认流场景尚未开通（无消费链），confirm: true"
                f" 的工具暂不可调用——如需使用请改 confirm: false 或等确认流接入"
                f"。"
            )
        transport = self._transports.get(server)
        if transport is None:
            raise _registry.ToolRejected(
                f"MCP server 不可用（未连接或已摘除）：{server}"
            )
        timeout = meta.get("timeout_s", 30)
        try:
            value = await asyncio.wait_for(
                transport.call_tool(tool, args=dict(args or {})), timeout=timeout)
        except asyncio.TimeoutError as exc:
            logger.bind(server=server, tool=tool).warning(
                "MCP 调用超时（ok=false 回模型）：{}/{}（{}s）", server, tool, timeout)
            raise TimeoutError(
                f"MCP 调用超时（{timeout}s）：{server}/{tool}") from exc
        except Exception:
            # 调用期失败原样上抛——executor 统一降级 ok=false 留痕回模型（不崩对话）
            raise
        return _normalize_result(value)

    # ----------------------------------------------------------- 台账与视图

    def status(self) -> list[dict]:
        """状态台账（[{name, transport, enabled, state, tool_count,
        error}]——同名取首声明；enabled=false → disabled，未扫 → unknown）。"""
        rows: list[dict] = []
        seen: set[str] = set()
        for decl in self._servers:
            name = str(decl.get("name") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            st = self._state.get(name, {})
            enabled = bool(decl.get("enabled", True))
            rows.append({
                "name": name,
                "transport": str(decl.get("transport") or "stdio"),
                "enabled": enabled,
                "state": "disabled" if not enabled else st.get("state", "unknown"),
                "tool_count": st.get("tool_count", 0) if enabled else 0,
                "error": st.get("error"),
            })
        return rows

    def server_tools(self, name: str) -> list[dict]:
        """某 server 当前注册的工具清单（GET 合并视图的 tools 面）。"""
        return [{"name": s.name, "description": s.description}
                for s in self._specs_by_server.get(name, ())]

    def view_servers(self) -> list[dict]:
        """GET /mcp/servers 合并视图行：配置声明（local > tracked，带 source）
        ⊕ 运行台账（state/tool_count/error）⊕ 工具清单——台账缺席的纯配置行
        state=unknown（不伪造运行事实，前端约定同源）。"""
        decls, sources = load_server_views()
        ledger = {row["name"]: row for row in self.status()}
        rows: list[dict] = []
        seen: set[str] = set()
        ordered = [str(d.get("name") or "") for d in decls]
        ordered += [name for name in ledger if name not in ordered]
        for name in ordered:
            if not name or name in seen:
                continue
            seen.add(name)
            decl = next((d for d in decls if str(d.get("name") or "") == name), None)
            run = ledger.get(name)
            enabled = bool(run["enabled"]) if run else bool(
                (decl or {}).get("enabled", True))
            row = {
                "name": name,
                "transport": str((decl or {}).get("transport")
                                 or (run or {}).get("transport") or "stdio"),
                "command": (decl or {}).get("command"),
                "enabled": enabled,
                "state": (run or {}).get("state", "unknown"),
                "tool_count": (run or {}).get("tool_count", 0),
                "error": (run or {}).get("error"),
                "tools": self.server_tools(name),
                "source": sources.get(name, "runtime"),
            }
            rows.append(row)
        return rows

    # ----------------------------------------------------------- 热重扫与写面

    async def reload(self, servers: list[dict] | None = None) -> list[ToolSpec]:
        """热重扫（POST /mcp/reload 落点）：缺省重读 tracked+覆盖层合并配置后
        discover（幂等——同名替换、enabled=false 摘除、零重启）。"""
        if servers is None:
            servers = load_server_configs()
        return await self.discover(servers)

    def add_server(self, payload: dict) -> tuple[int, dict]:
        """POST /mcp/servers：schema 校验 + 覆盖层落盘（tracked 永不触碰）。

        返回 (status, body)：缺必填 400（指名字段清单）/ name 非法 400 /
        传输不支持 400 / 覆盖层重名 409（tracked 同名并存合法——local 覆盖，
        配置约定同款）/ 成功 201。拒绝路径零落盘（错误与边界）。"""
        decl, error = _validate_decl(payload)
        if error is not None:
            return error
        name = str(payload.get("name")).strip()
        _, overlay_path = config_paths()
        existing = _read_overlay_list(overlay_path)
        if any(str(d.get("name") or "").strip() == name for d in existing):
            return 409, {"error": f"server 重名（覆盖层已有同名声明）：{name}"}
        existing.append(decl)
        _write_overlay(existing, overlay_path)
        logger.bind(server=name).info("MCP server 已添加（写覆盖层 mcp.local.yaml）")
        return 201, {"name": name, "status": "created"}

    def update_server(self, name: str, patch: dict) -> tuple[int, dict]:
        """PUT /mcp/servers/{name}：改配/启停（写覆盖层——tracked 声明以
        local 同名条目覆盖表达）。未知 server 404；name 不可改。"""
        name = str(name or "").strip()
        tracked_path, overlay_path = config_paths()
        tracked = {str(d.get("name") or "").strip(): d
                   for d in _read_server_list(tracked_path)}
        existing = _read_overlay_list(overlay_path)
        merged_names = set(tracked) | {str(d.get("name") or "").strip()
                                       for d in existing}
        if name not in merged_names:
            return 404, {"error": f"未知 server：{name}"}
        base: dict | None = next(
            (d for d in existing if str(d.get("name") or "").strip() == name), None)
        if base is None:
            base = dict(tracked[name])
        updated = dict(base)
        for key in _DECL_KEYS:
            if key == "name":
                continue  # name 是路径标识，改配不可改（改 = 删 + 增）
            if key in (patch or {}):
                updated[key] = patch[key]
        updated["name"] = name
        cleaned, error = _validate_decl(updated, partial=True)
        if error is not None:
            return error
        cleaned.pop("deleted", None)
        replaced = False
        for i, d in enumerate(existing):
            if str(d.get("name") or "").strip() == name:
                existing[i] = cleaned
                replaced = True
                break
        if not replaced:
            existing.append(cleaned)
        _write_overlay(existing, overlay_path)
        logger.bind(server=name).info("MCP server 已改配（写覆盖层 mcp.local.yaml）")
        return 200, {"name": name, "enabled": bool(cleaned.get("enabled", True)),
                     "status": "ok"}

    def delete_server(self, name: str) -> tuple[int, dict]:
        """DELETE /mcp/servers/{name}：删覆盖层条目；tracked 声明以影删条目
        （deleted: true）表达删除（写面不碰 tracked）。未知 404。"""
        name = str(name or "").strip()
        tracked_path, overlay_path = config_paths()
        tracked_names = {str(d.get("name") or "").strip()
                         for d in _read_server_list(tracked_path)}
        existing = _read_overlay_list(overlay_path)
        hit = any(str(d.get("name") or "").strip() == name for d in existing)
        if not hit and name not in tracked_names:
            return 404, {"error": f"未知 server：{name}"}
        existing = [d for d in existing
                    if str(d.get("name") or "").strip() != name]
        if name in tracked_names:
            existing.append({"name": name, "enabled": False, "deleted": True})
        _write_overlay(existing, overlay_path)
        logger.bind(server=name).info("MCP server 已删除（写覆盖层 mcp.local.yaml）")
        return 200, {"deleted": name, "status": "ok"}

    # ----------------------------------------------------------- transport 面

    def _make_transport(self, cfg: dict):
        """transport 构造（注入缝优先；缺省 = 官方 mcp SDK stdio client 懒导入）。"""
        if self._transport_factory is not None:
            return self._transport_factory(dict(cfg))
        return _default_stdio_transport(cfg)


def _as_timeout(value) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 30.0
    return out if out > 0 else 30.0


def _expand_env(decl: dict) -> dict:
    """env ${VAR} 引用展开（桥发现期；缺席变量指名报错——值零落日志/事件流）。"""
    env = decl.get("env") or {}
    if not isinstance(env, dict):
        env = {}
    expanded: dict[str, str] = {}
    for key, value in env.items():
        if isinstance(value, str):
            match = _ENV_REF_RE.fullmatch(value.strip())
            if match:
                var = match.group(1)
                resolved = os.environ.get(var)
                if resolved is None:
                    raise McpEnvMissingError(f"MCP server 环境变量缺失：{var}")
                expanded[str(key)] = resolved
                continue
        expanded[str(key)] = value
    cfg = dict(decl)
    cfg["env"] = expanded
    return cfg


def _validate_decl(payload: dict, partial: bool = False) -> tuple[dict | None, tuple[int, dict] | None]:
    """声明校验（POST 全量 / PUT 补挂后的半量口径）：返回 (decl, None) 或
    (None, (status, body))。必填缺失 400 指名 / name 非法 400 / 传输 400。"""
    missing = [f for f in _REQUIRED_FIELDS
               if not str((payload or {}).get(f) or "").strip()]
    if missing:
        return None, (400, {"error": f"缺必填字段：{', '.join(missing)}"})
    name = str(payload["name"]).strip()
    if not SERVER_NAME_RE.fullmatch(name):
        return None, (400, {"error": f"name 非法（须匹配 ^[a-z0-9_]+$）：{name}"})
    transport = str(payload.get("transport") or "stdio")
    if transport not in SUPPORTED_TRANSPORTS:
        return None, (400, {"error": f"不支持的 transport：{transport}（当前仅支持 stdio）"})
    args = payload.get("args") or []
    if not isinstance(args, list):
        return None, (400, {"error": "args 须为字符串列表"})
    env = payload.get("env") or {}
    if not isinstance(env, dict):
        return None, (400, {"error": "env 须为键值对（值支持 ${ENV_VAR} 引用）"})
    decl = {
        "name": name,
        "transport": transport,
        "command": str(payload["command"]).strip(),
        "args": [str(a) for a in args],
        "env": {str(k): v for k, v in env.items()},
        "enabled": bool(payload.get("enabled", True)),
        "confirm": bool(payload.get("confirm", False)),
        "timeout_s": _as_timeout(payload.get("timeout_s")),
    }
    if partial and "deleted" in (payload or {}):
        decl["deleted"] = bool(payload["deleted"])
    return decl, None


# ----------------------------------------------------------------- 进程活动桥

_ACTIVE_BRIDGE: "McpBridge | None" = None


def get_active_bridge() -> "McpBridge | None":
    """进程活动桥定位面（kernel/assembly 的中转目标；缺席 = None →
    web /mcp 端点族降级 503）。"""
    return _ACTIVE_BRIDGE


# ----------------------------------------------------------------- 缺省 SDK 传输


class _SdkStdioTransport:
    """官方 mcp SDK stdio client 的鸭子面适配（connect/list_tools/call_tool/
    close 四异步方法——与注入假 transport 同构）。仅真实装配触达（测试全注入，
    零子进程零网络）。"""

    def __init__(self, cfg: dict) -> None:
        self._cfg = cfg
        self._cm = None
        self._session = None

    async def connect(self, *args, **kwargs):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        env = self._cfg.get("env") or {}
        params = StdioServerParameters(
            command=str(self._cfg.get("command") or ""),
            args=[str(a) for a in (self._cfg.get("args") or [])],
            env={str(k): str(v) for k, v in env.items()} if env else None,
        )
        self._cm = stdio_client(params)
        read, write = await self._cm.__aenter__()
        self._session = ClientSession(read, write)
        await self._session.__aenter__()
        await self._session.initialize()
        return self

    async def list_tools(self, *args, **kwargs) -> list[dict]:
        response = await self._session.list_tools()
        return [
            {
                "name": str(t.name),
                "description": str(getattr(t, "description", "") or ""),
                "inputSchema": getattr(t, "inputSchema", None) or {},
            }
            for t in (response.tools or [])
        ]

    async def call_tool(self, name, args=None, **kwargs):
        response = await self._session.call_tool(name, arguments=dict(args or {}))
        texts = [
            str(part.text)
            for part in (response.content or [])
            if getattr(part, "type", "") == "text"
        ]
        if getattr(response, "isError", False):
            raise RuntimeError("; ".join(texts) or "MCP server 返回错误")
        if texts:
            return "\n".join(texts)
        return response # 非文本 → 桥侧统一占位（富媒体）

    async def close(self, *args, **kwargs) -> None:
        if self._session is not None:
            await self._session.__aexit__(None, None, None)
            self._session = None
        if self._cm is not None:
            await self._cm.__aexit__(None, None, None)
            self._cm = None


def _default_stdio_transport(cfg: dict) -> "_SdkStdioTransport":
    """缺省 transport 构造（SDK 依赖缺席 → RuntimeError → state=error 启动绿）。"""
    try:
        import mcp  # noqa: F401 — 懒导入探针（未触达 MCP 的进程零依赖）
    except ImportError as exc:
        raise RuntimeError(
            "官方 mcp SDK 未安装（pip install 'mcp'），无法创建 stdio transport"
        ) from exc
    return _SdkStdioTransport(cfg)
