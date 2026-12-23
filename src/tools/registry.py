"""tools/registry.py ——工具注册表 + 执行边界（权限白名单 · 8K 截断 · tool_result 落盘）。


我是：@tool 装饰器注册表（描述与实现同文件，防漂移）与工具
执行边界——kernel 循环只经本模块的 ToolExecutor 触达工具（辐条，器官间零横向调用，
tools 不被 memory/soul/adapters 调用）。我不是：工具实现（builtin.py）、
不是搜索渠道细节（websearch.py）。

权限面：本模块 append `tool_result`（与 kernel 的 `tool_call` 按 call_id
配对）——execute() 是唯一落盘点；工具副作用不写 T0 之外的文件（红线：
read_only 工具集，AI 的写入只有事件）。

数据面纪律：工具本体只 append 自身领域事件（目前只有 intention 工具族），不碰任何
文件。装配面：ToolExecutor 构造时把注入的 storage（事件存储）经 builtin.bind
(writer=...) 交给工具实现——append 能力面 = 构造注入的 storage 复用，工具本体
不持有 executor 引用；append 走事件存储的写边界（validate_payload + 哈希链全量
生效，工具无旁路）。文件写入禁止。

8K 截断（工具层强制）：边界 = TOOL_RESULT_MAX_CHARS（从 events.py 导入，
  8000，与 history_budget(8_000) 的 K=1000 口径同源）——在 execute 层
统一强制、普适于所有工具（不依赖工具自觉），超限截断 + 尾部标注 "[truncated]"
（冻结标记）。此处只截不拒：events.validate_payload 在写边界拒绝超限值，
两层各司其职（契约）。

权限白名单：默认根 data/ 与 diary/ 只读（cwd 相对
解析，绝对路径参数 resolve 后按根前缀判定——路径双形态都合法）。
白名单外路径 → ToolRejected → ok=false result（错误说明，不泄漏目标内容）+ app 日志；
不产生 tool_result 之外的事件——被拒绝的尝试没有进入生命，唯一痕迹是日志。
拒绝以专用异常类型（ToolRejected）与普通执行失败分型，日志可审计。
工具自己的预期失败（授权区内读不到文件）用它的子类 ToolFailed：同样 ok=false 加固定
文案，但不是越权尝试，不写"白名单拒绝"的审计日志行，审计痕迹里只有真正的拒绝。

intention_id 进 tool_call 事件的方式：prepare 钩子机制——@tool 可注册 args
预处理器，kernel 在落 tool_call 半条**前**调用 prepare_args()，把工具声明的生成 ID
注入进事件 args。kernel 不硬编码工具名，ID 的生成器归属工具自身（builtin.py）。
"""

from __future__ import annotations

import contextvars
import errno
import inspect
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, NamedTuple

from loguru import logger

from src.events import TOOL_RESULT_MAX_CHARS, new_event

# 截断标记（冻结字面）
TRUNCATION_MARK = "[truncated]"

# 白名单默认根（无同名配置键；缺省 data/ 与 diary/ 只读——相对 cwd 解析；
# 生产装配经 ToolExecutor(allowed_roots=...) 构造参数显式覆盖，不读配置文件）
DEFAULT_ALLOWED_READ_ROOTS: tuple[str, ...] = ("data", "diary")


@dataclass
class ToolSchema:
    """工具 schema（JSON Schema 子集；接口契约三字段冻结）。"""

    name: str
    description: str
    parameters: dict


@dataclass
class ToolEntry:
    """注册项：schema 与实现绑定（描述与实现同文件的载体）+ 可选 args 预处理器。"""

    schema: ToolSchema
    fn: Callable
    prepare: Callable[[dict], dict] | None = None


# 全局注册表（进程级单例；@tool 装饰器是唯一写入口）
REGISTRY: dict[str, ToolEntry] = {}

# 当前执行中的工具调用所属会话（look_image 会话域越权守卫的读面）——
# execute 内置位、调用结束复位；contextvar 天然按 asyncio 任务/线程池拷贝隔离，
# 并发会话的工具调用互不串号。工具签名零改动（模型可见 schema 不变）。
_CURRENT_SESSION: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "tool_current_session", default=None)
_CURRENT_CALL_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "tool_current_call_id", default=None)
_CURRENT_TURN_REF: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "tool_current_turn_ref", default=None)


class FileScope(NamedTuple):
    """read_file/list_files 的执行器自有作用域：(物理白名单根, 解析基点, 库授权
    allow-list)。三者一起随执行器走，不能各自从全局槽位读。"""

    roots: tuple[Path, ...]
    base: Path | None
    access_policy: object | None


# 当前执行中的工具调用所属执行器的文件作用域（read_file/list_files 的读面）——
# execute 内置位、调用结束复位，机制同上面三个 contextvar（按 asyncio 任务隔离，
# 并发的多个执行器互不串号）。builtin._RUNTIME 只是进程级全局槽位：每次构造
# ToolExecutor 都会覆盖它（main 先建带访问闸的主执行器、再建无 access_policy 的
# dialogue_executor，之后 Kernel 内部又建接力/定时执行器），它最多代表"最后建的
# 那个"，不能代表正在执行的这个执行器。直接调用（不经 execute）时本值为 None，
# builtin 才回落到 _RUNTIME。
_CURRENT_FILE_SCOPE: contextvars.ContextVar[FileScope | None] = contextvars.ContextVar(
    "tool_current_file_scope", default=None)


def current_turn_ref() -> str | None:
    return _CURRENT_TURN_REF.get()


def current_call_id() -> str | None:
    return _CURRENT_CALL_ID.get()


def current_session_id() -> str | None:
    """当前工具调用所属会话 id（执行边界之外 / 系统级调用 = None）。"""
    return _CURRENT_SESSION.get()


def current_file_scope() -> FileScope | None:
    """当前工具调用所属执行器的文件作用域（执行边界之外 / 直接调用 = None）。"""
    return _CURRENT_FILE_SCOPE.get()


def tool(name: str, description: str, parameters: dict,
         prepare: Callable[[dict], dict] | None = None) -> Callable:
    """注册装饰器：schema 与实现绑定进 REGISTRY，函数本体原样返回（可继续调用）。

    prepare（可选）：args 预处理器，在 tool_call 事件落盘前由
    ToolExecutor.prepare_args 调用——用于把实现侧生成的 intention_id 注入
    事件 args。入参/返回均为 args dict（入参为拷贝，可原地改）。
    """
    def decorator(fn: Callable) -> Callable:
        REGISTRY[name] = ToolEntry(
            schema=ToolSchema(name=name, description=description, parameters=dict(parameters)),
            fn=fn,
            prepare=prepare,
        )
        return fn

    return decorator


def render_schemas() -> list[ToolSchema]:
    """白名单工具的 schema 列表（辐条③）——与注册项描述同源
    （不另造描述：测试逐字断言一致）。"""
    return [entry.schema for entry in REGISTRY.values()]


def get(name: str) -> ToolEntry | None:
    """注册项查询（未知工具返回 None——调用方决定降级形态）。"""
    return REGISTRY.get(name)


# --------------------------------------------------------------------- 8K 截断


def truncate_result(text: str) -> str:
    """工具返回文本的统一截断（工具层强制）。

    ≤ TOOL_RESULT_MAX_CHARS 原样返回；超限截到恰好 8000 chars（含尾部标记）——
    与 events.validate_payload 的写边界拒绝值（>8000 抛错）衔接：截后必过校验。
    """
    if len(text) <= TOOL_RESULT_MAX_CHARS:
        return text
    keep = TOOL_RESULT_MAX_CHARS - len(TRUNCATION_MARK)
    return text[:keep] + TRUNCATION_MARK


# ----------------------------------------------------------------- 权限白名单


class ToolRejected(Exception):
    """权限白名单拒绝（负空间：唯一痕迹 = app 日志 + ok=false 的 tool_result——
    被拒绝的尝试没有进入生命）。"""


class ToolFailed(ToolRejected):
    """工具自己的预期失败（例如授权区内的文件不存在、读不了）：和白名单拒绝一样回
    ok=false 加固定文案（既有的 ``except ToolRejected`` 照常接住它），但不是越权尝试——
    ``ToolExecutor._invoke`` 不把它记成"工具调用被白名单拒绝"，安全审计痕迹里只有
    真正的拒绝。失败原因由抛出方自己写日志（文案固定，不带路径与异常类型）。"""


def resolve_roots(configured=None, base: Path | None = None) -> list[Path]:
    """白名单根解析（相对与绝对配置都支持）。

    相对根按 base 解析为绝对路径。base 口径 = **数据根（writer root）**：
    两套测试用例（whitelist 的 chdir 形态与 kernel_loop 的不 chdir 形态）中，
    data/ 与 diary/ 都位于 writer root 之下（writer root 即该世界的应用根）；
    生产装配在 main 显式传 base=仓库根，data/ 与 diary/ 语义不变
    （root==cwd 时各口径重合，writer-root 口径是共同覆盖面）。
    base 缺省 = cwd（不经 executor 的直接调用形态兜底）。
    """
    roots = configured if configured else DEFAULT_ALLOWED_READ_ROOTS
    base = (base or Path.cwd()).resolve()
    resolved: list[Path] = []
    for raw in roots:
        p = Path(str(raw)).expanduser()
        resolved.append((p if p.is_absolute() else base / p).resolve())
    return resolved


def path_within_whitelist(path, roots: list[Path], base: Path | None = None) -> Path:
    """路径白名单判定：resolve 后按根前缀放行（相对与绝对参数都合法）。
    相对路径按 base（数据根父目录，同 resolve_roots 口径）
    解析。白名单外抛 ToolRejected（错误说明不含目标内容，不泄漏）。
    """
    raw = Path(str(path)).expanduser()
    base = (base or Path.cwd()).resolve()
    candidate = raw if raw.is_absolute() else base / raw
    # Python 3.13 的 Path.resolve()/realpath(strict=False) 会把符号链接自环解析回
    # 自身而不报错；显式用 strict 探测一次，ELOOP 统一拒绝（ENOENT 是正常的
    # 不存在路径，继续按原逻辑解析）。3.11/3.12 此处也会抛 ELOOP，行为一致。
    try:
        os.path.realpath(candidate, strict=True)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            logger.warning("拒绝符号链接环：{}", candidate)
            raise ToolRejected(_ACCESS_DENIED_TEXT) from None
    target = candidate.resolve()
    for root in roots:
        if target == root or root in target.parents:
            return target
    listing = ", ".join(str(r) for r in roots)
    raise ToolRejected(
        f"拒绝：路径不在只读白名单内（allowed_read_roots = {listing}）"
    )


# ------------------------------------------------------------- 库授权 allow-list
#
# read_file/list_files 在 path_within_whitelist
# 通过之后再过一道更窄的 allow-list 闸——executor 的根目录只是"物理可达"，
# 真正能读到的只有：'diary' 已授权时的日记目录，以及已授权、未退役的摄取库
# 子树（且必须同时落在 executor 原有根目录之内）。allow-list 设计（而非
# deny-list）：state/、soul/、assets/、知识派生状态等其余目录即使在根目录内
# 也默认不可读，不需要逐个列出禁止项——新增的内部目录天然落在闸外。
#
# 嵌套库：LibraryRegistry 允许库嵌套（library_for 取最长路径前缀），读闸沿用同一条
# 规则——登记过的库里、包含目标且路径最深的那个（日记目录按库 'diary' 计）决定
# 可读性，它已授权且未退役才可读。已授权父库目录里的未授权/已退役子库不可读；
# 未授权父库里已授权的子库仍可读；同一目录登记了两次且状态冲突时按不可读处理。
#
# 统一拒绝文案：不区分「越界（含白名单根之外的绝对路径）」「未授权」「内部目录」
# 「点开头」「符号链接」「缺席」「路径无法解析（未知用户的 ~name、符号链接环、NUL
# 字节）」中的任何一种原因——拒绝文案本身不能成为探测授权状态、也不能成为探测
# 服务器目录结构或系统账号的侧信道；原因细节只写 warning 日志。
_ACCESS_DENIED_TEXT = "拒绝：路径不在已授权的可读范围内"


class GateSnapshot(NamedTuple):
    """访问闸在调用时刻的一次读取结果：同一次工具调用的所有判定共用这一份视图，
    不会出现"前半段按旧授权、后半段按新授权"的混合状态。

    ``allowed``：当前可读的库子树（已授权且未退役）；``blocked``：已登记、但当前
    不可读的库子树（未授权、已退役或授权查询失败）。两者合起来就是全部已登记库
    的目录，可读性由包含目标的最深一个决定（见 ``resolve_gated_path``）。
    """

    allowed: tuple[Path, ...]
    blocked: tuple[Path, ...] = ()


class LibraryReadGate:
    """read_file/list_files 的 allow-list 鸭子面：``snapshot()`` 返回当前（调用时刻）
    可读与不可读的库子树（绝对目录）。

    三个来源都是零参 callable（鸭子面，便于测试注入替身）：
    - ``is_authorised(library_id) -> bool``：库级 AI 访问授权查询（``LibraryAccess``
      同型；缺席/损坏/读取失败按契约返回 False，本类不重复兜底，只负责调用）；
    - ``library_rows() -> Mapping[str, Mapping]``：``{library_id: {"path": 相对
      ingest_root 的 POSIX 路径, "retired": bool, ...}}``（``LibraryRegistry.libraries()``
      同型）；
    - ``diary_dir``/``ingest_root``：绝对路径（``Path`` 或 None——未配置摄取时
      ingest_root 为 None，不产生任何摄取库子树）。

    任何来源抛异常都按"零可读子树"降级（失败关闭——没有访问对象，或访问对象
    抛错，等价于什么都不可读）；每次调用都重新读取 is_authorised 与
    library_rows（不缓存），重新授权立即生效。
    """

    def __init__(self, *, is_authorised, library_rows=None, diary_dir=None,
                ingest_root=None) -> None:
        self._is_authorised = is_authorised
        self._library_rows = library_rows
        self._diary_dir = Path(diary_dir).resolve() if diary_dir is not None else None
        self._ingest_root = Path(ingest_root).resolve() if ingest_root is not None else None

    def _authorised(self, library_id: str) -> bool:
        try:
            return bool(self._is_authorised(library_id))
        except Exception as exc:  # noqa: BLE001 — 授权查询异常按未授权处理（失败关闭）
            logger.warning("库授权查询异常（按未授权处理）：library_id={} {!r}", library_id, exc)
            return False

    def snapshot(self) -> GateSnapshot:
        """可读/不可读子树（调用时刻现算，不缓存——重新授权立即生效）。

        登记表与每个库的授权状态各读一次；日记目录按库 'diary' 计入，已登记库
        （含已退役、授权查询失败的）要么落在 allowed，要么落在 blocked。
        """
        allowed: list[Path] = []
        blocked: list[Path] = []
        if self._diary_dir is not None:
            (allowed if self._authorised("diary") else blocked).append(self._diary_dir)
        if self._ingest_root is not None and self._library_rows is not None:
            try:
                rows = dict(self._library_rows() or {})
            except Exception as exc:  # noqa: BLE001 — 登记表读取异常 = 零摄取库子树
                logger.warning("库登记表读取异常（本次零摄取库子树）：{!r}", exc)
                rows = {}
            for library_id, row in rows.items():
                relative = str(row.get("path") or "").strip() if isinstance(row, dict) else ""
                if not relative:
                    continue
                subtree = (self._ingest_root / relative).resolve()
                readable = not row.get("retired") and self._authorised(str(library_id))
                (allowed if readable else blocked).append(subtree)
        return GateSnapshot(tuple(allowed), tuple(blocked))


def snapshot_gate(gate) -> GateSnapshot:
    """读一次访问闸，得到本次判定用的视图（``GateSnapshot``）。

    ``gate`` 为 None、没有 ``snapshot()`` 或读取抛异常 → ``ToolRejected``（失败
    关闭，统一拒绝文案）；传入的已经是 ``GateSnapshot`` 时原样返回，调用方可以
    先取一份、在多处复用。
    """
    if gate is None:
        raise ToolRejected(_ACCESS_DENIED_TEXT)
    if isinstance(gate, GateSnapshot):
        return gate
    try:
        return gate.snapshot()
    except Exception as exc:  # noqa: BLE001 — 访问闸异常（含没有 snapshot）= 拒绝（失败关闭）
        logger.warning("访问闸读取异常（按拒绝处理）：{!r}", exc)
        raise ToolRejected(_ACCESS_DENIED_TEXT) from exc


def _has_dotted_component(relative: Path) -> bool:
    """相对路径任一段以 ``.`` 开头（``.env``/``.git``/``.obsidian`` 等）。"""
    return any(part.startswith(".") for part in relative.parts)


def _resolved_within(target: Path, subtree: Path) -> bool:
    """``target``（已 resolve）是否落在 ``subtree``（已 resolve）之内（含自身）。"""
    return target == subtree or subtree in target.parents


def _fold(path: Path) -> tuple[str, ...]:
    """路径各段的忽略大小写形态（不可读子树的匹配用）。"""
    return tuple(part.casefold() for part in path.parts)


def _owner_is_readable(target: Path, view: GateSnapshot) -> bool:
    """``target``（已 resolve）的"最深登记库"是否可读。

    ``view`` 里包含 target 的子树彼此都是祖先关系（路径越长越深），取最深的一个：
    它在 allowed 才可读；没有任何登记库包含 target → 不可读。同一路径既在
    allowed 又在 blocked（同一目录登记了两次且状态冲突）时按 blocked 处理。

    不可读子树按忽略大小写匹配：大小写不敏感的文件系统（WSL 下的 /mnt/c、macOS）
    上 ``notes/Private`` 与 ``notes/private`` 是同一个目录，按精确大小写比较会让
    它绕过未授权子库。可读子树仍按精确大小写——写法对不上只会多拒，不会多放；
    代价是大小写敏感的文件系统上只差大小写的另一个目录也一并被拦（失败关闭）。
    """
    depth, readable = -1, False
    for subtree in view.allowed:
        if _resolved_within(target, subtree) and len(subtree.parts) > depth:
            depth, readable = len(subtree.parts), True
    folded = _fold(target)
    for subtree in view.blocked:
        blocked_parts = _fold(subtree)
        if folded[:len(blocked_parts)] == blocked_parts and len(blocked_parts) >= depth:
            depth, readable = len(blocked_parts), False
    return readable


def resolve_gated_path(path, roots: list[Path], gate, *, base: Path | None = None) -> Path:
    """read_file 的二级闸：先过 ``path_within_whitelist``（物理根），再过访问闸的
    库授权视图（allow-list，见 ``snapshot_gate``/``_owner_is_readable``）。

    额外拒绝：路径任一段以 ``.`` 开头（点开头目录/文件，如 ``.env``/``.git``）；
    resolve 后与子树判定一致（symlink 跳出子树同样拒绝——两次 resolve 的目标
    必须落在同一个已授权子树之内，不能先过白名单根再经符号链接漂出）；嵌套库按
    最深登记库判定（已授权父库里的未授权/已退役子库不可读）。

    ``gate`` 为 None（executor 未装配访问闸）或抛异常 → 一律拒绝（失败关闭：
    没有访问对象，或访问对象本身坏了，都等价于"什么都不可读"）。``gate`` 也可以
    是 ``GateSnapshot``（调用方先取一份视图、多处复用）。所有拒绝都用统一文案
    （``_ACCESS_DENIED_TEXT``），不区分原因；路径本身无法解析（``expanduser``/``resolve``
    抛 OSError/RuntimeError/ValueError）同样算拒绝。白名单根之外与解析失败的细节只写
    warning 日志（绑定本次调用的 call_id）。
    """
    try:
        target = path_within_whitelist(path, roots, base=base)
    except ToolRejected as exc:
        logger.bind(call_id=current_call_id()).warning(
            "路径越出可读白名单根（对外按统一拒绝文案）：{}", exc)
        raise ToolRejected(_ACCESS_DENIED_TEXT) from exc
    except (OSError, RuntimeError, ValueError) as exc:
        # expanduser()/resolve() 在越界判定之前就可能抛异常：未知用户的 "~name"
        # （RuntimeError）、符号链接环（RuntimeError）、NUL 字节（ValueError）、
        # 其它系统调用失败（OSError）。异常文本带绝对路径、也区分原因，不能回给模型。
        logger.bind(call_id=current_call_id()).warning(
            "路径解析失败（对外按统一拒绝文案）：{}: {}", type(exc).__name__, exc)
        raise ToolRejected(_ACCESS_DENIED_TEXT) from exc
    # 点开头判定：对已 resolve 的目标相对其命中白名单根的剩余部分逐段检查
    # （同时覆盖相对与绝对两种入参形态——resolve 已吸收 "./" 与大小写无关的
    # 路径噪音，按 target 判定比按原始 path 字面判定更不可绕过）。
    if _has_dotted_component(_relative_to_matched_root(target, roots)):
        raise ToolRejected(_ACCESS_DENIED_TEXT)
    if not _owner_is_readable(target, snapshot_gate(gate)):
        raise ToolRejected(_ACCESS_DENIED_TEXT)
    return target


def _relative_to_matched_root(target: Path, roots: list[Path]) -> Path:
    """resolve 后的目标路径相对其命中白名单根的部分（用于逐段点开头判定；
    未命中任何根时原样返回——理论不可达，path_within_whitelist 已先行拒绝）。"""
    for root in roots:
        if target == root:
            return Path(".")
        if root in target.parents:
            return target.relative_to(root)
    return target


def _walk_without_symlinks(directory: Path, blocked: frozenset[str] = frozenset()):
    """递归列文件，只列 read_file 读得到的东西（list_files 的过滤都在这里做）：

    - 不下降进符号链接目录、不列经符号链接到达的文件（目录项本身是符号链接 →
      整支跳过，不管它指向哪里）；
    - 名字以 ``.`` 开头的目录/文件整支跳过（read_file 对它们一律拒绝，不能
      让 ``.git`` 之类的大目录占满条数上限）；
    - 本身就是 ``blocked`` 里某个库子树的目录整支跳过（嵌套在已授权库里的
      未授权/已退役子库）。``blocked`` 是这些子树路径忽略大小写后的字符串集合
      （匹配口径同 ``_owner_is_readable``）；
    - 名字编不成 UTF-8 的条目（GBK 压缩包解压到 ext4 之类：``os.fsdecode`` 给出孤立
      代理字符）整支跳过并写 warning 日志：这样的路径写进 tool_result 会抛
      UnicodeEncodeError，把整个 ``ToolExecutor.execute`` 带崩，tool_call 半条悬空。
      遍历根自己的路径同样要能编成 UTF-8（``list_files(subdir=别名)`` 经符号链接解析后
      可以落在这样的真实目录里）：不能就整支跳过并写 warning；
    - 读不了的目录/条目（权限不足、名字过长等 OSError）跳过并写 warning 日志，其余
      照常列出——异常不外抛（外抛的话异常文本带着服务器绝对路径）。
    """
    try:
        str(directory).encode("utf-8")
    except UnicodeEncodeError:
        logger.bind(call_id=current_call_id()).warning(
            "list_files 跳过路径不是合法 UTF-8 的目录（写不进 tool_result）：{!r}", str(directory))
        return
    try:
        entries = sorted(directory.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return  # 刚被删掉，或本身是文件（把文件当 subdir 传入）：没有可列的东西，不算故障
    except OSError as exc:
        logger.bind(call_id=current_call_id()).warning(
            "list_files 跳过读不了的目录：{}: {}", type(exc).__name__, exc)
        return
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            entry.name.encode("utf-8")
        except UnicodeEncodeError:
            logger.bind(call_id=current_call_id()).warning(
                "list_files 跳过名字不是合法 UTF-8 的条目（写不进 tool_result）：{!r}", entry.name)
            continue
        try:
            if entry.is_symlink():
                continue
            is_dir = entry.is_dir()
            is_file = not is_dir and entry.is_file()
        except OSError as exc:
            logger.bind(call_id=current_call_id()).warning(
                "list_files 跳过判不了类型的条目：{}: {}", type(exc).__name__, exc)
            continue
        if is_dir:
            if str(entry).casefold() not in blocked:
                yield from _walk_without_symlinks(entry, blocked)
        elif is_file:
            yield entry


def list_gated_files(path: Path, blocked=()) -> list[Path]:
    """list_files 的候选面：在已授权子树内部递归列文件（跳过符号链接、点开头
    条目和 ``blocked`` 里的嵌套库子树），不在本函数内应用条数上限——调用方须
    在合并全部授权子树的候选之后再统一截断（过滤先于上限，不会出现"因为某个
    子树占满上限而漏掉另一个已授权子树"的误伤）。

    ``path`` 已经过 ``resolve_gated_path`` 判定（调用方契约：一定落在某个授权
    子树之内，且本身读得到）；本函数只负责在该子树内部递归枚举。``blocked`` 通常
    取 ``GateSnapshot.blocked``，按忽略大小写匹配（同 ``_owner_is_readable``）。
    """
    return list(_walk_without_symlinks(path, frozenset(str(p).casefold() for p in blocked)))


def display_path(path: Path, base: Path | None = None) -> str:
    """list_files 每行的写法：落在 base（缺省 cwd，同 path_within_whitelist 的
    解析基点）之下 → 相对 base 的 POSIX 路径，否则绝对路径。两种写法 read_file
    都接受，整行可以原样回传。``path`` 须是已 resolve 的绝对路径。"""
    root = (base or Path.cwd()).resolve()
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


# ------------------------------------------------------------------ 执行边界


class ToolExecutor:
    """工具执行边界（kernel 循环的唯一工具触点）。

    职责：prepare_args（ID 注入通道）→ execute（调用实现 → 异常降级 →
    8K 截断 → tool_result 事件落盘）→ render_schemas（辐条③，builder 经此取
    schema——ctx.tools 由 builder 从注入的 tools_source 填充）。

    装配：main 显式构造注入 Kernel(tools=...)；Kernel 缺省自建
    （不传 tools 时用默认执行器）。
    """

    def __init__(self, storage, allowed_roots=None, base=None, search_provider=None,
                 whitelist=None, blocked=None, access_policy=None,
                 hidden_provider=None) -> None:
        self._storage = storage          # 鸭子面：append(event) + root（事件存储）
        # 自主白名单注入缝（缺省 = 全量，零行为差）：
        # None = 不设限（对话轮既有形态）；frozenset(工具名) = 白名单外调用一律
        # ok=false 硬拒（结果回模型并留 tool_result 留痕，工具本体零触达——
        # 自主上下文的写类工具比确认流更硬的闸门）。
        self._whitelist = frozenset(whitelist) if whitelist is not None else None
        self._blocked = frozenset(blocked or ())
        # 动态隐藏缝（零参 callable → 可迭代工具名）：按当轮模型能力让工具在
        # 主对话里暂时看不见也调不了（例如主对话模型自带生图时隐藏 image_gen）。
        # 探针异常 = 不隐藏（回落常态，不连坐对话）。
        self._hidden_provider = hidden_provider
        # 白名单解析基点（见 resolve_roots 口径）：缺省 = writer root（测试 fixture
        # 世界观：writer root 即应用根）；生产装配 main 显式传仓库根。
        self._base = Path(base) if base is not None else Path(getattr(storage, "root", ".")).resolve()
        self._roots = resolve_roots(allowed_roots, base=self._base)
        # 库授权 allow-list（LibraryReadGate 鸭子面；None =
        # read_file/list_files 一律拒绝——没有访问闸等价于零可读子树，失败关闭）。
        self._access_policy = access_policy
        # 运行时面注入（延迟导入避免 registry←builtin 装配环：builtin 反向注册进
        # REGISTRY，包 __init__ 已保证 import 顺序；此处只为把数据根与白名单根
        # 交给工具实现——工具本体不持有 executor 引用）。其中 allowed_roots/base/
        # access_policy 绑定的是进程级全局槽位（后建的执行器覆盖先建的），只作为
        # 不经 execute 的直接调用的回落；经 execute 的调用读本执行器自己的
        # _file_scope()（见 _CURRENT_FILE_SCOPE），不受构造顺序影响。
        # writer=：append 能力面 = 构造注入的 storage 复用——
        # "工具 append 领域事件"模式的装配载体；写边界 validate/哈希链/原子序
        # 全量生效，工具无旁路。
        from src.tools import builtin as _builtin

        _builtin.bind(
            root=Path(getattr(storage, "root", ".")),
            allowed_roots=self._roots,
            base=self._base,
            writer=storage,
            access_policy=self._access_policy,
        )
        if search_provider is not None:
            from src.tools import websearch

            websearch.set_provider(search_provider)

    def _file_scope(self) -> FileScope:
        """本执行器的文件作用域快照（execute 内置位给 read_file/list_files）。"""
        return FileScope(tuple(self._roots), self._base, self._access_policy)

    # --------------------------------------------------------- 辐条③ schema

    def _hidden_names(self) -> frozenset[str]:
        provider = self._hidden_provider
        if provider is None:
            return frozenset()
        try:
            return frozenset(str(name) for name in (provider() or ()))
        except Exception as exc:  # noqa: BLE001 — 探针故障 = 不隐藏（常态可见）
            logger.debug("工具隐藏探针失败（按不隐藏处理）：{!r}", exc)
            return frozenset()

    def render_schemas(self) -> list[ToolSchema]:
        schemas = render_schemas()
        schemas = [schema for schema in schemas if schema.name not in self._blocked]
        hidden = self._hidden_names()
        if hidden:
            schemas = [schema for schema in schemas if schema.name not in hidden]
        if self._whitelist is None:
            return schemas
        return [schema for schema in schemas if schema.name in self._whitelist]

    # ------------------------------------------------------- args 预处理

    def prepare_args(self, tool_name: str, args: dict) -> dict:
        """tool_call 落盘前的 args 预处理（intention_create 的 intention_id 注入）。

        入参拷贝后交注册项的 prepare 钩子（无钩子原样返回）——kernel 对工具
        语义无知，ID 的生成器在工具侧（描述与实现同文件）。
        """
        final_args = dict(args or {})
        entry = REGISTRY.get(tool_name)
        if entry is not None and entry.prepare is not None:
            final_args = entry.prepare(final_args) or final_args
        return final_args

    # ------------------------------------------------------------- execute

    async def execute(self, call_id: str, tool_name: str, args: dict,
                      session_id: str | None, *, turn_ref=None, execution_ref=None,
                      task_ref=None) -> Event:
        """执行一次工具调用并落 tool_result 事件（工具返回独立成事件）。

        调用方（kernel）已先落 tool_call 半条——本方法**必**产出配对 result
        （未知工具/拒绝/异常都降级为 ok=false 的 result，不产生悬空半条）。
        返回落盘的 tool_result 事件本体（kernel 据此折叠）。
        """
        started = time.monotonic()
        if tool_name in self._blocked:
            ok, text = False, f"拒绝：{tool_name} 在当前执行环境不可用"
            assets = None
            asset_meta = None
        elif tool_name in self._hidden_names():
            logger.bind(call_id=call_id, tool=tool_name).info(
                "工具在当前上下文隐藏，拒绝调用（工具本体零触达）")
            ok, text = False, f"拒绝：工具 {tool_name} 在当前上下文不可用"
            assets = None
            asset_meta = None
        elif self._whitelist is not None and tool_name not in self._whitelist:
            # 自主白名单硬闸：白名单外一律 ok=false
            # 拒绝（含未知工具）——结果回模型并留 tool_result 留痕，工具本体
            # 零触达（零副作用）；与路径白名单 ToolRejected 同型的负空间面。
            logger.bind(call_id=call_id, tool=tool_name).warning(
                "自主上下文白名单硬拒（工具本体零触达，ok=false 留痕）：白名单={}",
                sorted(self._whitelist),
            )
            ok, text = False, (
                f"拒绝：工具 {tool_name} 不在自主上下文白名单内"
                f"（自主执行环只放行：{', '.join(sorted(self._whitelist))}）"
            )
            assets = None
            asset_meta = None  # 硬拒分支无资产面（可选键）
        else:
            token = _CURRENT_SESSION.set(session_id)
            call_token = _CURRENT_CALL_ID.set(call_id)
            turn_token = _CURRENT_TURN_REF.set(turn_ref)
            # 本执行器自己的文件作用域：read_file/list_files 执行期读它，而不是读
            # builtin._RUNTIME 里"最后构造的执行器"的全局值（见 _CURRENT_FILE_SCOPE）。
            scope_token = _CURRENT_FILE_SCOPE.set(self._file_scope())
            try:
                ok, text, assets, asset_meta = await self._invoke(call_id, tool_name, args)
            finally:
                _CURRENT_FILE_SCOPE.reset(scope_token)
                _CURRENT_TURN_REF.reset(turn_token)
                _CURRENT_CALL_ID.reset(call_token)
                _CURRENT_SESSION.reset(token)
        text = truncate_result(text)
        extra = {"assets": assets} if assets else {} # 可选键（无资产 = 不写该键）
        if asset_meta: # 资产引用元数据可选键（未知 payload 键容忍——schema 演进只加不改）
            extra["asset_meta"] = asset_meta
        if turn_ref is not None:
            extra.update(turn_ref=turn_ref, execution_ref=execution_ref)
        if task_ref is not None:
            extra["task_ref"] = task_ref
        event = new_event(
            "tool_result",
            session_id,
            call_id=call_id,
            ok=ok,
            result=text,
            **extra,
        )
        await self._storage.append(event)
        logger.bind(call_id=call_id, session_id=session_id, tool=tool_name).info(
            "工具执行完成：ok={} 耗时={:.0f}ms result_chars={}",
            ok, (time.monotonic() - started) * 1000, len(text),
        )
        return event

    async def _invoke(self, call_id: str, tool_name: str,
                      args: dict) -> tuple[bool, str, list[str] | None, dict | None]:
        """调用工具实现本体，归一为 (ok, result_text, assets, asset_meta)——异常
        只降级不上抛（不中断对话循环）。

        assets 通道：工具返回 dict 且含 "assets" 键 →
        抽出为 tool_result 可选键（ast_ 前缀 list[str]，形态由写边界
        validate_payload 把关）；dict 且含 "result" 字符串键 → result 文本 =
        该串逐字（截屏链的转写原文形态，替代剩余键 JSON 化——原文
        逐字是标记前缀可反解的前提）；dict 且含 "asset_meta" dict 键 →
        抽出为 tool_result 可选键（资产引用元数据）；三者皆缺席 → result 文本
        = 剩余键 JSON 化。"""
        entry = REGISTRY.get(tool_name)
        if entry is None:
            available = ", ".join(sorted(REGISTRY)) or "无"
            logger.bind(call_id=call_id).warning("未知工具调用：{}（可用：{}）", tool_name, available)
            return False, f"未知工具：{tool_name}。可用工具：{available}", None, None
        # 实现解析缝：按注册项 fn 的 __module__/__name__ 动态解析当前
        # 模块绑定——常态下解析结果 ≡ entry.fn（同一对象，零行为差），运行期
        # 被替换的模块绑定（替身注入/热修面）以当前绑定为准。
        fn = entry.fn
        module = sys.modules.get(getattr(fn, "__module__", "") or "")
        if module is not None:
            current = getattr(module, getattr(fn, "__name__", ""), None)
            if callable(current):
                fn = current
        try:
            value = fn(**dict(args or {}))
            if inspect.isawaitable(value):  # 工具实现允许 sync/async 双形态
                value = await value
        except ToolFailed as exc:
            # 必须排在 ToolRejected 之前（子类）：预期内的工具失败（授权区内读不到文件）
            # 不是越权，不进"白名单拒绝"的审计日志行；原因已由抛出方记过日志。
            logger.bind(call_id=call_id, tool=tool_name).info(
                "工具返回预期内的失败（ok=false，与越权无关）：args={} 结果={}",
                args, exc,
            )
            return False, str(exc), None, None
        except ToolRejected as exc:
            # 负空间：拒绝不进事件流（除 tool_result 外），唯一
            # 痕迹 = 本日志（工具名/call_id 可检索，安全审计靠它）+ ok=false result。
            logger.bind(call_id=call_id, tool=tool_name).warning(
                "工具调用被白名单拒绝（负空间，仅 tool_result 与本日志为痕）：args={} 原因={}",
                args, exc,
            )
            return False, str(exc), None, None
        except Exception as exc:  # noqa: BLE001 — 工具异常面不设限（替身/实现自定义异常均可）
            logger.bind(call_id=call_id, tool=tool_name).error(
                "工具执行异常（降级 ok=false，循环不中断）：args={} {!r}", args, exc,
            )
            return False, f"{type(exc).__name__}: {exc}", None, None
        if isinstance(value, str):
            return True, value, None, None
        assets = None
        asset_meta = None
        exact_text = None
        if isinstance(value, dict):
            value = dict(value)
            if "assets" in value:
                assets = value.pop("assets")
                if not isinstance(assets, (list, tuple)) or not all(
                    isinstance(a, str) and a.startswith("ast_") for a in assets
                ):
                    # 形态非法不得炸写边界（tool_result 必配对）：降级 ok=false
                    logger.bind(call_id=call_id, tool=tool_name).error(
                        "工具返回 assets 形态非法（降级 ok=false）：{!r}", assets,
                    )
                    return False, "工具返回的 assets 形态非法（须为 ast_ 前缀的字符串列表）", None, None
                assets = list(assets)
            meta = value.pop("asset_meta", None)
            if isinstance(meta, dict) and meta:
                asset_meta = meta
            if isinstance(value.get("result"), str):
                exact_text = value.pop("result")
        if exact_text is not None: # 原文逐字形态（转写面；JSON 化会破标记前缀反解）
            return True, exact_text, assets, asset_meta
        # 非字符串返回先文本化（tool_result.result 为 str；结构化返回 JSON 化）
        return True, json.dumps(value, ensure_ascii=False, default=str), assets, asset_meta
