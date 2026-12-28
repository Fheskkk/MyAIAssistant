"""库级 AI 访问授权（src.knowledge.access）：目录并集、首次初始化、读写与并发冲突。

写法与 tests/unit/test_brand_names.py 同款：只用 tmp_path 合成数据根。
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from loguru import logger

from src.knowledge import access as access_unit
from src.knowledge.access import (
    AccessRevisionConflict,
    AccessUnavailable,
    CatalogUnavailable,
    LibraryAccess,
    LibraryCatalog,
    UnknownLibrary,
)
from src.storage import governance as durable


def _plan(library_id, name):
    from types import SimpleNamespace

    return SimpleNamespace(library_id=library_id, name=name)


def _catalog(*, plans=None, registry=None, pg_ids=None):
    return LibraryCatalog(
        plans=lambda: dict(plans or {}),
        registry=lambda: dict(registry or {}),
        pg_library_ids=lambda: list(pg_ids or []),
    )


# --------------------------------------------------------------- LibraryCatalog


def test_catalog_unions_plans_registry_diary_and_pg_ids():
    catalog = _catalog(
        plans={"home": _plan("home", "家"), "work": _plan("work", "工作")},
        registry={"notes": {"name": "笔记", "path": "notes", "retired": False}},
        pg_ids=["uploaded_lib"],
    )

    libraries = catalog.libraries()

    assert libraries == {
        "home": "家",
        "work": "工作",
        "notes": "笔记",
        "diary": "日记",
        "gallery": "图库",
        "uploaded_lib": "uploaded_lib",
    }


def test_catalog_excludes_retired_registry_libraries():
    catalog = _catalog(
        registry={"old": {"name": "旧库", "path": "old", "retired": True}},
    )

    assert "old" not in catalog.libraries()


def test_catalog_always_has_diary_and_gallery_but_never_default():
    catalog = _catalog(
        plans={"default": _plan("default", "默认知识库")},
        registry={"default": {"name": "默认知识库", "path": "default", "retired": False}},
        pg_ids=["default"],
    )
    libraries = catalog.libraries()
    assert libraries["diary"] == "日记"
    assert libraries["gallery"] == "图库"
    assert "default" not in libraries


@pytest.mark.parametrize("broken", ["plans", "registry", "pg_library_ids"])
def test_catalog_any_source_failure_raises_unavailable_not_partial(broken):
    sources = {
        "plans": lambda: {},
        "registry": lambda: {},
        "pg_library_ids": lambda: [],
    }

    def boom():
        raise RuntimeError("boom")

    sources[broken] = boom
    catalog = LibraryCatalog(**sources)

    with pytest.raises(CatalogUnavailable) as excinfo:
        catalog.libraries()
    assert excinfo.value.source == broken


# ----------------------------------------------------------------- ensure()


def test_ensure_creates_record_authorising_every_catalog_library(tmp_path):
    catalog = _catalog(plans={"work": _plan("work", "工作")},
                       registry={"notes": {"name": "笔记", "path": "notes", "retired": False}})
    access = LibraryAccess(tmp_path, catalog)

    status = access.ensure()

    assert status["status"] == "created"
    # A9a：内置图库是隐私面，首次初始化也不授权（产品默认「图库 AI 访问关闭」）。
    assert access.authorised_ids() == {"diary", "notes", "work"}
    assert access.is_authorised("gallery") is False
    on_disk = json.loads((tmp_path / "state" / "library_access.json").read_text(encoding="utf-8"))
    assert on_disk["updated_by"] == "init"
    assert on_disk["revision"] == 1
    assert on_disk["libraries"]["gallery"] == {"ai_access": False}
    assert all(
        row["ai_access"] is True
        for library_id, row in on_disk["libraries"].items()
        if library_id != "gallery"
    )


def test_ensure_is_a_noop_when_record_already_exists(tmp_path):
    catalog = _catalog(plans={"work": _plan("work", "工作")})
    access = LibraryAccess(tmp_path, catalog)
    access.ensure()

    # 目录后来新增一个库；record 已存在时 ensure() 不补它为已授权（新库默认未授权）。
    catalog_grown = _catalog(
        plans={"work": _plan("work", "工作"), "new_lib": _plan("new_lib", "新库")},
    )
    access_grown = LibraryAccess(tmp_path, catalog_grown)
    status = access_grown.ensure()

    assert status["status"] == "exists"
    assert "new_lib" not in access_grown.authorised_ids()
    assert "work" in access_grown.authorised_ids()


def test_ensure_never_raises_on_catalog_failure_and_builds_no_record(tmp_path):
    def boom():
        raise RuntimeError("pg down")

    catalog = LibraryCatalog(plans=lambda: {}, registry=lambda: {}, pg_library_ids=boom)
    access = LibraryAccess(tmp_path, catalog)

    status = access.ensure()

    assert status["status"] == "catalog_unavailable"
    assert not (tmp_path / "state" / "library_access.json").is_file()


def test_ensure_never_raises_when_lock_is_held(tmp_path, monkeypatch):
    import fcntl
    import os

    monkeypatch.setattr(access_unit, "_LOCK_RETRY_INTERVAL_S", 0.01)
    monkeypatch.setattr(access_unit, "_LOCK_RETRY_BUDGET_S", 0.05)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    fd = os.open(state_dir / "library_access.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        catalog = _catalog(plans={"work": _plan("work", "工作")})
        access = LibraryAccess(tmp_path, catalog)

        status = access.ensure()

        # 域锁争用是暂时失败：有自己的状态，装配根据此在进程内重试（与"记录需要人工
        # 处理"的 unavailable 分开）。
        assert status["status"] == "lock_contended"
        assert not (tmp_path / "state" / "library_access.json").is_file()
    finally:
        os.close(fd)


def test_lock_retry_interval_and_budget_are_read_when_the_lock_is_taken(tmp_path, monkeypatch):
    """_locked 在每次调用时读模块常量，而不是把它们在定义时绑成默认参数——否则上面那条
    锁争用用例里的 monkeypatch 不起作用，用例总要真等满 3 秒。假时钟 + 恒争用的域锁，
    不靠真实等待：间隔 0.25、预算 1.0（都是二进制精确小数）正好退避 4 次后放弃。"""
    clock = {"now": 100.0}
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += seconds

    @contextmanager
    def always_contended(_root, _name):
        raise BlockingIOError(11, "Resource temporarily unavailable")
        yield  # pragma: no cover — 让它成为生成器函数

    monkeypatch.setattr(access_unit, "time", SimpleNamespace(
        monotonic=lambda: clock["now"], sleep=fake_sleep))
    monkeypatch.setattr(access_unit.durable, "domain_lock", always_contended)
    monkeypatch.setattr(access_unit, "_LOCK_RETRY_INTERVAL_S", 0.25)
    monkeypatch.setattr(access_unit, "_LOCK_RETRY_BUDGET_S", 1.0)
    access = LibraryAccess(tmp_path, _catalog(plans={"work": _plan("work", "工作")}))

    status = access.ensure()

    assert status == {"status": "lock_contended"}
    assert sleeps == [0.25] * 4  # 缺省值 0.1 秒 x 3 秒预算会是 30 次 0.1


# ------------------------------------------- ensure()：形状不合法的记录不是"缺席"
#
# governance.read_state 对缺席文件返回 {"schema_version": 1}，对可解析的文件原样返回。
# 所以只有"仅含 schema_version"才等于缺席；libraries 缺失/null/列表/字符串的记录是被
# 改坏的记录：播种会把用户先前的撤销连同 revision 一起悄悄抹掉并全部授权（失败打开）。

# 手改过的 revision：缺席/None（按 0）与非负整数（bool 除外）合法，其余一律让记录"形状
# 不合法"——否则 view()/set_access 里的 int(...) 会抛 ValueError/TypeError，HTTP 层 500。
_BAD_REVISIONS = {
    "string": "abc", "list": [1], "object": {}, "negative": -1, "bool": True,
    "float": 1.5, "numeric-string": "3",
}

_UNUSABLE_RECORDS = [
    # 可解析、带 schema_version，但没有 libraries 对象：
    pytest.param({"schema_version": 1, "revision": 7, "libraries": None}, id="libraries-null"),
    pytest.param({"schema_version": 1, "revision": 7, "libraries": []}, id="libraries-list"),
    pytest.param({"schema_version": 1, "revision": 7, "libraries": "x"}, id="libraries-string"),
    pytest.param({"schema_version": 1, "revision": 7}, id="libraries-missing"),
    # libraries 合法，但 revision 不是非负整数：同样是被改坏的记录。
    *[
        pytest.param({"schema_version": 1, "revision": value,
                      "libraries": {"work": {"ai_access": True}}}, id=f"revision-{name}")
        for name, value in _BAD_REVISIONS.items()
    ],
    # 不可读（read_state 抛 StateUnreadable）：JSON 损坏、schema_version 不符。
    pytest.param(b"{ not json", id="broken-json"),
    pytest.param({"schema_version": 2, "libraries": {"work": {"ai_access": True}}},
                 id="wrong-schema-version"),
]


def _record_path(tmp_path):
    return tmp_path / "state" / "library_access.json"


def _write_record(tmp_path, body) -> bytes:
    """把 body 原样写成记录文件（绕过 write_state，用来造出手改/外来写入的形状）；
    bytes 原样写入，用来造出损坏的 JSON。"""
    _record_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    _record_path(tmp_path).write_bytes(raw)
    return raw


@pytest.mark.parametrize("record", _UNUSABLE_RECORDS)
def test_ensure_never_overwrites_a_record_it_cannot_use(tmp_path, record):
    raw = _write_record(tmp_path, record)
    access = LibraryAccess(tmp_path, _catalog(plans={"work": _plan("work", "工作")}))
    messages = []
    sink = logger.add(messages.append, level="ERROR", format="{message}")
    try:
        status = access.ensure()
    finally:
        logger.remove(sink)

    assert status["status"] == "unavailable"
    assert _record_path(tmp_path).read_bytes() == raw
    assert len(messages) == 1 and "知识库授权初始化" in messages[0]  # 只记一条错误
    # 读写面对这种记录一致失败关闭：没有授权，界面报 unavailable，写入被拒且不改文件。
    assert access.authorised_ids() == frozenset()
    view = access.view()
    assert view["state"] == "unavailable"
    assert all(row["ai_access"] is False for row in view["libraries"])
    with pytest.raises(AccessUnavailable):
        access.set_access("work", False, actor="user")
    assert _record_path(tmp_path).read_bytes() == raw


@pytest.mark.parametrize("seed_file", [False, True], ids=["file-absent", "schema-version-only"])
def test_ensure_still_seeds_when_the_record_is_absent_or_holds_only_the_schema_version(
        tmp_path, seed_file):
    if seed_file:
        _write_record(tmp_path, {"schema_version": 1})
    access = LibraryAccess(tmp_path, _catalog(plans={"work": _plan("work", "工作")}))

    status = access.ensure()

    assert status["status"] == "created"
    assert access.authorised_ids() == {"diary", "work"}
    assert access.view()["state"] == "ready"


@pytest.mark.parametrize("revision_fields, expected", [
    pytest.param({"revision": 0}, 0, id="zero"),
    pytest.param({"revision": 7}, 7, id="seven"),
    pytest.param({}, 0, id="missing"),
    pytest.param({"revision": None}, 0, id="null"),
])
def test_a_missing_or_non_negative_integer_revision_keeps_the_record_usable(
        tmp_path, revision_fields, expected):
    _write_record(tmp_path, {"schema_version": 1, **revision_fields, "libraries": {
        "home": {"ai_access": True}, "work": {"ai_access": True}}})
    access = LibraryAccess(tmp_path, _catalog(
        plans={"home": _plan("home", "家"), "work": _plan("work", "工作")}))

    view = access.view()
    assert (view["state"], view["revision"]) == ("ready", expected)
    assert access.authorised_ids() == {"home", "work"}
    assert access.ensure() == {"status": "exists"}

    updated = access.set_access("work", False, expected_revision=expected, actor="user")
    assert updated["revision"] == expected + 1
    assert access.is_authorised("work") is False


@pytest.mark.parametrize("foreign, expected", [
    pytest.param({"schema_version": 1, "revision": 7, "libraries": None}, "unavailable",
                 id="malformed"),
    pytest.param({"schema_version": 1, "revision": "abc",
                  "libraries": {"work": {"ai_access": True}}}, "unavailable",
                 id="bad-revision"),
    pytest.param(b"{ not json", "unavailable", id="unreadable"),
    pytest.param({"schema_version": 1, "revision": 4, "updated_by": "user",
                  "libraries": {"work": {"ai_access": False}}}, "exists", id="well-formed"),
])
def test_ensure_rechecks_the_record_under_the_domain_lock(tmp_path, monkeypatch, foreign, expected):
    """另一个进程在 ensure() 第一次读取（缺席）之后、拿到域锁之前写入了记录：
    锁内复查必须用同一条规则，不能把它当缺席覆盖。"""
    real_locked = access_unit._locked
    written = {}

    @contextmanager
    def locked_after_a_foreign_write(root, **kwargs):
        written["raw"] = _write_record(tmp_path, foreign)
        with real_locked(root, **kwargs):
            yield

    monkeypatch.setattr(access_unit, "_locked", locked_after_a_foreign_write)
    access = LibraryAccess(tmp_path, _catalog(plans={"work": _plan("work", "工作")}))

    status = access.ensure()

    assert status["status"] == expected
    assert _record_path(tmp_path).read_bytes() == written["raw"]


# ------------------------------------------------------------ authorised_ids / view


def test_authorised_ids_empty_when_record_missing(tmp_path):
    access = LibraryAccess(tmp_path, _catalog())
    assert access.authorised_ids() == frozenset()
    assert access.is_authorised("work") is False
    assert access.is_authorised("default") is False


def test_view_pending_before_init_has_every_library_unauthorised(tmp_path):
    catalog = _catalog(plans={"work": _plan("work", "工作")})
    access = LibraryAccess(tmp_path, catalog)

    view = access.view()

    assert view["state"] == "pending"
    assert view["revision"] == 0
    assert all(row["ai_access"] is False for row in view["libraries"])


def test_view_unavailable_when_catalog_fails():
    def boom():
        raise RuntimeError("boom")

    catalog = LibraryCatalog(plans=boom, registry=lambda: {}, pg_library_ids=lambda: [])
    access = LibraryAccess("/nonexistent", catalog)

    assert access.view() == {"state": "unavailable", "revision": 0, "libraries": []}


def test_view_sorts_diary_first_then_by_name(tmp_path):
    catalog = _catalog(
        plans={"zzz": _plan("zzz", "最后"), "aaa": _plan("aaa", "最先")},
    )
    access = LibraryAccess(tmp_path, catalog)
    access.ensure()

    ids = [row["library_id"] for row in access.view()["libraries"]]

    # default 已退役不在目录；diary 排第一，gallery 与自建库按展示名排。
    assert ids == ["diary", "gallery", "aaa", "zzz"]


def test_view_shows_exactly_what_authorised_ids_enforces(tmp_path):
    """手改记录里 ai_access 的非布尔值（"false"/1/"yes"）执行点一律不认（要求 is True）；
    界面不能把它们显示成已授权。"""
    _write_record(tmp_path, {"schema_version": 1, "revision": 2, "libraries": {
        "default": {"ai_access": True},
        "diary": {"ai_access": 1},
        "notes": {"ai_access": True},
        "work": {"ai_access": "yes"},
        "spare": {"ai_access": False},
    }})
    catalog = _catalog(
        plans={"work": _plan("work", "工作"), "spare": _plan("spare", "备用")},
        registry={"notes": {"name": "笔记", "path": "notes", "retired": False}},
    )
    access = LibraryAccess(tmp_path, catalog)

    view = access.view()
    authorised = access.authorised_ids()

    assert view["state"] == "ready"
    assert authorised == {"notes"}
    assert {row["library_id"] for row in view["libraries"]} == {
        "diary", "gallery", "notes", "work", "spare"}
    for row in view["libraries"]:
        assert row["ai_access"] is (row["library_id"] in authorised), row


def test_authorised_ids_skips_blank_and_padded_ids(tmp_path):
    """空白 id 不能进入已授权集合：PgKnowledgeRetriever._library_set 会 strip 并丢掉空串，
    空白 id 会把检索范围放宽成全库。带首尾空白的 id 同理（下游 strip 后会授权到
    is_authorised 认不出的库），一律不算。"""
    _write_record(tmp_path, {"schema_version": 1, "revision": 3, "libraries": {
        "": {"ai_access": True},
        "   ": {"ai_access": True},
        "　": {"ai_access": True},  # 全角空格：str.strip() 同样视为空白
        " work ": {"ai_access": True},
        "notes": {"ai_access": True},
    }})
    access = LibraryAccess(tmp_path, _catalog())

    assert access.authorised_ids() == {"notes"}
    for blank in ("", "   ", "　", None):
        assert access.is_authorised(blank) is False
    assert access.is_authorised("work") is False
    assert access.is_authorised(" notes ") is True  # 查询侧按 strip 归一，记录侧才是规范键


def test_retired_default_is_never_authorised_even_if_written_in_the_record(tmp_path):
    """default 已退役：旧记录/备份里残留 default: ai_access=True 也不算已授权，
    界面看不到它，也不能再对它开授权（UnknownLibrary）。"""
    _write_record(tmp_path, {"schema_version": 1, "revision": 2, "libraries": {
        "default": {"ai_access": True},
        "work": {"ai_access": True},
    }})
    access = LibraryAccess(tmp_path, _catalog(plans={"work": _plan("work", "工作")}))

    assert access.authorised_ids() == {"work"}
    assert access.is_authorised("default") is False
    view = access.view()
    assert "default" not in {row["library_id"] for row in view["libraries"]}
    with pytest.raises(UnknownLibrary) as excinfo:
        access.set_access("default", True, actor="user")
    assert excinfo.value.library_id == "default"


# --------------------------------------------------------------- set_access


def test_set_access_updates_ai_access_and_bumps_revision(tmp_path):
    catalog = _catalog(plans={"home": _plan("home", "家"), "work": _plan("work", "工作")})
    access = LibraryAccess(tmp_path, catalog)
    access.ensure()

    view = access.set_access("work", False, actor="user")

    row = next(item for item in view["libraries"] if item["library_id"] == "work")
    assert row["ai_access"] is False
    assert view["revision"] == 2
    assert access.is_authorised("work") is False
    assert access.is_authorised("diary") is True


def test_set_access_unknown_library_raises(tmp_path):
    catalog = _catalog(plans={"work": _plan("work", "工作")})
    access = LibraryAccess(tmp_path, catalog)
    access.ensure()

    with pytest.raises(UnknownLibrary) as excinfo:
        access.set_access("ghost", True, actor="user")
    assert excinfo.value.library_id == "ghost"


def test_set_access_revision_conflict(tmp_path):
    catalog = _catalog(plans={"work": _plan("work", "工作")})
    access = LibraryAccess(tmp_path, catalog)
    access.ensure()

    with pytest.raises(AccessRevisionConflict) as excinfo:
        access.set_access("work", False, expected_revision=99, actor="user")
    assert excinfo.value.current_revision == 1


def test_set_access_rejects_when_record_missing(tmp_path):
    catalog = _catalog(plans={"work": _plan("work", "工作")})
    access = LibraryAccess(tmp_path, catalog)  # 未 ensure()：记录不存在

    with pytest.raises(AccessUnavailable):
        access.set_access("work", False, actor="user")


def test_set_access_catalog_failure_raises_unavailable(tmp_path):
    def boom():
        raise RuntimeError("boom")

    catalog = LibraryCatalog(plans=lambda: {"work": _plan("work", "工作")},
                             registry=lambda: {}, pg_library_ids=boom)
    access = LibraryAccess(tmp_path, catalog)

    with pytest.raises(AccessUnavailable):
        access.set_access("work", False, actor="user")


def test_concurrent_set_access_never_loses_an_update(tmp_path):
    catalog = _catalog(plans={"home": _plan("home", "家"), "work": _plan("work", "工作")})
    access = LibraryAccess(tmp_path, catalog)
    access.ensure()
    errors = []

    def attempt(value):
        for _ in range(50):
            try:
                access.set_access("work", value, actor="user")
                return
            except durable.StateUnreadable:
                raise
            except AccessUnavailable:
                time.sleep(0.01)
        errors.append(value)

    threads = [threading.Thread(target=attempt, args=(flag,)) for flag in (True, False)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert not errors
    final = access.view()
    assert final["revision"] == 3  # ensure() 的一次 + 两次 set_access
