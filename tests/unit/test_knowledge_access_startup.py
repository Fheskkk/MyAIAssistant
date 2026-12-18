"""库级 AI 访问授权的启动装配（src.main._build_library_access 系列）。

只用内存替身与 tmp_path：不连 PostgreSQL、不启动后端。
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import textwrap
import threading
from types import SimpleNamespace

import pytest
from loguru import logger

from src.knowledge.access import LibraryAccess, LibraryCatalog
from src.tools import registry as tools_registry


@pytest.fixture(scope="module")
def main_module():
    import src.main as main

    return main


class _Writer:
    """LibraryReconciler/IngestScheduler 的事件写入替身（这里的场景不应产生库事件）。"""

    def __init__(self):
        self.events = []

    async def append(self, event):
        self.events.append(event)


class _World:
    """合成数据根 + 摄取根 + 可变的 ``knowledge.ingest`` 配置（白名单可在运行中改）。"""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.data_root = tmp_path / "data"
        self.vault = tmp_path / "vault"
        self.data_root.mkdir()
        self.vault.mkdir()
        self.whitelist: tuple[str, ...] = ()

    def make(self, relative, text=None):
        """创建摄取根下的目录；给了 text 就在其中写一个 note.md。"""
        directory = self.vault / relative
        directory.mkdir(parents=True, exist_ok=True)
        if text is not None:
            (directory / "note.md").write_text(text, encoding="utf-8")

    def config(self):
        from src.knowledge.config import IngestConfig

        return IngestConfig(root=str(self.vault), whitelist=tuple(self.whitelist), libraries={})

    def gate(self, access, registry):
        return tools_registry.LibraryReadGate(
            is_authorised=access.is_authorised, library_rows=registry.libraries,
            diary_dir=self.data_root / "diary", ingest_root=self.vault)

    def readable(self, gate, relative) -> bool:
        roots = tools_registry.resolve_roots((self.data_root, self.vault), base=self.tmp)
        try:
            tools_registry.resolve_gated_path(
                str(self.vault / relative), roots, gate, base=self.tmp)
        except tools_registry.ToolRejected:
            return False
        return True


@pytest.fixture
def world(tmp_path, main_module, monkeypatch):
    built = _World(tmp_path)
    monkeypatch.setattr(main_module.knowledge_unit, "load_ingest_config",
                        lambda *a, **k: built.config())
    monkeypatch.setattr("src.knowledge.config.load_library_plans", lambda *a, **k: {})
    monkeypatch.setattr(
        "src.knowledge.config.load_knowledge_config",
        lambda *a, **k: SimpleNamespace(chunk_target_chars=0, chunk_hard_max_chars=0))
    return built


class _FakeRegistry:
    def __init__(self, rows):
        self._rows = dict(rows)

    def libraries(self):
        return dict(self._rows)


class _FakeStore:
    def __init__(self, ids):
        self._ids = list(ids)

    def permanent_library_ids(self):
        return list(self._ids)


def test_build_library_access_assembles_a_working_catalog(main_module, monkeypatch):
    from src.knowledge.config import GenerationPlan, IngestConfig, LibraryPlan, RetrievalPlan

    plans = {"default": LibraryPlan(
        library_id="default", name="默认知识库",
        retrieval=RetrievalPlan(), generation=GenerationPlan(),
    )}
    monkeypatch.setattr("src.knowledge.config.load_library_plans", lambda *a, **k: plans)
    # plans 来源每次现读摄取配置（白名单目录库的判定）：不读真实配置文件。
    monkeypatch.setattr(main_module.knowledge_unit, "load_ingest_config",
                        lambda *a, **k: IngestConfig())
    registry = _FakeRegistry({"notes": {"name": "笔记", "path": "notes", "retired": False}})
    store = _FakeStore(["uploaded_lib"])

    access = main_module._build_library_access("/nonexistent", registry, store)

    assert isinstance(access._catalog, LibraryCatalog)
    libraries = access._catalog.libraries()
    # A9a：内置图库恒在目录里（未授权，不因出现在目录里而可读）。
    assert libraries == {
        "default": "默认知识库", "notes": "笔记", "diary": "日记",
        "gallery": "图库", "uploaded_lib": "uploaded_lib",
    }


def test_build_ingest_library_registry_reads_ingest_config(main_module, monkeypatch):
    from src.knowledge.config import IngestConfig

    monkeypatch.setattr(
        main_module.knowledge_unit, "load_ingest_config",
        lambda: IngestConfig(whitelist=("notes",), libraries={"notes": {"name": "笔记"}}),
    )

    # 未配置摄取根：没有目录事实可裁剪，白名单条目原样进登记表（与调度器同口径）。
    registry = main_module._build_ingest_library_registry("/nonexistent/data-root")

    assert registry.definitions()["notes"]["name"] == "笔记"


# ------------------------------------------- 唯一登记表：目录事实裁剪 + 调度器共用


def test_registry_is_pruned_like_the_scheduler_prunes_its_own(main_module, world):
    world.whitelist = ("notes", "later")
    world.make("notes")

    shared = main_module._build_ingest_library_registry(world.data_root)
    scheduler = main_module._build_ingest_scheduler(world.data_root, writer=_Writer())

    # 目录不存在的白名单条目不进登记表；两条构造路径给出同一份定义。
    assert sorted(shared.definitions()) == ["notes"]
    assert sorted(scheduler.library_registry.definitions()) == sorted(shared.definitions())


def test_scheduler_reconciler_and_indexer_share_the_given_registry(main_module, world):
    world.whitelist = ("notes",)
    world.make("notes")
    shared = main_module._build_ingest_library_registry(world.data_root)

    scheduler = main_module._build_ingest_scheduler(
        world.data_root, collections=object(), writer=_Writer(), registry=shared)

    assert scheduler.library_registry is shared
    assert scheduler.reconciler.registry is shared
    assert scheduler.indexer.library_registry is shared


def _plans(*items):
    """{library_id: LibraryPlan}：items 是 (library_id, 展示名)，与 load_library_plans 同形。"""
    from src.knowledge.config import GenerationPlan, LibraryPlan, RetrievalPlan

    return {
        library_id: LibraryPlan(library_id=library_id, name=name,
                                retrieval=RetrievalPlan(), generation=GenerationPlan())
        for library_id, name in items
    }


_PLANNED_LIBRARIES = (
    ("default", "默认知识库"),
    ("notes", "笔记"),  # 白名单目录在：普通库
    ("later", "稍后"),  # 白名单目录还不存在：被裁掉的目录库，却有自己的方案
    ("logical", "逻辑库"),  # 只有方案、不对应任何白名单目录：逻辑库
)


def test_a_pruned_whitelist_library_with_a_plan_is_not_seeded_but_a_logical_library_is(
        main_module, world, monkeypatch):
    """库目录 = 方案 ∪ 登记表 ∪ diary ∪ PG 永久库。目录还不存在的白名单库不进登记表，也不能
    经它自己的 `knowledge.libraries` 方案进入库目录而被播种成已授权；目录之后出现，它是
    新库，默认未授权。没有对应白名单目录的方案库（逻辑库）照旧列出并播种，目录在的普通
    库保留自己的方案（展示名）。"""
    monkeypatch.setattr("src.knowledge.config.load_library_plans",
                        lambda *a, **k: _plans(*_PLANNED_LIBRARIES))
    world.whitelist = ("notes", "later")
    world.make("notes", "公开笔记")
    shared = main_module._build_ingest_library_registry(world.data_root)
    access = main_module._build_library_access(world.data_root, shared, _FakeStore([]))
    scheduler = main_module._build_ingest_scheduler(
        world.data_root, writer=_Writer(), registry=shared)

    assert access.ensure()["status"] == "created"

    record = json.loads(
        (world.data_root / "state" / "library_access.json").read_text(encoding="utf-8"))
    assert set(record["libraries"]) == {
        "default", "diary", "gallery", "notes", "logical"}
    assert record["libraries"]["gallery"] == {"ai_access": False}
    listed = {row["library_id"]: row for row in access.view()["libraries"]}
    assert set(listed) == {"default", "diary", "gallery", "notes", "logical"}
    assert listed["notes"]["name"] == "笔记" and listed["logical"]["ai_access"] is True

    world.make("later", "私人笔记")
    scheduler.reconciler.sync()

    rows = {row["library_id"]: row for row in access.view()["libraries"]}
    assert rows["later"]["ai_access"] is False
    assert rows["later"]["name"] == "稍后"  # 登记表认识它之后，plans 现读，它自己的方案名回来了
    assert access.is_authorised("later") is False
    gate = world.gate(access, shared)
    assert world.readable(gate, "notes/note.md") is True
    assert world.readable(gate, "later/note.md") is False
    access.set_access("later", True)
    assert world.readable(gate, "later/note.md") is True


def test_a_pruned_whitelist_library_that_already_has_permanent_documents_is_seeded(
        main_module, world, monkeypatch):
    """目录还不存在的白名单库不被播种，但 PG 里已有永久文档的库属于既有库：照旧播种成已授权。"""
    monkeypatch.setattr("src.knowledge.config.load_library_plans",
                        lambda *a, **k: _plans(*_PLANNED_LIBRARIES))
    world.whitelist = ("notes", "later")
    world.make("notes", "公开笔记")
    shared = main_module._build_ingest_library_registry(world.data_root)
    access = main_module._build_library_access(world.data_root, shared, _FakeStore(["later"]))

    assert access.ensure()["status"] == "created"

    record = json.loads(
        (world.data_root / "state" / "library_access.json").read_text(encoding="utf-8"))
    assert "later" in record["libraries"] and record["libraries"]["later"]["ai_access"] is True


def test_libraries_added_while_running_reach_the_gate_blocked_by_default(main_module, world):
    """security-4：读闸与授权目录读的是调度器对账的同一个登记表。运行中新增的嵌套子库
    （notes/private）对账后即被读闸认得并默认挡住，不再因父库 notes 已授权而可读；
    新增的同级库在用户授权后无需重启即可读。"""
    world.whitelist = ("notes",)
    world.make("notes", "公开")
    world.make("notes/private", "私密")
    world.make("other", "同级")
    shared = main_module._build_ingest_library_registry(world.data_root)
    access = main_module._build_library_access(world.data_root, shared, _FakeStore([]))
    scheduler = main_module._build_ingest_scheduler(
        world.data_root, writer=_Writer(), registry=shared)
    assert access.ensure()["status"] == "created"
    gate = world.gate(access, shared)

    world.whitelist = ("notes", "notes/private", "other")  # 配置热更：load_ingest_config 重读
    scheduler.reconciler.sync()

    rows = {row["library_id"]: row for row in access.view()["libraries"]}
    assert {"private", "other"} <= set(rows)
    assert rows["private"]["ai_access"] is False and rows["other"]["ai_access"] is False
    assert world.readable(gate, "notes/note.md") is True
    assert world.readable(gate, "notes/private/note.md") is False  # 子库默认未授权，父库授权不外溢
    assert world.readable(gate, "other/note.md") is False
    access.set_access("other", True)
    assert world.readable(gate, "other/note.md") is True
    access.set_access("private", True)
    assert world.readable(gate, "notes/private/note.md") is True


def test_knowledge_search_never_widens_to_every_library_for_a_blank_authorised_id(
        tmp_path, main_module):
    """手改记录里的空白 id 授权：不得变成传给检索器的 library_ids=['  ']
    （PgKnowledgeRetriever._library_set 会把它归一成"全库"）。"""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "library_access.json").write_text(
        json.dumps({"schema_version": 1, "revision": 2,
                    "libraries": {"  ": {"ai_access": True}}}), encoding="utf-8")
    access = LibraryAccess(tmp_path, LibraryCatalog(
        plans=lambda: {}, registry=lambda: {}, pg_library_ids=lambda: []))

    class Retriever:
        def __init__(self):
            self.calls = []

        def retrieve(self, query, k=5, library_ids=None):
            self.calls.append(library_ids)
            return []

    retriever = Retriever()
    result = main_module._knowledge_search_backend(retriever, access)("任意问题")

    assert result == main_module._NO_KNOWLEDGE_HIT_TEXT
    assert retriever.calls == []


@pytest.mark.parametrize("with_plans", [False, True], ids=["no-plans", "with-plans"])
def test_refine_now_gate_seeds_from_the_same_pruned_registry(
        main_module, world, monkeypatch, with_plans):
    """`--refine-now` 的日记授权门禁自己装配一份登记表来播种：同样按目录事实裁剪，
    被裁掉的目录库也不能经自己的方案进入库目录（与服务路径同一条 plans 规则）。"""
    if with_plans:
        monkeypatch.setattr("src.knowledge.config.load_library_plans",
                            lambda *a, **k: _plans(*_PLANNED_LIBRARIES))
    world.whitelist = ("notes", "later")
    world.make("notes")
    monkeypatch.setattr(main_module, "_DATA_ROOT", world.data_root)
    monkeypatch.setattr("src.storage.config.resolve_storage_config",
                        lambda: SimpleNamespace(dsn="postgresql://unused", schema="unused"))
    monkeypatch.setattr("src.knowledge.documents.PGKnowledgeStore",
                        lambda *args, **kwargs: _FakeStore([]))

    diary_authorised = main_module._manual_diary_access_check()

    assert diary_authorised() is True  # 首次初始化把内置 diary 写成已授权
    record = json.loads(
        (world.data_root / "state" / "library_access.json").read_text(encoding="utf-8"))
    assert "notes" in record["libraries"] and "later" not in record["libraries"]
    assert ("logical" in record["libraries"]) is with_plans  # 配置了方案的逻辑库同样写入


# ----------------------------------------------------- 启动期预热登记表


def test_warm_library_registry_failure_only_warns(main_module):
    class Registry:
        def libraries(self):
            raise RuntimeError("pg down")

    messages = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")
    try:
        asyncio.run(main_module._warm_library_registry(Registry()))
    finally:
        logger.remove(sink)

    assert len(messages) == 1 and "登记表预热失败" in messages[0]


def test_first_gated_read_after_the_warmup_does_not_replay_the_event_store(
        main_module, world, monkeypatch):
    """读闸在每次 read_file/list_files 里读登记表，而这两个工具在事件循环里同步执行：
    首次 libraries() 会按 T0 全量重放事件流。预热把这次重放挪到工作线程。"""
    from src.knowledge import libraries as libraries_unit

    replay_threads = []
    real_iter_events = libraries_unit.iter_events

    def recording_iter_events(*args, **kwargs):
        replay_threads.append(threading.get_ident())
        return real_iter_events(*args, **kwargs)

    monkeypatch.setattr(libraries_unit, "iter_events", recording_iter_events)
    world.whitelist = ("notes",)
    world.make("notes", "公开")
    shared = main_module._build_ingest_library_registry(world.data_root)
    gate = tools_registry.LibraryReadGate(
        is_authorised=lambda _library_id: True, library_rows=shared.libraries,
        diary_dir=world.data_root / "diary", ingest_root=world.vault)

    async def scenario():
        await main_module._warm_library_registry(shared)
        replays_after_warmup = len(replay_threads)
        gate.snapshot()  # 事件循环线程上的首次读闸
        return threading.get_ident(), replays_after_warmup

    loop_thread, replays_after_warmup = asyncio.run(scenario())

    assert replays_after_warmup == 1
    assert len(replay_threads) == 1  # 读闸没有再触发重放
    assert replay_threads[0] != loop_thread


# ------------------------------------- 首次初始化的进程内重试


class _ScriptedAccess:
    """ensure() 按脚本依次返回状态（Exception 实例则抛出），并记录调用所在线程。"""

    def __init__(self, *script):
        self._script = list(script)
        self.threads = []

    @property
    def calls(self):
        return len(self.threads)

    def ensure(self):
        self.threads.append(threading.get_ident())
        step = self._script.pop(0)
        if isinstance(step, Exception):
            raise step
        return {"status": step}


async def _no_wait(_delay):
    return None


@pytest.mark.parametrize("status, expected", [
    (None, True),  # ensure() 本身抛了异常
    ({"status": "catalog_unavailable"}, True),
    ({"status": "lock_contended"}, True),
    ({"status": "unavailable"}, False),  # 记录损坏/形状不合法：要用户修文件
    ({"status": "created", "libraries": 3}, False),
    ({"status": "exists"}, False),
])
def test_only_transient_startup_failures_are_retried(main_module, status, expected):
    assert main_module._library_access_ensure_should_retry(status) is expected


def test_a_failed_first_start_init_is_retried_until_the_catalog_recovers(
        tmp_path, main_module):
    """一个只失败一次、随后恢复的目录来源：首次 ensure() 报 catalog_unavailable，
    进程内重试等一轮退避后建出记录——不需要重启。"""
    pg = {"up": False}

    def pg_library_ids():
        if not pg["up"]:
            raise RuntimeError("connection refused")
        return ["uploaded_lib"]

    access = LibraryAccess(tmp_path, LibraryCatalog(
        plans=lambda: {}, registry=lambda: {}, pg_library_ids=pg_library_ids))
    first = access.ensure()
    assert first == {"status": "catalog_unavailable"}
    assert main_module._library_access_ensure_should_retry(first) is True
    assert access.view()["state"] == "unavailable"

    delays = []

    async def sleep_while_pg_recovers(delay):
        delays.append(delay)
        pg["up"] = True

    final = asyncio.run(
        main_module._retry_library_access_ensure(access, sleep=sleep_while_pg_recovers))

    assert final["status"] == "created"
    assert delays == [30.0]
    assert access.view()["state"] == "ready"
    assert access.authorised_ids() == {"default", "diary", "uploaded_lib"}


def test_retry_stops_at_a_record_that_needs_manual_repair(main_module):
    access = _ScriptedAccess("lock_contended", "unavailable", "created")

    final = asyncio.run(main_module._retry_library_access_ensure(access, sleep=_no_wait))

    assert final == {"status": "unavailable"}
    assert access.calls == 2  # 第三次（created）不会发生


def test_retry_survives_an_exception_from_ensure_with_one_warning_per_failure(main_module):
    access = _ScriptedAccess(RuntimeError("boom"), OSError("disk"), "exists")
    messages = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")
    try:
        final = asyncio.run(main_module._retry_library_access_ensure(access, sleep=_no_wait))
    finally:
        logger.remove(sink)

    assert final == {"status": "exists"}
    assert access.calls == 3
    assert len(messages) == 2 and all("知识库授权初始化" in message for message in messages)


@pytest.mark.parametrize("status, retried", [
    (None, True),
    ({"status": "catalog_unavailable"}, True),
    ({"status": "lock_contended"}, True),
    ({"status": "unavailable"}, False),
    ({"status": "exists"}, False),
    ({"status": "created", "libraries": 2}, False),
])
def test_retry_scope_starts_a_task_only_for_transient_failures_and_cancels_it_on_exit(
        main_module, status, retried):
    async def scenario():
        async with main_module._library_access_retry(object(), status) as task:
            running = task is not None and not task.done()
        # 必须在 asyncio.run 收尾之前判断：run 会替遗留任务补一次取消，掩盖 scope 漏取消。
        return task, running, (task.cancelled() if task is not None else None)

    task, running, cancelled_on_exit = asyncio.run(scenario())

    assert (task is not None) is retried
    if retried:
        assert running and cancelled_on_exit is True  # 退出 scope 时已取消并收尾，没有遗留任务


# ----------------------------------------------- _amain 装配点（无法整段运行：AST 钉住）


def _amain_tree(main_module):
    return ast.parse(textwrap.dedent(inspect.getsource(main_module._amain)))


def _calls_named(tree, name):
    return [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", getattr(node.func, "attr", None)) == name
    ]


def test_amain_shares_one_registry_between_scheduler_catalog_and_read_gate(main_module):
    tree = _amain_tree(main_module)

    (registry_build,) = _calls_named(tree, "_build_ingest_library_registry")
    (scheduler_build,) = _calls_named(tree, "_build_ingest_scheduler")
    (access_build,) = _calls_named(tree, "_build_library_access")
    (gate_build,) = _calls_named(tree, "LibraryReadGate")

    assigned = [
        target.id for node in ast.walk(tree) if isinstance(node, ast.Assign)
        and node.value is registry_build for target in node.targets
    ]
    assert assigned == ["library_registry"]
    scheduler_keywords = {kw.arg: ast.unparse(kw.value) for kw in scheduler_build.keywords}
    gate_keywords = {kw.arg: ast.unparse(kw.value) for kw in gate_build.keywords}
    assert scheduler_keywords["registry"] == "library_registry"
    assert ast.unparse(access_build.args[1]) == "library_registry"
    assert gate_keywords["library_rows"] == "library_registry.libraries"


def test_amain_warms_the_registry_after_the_init_and_retries_in_a_scope(main_module):
    tree = _amain_tree(main_module)

    warmups = [
        node for node in ast.walk(tree) if isinstance(node, ast.Await)
        and isinstance(node.value, ast.Call)
        and getattr(node.value.func, "id", None) == "_warm_library_registry"
    ]
    (warmup,) = warmups
    assert ast.unparse(warmup.value.args[0]) == "library_registry"
    ensure_lines = [call.lineno for call in _calls_named(tree, "ensure")]
    assert ensure_lines and max(ensure_lines) < warmup.lineno

    scopes = [
        node for node in ast.walk(tree) if isinstance(node, ast.AsyncWith)
        and any(getattr(item.context_expr.func, "id", None) == "_library_access_retry"
                for item in node.items if isinstance(item.context_expr, ast.Call))
    ]
    (scope,) = scopes
    (scope_call,) = [item.context_expr for item in scope.items]
    assert [ast.unparse(arg) for arg in scope_call.args] == ["library_access", "init_status"]
    assert _calls_named(scope, "_supervise")  # 重试任务的生命周期 = 监督循环的生命周期
