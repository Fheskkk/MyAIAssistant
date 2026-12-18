"""knowledge/access.py —— 库级 AI 访问授权：知识库是否允许主对话读取的唯一权威。

我是：``<root>/state/library_access.json`` 的读写面（经 ``src.storage.governance``
的原子写与域锁 ``library_access``），与 ``src.brand.names`` 同一写法（治理原子写、
域锁 + ``BlockingIOError`` 短暂重试、revision、``updated_at``/``updated_by``、
查询期永不抛错）。不在记录里的库按未授权处理——``NEW_LIBRARY_AI_ACCESS = False``：
以后新出现的库默认不开放给模型读取，需要时由用户在记忆页显式打开。

``LibraryCatalog`` 是库目录的只读投影：配置里的库方案（含 ``default``）∪ 登记表
未退役的库 ∪ ``diary`` ∪ PG 里 ``scope='permanent'`` 且 ready 的文档出现过的
``library_id``。任何来源读取失败都整体失败（``CatalogUnavailable``），不返回
局部目录——局部目录会让"记录里没有的库视为未授权"这条规则悄悄授权了错误的库。

``LibraryAccess.ensure()`` 是首次初始化：记录不存在时把当时的目录整体写成已授权
（``updated_by='init'``）；记录已存在则不改动（即使目录后来新增了库——新库
按 ``NEW_LIBRARY_AI_ACCESS`` 走默认未授权，不会被 ``ensure()`` 补成已授权）。
"不存在"只指文件缺席（``read_state`` 返回仅含 ``schema_version`` 的字典）：可解析却
没有 ``libraries`` 对象的记录（缺失、null、列表、字符串……），或 ``revision`` 不是非负
整数（缺席/null 按 0；字符串、列表、对象、负数、小数、布尔都不算）的记录，是被改坏的
记录，任何读写面都不覆盖、不播种——授权为空，``view()`` 报 ``unavailable``，
``set_access`` 拒绝（抛 ``AccessUnavailable``，HTTP 503），都不因手改值而抛别的异常。
``ensure()`` 的暂时失败（目录来源读取失败、域锁争用）各有状态，装配根按
``ENSURE_RETRYABLE`` 在进程内退避重试；记录损坏或形状不合法要用户处理文件，不重试。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from loguru import logger

from src.common.library import (
    DEFAULT_LIBRARY_ID,
    DEFAULT_LIBRARY_NAME,
    GALLERY_LIBRARY_ID,
    GALLERY_LIBRARY_NAME,
)
from src.storage import governance as durable

_STATE_NAME = "library_access"
_LOCK_NAME = "library_access"
_DIARY_LIBRARY_ID = "diary"
_DIARY_LIBRARY_NAME = "日记"

# 新出现的库默认不授权 AI 访问（用户 2026-12-14 决定）：不在记录里 = 未授权。
NEW_LIBRARY_AI_ACCESS = False

# ensure() 的暂时失败状态：装配根在进程内退避重试，直到返回 created/exists。
# ``unavailable``（记录不可读或形状不合法）不在其中：要用户处理文件，重试没有意义。
ENSURE_RETRYABLE = frozenset({"catalog_unavailable", "lock_contended"})

# 域锁重试预算：与 src/brand/names.py 同口径（同步调用，争用时短退避重试）。
_LOCK_RETRY_INTERVAL_S = 0.1
_LOCK_RETRY_BUDGET_S = 3.0

# 进程内「上一次成功读到的已授权集合」缓存（按数据根区分；仅用于同状态只警告一次）。
_LAST_STATE: dict[str, str] = {}


@contextmanager
def _locked(root, *, retry_interval=None, retry_budget=None):
    """``durable.domain_lock`` 的有界重试包装，与 ``src/brand/names.py`` 同款。

    间隔与预算缺省取模块常量，每次调用时读取（不是在定义时绑成默认参数）：改常量立即
    生效，测试可以把预算压到毫秒级。"""
    interval = _LOCK_RETRY_INTERVAL_S if retry_interval is None else retry_interval
    budget = _LOCK_RETRY_BUDGET_S if retry_budget is None else retry_budget
    deadline = time.monotonic() + budget
    while True:
        try:
            with durable.domain_lock(root, _LOCK_NAME):
                yield
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(interval)


def _root_key(root) -> str:
    return str(Path(root))


def _mark_state(root, state: str, *, warn: str | None = None) -> None:
    key = _root_key(root)
    previous = _LAST_STATE.get(key)
    _LAST_STATE[key] = state
    if warn and previous != state:
        logger.warning(warn)


class CatalogUnavailable(RuntimeError):
    """库目录任一来源读取失败：绝不返回局部目录（会被误判为"不存在即未授权"）。"""

    def __init__(self, source: str) -> None:
        super().__init__("catalog_unavailable")
        self.source = source


class UnknownLibrary(ValueError):
    """``set_access`` 的 library_id 不在当前库目录里。"""

    def __init__(self, library_id: str) -> None:
        super().__init__("unknown_library")
        self.library_id = library_id


class AccessRevisionConflict(ValueError):
    """``expected_revision`` 与当前记录不一致（乐观并发冲突）。"""

    def __init__(self, current_revision: int) -> None:
        super().__init__("library_access_revision_conflict")
        self.current_revision = current_revision


class AccessUnavailable(RuntimeError):
    """记录缺席/损坏/形状不合法/锁等待超时：写入面拒绝覆盖，不做修复。"""

    def __init__(self) -> None:
        super().__init__("library_access_unavailable")


@dataclass(frozen=True)
class LibraryCatalog:
    """库目录的只读并集投影（plans ∪ registry ∪ diary ∪ PG permanent library ids）。

    三个来源都是零参 callable（鸭子面，装配根传真实实现，测试传替身）：
    - ``plans``：``load_library_plans`` 形态，返回 ``{library_id: LibraryPlan}``；
    - ``registry``：``LibraryRegistry.libraries()`` 形态，返回
      ``{library_id: {name, path, retired}}``；
    - ``pg_library_ids``：``PGKnowledgeStore.permanent_library_ids()`` 形态，返回
      ``list[str]``。

    任一来源抛出异常都整体失败（``CatalogUnavailable``），不拼出局部目录。
    """

    plans: Callable[[], Mapping]
    registry: Callable[[], Mapping]
    pg_library_ids: Callable[[], list]

    def libraries(self) -> dict[str, str]:
        """{library_id: 展示名}；display name 依次取方案名、登记表显示名、常量、库标识本身。"""
        try:
            plans = dict(self.plans() or {})
        except Exception as exc:  # noqa: BLE001 — 任一来源失败 = 整体不可用
            raise CatalogUnavailable("plans") from exc
        try:
            registry_rows = dict(self.registry() or {})
        except Exception as exc:  # noqa: BLE001
            raise CatalogUnavailable("registry") from exc
        try:
            pg_ids = list(self.pg_library_ids() or [])
        except Exception as exc:  # noqa: BLE001
            raise CatalogUnavailable("pg_library_ids") from exc

        out: dict[str, str] = {}
        for library_id, row in registry_rows.items():
            if isinstance(row, Mapping) and row.get("retired"):
                continue
            key = str(library_id or "").strip()
            if key:
                out[key] = str((row or {}).get("name") or key).strip() or key
        for library_id, plan in plans.items():
            key = str(library_id or "").strip()
            if not key:
                continue
            name = str(getattr(plan, "name", "") or "").strip()
            out[key] = name or out.get(key, key)
        for library_id in pg_ids:
            key = str(library_id or "").strip()
            if key:
                out.setdefault(key, key)
        out[_DIARY_LIBRARY_ID] = _DIARY_LIBRARY_NAME
        # 内置图库恒在目录里（A9）：即使没有任何图片也要能在「记忆 → 知识库」里
        # 看到并显式开启 AI 访问；授权仍只看记录，不因出现在目录里而变为可读。
        out.setdefault(GALLERY_LIBRARY_ID, GALLERY_LIBRARY_NAME)
        out[DEFAULT_LIBRARY_ID] = out.get(DEFAULT_LIBRARY_ID) or DEFAULT_LIBRARY_NAME
        return out


def _sort_key(item: tuple[str, dict]) -> tuple[int, int, str]:
    library_id, row = item
    if library_id == DEFAULT_LIBRARY_ID:
        return (0, 0, "")
    if library_id == _DIARY_LIBRARY_ID:
        return (1, 0, "")
    return (2, 0, str(row.get("name") or library_id))


_SHAPE_OK = "ok"  # libraries 是对象（可以为空对象）且 revision 合法：记录存在且形状合法
_SHAPE_ABSENT = "absent"  # 只有 schema_version：文件缺席（read_state 的缺席形态）
# 可解析且带 schema_version，却没有 libraries 对象，或 revision 不是非负整数
_SHAPE_MALFORMED = "malformed"
_SHAPE_REASON = "形状不合法（libraries 缺失或不是对象，或 revision 不是非负整数）"


def _revision_of(record: Mapping) -> int | None:
    """记录的 revision：缺席或 null → 0；非负整数（bool 不算）→ 原值；其余（字符串、列表、
    对象、负数、小数、布尔……）→ None，即记录形状不合法。严格按类型判，不做 ``int()``
    转换：手改成 "3" 或 1.5 的值不会被悄悄接受，``expected_revision`` 的乐观并发比较也
    不会建立在一个被改坏的计数上。"""
    value = record.get("revision")
    if value is None:
        return 0
    if type(value) is int and value >= 0:
        return value
    return None


def _record_shape(record: Mapping) -> str:
    """授权记录的形状。``governance.read_state`` 对缺席文件返回 ``{"schema_version": 1}``，
    对可解析的文件原样返回，所以只有"仅含 schema_version"才等于缺席；其余没有 libraries
    对象的字典（缺失、null、列表、字符串……），以及 revision 不合法（见 ``_revision_of``）
    的字典，是被改坏的记录。``ensure()``、``_read_record`` 与 ``set_access`` 共用这一判据：
    缺席可以播种，改坏的记录任何一面都不碰（读面按 unavailable，写面抛 AccessUnavailable）。
    """
    if isinstance(record.get("libraries"), dict):
        return _SHAPE_OK if _revision_of(record) is not None else _SHAPE_MALFORMED
    if not set(record) - {"schema_version"}:
        return _SHAPE_ABSENT
    return _SHAPE_MALFORMED


def _authorised_in(record: Mapping) -> frozenset:
    """记录里已授权的库 id：``ai_access`` 严格为 ``True``（1、"yes"、"false" 等手改值
    一律不算）。``authorised_ids()`` 与 ``view()`` 共用这一判据，界面显示的授权状态与
    各执行点的判定不会分歧。

    空白 id 与带首尾空白的 id 不算：下游 ``PgKnowledgeRetriever._library_set`` 会 strip 并
    丢掉空串，空白 id 授权会把检索范围放宽成全库；带空白的 id 则会授权到一个
    ``is_authorised()`` 认不出的库。"""
    libraries = record.get("libraries")
    if not isinstance(libraries, dict):
        return frozenset()
    return frozenset(
        library_id for library_id, row in libraries.items()
        if isinstance(library_id, str) and library_id and library_id == library_id.strip()
        and isinstance(row, Mapping) and row.get("ai_access") is True
    )


class LibraryAccess:
    """``state/library_access.json`` 的读写面：库级 AI 访问授权的唯一权威。"""

    def __init__(self, data_root, catalog: LibraryCatalog) -> None:
        self._root = Path(data_root)
        self._catalog = catalog

    # ------------------------------------------------------------- 首次初始化

    def ensure(self) -> dict:
        """首次初始化：记录缺席 → 把当时目录整体写成已授权；记录已存在 → 不改。

        返回简短状态 ``{"status": ...}``（目录/记录/域锁问题都转成状态而不抛出；写盘的
        ``OSError`` 例外，原样上抛由调用方兜底）：
        - ``created``（带 ``libraries`` 个数）/``exists``：初始化完成，记录已存在时一字不改；
        - ``catalog_unavailable``：库目录任一来源读取失败，不建记录（不猜测库清单），
          记一条错误日志；``lock_contended``：域锁争用超时，记一条警告。两者是暂时失败
          （``ENSURE_RETRYABLE``），ensure 幂等且域锁内复查，可以放心再调；
        - ``unavailable``：记录不可读（JSON 损坏、schema_version 不符），或可解析却没有
          ``libraries`` 对象（缺失、null、列表、字符串……），或 ``revision`` 不是非负整数。
          绝不覆盖、不播种，记一条错误日志；要用户处理文件，重试没有意义。
        """
        try:
            existing = durable.read_state(self._root, _STATE_NAME)
        except durable.StateUnreadable:
            return self._refuse_to_seed("不可读（损坏或版本不符）")
        shape = _record_shape(existing)
        if shape == _SHAPE_OK:
            return {"status": "exists"}
        if shape == _SHAPE_MALFORMED:
            return self._refuse_to_seed(_SHAPE_REASON)

        try:
            libraries = self._catalog.libraries()
        except CatalogUnavailable as exc:
            logger.error("知识库授权初始化：库目录读取失败（{}），本次不建记录，稍后重试", exc.source)
            return {"status": "catalog_unavailable"}

        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        record = {
            "schema_version": 1,
            "version": 1,
            "revision": 1,
            "updated_at": now,
            "updated_by": "init",
            "libraries": {
                library_id: {
                    # 图库是隐私面：首次初始化也不授权（产品默认「图库 AI 访问关闭」，
                    # 用户必须显式打开）。其余库维持既有行为（初始化即授权）。
                    "ai_access": library_id != GALLERY_LIBRARY_ID,
                }
                for library_id in libraries
            },
        }
        try:
            with _locked(self._root):
                # 锁内复查：首次读取之后可能有别的进程写入了记录；用同一条形状规则。
                recheck = durable.read_state(self._root, _STATE_NAME)
                recheck_shape = _record_shape(recheck)
                if recheck_shape == _SHAPE_OK:
                    return {"status": "exists"}
                if recheck_shape == _SHAPE_MALFORMED:
                    return self._refuse_to_seed(_SHAPE_REASON)
                durable.write_state(self._root, _STATE_NAME, record)
        except BlockingIOError:
            logger.warning("知识库授权初始化：域锁争用，本次跳过，稍后重试")
            return {"status": "lock_contended"}
        except durable.StateUnreadable:
            return self._refuse_to_seed("不可读（损坏或版本不符）")
        logger.info("知识库授权初始化：播种 {} 个库为已授权", len(libraries))
        return {"status": "created", "libraries": len(libraries)}

    @staticmethod
    def _refuse_to_seed(reason: str) -> dict:
        """记录需要人工处理：记一条错误日志（不含文件内容），不覆盖、不播种。"""
        logger.error(
            "知识库授权初始化：授权记录{}，不覆盖、不播种；请检查 state/library_access.json", reason)
        return {"status": "unavailable"}

    # --------------------------------------------------------------- 只读面

    def _read_record(self) -> dict | None:
        """记录缺席/损坏/形状不合法/读取失败 → None（调用方按各自语义降级，只告警一次）。

        状态缓存区分两类 None：缺席（尚未初始化）标 ``pending``；损坏或形状不合法
        （``libraries`` 缺失/不是对象，或 ``revision`` 不合法，见 ``_record_shape``）标
        ``degraded``，``view()`` 据此报 ``unavailable``。"""
        try:
            record = durable.read_state(self._root, _STATE_NAME)
        except durable.StateUnreadable:
            _mark_state(self._root, "degraded",
                       warn=f"知识库授权记录读取失败（记录损坏）：{self._root}")
            return None
        shape = _record_shape(record)
        if shape == _SHAPE_MALFORMED:
            _mark_state(self._root, "degraded", warn=f"知识库授权记录{_SHAPE_REASON}：{self._root}")
            return None
        if shape == _SHAPE_ABSENT:
            _mark_state(self._root, "pending")
            return None
        _mark_state(self._root, "ok")
        return record

    def authorised_ids(self) -> frozenset:
        """已授权库 id 集合；记录缺席/损坏/形状不合法/读取失败 → 空集合（绝不全授权）。"""
        record = self._read_record()
        if record is None:
            return frozenset()
        return _authorised_in(record)

    def is_authorised(self, library_id) -> bool:
        return str(library_id or "").strip() in self.authorised_ids()

    def view(self) -> dict:
        """{state, revision, libraries: [{library_id, name, ai_access}, ...]}。

        state 为 ``ready``/``pending``（记录尚未初始化）/``unavailable``（记录损坏或
        形状不合法，或库目录不可读）；pending/unavailable 时每个库的 ``ai_access``
        都是 False。``ready`` 时的 ``ai_access`` 与 ``authorised_ids()`` 同一判据
        （``_authorised_in``）。排序：default 第一、diary 第二，其余按展示名。
        """
        try:
            catalog = self._catalog.libraries()
        except CatalogUnavailable:
            return {"state": "unavailable", "revision": 0, "libraries": []}

        record = self._read_record()
        if record is None:
            # 区分「尚未初始化」与「记录损坏/形状不合法」：后者状态缓存已被标记为 degraded。
            state = "unavailable" if _LAST_STATE.get(_root_key(self._root)) == "degraded" else "pending"
            revision = 0
            authorised: frozenset = frozenset()
        else:
            state = "ready"
            revision = _revision_of(record)  # _read_record 已验过形状：这里一定是 int
            authorised = _authorised_in(record)

        rows = {
            library_id: {
                "library_id": library_id,
                "name": name,
                "ai_access": library_id in authorised,
            }
            for library_id, name in catalog.items()
        }
        ordered = sorted(rows.items(), key=_sort_key)
        return {
            "state": state,
            "revision": revision,
            "libraries": [row for _key, row in ordered],
        }

    # --------------------------------------------------------------- 写入面

    def set_access(self, library_id, ai_access: bool, *, expected_revision=None,
                   actor: str = "user") -> dict:
        """改单个库的 ai_access；成功返回新的 ``view()``。

        ``UnknownLibrary``：库不在当前目录；``AccessRevisionConflict``：乐观并发
        冲突；``AccessUnavailable``：记录缺席/损坏/形状不合法/锁等待超时（拒绝覆盖
        损坏文件，也拒绝在未初始化时凭空创建记录——初始化是 ``ensure()`` 的职责）。
        """
        key = str(library_id or "").strip()
        try:
            catalog = self._catalog.libraries()
        except CatalogUnavailable as exc:
            raise AccessUnavailable() from exc
        if key not in catalog:
            raise UnknownLibrary(key)

        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            with _locked(self._root):
                try:
                    record = durable.read_state(self._root, _STATE_NAME)
                except durable.StateUnreadable as exc:
                    raise AccessUnavailable() from exc
                if _record_shape(record) != _SHAPE_OK:  # 缺席或被改坏（含 revision 不合法）
                    raise AccessUnavailable()
                current_revision = _revision_of(record)
                if expected_revision is not None and expected_revision != current_revision:
                    raise AccessRevisionConflict(current_revision)
                libraries = dict(record.get("libraries") or {})
                libraries[key] = {"ai_access": bool(ai_access)}
                next_record = {
                    "schema_version": 1,
                    "version": 1,
                    "revision": current_revision + 1,
                    "updated_at": now,
                    "updated_by": actor,
                    "libraries": libraries,
                }
                durable.write_state(self._root, _STATE_NAME, next_record)
        except BlockingIOError as exc:
            raise AccessUnavailable() from exc
        _mark_state(self._root, "ok")
        return self.view()
