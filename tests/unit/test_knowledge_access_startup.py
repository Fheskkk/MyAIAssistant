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


class _World:
    """合成数据根（目录摄取已下线：没有摄取根，只有数据根与日记目录）。"""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.data_root = tmp_path / "data"
        self.data_root.mkdir()

    def gate(self, access, registry=None):
        return tools_registry.LibraryReadGate(
            is_authorised=access.is_authorised, diary_dir=self.data_root / "diary")


@pytest.fixture
def world(tmp_path, main_module, monkeypatch):
    built = _World(tmp_path)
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
    from src.knowledge.config import GenerationPlan, LibraryPlan, RetrievalPlan

    plans = {"work": LibraryPlan(
        library_id="work", name="工作",
        retrieval=RetrievalPlan(), generation=GenerationPlan(),
    )}
    monkeypatch.setattr("src.knowledge.config.load_library_plans", lambda *a, **k: plans)
    registry = _FakeRegistry({"notes": {"name": "笔记", "path": "notes", "retired": False}})
    store = _FakeStore(["uploaded_lib"])

    access = main_module._build_library_access("/nonexistent", registry, store)

    assert isinstance(access._catalog, LibraryCatalog)
    libraries = access._catalog.libraries()
    # A9a：内置图库恒在目录里（未授权，不因出现在目录里而可读）。
    assert libraries == {
        "work": "工作", "notes": "笔记", "diary": "日记",
        "gallery": "图库", "uploaded_lib": "uploaded_lib",
    }
    # 配置方案全量进目录（目录摄取下线后没有「白名单目录尚未出现」的裁剪）
    assert set(access._catalog.plans()) == {"work"}


def test_build_library_registry_has_no_definitions(main_module, tmp_path):
    """目录摄取下线：登记表不再从白名单/目录事实取定义，新装实例下是空表。"""
    registry = main_module._build_library_registry(tmp_path)

    assert registry.definitions() == {}
    assert registry.libraries() == {}
    assert registry.library_for("notes/a.md") is None


def test_logical_library_plans_are_listed_and_seeded(main_module, world, monkeypatch):
    """只有配置方案的逻辑库照常列出；首次初始化把库目录整体播种为已授权
    （与目录摄取下线前的规则一致：方案库不区分「目录在不在」）。"""
    monkeypatch.setattr("src.knowledge.config.load_library_plans",
                        lambda *a, **k: _plans(*_PLANNED_LIBRARIES))
    registry = main_module._build_library_registry(world.data_root)
    access = main_module._build_library_access(world.data_root, registry, _FakeStore([]))

    assert "logical" in access._catalog.libraries()
    access.ensure()

    assert access.is_authorised("logical") is True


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
def test_refine_now_gate_seeds_from_the_same_catalog_rules(
        main_module, world, monkeypatch, with_plans):
    """`--refine-now` 的日记授权门禁自己装配一份登记表来播种：与服务路径同一套
    目录规则（配置方案 ∪ 登记表 ∪ diary ∪ PG 永久库）。"""
    if with_plans:
        monkeypatch.setattr("src.knowledge.config.load_library_plans",
                            lambda *a, **k: _plans(*_PLANNED_LIBRARIES))
    monkeypatch.setattr(main_module, "_DATA_ROOT", world.data_root)
    monkeypatch.setattr("src.storage.config.resolve_storage_config",
                        lambda: SimpleNamespace(dsn="postgresql://unused", schema="unused"))
    monkeypatch.setattr("src.knowledge.documents.PGKnowledgeStore",
                        lambda *args, **kwargs: _FakeStore([]))

    diary_authorised = main_module._manual_diary_access_check()

    assert diary_authorised() is True  # 首次初始化把内置 diary 写成已授权
    record = json.loads(
        (world.data_root / "state" / "library_access.json").read_text(encoding="utf-8"))
    assert "diary" in record["libraries"]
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
    """登记表在每次 read_file/list_files 里读（经授权目录），而这两个工具在事件循环里
    同步执行：首次 libraries() 会按 T0 全量重放事件流。预热把这次重放挪到工作线程。"""
    from src.knowledge import libraries as libraries_unit

    replay_threads = []
    real_iter_events = libraries_unit.iter_events

    def recording_iter_events(*args, **kwargs):
        replay_threads.append(threading.get_ident())
        return real_iter_events(*args, **kwargs)

    monkeypatch.setattr(libraries_unit, "iter_events", recording_iter_events)
    monkeypatch.setattr("src.storage.config.resolve_storage_config",
                        lambda: SimpleNamespace(dsn="postgresql://unused", schema="unused"))
    monkeypatch.setattr("src.knowledge.documents.PGKnowledgeStore",
                        lambda *args, **kwargs: _FakeStore([]))
    shared = main_module._build_library_registry(world.data_root)
    access = main_module._build_library_access(world.data_root, shared, _FakeStore([]))
    gate = world.gate(access)

    async def scenario():
        await main_module._warm_library_registry(shared)
        replays_after_warmup = len(replay_threads)
        gate.snapshot()  # 事件循环线程上的首次读闸
        access.is_authorised("diary")  # 读闸随后读授权目录（会现读登记表）
        return threading.get_ident(), replays_after_warmup

    loop_thread, replays_after_warmup = asyncio.run(scenario())

    assert replays_after_warmup == 1
    assert replay_threads[0] != loop_thread  # 首次重放在工作线程里
    assert len(set(replay_threads)) >= 1

def _plans(*items):
    """{library_id: LibraryPlan}：items 是 (library_id, 展示名)，与 load_library_plans 同形。"""
    from src.knowledge.config import GenerationPlan, LibraryPlan, RetrievalPlan

    return {
        library_id: LibraryPlan(library_id=library_id, name=name,
                                retrieval=RetrievalPlan(), generation=GenerationPlan())
        for library_id, name in items
    }


_PLANNED_LIBRARIES = (
    ("work", "工作"),
    ("logical", "逻辑库"),  # 只有配置方案、不对应任何目录：逻辑库（目录摄取已下线，不再有目录库）
)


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
    assert access.authorised_ids() == {"diary", "uploaded_lib"}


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


def test_amain_shares_one_registry_between_catalog_and_read_gate(main_module):
    tree = _amain_tree(main_module)

    (registry_build,) = _calls_named(tree, "_build_library_registry")
    assert _calls_named(tree, "_build_ingest_scheduler") == []  # 目录摄取调度已下线
    (access_build,) = _calls_named(tree, "_build_library_access")
    (gate_build,) = _calls_named(tree, "LibraryReadGate")

    assigned = [
        target.id for node in ast.walk(tree) if isinstance(node, ast.Assign)
        and node.value is registry_build for target in node.targets
    ]
    assert assigned == ["library_registry"]
    gate_keywords = {kw.arg: ast.unparse(kw.value) for kw in gate_build.keywords}
    assert ast.unparse(access_build.args[1]) == "library_registry"
    assert gate_keywords == {"is_authorised": "library_access.is_authorised",
                             "diary_dir": "_DATA_ROOT / 'diary'"}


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
