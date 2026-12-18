"""敏感来源治理控制面（storage/sensitive_sources）：只定位与登记，不执行任何破坏性动作。

只使用 tmp_path 合成数据根与替身定位器/灵魂数据源，不连数据库、不读真实 data/。
请求账本与屏障走真实的 deletion_control（flock，Linux/WSL 才有 fcntl）。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from src.storage import deletion_control, diary_source
from src.storage import governance as durable
from src.storage.sensitive_sources import (
    SensitiveGovernance,
    managed_assets,
    normalize_scope,
)

SECRET = "SECRET-BODY-不可外泄"


def found(assets=(), *, events=(), paths=(), docs=()):
    return {
        "assets": list(assets),
        "matched": {
            "source_event_ids": set(events),
            "source_paths": set(paths),
            "doc_ids": set(docs),
        },
    }


class FakeLocator:
    """替身 PG 定位器：返回预置结果（或抛预置异常），记录调用；本身没有任何写方法。"""

    def __init__(self, conversation=None, event_copies=None, documents=None):
        self.data = {"conversation": conversation, "event_copies": event_copies,
                     "documents": documents}
        self.calls = []

    def _answer(self, name, *args):
        self.calls.append((name, *args))
        value = self.data[name]
        if isinstance(value, Exception):
            raise value
        return value if value is not None else found()

    def conversation(self, event_ids):
        return self._answer("conversation", list(event_ids))

    def event_copies(self, event_ids, paths):
        return self._answer("event_copies", list(event_ids), list(paths))

    def documents(self, paths, doc_ids):
        return self._answer("documents", list(paths), list(doc_ids))


def event_ref(event_id):
    return {"kind": "event", "event_id": event_id}


def diary_ref(path, version):
    return {"kind": "diary", "source_path": path, "source_version": version,
            "coordinate_system": "utf8-surrogateescape-char-v1",
            "source_start": 0, "source_end": 5}


def paragraph(*, file="values.md", start=0, end=10, text_hash="hash", lineage="known",
              added=(), inherited=()):
    """灵魂段落替身：故意带上正文与标题，用来证明治理结果从不复制它们。"""
    return {
        "file": file,
        "target": {"version": "v1", "start": start, "end": end, "text_hash": text_hash,
                   "coordinate_system": "unicode-char-v1"},
        "content": SECRET, "heading": SECRET, "lineage": lineage,
        "added_refs": list(added),
        "inherited_refs": [{"source_refs": list(group)} for group in inherited],
    }


CHUNK_ASSETS = [
    {"kind": "event", "id": "evt_1", "state": "immutable", "event_type": "message"},
    {"kind": "conversation_chunk", "id": "evt_1", "state": "located", "count": 3},
    {"kind": "conversation_vector", "id": "evt_1", "space_id": "sp_a", "state": "located",
     "count": 3},
    {"kind": "conversation_vector", "id": "evt_1", "space_id": "sp_b", "state": "located",
     "count": 2},
]


@pytest.fixture
def root(tmp_path):
    path = tmp_path / "data"
    path.mkdir()
    return path


def governance_for(root, *, locator=None, soul=lambda: []):
    return SensitiveGovernance(
        root, locator=locator if locator is not None else FakeLocator(), soul_paragraphs=soul)


def capture_diary(root, tmp_path, name, text):
    """真实走日记账本：写源文件、领取并提交过渡，得到一个版本快照资产。"""
    diary_dir = tmp_path / "diary"
    diary_dir.mkdir(exist_ok=True)
    (diary_dir / name).write_text(text, encoding="utf-8")
    transition = diary_source.claim_diary(root, diary_dir, name, "soul")
    diary_source.save_diary_transition(root, {**transition, "status": "committed"},
                                       committed=True)
    return transition["source_version"]


def tree(root):
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file()}


# ------------------------------------------------------------------ 范围归一


def test_scope_is_normalized_sorted_deduplicated_and_ignores_unknown_keys():
    scope = normalize_scope({
        "source_event_ids": [" evt_b ", "evt_a", "evt_a", ""],
        "source_paths": ["./notes\\a.md", "notes/a.md", "2026-12-01.md"],
        "doc_ids": "doc_1",
        "source_versions": ["a" * 64],
        "unknown": 1,
    })

    assert scope == {
        "source_event_ids": ["evt_a", "evt_b"],
        "source_paths": ["2026-12-01.md", "notes/a.md"],
        "doc_ids": ["doc_1"],
        "source_versions": ["a" * 64],
    }


@pytest.mark.parametrize("scope", [
    None, [], "evt_1", {}, {"source_event_ids": []},
    {"unknown": ["x"]},  # 只有未知键 = 没有可治理的来源
    {"source_versions": ["a" * 64]},  # 版本只是收窄条件，不能单独成为范围
    {"source_event_ids": [1]}, {"source_event_ids": {"a": 1}}, {"source_paths": [None]},
    {"source_paths": ["../secret.md"]}, {"source_paths": ["a/../b.md"]},
    {"source_event_ids": ["evt\n1"]}, {"source_event_ids": ["x" * 513]},
    {"source_event_ids": [f"evt_{i}" for i in range(1001)]},
])
def test_invalid_scope_is_rejected(scope):
    with pytest.raises(ValueError, match="^invalid_scope$"):
        normalize_scope(scope)


@pytest.mark.parametrize("version", ["abc", "A" * 64, "g" * 64, "a" * 63, "a" * 65])
def test_source_versions_must_be_sha256_hex(version):
    with pytest.raises(ValueError, match="^invalid_source_version$"):
        normalize_scope({"source_event_ids": ["evt_1"], "source_versions": [version]})


# ------------------------------------------------------------------ 计划（只读定位）


def test_plan_lists_every_copy_by_id_and_count_and_never_carries_text(root):
    locator = FakeLocator(
        conversation=found(CHUNK_ASSETS, events={"evt_1"}),
        event_copies=found([{"kind": "ingest_event", "id": "notes/a.md",
                             "state": "immutable", "count": 1}], paths={"notes/a.md"}))
    soul = lambda: [paragraph(start=0, end=40, text_hash="p1", added=[event_ref("evt_1")])]  # noqa: E731

    plan = governance_for(root, locator=locator, soul=soul).plan({"source_event_ids": ["evt_1"]})

    assert [(a["kind"], a.get("space_id")) for a in plan["assets"]] == [
        ("event", None), ("conversation_chunk", None), ("conversation_vector", "sp_a"),
        ("conversation_vector", "sp_b"), ("ingest_event", None), ("soul_paragraph", None)]
    soul_asset = plan["assets"][-1]
    assert soul_asset["id"] == "values.md:0:40:p1"
    assert soul_asset["state"] == "needs_review"
    assert plan["status"] == "needs_review"
    assert plan["unmatched"] == [] and plan["uncertain"] == []
    assert plan["hard_delete_available"] is False
    assert plan["hard_delete_reason"] == "hard_delete_unavailable"
    assert SECRET not in json.dumps(plan, ensure_ascii=False)


def test_preview_counts_each_kind_by_the_located_rows(root):
    locator = FakeLocator(conversation=found(CHUNK_ASSETS, events={"evt_1"}))

    preview = governance_for(root, locator=locator).preview({"source_event_ids": ["evt_1"]})

    assert preview["counts"] == {"event": 1, "conversation_chunk": 3, "conversation_vector": 5}


def test_plan_is_no_match_only_when_every_lookup_succeeded_and_found_nothing(root):
    plan = governance_for(root).plan({
        "source_event_ids": ["evt_x"], "source_paths": ["2026-12-01.md"], "doc_ids": ["doc_x"]})

    assert plan["status"] == "no_match"
    assert plan["assets"] == [] and plan["uncertain"] == []
    assert plan["unmatched"] == [
        {"kind": "source_event_id", "id": "evt_x"},
        {"kind": "source_path", "id": "2026-12-01.md"},
        {"kind": "doc_id", "id": "doc_x"},
    ]


def test_a_failed_lookup_is_uncertain_not_empty_and_never_leaks_the_error_text(root):
    locator = FakeLocator(conversation=RuntimeError("dsn=postgresql://u:hunter2@h/db"))

    plan = governance_for(root, locator=locator).plan({"source_event_ids": ["evt_1"]})

    assert plan["uncertain"] == [{"kind": "conversation", "reason": "RuntimeError"}]
    assert plan["status"] == "needs_review"
    assert plan["unmatched"] == []  # 查询失败时不能宣称「没有匹配」
    assert "hunter2" not in json.dumps(plan)


def test_missing_locator_and_soul_source_are_reported_as_uncertain(root):
    plan = SensitiveGovernance(root).plan({"source_event_ids": ["evt_1"]})

    assert [(u["kind"], u["reason"]) for u in plan["uncertain"]] == [
        ("conversation", "locator_unavailable"), ("event_copies", "locator_unavailable"),
        ("soul", "soul_unavailable")]
    assert plan["status"] == "needs_review"


def test_unreadable_diary_ledger_is_uncertain(root):
    (root / "state").mkdir()
    (root / "state" / "diary_versions.json").write_text("{not json", encoding="utf-8")

    plan = governance_for(root).plan({"source_paths": ["2026-12-01.md"]})

    assert {"kind": "diary_versions", "reason": "StateUnreadable"} in plan["uncertain"]
    assert plan["status"] == "needs_review"


# ------------------------------------------------------------------ 日记与知识库


def test_diary_path_locates_the_snapshots_and_asks_for_the_diary_document(root, tmp_path):
    version = capture_diary(root, tmp_path, "2026-12-01.md", "日记正文")
    capture_diary(root, tmp_path, "2026-12-02.md", "不在范围内的另一天")
    document = {"kind": "knowledge_document", "id": "diary_2026-12-01", "state": "located",
                "library_id": "diary"}
    locator = FakeLocator(documents=found([document], docs={"diary_2026-12-01"}))

    plan = governance_for(root, locator=locator).plan({"source_paths": ["2026-12-01.md"]})

    assert ("documents", ["2026-12-01.md"], ["diary_2026-12-01"]) in locator.calls
    snapshots = [a for a in plan["assets"] if a["kind"] == "diary_snapshot"]
    assert [(a["source_path"], a["source_version"], a["snapshot_state"], a["state"])
            for a in snapshots] == [("2026-12-01.md", version, "available", "located")]
    assert document in plan["assets"]
    assert plan["unmatched"] == []
    assert "日记正文" not in json.dumps(plan, ensure_ascii=False)


def test_diary_document_id_scope_reaches_the_same_snapshots(root, tmp_path):
    version = capture_diary(root, tmp_path, "2026-12-01.md", "日记正文")
    locator = FakeLocator()

    plan = governance_for(root, locator=locator).plan({"doc_ids": ["diary_2026-12-01"]})

    assert ("documents", ["2026-12-01.md"], ["diary_2026-12-01"]) in locator.calls
    assert [a["source_version"] for a in plan["assets"] if a["kind"] == "diary_snapshot"] == [
        version]
    assert plan["unmatched"] == []  # 快照命中就算这个文档 id 有对应来源


def test_source_versions_narrow_only_the_version_addressed_assets(root, tmp_path):
    first = capture_diary(root, tmp_path, "2026-12-01.md", "第一版")
    second = capture_diary(root, tmp_path, "2026-12-01.md", "第二版")
    governance = governance_for(root)

    narrowed = governance.plan({"source_paths": ["2026-12-01.md"], "source_versions": [second]})
    everything = governance.plan({"source_paths": ["2026-12-01.md"]})

    assert [a["source_version"] for a in narrowed["assets"]
            if a["kind"] == "diary_snapshot"] == [second]
    assert sorted(a["source_version"] for a in everything["assets"]
                  if a["kind"] == "diary_snapshot") == sorted([first, second])


# ------------------------------------------------------------------ 灵魂段落


def test_soul_paragraphs_are_matched_by_source_identity_and_reported_without_text(root):
    version = "b" * 64
    paragraphs = [
        paragraph(start=0, end=20, text_hash="p1", added=[event_ref("evt_1")]),
        paragraph(start=21, end=40, text_hash="p2",
                  inherited=[[diary_ref("2026-12-01.md", version)]]),
        paragraph(start=41, end=60, text_hash="p3", added=[event_ref("evt_other")]),
        paragraph(start=61, end=80, text_hash="p4", lineage="unknown"),
        paragraph(start=81, end=90, text_hash="p5", lineage="mixed", added=[event_ref("evt_1")]),
        paragraph(start=0, end=0, text_hash="empty", lineage="unknown"),
    ]

    plan = governance_for(root, soul=lambda: paragraphs).plan(
        {"source_event_ids": ["evt_1"], "source_paths": ["2026-12-01.md"]})

    soul = [a for a in plan["assets"] if a["kind"] == "soul_paragraph"]
    assert [a["id"] for a in soul] == ["values.md:0:20:p1", "values.md:21:40:p2",
                                       "values.md:81:90:p5"]
    assert {a["state"] for a in soul} == {"needs_review"}
    # 无关且血缘已知的段落不出现；血缘不足的无法证明无关，列为不确定；空段落忽略
    assert plan["uncertain"] == [{"kind": "soul_paragraph", "id": "values.md:61:80:p4",
                                  "file": "values.md", "lineage": "unknown",
                                  "reason": "lineage_unproven"}]
    assert SECRET not in json.dumps(plan, ensure_ascii=False)


def test_source_versions_also_narrow_diary_references_in_the_soul(root):
    version = "b" * 64
    paragraphs = [paragraph(start=0, end=20, text_hash="p2",
                            inherited=[[diary_ref("2026-12-01.md", version)]])]
    governance = governance_for(root, soul=lambda: paragraphs)

    hit = governance.plan({"source_paths": ["2026-12-01.md"], "source_versions": [version]})
    miss = governance.plan({"source_paths": ["2026-12-01.md"], "source_versions": ["c" * 64]})

    assert [a["kind"] for a in hit["assets"]] == ["soul_paragraph"]
    assert [a["kind"] for a in miss["assets"]] == []


def test_a_failing_soul_source_is_uncertain(root):
    def broken():
        raise OSError("soul unreadable /secret/path")

    plan = governance_for(root, soul=broken).plan({"source_event_ids": ["evt_1"]})

    assert {"kind": "soul", "reason": "OSError"} in plan["uncertain"]
    assert "secret/path" not in json.dumps(plan)


def test_the_assembly_feeds_governance_from_the_real_committed_soul_without_its_text(root):
    # 装配根的灵魂段落来源读真实的已提交账本（soul_versions + soul/*.md）：
    # 形态必须与治理期望的一致，且只出 id 与来源引用，不带段落正文。
    import src.main as main
    from src.soul import operations as soul_operations

    body = f"{SECRET}，引用了一条消息。\n\n这一段没有任何来源记录。"
    first, second = (p["target"] for p in soul_operations.paragraphs(body, "v1"))
    key = f"{first['start']}:{first['end']}:{first['text_hash']}"
    durable.write_bytes(root, "soul/values.md", body.encode("utf-8"))
    durable.write_state(root, "soul_versions", {"operations": {}, "current": {"values.md": {
        "version": "v1", "content_hash": durable.digest(body),
        "metadata": {key: {"lineage": "known", "added_refs": [event_ref("evt_1")],
                           "inherited_refs": []}}}}})
    source = main._soul_paragraph_source(SimpleNamespace(root=root))

    plan = governance_for(root, soul=source).plan({"source_event_ids": ["evt_1"]})

    assert plan["assets"] == [{
        "kind": "soul_paragraph", "id": f"values.md:{first['start']}:{first['end']}:{first['text_hash']}",
        "file": "values.md", "lineage": "known", "state": "needs_review", "matched_refs": 1}]
    # 第二段没有来源记录（血缘未知），无法证明与选定来源无关；缺失的其他灵魂文件是空段落，被忽略
    assert plan["uncertain"] == [{
        "kind": "soul_paragraph",
        "id": f"values.md:{second['start']}:{second['end']}:{second['text_hash']}",
        "file": "values.md", "lineage": "unknown", "reason": "lineage_unproven"}]
    assert plan["unmatched"] == []
    assert SECRET not in json.dumps(plan, ensure_ascii=False)


def test_the_assembly_builds_the_locator_from_the_storage_settings(root, monkeypatch):
    import src.main as main
    from src.storage import pg_source_locator

    built = []

    class Locator:
        def __init__(self, dsn, *, schema="public"):
            built.append((dsn, schema))

        def conversation(self, event_ids):
            return found([{"kind": "event", "id": "evt_1", "state": "immutable"}],
                         events=event_ids)

        def event_copies(self, event_ids, paths):
            return found()

    monkeypatch.setattr(pg_source_locator, "PgSourceLocator", Locator)
    monkeypatch.setattr(main, "_DATA_ROOT", root)
    settings = SimpleNamespace(dsn="postgresql://db.invalid/app", schema="s_1")

    service, inventory = main._sensitive_sources(settings, SimpleNamespace(soul_operations=None))

    assert built == [("postgresql://db.invalid/app", "s_1")]
    assert service.plan({"source_event_ids": ["evt_1"]})["assets"] == [
        {"kind": "event", "id": "evt_1", "state": "immutable"}]
    assert {"database_table", "store"} <= {item["kind"] for item in inventory()}


def test_a_locator_that_cannot_be_built_degrades_to_uncertain_instead_of_blocking_startup(
        root, monkeypatch):
    import src.main as main
    from src.storage import pg_source_locator

    def broken(*args, **kwargs):
        raise OSError("database down, password=hunter2")

    monkeypatch.setattr(pg_source_locator, "PgSourceLocator", broken)
    monkeypatch.setattr(main, "_DATA_ROOT", root)
    settings = SimpleNamespace(dsn="postgresql://db.invalid/app", schema="s_1")

    service, _inventory = main._sensitive_sources(settings, SimpleNamespace(soul_operations=None))
    plan = service.plan({"source_event_ids": ["evt_1"]})

    assert {"kind": "conversation", "reason": "locator_unavailable"} in plan["uncertain"]
    assert plan["status"] == "needs_review"
    assert "hunter2" not in json.dumps(plan)


def test_soul_is_not_consulted_for_a_document_only_scope(root):
    consulted = []

    def soul():
        consulted.append(1)
        return []

    plan = governance_for(root, soul=soul).plan({"doc_ids": ["doc_1"]})

    assert consulted == [] and plan["status"] == "no_match"


# ------------------------------------------------------------------ 提交


def payload(**overrides):
    return {"confirm": True, "request_id": "req_1", "scope": {"source_event_ids": ["evt_1"]},
            **overrides}


@pytest.mark.parametrize(("body", "code"), [
    ({"request_id": "r", "scope": {"source_event_ids": ["e"]}}, "confirm_required"),
    ({"confirm": True, "scope": {"source_event_ids": ["e"]}}, "invalid_request_id"),
    ({"confirm": True, "request_id": "  ", "scope": {"source_event_ids": ["e"]}},
     "invalid_request_id"),
    ({"confirm": True, "request_id": "x" * 201, "scope": {"source_event_ids": ["e"]}},
     "invalid_request_id"),
    ({"confirm": True, "request_id": "r", "scope": {"source_event_ids": ["e"]},
      "mode": "hard_delete"}, "hard_delete_unavailable"),
    ({"confirm": True, "request_id": "r", "scope": {}}, "invalid_scope"),
    ({"confirm": True, "request_id": "r", "scope": {"unknown": ["x"]}}, "invalid_scope"),
])
def test_submit_validates_before_anything_is_recorded(root, body, code):
    with pytest.raises(ValueError, match=f"^{code}$"):
        governance_for(root).submit(body)

    assert deletion_control.current_generation(root) == 0
    assert tree(root) == {}


def test_submit_records_the_request_and_changes_nothing_else(root, tmp_path):
    capture_diary(root, tmp_path, "2026-12-01.md", "日记正文")
    locator = FakeLocator(conversation=found(CHUNK_ASSETS, events={"evt_1"}))
    governance = governance_for(root, locator=locator)
    before = tree(root)

    record = governance.submit(payload(
        scope={"source_event_ids": ["evt_1"], "source_paths": ["2026-12-01.md"]}))

    assert record["status"] == "located"
    assert record["destructive_actions"] == 0
    assert record["generation"] == 1
    assert [a["kind"] for a in record["assets"]][:2] == ["event", "conversation_chunk"]
    assert deletion_control.load(root)["barrier"] == {"active": True, "request_id": "req_1"}
    after = tree(root)
    changed = {name for name in after if before.get(name) != after[name]}
    # 屏障账本及其锁文件之外，不得有任何文件（事件、日记、灵魂、快照）被改写
    assert changed <= {"state/deletion_control.json", "state/deletion_control.lock"}
    assert {name for name in before if name not in after} == set()


def test_submit_never_reports_completed(root):
    cases = [
        FakeLocator(conversation=found(CHUNK_ASSETS, events={"evt_1"})),  # located
        FakeLocator(),  # no_match
        FakeLocator(conversation=RuntimeError("down")),  # needs_review
    ]
    statuses = [governance_for(root, locator=locator).submit(payload(request_id=f"req_{i}"))["status"]
                for i, locator in enumerate(cases)]

    assert statuses == ["located", "no_match", "needs_review"]


def test_the_request_ledger_never_stores_source_text(root):
    soul = lambda: [paragraph(start=0, end=40, text_hash="p1", added=[event_ref("evt_1")])]  # noqa: E731
    locator = FakeLocator(conversation=found(CHUNK_ASSETS, events={"evt_1"}))

    governance_for(root, locator=locator, soul=soul).submit(payload(reason="用户备注"))

    raw = (root / "state" / "deletion_control.json").read_text(encoding="utf-8")
    assert SECRET not in raw
    assert "values.md:0:40:p1" in raw  # 只留标识


def test_submit_replay_is_idempotent_and_a_different_scope_conflicts(root):
    governance = governance_for(root, locator=FakeLocator(
        conversation=found(CHUNK_ASSETS, events={"evt_1"})))

    first = governance.submit(payload())
    second = governance.submit(payload())

    assert second == first
    assert deletion_control.current_generation(root) == 1
    with pytest.raises(ValueError, match="^request_id_reused$"):
        governance.submit(payload(scope={"source_event_ids": ["evt_2"]}))
    assert deletion_control.current_generation(root) == 1
    assert governance.submit(payload(request_id="req_2"))["generation"] == 2


def test_an_undo_that_lands_while_a_submit_is_locating_is_not_overwritten(root):
    governance = governance_for(root)
    evaluate = governance._evaluate

    def undo_then_evaluate(request_id, plan, **kwargs):
        governance.undo(request_id)  # 另一个请求在定位结果写回之前撤销了它
        return evaluate(request_id, plan, **kwargs)

    governance._evaluate = undo_then_evaluate

    with pytest.raises(ValueError, match="^request_revoked$"):
        governance.submit(payload())

    assert deletion_control.read_request(root, "req_1")["status"] == "revoked"
    assert deletion_control.load(root)["barrier"] == {"active": False, "request_id": None}


# ------------------------------------------------------------------ 状态 / 重试 / 撤销


def test_retry_relocates_from_the_recorded_scope(root):
    locator = FakeLocator()
    governance = governance_for(root, locator=locator)
    assert governance.submit(payload())["status"] == "no_match"
    locator.data["conversation"] = found(CHUNK_ASSETS, events={"evt_1"})

    retried = governance.retry("req_1")

    assert retried["status"] == "located"
    assert retried["unmatched"] == []
    assert retried["generation"] == 1  # 重试不新开屏障代际
    assert deletion_control.current_generation(root) == 1


def test_a_retry_racing_an_undo_cannot_bring_the_revoked_request_back(root):
    locator = FakeLocator()
    governance = governance_for(root, locator=locator)
    governance.submit(payload())
    locator.data["conversation"] = found(CHUNK_ASSETS, events={"evt_1"})
    plan = governance.plan

    def locate_then_undo(scope):
        result = plan(scope)
        governance.undo("req_1")  # 重新定位期间，另一个请求撤销了它
        return result

    governance.plan = locate_then_undo

    with pytest.raises(ValueError, match="^request_revoked$"):
        governance.retry("req_1")

    record = deletion_control.read_request(root, "req_1")
    assert record["status"] == "revoked"
    assert record["assets"] == []  # 迟到的评估结果没有写进已撤销的请求
    assert deletion_control.load(root)["barrier"] == {"active": False, "request_id": None}


def test_undo_revokes_the_request_and_releases_the_barrier(root):
    governance = governance_for(root, locator=FakeLocator(
        conversation=found(CHUNK_ASSETS, events={"evt_1"})))
    governance.submit(payload())

    undone = governance.undo("req_1")

    assert undone["status"] == "revoked"
    assert deletion_control.load(root)["barrier"] == {"active": False, "request_id": None}
    assert deletion_control.current_generation(root) == 1  # 代际单调，不回退
    assert governance.undo("req_1")["status"] == "revoked"  # 幂等


def test_undoing_an_older_request_keeps_the_newer_requests_barrier(root):
    governance = governance_for(root)
    governance.submit(payload(request_id="req_old"))
    governance.submit(payload(request_id="req_new"))

    governance.undo("req_old")
    assert deletion_control.load(root)["barrier"] == {"active": True, "request_id": "req_new"}

    governance.undo("req_new")
    assert deletion_control.load(root)["barrier"] == {"active": False, "request_id": None}


# ------------------------------------------------------------------ 受管理资产盘点


def test_managed_assets_cover_the_current_stores(tmp_path):
    root = tmp_path / "data"
    (root / "state").mkdir(parents=True)
    (root / "state" / "deletion_control.json").write_text("{}", encoding="utf-8")
    (root / "state" / ".x.pending").write_text("", encoding="utf-8")
    (root / "diary_versions").mkdir()
    (root / "assets").mkdir()

    items = managed_assets(root)

    paths = {item["relative_path"] for item in items if "relative_path" in item}
    assert {"state/deletion_control.json", "state/diary_versions.json",
            "state/session_snapshot.json", "state/.x.pending", "diary_versions",
            "assets"} <= paths
    states = {item["relative_path"]: item["state"] for item in items if "relative_path" in item}
    assert states["state/deletion_control.json"] == "available"
    assert states["state/diary_versions.json"] == "missing"
    tables = {item["table"] for item in items if item["kind"] == "database_table"}
    assert {"events", "conversation_messages", "conversation_chunks",
            "conversation_chunk_vectors", "conversation_vector_rejects", "knowledge_documents",
            "knowledge_chunks", "knowledge_chunk_vectors"} <= tables
    assert all(item["disposal"] == "pending" for item in items)
