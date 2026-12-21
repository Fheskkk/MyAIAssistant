"""AI 文档区（笔记）存储语义：路径安全、配额、原子写、并发、回收站与清理。

只用合成数据与 ``tmp_path``：不读真实 ``data/``、不联网、不依赖 PG。
"""

from __future__ import annotations

import errno
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.notes import config, paths
from src.notes.errors import (
    BUSY_TEXT,
    DIRTY_DIR_TEXT,
    RESTORE_BROKEN_TEXT,
    RESTORE_MISMATCH_TEXT,
    TRASH_UNAVAILABLE_TEXT,
    Conflict,
    InvalidPath,
    NotFound,
    QuotaExceeded,
    Unavailable,
    UnsupportedType,
)
from src.notes.store import NotesStore


@pytest.fixture
def store(tmp_path) -> NotesStore:
    return NotesStore(tmp_path / "data")


# ---------------------------------------------------------------- 基础读写


def test_write_read_tree_list_roundtrip_with_chinese_and_spaces(store):
    store.write("周报/第 51 周 复盘.md", "# 第 51 周\n\n正文")
    store.write("总览.md", "总览")

    data = store.read("周报/第 51 周 复盘.md")
    assert data["content"] == "# 第 51 周\n\n正文"
    assert data["path"] == "周报/第 51 周 复盘.md"
    assert data["mtime"].endswith("+08:00")
    assert len(data["sha256"]) == 64

    tree = store.tree()
    assert tree["counts"]["files"] == 2 and tree["counts"]["dirs"] == 1
    # 目录在前、文件在后
    assert tree["children"][0]["type"] == "dir"
    assert tree["children"][0]["path"] == "周报"
    assert tree["children"][0]["children"][0]["path"] == "周报/第 51 周 复盘.md"

    listing = store.list_text("")
    assert "周报/" in listing
    assert "总览.md" in listing
    assert "（共 2 项）" in listing
    assert store.list_text("周报").splitlines()[0] == "目录：周报/"


def test_empty_document_area_is_not_created_by_reads(store):
    tree = store.tree()
    assert tree["children"] == []
    assert tree["counts"] == {"files": 0, "dirs": 0, "bytes": 0}
    assert store.list_text() == "（共 0 项）"
    assert not store.notes_root.exists()  # 读不建目录


def test_missing_file_is_not_found(store):
    with pytest.raises(NotFound):
        store.read("不存在.md")
    with pytest.raises(NotFound):
        store.read_text("不存在.md")


# ---------------------------------------------------------------- 路径安全


@pytest.mark.parametrize("bad", [
    "../x.md",
    "a/../../b.md",
    "/etc/passwd",
    "C:\\x.md",
    "\\\\host\\share\\x.md",
    "~/.ssh/x.md",
    "notes/../../x.md",
    "a//b.md",
    "./a.md",
    "a/./b.md",
    "",
    "   ",
])
def test_illegal_relative_paths_are_rejected(store, bad):
    with pytest.raises((InvalidPath, UnsupportedType)) as excinfo:
        store.write(bad, "x")
    # 拒绝文案不含用户输入的绝对路径
    message = str(excinfo.value)
    assert message
    if bad:
        assert bad not in message


def test_extension_must_be_markdown(store):
    with pytest.raises(UnsupportedType):
        store.write("x.txt", "x")
    with pytest.raises(UnsupportedType):
        store.write("x.md.exe", "x")
    with pytest.raises(UnsupportedType):
        store.read("x.txt")
    # 大写扩展名允许并规范化为小写
    store.write("x.MD", "内容")
    assert (store.notes_root / "x.md").is_file()


def test_hidden_reserved_and_trailing_dot_names(store):
    for bad in (".hidden.md", "CON.md", "nul.md", "a.", " a.md", "a "):
        with pytest.raises(InvalidPath):
            store.write(bad, "x")


def test_directory_name_cannot_end_with_markdown_suffix(store):
    with pytest.raises(InvalidPath):
        store.mkdir("周报.md")


def test_name_length_and_depth_limits(store):
    with pytest.raises(InvalidPath):
        store.write("啊" * (config.MAX_SEGMENT_CHARS + 1) + ".md", "x")
    ok = "/".join([f"d{i}" for i in range(config.MAX_DEPTH - 1)]) + "/f.md"
    store.write(ok, "6 层合题")
    too_deep = "/".join([f"d{i}" for i in range(config.MAX_DEPTH)]) + "/f.md"
    with pytest.raises(InvalidPath):
        store.write(too_deep, "7 层越界")


def test_symlink_file_and_dir_are_rejected(store, tmp_path):
    notes = tmp_path / "data" / "notes"
    notes.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    os.symlink(outside, notes / "link.md")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    os.symlink(outside_dir, notes / "dlink")

    with pytest.raises(InvalidPath):
        store.read("link.md")
    with pytest.raises(InvalidPath):
        store.list_text("dlink")
    with pytest.raises(InvalidPath):
        store.write("link.md", "覆盖")
    with pytest.raises(InvalidPath):
        store.delete("link.md")
    # 符号链接既不被列出，也不被计数
    assert outside.read_text(encoding="utf-8") == "secret"
    assert "link.md" not in store.list_text()
    assert store.tree()["counts"]["files"] == 0


def test_mount_point_escape_is_rejected(store, monkeypatch):
    monkeypatch.setattr(paths, "_device_matches", lambda actual, expected: False)
    with pytest.raises(InvalidPath):
        store.write("子目录/a.md", "x")


def test_casefold_collision_is_rejected(store):
    store.write("A.md", "one")
    with pytest.raises(Conflict):
        store.write("a.md", "two")


# ---------------------------------------------------------------- 配额


def test_single_write_and_file_size_limits(store, monkeypatch):
    with pytest.raises(QuotaExceeded) as excinfo:
        store.write("big.md", "x" * (config.MAX_WRITE_BYTES + 1))
    assert "上限" in str(excinfo.value)

    # 写满 256 KiB 后追加 1 字节越界（每段以换行结尾，append 不再补字节）
    chunk = "x" * (config.MAX_WRITE_BYTES - 1) + "\n"
    store.write("full.md", chunk)
    for _ in range(config.MAX_FILE_BYTES // config.MAX_WRITE_BYTES - 1):
        store.write("full.md", chunk, mode="append")
    assert (store.notes_root / "full.md").stat().st_size == config.MAX_FILE_BYTES
    with pytest.raises(QuotaExceeded):
        store.write("full.md", "y", mode="append")


def test_file_count_limit(store, monkeypatch):
    monkeypatch.setattr(config, "MAX_FILES", 2)
    store.write("a.md", "1")
    store.write("b.md", "2")
    with pytest.raises(QuotaExceeded) as excinfo:
        store.write("c.md", "3")
    assert "2 / 2" in str(excinfo.value)


def test_total_bytes_limit(store, monkeypatch):
    monkeypatch.setattr(config, "MAX_TOTAL_BYTES", 10)
    store.write("a.md", "1234")
    store.write("b.md", "12345")
    with pytest.raises(QuotaExceeded) as excinfo:
        store.write("c.md", "12")
    assert "已满" in str(excinfo.value)


def test_directory_count_limit(store, monkeypatch):
    monkeypatch.setattr(config, "MAX_DIRS", 2)
    with pytest.raises(QuotaExceeded):
        store.mkdir("a/b/c")


# ---------------------------------------------------------------- 原子写与并发


def test_atomic_write_failure_keeps_old_content_and_no_temp_left(store, monkeypatch):
    store.write("a.md", "old")

    def boom(*args, **kwargs):
        raise OSError(errno.ENOSPC, "no space")

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", boom)
        with pytest.raises(Unavailable):
            store.write("a.md", "new")
    assert store.read("a.md")["content"] == "old"
    leftovers = list(store.tmp_root.iterdir()) if store.tmp_root.is_dir() else []
    assert leftovers == []


def test_atomic_write_replaces_whole_file(store):
    store.write("a.md", "旧内容")
    store.write("a.md", "新内容")
    assert store.read("a.md")["content"] == "新内容"


def test_concurrent_writes_are_serialized(store):
    def worker(index: int) -> None:
        store.write(f"并发/{index}.md", "x" * 100)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, range(8)))

    assert store.tree()["counts"]["files"] == 8


def test_cross_process_lock_timeout_is_bounded(store, monkeypatch):
    import fcntl

    monkeypatch.setattr(config, "WRITE_LOCK_BUDGET_S", 0.05)
    monkeypatch.setattr(config, "LOCK_RETRY_INTERVAL_S", 0.01)
    state = store.root / "state"
    state.mkdir(parents=True, exist_ok=True)
    fd = os.open(state / "notes.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(Unavailable) as excinfo:
            store.write("a.md", "x")
        assert str(excinfo.value) == BUSY_TEXT
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ---------------------------------------------------------------- 移动/删除/恢复


def test_move_rejects_existing_target(store):
    store.write("a.md", "A")
    store.write("b.md", "B")
    with pytest.raises(Conflict):
        store.move("a.md", "b.md")
    store.move("a.md", "c.md")
    assert store.read("c.md")["content"] == "A"
    with pytest.raises(NotFound):
        store.read("a.md")


def test_delete_directory_requires_recursive_and_caps_subtree(store, monkeypatch):
    store.mkdir("周报")
    store.write("周报/a.md", "A")
    with pytest.raises(Conflict):
        store.delete("周报")

    monkeypatch.setattr(config, "DELETE_MAX_ENTRIES", 1)
    store.write("周报/b.md", "B")
    with pytest.raises(Conflict) as excinfo:
        store.delete("周报", recursive=True)
    assert "分批" in str(excinfo.value)


def test_delete_empty_directory_requires_recursive_message(store):
    store.mkdir("空目录")
    with pytest.raises(Conflict) as excinfo:
        store.delete("空目录")
    assert str(excinfo.value) == "目标是目录，删除目录需要 recursive=true"


def test_delete_and_restore_directory_tree(store):
    store.mkdir("周报")
    store.write("周报/a.md", "A")
    store.write("周报/b.md", "B")
    store.delete("周报", recursive=True)
    assert store.tree()["counts"]["files"] == 0
    assert not (store.notes_root / "周报").exists()

    message = store.restore("周报")
    assert "已恢复" in message
    assert store.read("周报/a.md")["content"] == "A"
    assert store.read("周报/b.md")["content"] == "B"


def test_delete_requires_explicit_true_not_string_false(store):
    store.mkdir("d")
    store.write("d/a.md", "A")
    with pytest.raises(Conflict):
        store.delete("d", recursive="false")


def test_restore_prefers_the_newest_record(store):
    store.write("a.md", "旧" * 4000)  # 触发覆盖快照
    store.write("a.md", "中间")
    store.delete("a.md")
    store.restore("a.md")
    assert store.read("a.md")["content"] == "中间"


def test_restore_refuses_when_target_exists(store):
    store.write("a.md", "A")
    store.delete("a.md")
    store.write("a.md", "新的")
    with pytest.raises(Conflict):
        store.restore("a.md")


def test_overwrite_snapshots_old_content_to_trash(store):
    old = "旧" * 4000  # > 8 KiB
    store.write("big.md", old)
    store.write("big.md", "新内容")
    snapshots = [
        item for item in store._trash_records() if item[1]["kind"] == "prewrite"
    ]
    assert snapshots, "覆盖大文件前必须先做快照"
    _, meta, record = snapshots[-1]
    assert meta["original_path"] == "big.md"
    assert (record / "payload" / "big.md").read_text(encoding="utf-8") == old
    assert store.read("big.md")["content"] == "新内容"


def test_prewrite_versions_are_capped(store, monkeypatch):
    monkeypatch.setattr(config, "PREWRITE_MAX_VERSIONS", 2)
    store.write("big.md", "a" * 9000)
    for index in range(4):
        store.write("big.md", f"{index}" * 9000)
    snapshots = [
        item for item in store._trash_records() if item[1]["kind"] == "prewrite"
    ]
    assert len(snapshots) == 2


# ---------------------------------------------------------------- 清理与编码


def test_trash_expires_after_retention_window(store):
    store.write("x.md", "1")
    store.delete("x.md")
    assert store._trash_records()
    store._clock = lambda: datetime.now(timezone.utc) + timedelta(
        days=config.TRASH_RETENTION_DAYS + 1)
    store.purge_now()
    assert store._trash_records() == []


def test_purge_interval_is_recorded(store):
    store.write("x.md", "1")
    state_path = store.root / "state" / "notes.json"
    assert state_path.is_file()
    payload = json.loads(state_path.read_text(encoding="utf-8"))
    assert payload["schema_version"] == 1
    assert payload["last_purge_at"]


def test_non_utf8_file_is_rejected(store):
    notes = store.notes_root
    notes.mkdir(parents=True, exist_ok=True)
    (notes / "gbk.md").write_bytes("中文".encode("gbk"))
    with pytest.raises(UnsupportedType) as excinfo:
        store.read("gbk.md")
    assert "UTF-8" in str(excinfo.value)


def test_crlf_is_normalized_and_nfc_is_applied(store):
    store.write("a.md", "第一行\r\n第二行")
    assert store.read("a.md")["content"] == "第一行\n第二行"
    store.write("cafe\u0301.md", "组合字符")
    assert (store.notes_root / "café.md").is_file()


def test_legacy_non_compliant_entries_are_invisible_and_not_counted(store):
    store.write("ok.md", "正文")
    notes = store.notes_root
    (notes / "foo.txt").write_text("legacy", encoding="utf-8")
    (notes / ".hidden.md").write_text("hidden", encoding="utf-8")
    (notes / ".git").mkdir()

    tree = store.tree()
    assert tree["counts"]["files"] == 1
    assert tree["counts"]["dirs"] == 0
    listing = store.list_text()
    assert "foo.txt" not in listing and "hidden" not in listing
    # 不影响继续写
    store.write("ok2.md", "正文")
    assert store.tree()["counts"]["files"] == 2


def test_read_text_paginates(store, monkeypatch):
    monkeypatch.setattr(config, "READ_MAX_LINES", 3)
    store.write("many.md", "\n".join(f"行{i}" for i in range(10)))
    first = store.read_text("many.md", 1, 3)
    assert "行0" in first and "行2" in first and "行3" not in first
    assert "start_line=4" in first
    tail = store.read_text("many.md", 9, 3)
    assert "行8" in tail and "行9" in tail
    assert "超出文件行数" in store.read_text("many.md", 99, 3)


def test_create_mode_refuses_to_overwrite(store):
    store.write("a.md", "A")
    with pytest.raises(Conflict):
        store.write("a.md", "B", mode="create")
    with pytest.raises(NotFound):
        store.write("missing.md", "B", mode="append")
    store.write("a.md", "B", mode="append")
    assert store.read("a.md")["content"] == "A\nB"


# ---------------------------------------------------------------- 类型/扩展名边界


def test_move_rejects_non_markdown_and_extension_mismatch(store):
    store.write("a.md", "A")
    store.mkdir("目录")
    store.write("目录/x.md", "X")
    notes = store.notes_root
    (notes / "foo.txt").write_text("ops", encoding="utf-8")
    (notes / "noext").write_text("ops", encoding="utf-8")
    (notes / "dir.md").mkdir()
    (notes / "dir.md" / "inner.md").write_text("inner", encoding="utf-8")

    for src, dst in [
        ("a.md", "a"),
        ("a.md", "b.txt"),
        ("foo.txt", "foo2.txt"),
        ("noext", "renamed.md"),
        ("目录", "目录.md"),
        ("dir.md", "dir2"),
    ]:
        with pytest.raises(InvalidPath):
            store.move(src, dst)
        assert (notes / src).exists(), (src, dst)
    assert not (notes / "a").exists()
    assert not (notes / "foo2.txt").exists()
    # 合法目标扩展名大写规范化为小写 .md
    store.move("a.md", "B.MD")
    assert (notes / "B.md").is_file()
    # 目录不能移进自己的子目录
    with pytest.raises(InvalidPath) as excinfo:
        store.move("目录", "目录/子目录")
    assert "子目录" in str(excinfo.value)
    assert (notes / "目录" / "x.md").is_file()
    # 目标父目录不存在（且不是子目录前缀情形）
    store.mkdir("已有")
    with pytest.raises(NotFound):
        store.move("B.md", "不存在/目标.md")
    assert (notes / "B.md").is_file()


def test_move_rejects_symlinks_special_files_and_unmanaged_dir_contents(store, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    notes = store.notes_root
    store.write("ok.md", "ok")
    os.symlink(outside, notes / "link.md")
    with pytest.raises(InvalidPath):
        store.move("link.md", "moved.md")
    assert outside.read_text(encoding="utf-8") == "secret"
    assert (notes / "link.md").is_symlink()

    store.mkdir("混合")
    store.write("混合/a.md", "A")
    (notes / "混合" / "ops.txt").write_text("ops", encoding="utf-8")
    with pytest.raises(InvalidPath) as excinfo:
        store.move("混合", "新位置")
    assert "不属于笔记工具" in str(excinfo.value)
    assert (notes / "混合" / "ops.txt").is_file()
    assert not (notes / "新位置").exists()

    if hasattr(os, "mkfifo"):
        os.mkfifo(notes / "pipe.md")
        with pytest.raises(InvalidPath):
            store.move("pipe.md", "pipe2.md")
        with pytest.raises(InvalidPath):
            store.delete("pipe.md")
        assert (notes / "pipe.md").exists()


def test_delete_rejects_unmanaged_entries_and_mixed_directories(store, tmp_path):
    notes = store.notes_root
    store.write("ok.md", "ok")
    (notes / "foo.txt").write_text("manual", encoding="utf-8")
    (notes / "noext").write_text("manual", encoding="utf-8")
    (notes / ".hidden.md").write_text("hidden", encoding="utf-8")
    (notes / "dir.md").mkdir()
    (notes / "dir.md" / "inner.md").write_text("inner", encoding="utf-8")
    store.mkdir("混合")
    store.write("混合/a.md", "A")
    (notes / "混合" / "manual.txt").write_text("manual", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    store.mkdir("带链接")
    store.write("带链接/a.md", "A")
    os.symlink(outside, notes / "带链接" / "link.md")
    store.mkdir("深层")
    (notes / "深层" / "sub.md").mkdir()

    for path, recursive in [
        ("foo.txt", False), ("noext", False), (".hidden.md", False),
        ("dir.md", True), ("混合", True), ("带链接", True), ("深层", True),
    ]:
        with pytest.raises(InvalidPath):
            store.delete(path, recursive=recursive)
    assert (notes / "foo.txt").is_file()
    assert (notes / ".hidden.md").is_file()
    assert (notes / "混合" / "manual.txt").is_file()
    assert (notes / "带链接" / "link.md").is_symlink()
    assert outside.read_text(encoding="utf-8") == "secret"
    assert store._trash_records() == []
    # 合规文件仍可正常删除
    store.delete("ok.md")
    assert store._trash_records()


def _make_trash_record(store, name, meta, *, payload_files=None, payload_dirs=()):
    record = store.trash_root / name
    (record / "payload").mkdir(parents=True)
    (record / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    for directory in payload_dirs:
        (record / "payload" / directory).mkdir(parents=True, exist_ok=True)
    for relative, content in (payload_files or {}).items():
        target = record / "payload" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return record


def test_restore_rejects_record_type_mismatch_and_corrupt_records(store, tmp_path):
    notes = store.notes_root
    # 目录 payload 被标成 .md 文件路径 → 类型不匹配
    _make_trash_record(store, "20261221T000001Z-aaaaaaaa", {
        "schema_version": 1, "kind": "delete", "original_path": "周报.md",
        "deleted_at": "2026-12-21T00:00:01+00:00", "files": 1, "bytes": 0,
    }, payload_dirs=("周报.md",))
    with pytest.raises(Conflict) as excinfo:
        store.restore("周报.md")
    assert str(excinfo.value) == RESTORE_MISMATCH_TEXT
    # 普通文件 payload 被标成目录路径 → 类型不匹配
    _make_trash_record(store, "20261221T000002Z-bbbbbbbb", {
        "schema_version": 1, "kind": "delete", "original_path": "资料",
        "deleted_at": "2026-12-21T00:00:02+00:00", "files": 1, "bytes": 1,
    }, payload_files={"资料": "x"})
    with pytest.raises(Conflict) as excinfo:
        store.restore("资料")
    assert str(excinfo.value) == RESTORE_MISMATCH_TEXT
    # prewrite 只针对文件：目录路径上的 prewrite 记录拒绝
    _make_trash_record(store, "20261221T000003Z-cccccccc", {
        "schema_version": 1, "kind": "prewrite", "original_path": "目录",
        "deleted_at": "2026-12-21T00:00:03+00:00", "files": 1, "bytes": 0,
    }, payload_dirs=("目录",))
    with pytest.raises(Conflict) as excinfo:
        store.restore("目录")
    assert str(excinfo.value) == RESTORE_MISMATCH_TEXT
    # 回收站里的 payload 是符号链接：拒绝且不跟随
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    record = store.trash_root / "20261221T000004Z-dddddddd"
    (record / "payload").mkdir(parents=True)
    (record / "meta.json").write_text(json.dumps({
        "schema_version": 1, "kind": "delete", "original_path": "link.md",
        "deleted_at": "2026-12-21T00:00:04+00:00", "files": 1, "bytes": 1,
    }), encoding="utf-8")
    os.symlink(outside, record / "payload" / "link.md")
    with pytest.raises(Conflict) as excinfo:
        store.restore("link.md")
    assert str(excinfo.value) == RESTORE_BROKEN_TEXT
    assert not (notes / "link.md").exists()
    assert outside.read_text(encoding="utf-8") == "secret"
    # 损坏记录（deleted_at 不可解析）拒绝且文案安全
    _make_trash_record(store, "20261221T000005Z-eeeeeeee", {
        "schema_version": 1, "kind": "delete", "original_path": "坏.md",
        "deleted_at": "not-a-time", "files": 1, "bytes": 1,
    }, payload_files={"坏.md": "x"})
    with pytest.raises(Conflict) as excinfo:
        store.restore("坏.md")
    assert str(excinfo.value) == RESTORE_BROKEN_TEXT
    assert str(store.notes_root) not in str(excinfo.value)


def test_restore_rejects_directory_payload_with_unmanaged_entries(store):
    _make_trash_record(store, "20261221T000001Z-aaaaaaaa", {
        "schema_version": 1, "kind": "delete", "original_path": "周报",
        "deleted_at": "2026-12-21T00:00:01+00:00", "files": 2, "bytes": 4,
    }, payload_files={"周报/a.md": "A", "周报/ops.txt": "ops"})
    with pytest.raises(Conflict) as excinfo:
        store.restore("周报")
    assert str(excinfo.value) == RESTORE_BROKEN_TEXT
    assert not (store.notes_root / "周报").exists()
    # 目录 payload 过深同样拒绝（按目标位置层级校验，给明确文案）
    _make_trash_record(store, "20261221T000002Z-bbbbbbbb", {
        "schema_version": 1, "kind": "delete", "original_path": "d1",
        "deleted_at": "2026-12-21T00:00:02+00:00", "files": 1, "bytes": 1,
    }, payload_files={"d1/d2/d3/d4/d5/d6/f.md": "x"})
    with pytest.raises(InvalidPath) as excinfo:
        store.restore("d1")
    assert "层级" in str(excinfo.value)
    assert str(excinfo.value) != DIRTY_DIR_TEXT
    assert not (store.notes_root / "d1").exists()


def test_move_directory_revalidates_depth_and_path_length_at_target(store):
    notes = store.notes_root
    store.mkdir("a")
    store.write("a/f.md", "F")
    store.mkdir("d1/d2/d3/d4/d5")

    # 移入第 6 层目录后 f.md 会变成第 7 层：拒绝且源位置不动
    with pytest.raises(InvalidPath) as excinfo:
        store.move("a", "d1/d2/d3/d4/d5/a")
    message = str(excinfo.value)
    assert "层级" in message and message != DIRTY_DIR_TEXT
    assert str(notes) not in message
    assert (notes / "a" / "f.md").is_file()
    assert not (notes / "d1" / "d2" / "d3" / "d4" / "d5" / "a").exists()

    # 放到第 5 层目录后 f.md 恰好第 6 层：允许，仍可读/可删
    store.move("a", "d1/d2/d3/d4/a")
    assert store.read("d1/d2/d3/d4/a/f.md")["content"] == "F"
    store.delete("d1/d2/d3/d4/a", recursive=True)
    assert "已恢复" in store.restore("d1/d2/d3/d4/a")
    assert store.read("d1/d2/d3/d4/a/f.md")["content"] == "F"

    # 空目录移到恰好第 6 层：允许
    store.mkdir("empty")
    store.move("empty", "d1/d2/d3/d4/d5/empty")
    assert (notes / "d1/d2/d3/d4/d5/empty").is_dir()

    # 历史上已放在第 6 层且内部有第 7 层文件的目录，移到浅层恢复
    legacy = notes / "d1" / "d2" / "d3" / "d4" / "d5" / "legacy"
    legacy.mkdir()
    (legacy / "恢复.md").write_text("旧内容", encoding="utf-8")
    store.move("d1/d2/d3/d4/d5/legacy", "legacy")
    assert store.read("legacy/恢复.md")["content"] == "旧内容"
    assert store.tree()["counts"]["files"] >= 1
    store.delete("legacy", recursive=True)


def test_move_directory_revalidates_path_length_at_target(store):
    notes = store.notes_root
    store.mkdir("s")
    long_name = "f" * 57 + ".md"  # 60 字符
    store.write(f"s/{long_name}", "内容")
    parent = "/".join(["d" * 60] * 4)  # 243 字符、4 层
    store.mkdir(parent)
    destination = parent + "/" + "t" * 20  # 264 字符、5 层，文件将 325 字符
    with pytest.raises(InvalidPath) as excinfo:
        store.move("s", destination)
    message = str(excinfo.value)
    assert "路径长度" in message and message != DIRTY_DIR_TEXT
    assert (notes / "s" / long_name).is_file()
    assert not (notes / destination).exists()

    # 较短目标路径合法（文件总长仍在 300 字符内）
    store.mkdir("s2")
    store.write("s2/ok.md", "OK")
    ok_destination = parent + "/" + "u" * 40  # 284 字符、5 层；子文件 291 字符
    store.move("s2", ok_destination)
    assert store.read(ok_destination + "/ok.md")["content"] == "OK"


def test_restore_directory_payload_revalidates_path_length_at_target(store):
    parent = "/".join(["p" * 60] * 4)  # 243 字符、4 层
    long_name = "f" * 57 + ".md"
    rel = parent + "/" + "t" * 20  # 264 字符、5 层
    _make_trash_record(store, "20261221T000001Z-aaaaaaaa", {
        "schema_version": 1, "kind": "delete", "original_path": rel,
        "deleted_at": "2026-12-21T00:00:01+00:00", "files": 1, "bytes": 2,
    }, payload_files={f"{rel}/{long_name}": "x"})
    with pytest.raises(InvalidPath) as excinfo:
        store.restore(rel)
    assert "路径长度" in str(excinfo.value)
    assert str(excinfo.value) != DIRTY_DIR_TEXT
    assert not (store.notes_root / rel).exists()


def test_restore_checks_quota_casefold_and_directory_count(store, monkeypatch):
    store.write("a.md", "abc")
    store.delete("a.md")
    store.write("A.md", "other")
    with pytest.raises(Conflict):
        store.restore("a.md")
    store.delete("A.md")
    with monkeypatch.context() as patch:
        patch.setattr(config, "MAX_TOTAL_BYTES", 1)
        with pytest.raises(QuotaExceeded):
            store.restore("a.md")
    with monkeypatch.context() as patch:
        patch.setattr(config, "MAX_FILES", 0)
        with pytest.raises(QuotaExceeded):
            store.restore("a.md")
    assert "已恢复" in store.restore("a.md")
    assert store.read("a.md")["content"] == "abc"

    store.mkdir("周报")
    store.write("周报/a.md", "A")
    store.delete("周报", recursive=True)
    with monkeypatch.context() as patch:
        patch.setattr(config, "MAX_DIRS", 0)
        with pytest.raises(QuotaExceeded):
            store.restore("周报")
    assert "已恢复" in store.restore("周报")
    assert store.read("周报/a.md")["content"] == "A"


# ---------------------------------------------------------------- 笔记内搜索


def test_search_matches_filename_and_body_case_insensitively(store, tmp_path):
    store.write("周报/计划.md", "# 计划\n本周完成 Search 功能\nsecond line SEARCH again\n无关")
    store.write("灵感/搜索.md", "nothing here")
    store.write("other.md", "无关键词")
    store.write("其他/说明.md", "search in another")
    store.write("Search 记录.md", "无")
    notes = store.notes_root
    (notes / "ignored.txt").write_text("search 不应命中", encoding="utf-8")
    (notes / ".hidden.md").write_text("search hidden", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("search outside", encoding="utf-8")
    os.symlink(outside, notes / "link.md")
    (notes / "dir.md").mkdir()
    (notes / "dir.md" / "inner.md").write_text("search inner", encoding="utf-8")

    result = store.search_text("search")
    assert "共 4 条匹配" in result
    assert "Search 记录.md:0: （文件名匹配）" in result
    assert "周报/计划.md:2: 本周完成 Search 功能" in result
    assert "周报/计划.md:3: second line SEARCH again" in result
    assert "其他/说明.md:1: search in another" in result
    assert "ignored.txt" not in result and "hidden" not in result
    assert "link.md" not in result and "dir.md" not in result
    assert str(notes) not in result
    # 按路径 + 行号有序
    assert (result.index("Search 记录.md:0:")
            < result.index("其他/说明.md:1:")
            < result.index("周报/计划.md:2:")
            < result.index("周报/计划.md:3:"))
    # 文件名与正文都命中：行号 0 在前，正文行在后
    named = store.search_text("计划")
    assert "周报/计划.md:0: （文件名匹配）" in named
    assert "周报/计划.md:1: # 计划" in named
    assert named.index("周报/计划.md:0:") < named.index("周报/计划.md:1:")
    # 中文文件名匹配
    chinese = store.search_text("搜索")
    assert "灵感/搜索.md:0: （文件名匹配）" in chinese
    assert "共 1 条匹配" in chinese
    # 限定目录
    limited = store.search_text("search", path="周报")
    assert "周报/计划.md:2:" in limited and "共 2 条匹配" in limited
    none = store.search_text("search", path="灵感")
    assert "共 0 条匹配" in none


def test_search_on_empty_area_does_not_create_notes_root(store):
    assert store.search_text("任意") == "搜索「任意」：共 0 条匹配"
    assert not store.notes_root.exists()


@pytest.mark.parametrize("query", ["", "   ", None, 123, ["x"]])
def test_search_rejects_invalid_query(store, query):
    with pytest.raises(InvalidPath) as excinfo:
        store.search_text(query)
    assert str(excinfo.value) == "搜索关键词必须是非空字符串"


def test_search_rejects_bad_path(store):
    store.write("计划.md", "x")
    for bad in ("../x", "a/../../b", "计划.md"):
        with pytest.raises(InvalidPath):
            store.search_text("x", path=bad)


def test_search_limits_results_and_output_length(store):
    store.write("many.md", "\n".join(f"match line {i}" for i in range(30)))
    result = store.search_text("match", max_results=5)
    assert "共 30 条匹配（显示前 5 条）" in result
    assert "还有 25 条未显示" in result
    lines = result.splitlines()
    assert len(lines) == 1 + 5 + 1
    assert lines[1].startswith("many.md:1: ") and lines[5].startswith("many.md:5: ")
    clamped = store.search_text("match", max_results=999)
    assert "共 30 条匹配" in clamped and "还有" not in clamped
    # 大量长行时按字符上限截断，整个返回仍 < 8000
    store.write("长文.md", "\n".join("needle " + "x" * 120 for _ in range(200)))
    long_result = store.search_text("needle", max_results=200)
    assert len(long_result) < 8000
    assert "共 200 条匹配" in long_result
    assert "还有" in long_result and "条未显示" in long_result


def test_search_skips_non_utf8_and_oversized_files(store):
    notes = store.notes_root
    store.write("ok.md", "plain")
    (notes / "gbk.md").write_bytes("搜索".encode("gbk"))
    (notes / "big.md").write_bytes(b"x" * (config.MAX_FILE_BYTES + 1))
    assert "共 0 条匹配" in store.search_text("搜索")
    by_name = store.search_text("gbk")
    assert "gbk.md:0: （文件名匹配）" in by_name


# ---------------------------------------------------------------- 回收站查看与清空


def test_trash_list_shows_records_newest_first_with_details(store):
    now = [datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)]
    store._clock = lambda: now[0]
    store.write("a.md", "12345")
    store.delete("a.md")
    now[0] = now[0] + timedelta(minutes=10)
    store.write("周报/b.md", "B")
    store.write("周报/c.md", "C")
    store.delete("周报", recursive=True)
    now[0] = now[0] + timedelta(minutes=10)
    store.write("big.md", "旧" * 5000)
    store.write("big.md", "新")  # 覆盖大文件触发 prewrite 快照
    now[0] = now[0] + timedelta(minutes=1)

    text = store.trash_list_text()
    assert "回收站共 3 条记录" in text
    assert text.index("[prewrite] big.md") < text.index("[delete] 周报")
    assert text.index("[delete] 周报") < text.index("[delete] a.md")
    assert "[delete] a.md（5 B）" in text
    assert "[delete] 周报（2 B，2 项）" in text
    assert "剩余 30 天" in text and "到期" in text
    assert str(store.trash_root) not in text
    now[0] = now[0] + timedelta(days=31)
    expired = store.trash_list_text()
    assert "剩余 0 天" in expired


def test_trash_list_empty_store(store):
    assert store.trash_list_text() == "回收站是空的"


def test_trash_empty_requires_explicit_confirm_and_clears_everything(store, tmp_path):
    store.write("a.md", "A")
    store.delete("a.md")
    for bad in (False, None, "", "false", 0, 1, "true", "yes", "on"):
        with pytest.raises(Conflict) as excinfo:
            store.trash_empty(confirm=bad)
        assert "未删除" in str(excinfo.value)
    assert store._trash_records()

    store.tmp_root.mkdir(parents=True, exist_ok=True)
    old_tmp = store.tmp_root / ".write-old"
    old_tmp.write_text("old", encoding="utf-8")
    os.utime(old_tmp, (1_000_000.0, 1_000_000.0))
    fresh_tmp = store.tmp_root / ".write-fresh"
    fresh_tmp.write_text("fresh", encoding="utf-8")

    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    os.symlink(outside, store.trash_root / "stray-link")
    record = next(
        path for path in store.trash_root.iterdir()
        if path.is_dir() and not path.is_symlink())
    outside_dir_file = tmp_path / "keep.txt"
    outside_dir_file.write_text("keep", encoding="utf-8")
    (record / "payload" / "link-out").symlink_to(tmp_path)

    message = store.trash_empty(confirm=True)
    assert "已清空" in message and "删除 2 条记录" in message
    assert store._trash_records() == []
    assert list(store.trash_root.iterdir()) == []
    assert outside.read_text(encoding="utf-8") == "keep"
    assert outside_dir_file.read_text(encoding="utf-8") == "keep"
    assert not old_tmp.exists()
    assert fresh_tmp.exists()
    assert store.trash_list_text() == "回收站是空的"
    with pytest.raises(NotFound):
        store.restore("a.md")
    assert store.trash_empty(confirm=True) == "回收站已经是空的"


def test_trash_empty_reports_partial_failure_without_leaking_internals(
        store, monkeypatch):
    import src.notes.store as store_module

    store.write("a.md", "A")
    store.write("b.md", "B")
    store.delete("a.md")
    store.delete("b.md")
    records = store._trash_records()
    assert len(records) == 2
    failing_name = records[0][0]
    original_rmtree = store_module.shutil.rmtree

    def flaky(target, *args, **kwargs):
        if Path(target).name == failing_name:
            raise OSError("模拟删除失败")
        return original_rmtree(target, *args, **kwargs)

    monkeypatch.setattr(store_module.shutil, "rmtree", flaky)
    with pytest.raises(Unavailable) as excinfo:
        store.trash_empty(confirm=True)
    message = str(excinfo.value)
    assert "未完成" in message
    assert "已删除 1 条" in message and "1 条删除失败" in message
    assert "模拟" not in message and "OSError" not in message
    assert str(store.trash_root) not in message
    remaining = store._trash_records()
    assert len(remaining) == 1 and remaining[0][0] == failing_name


def test_trash_root_symlink_or_non_dir_is_unavailable_consistently(store, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    store.root.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, store.trash_root)
    for call in (
        lambda: store.trash_list_text(),
        lambda: store.restore("a.md"),
        lambda: store.trash_empty(confirm=True),
    ):
        with pytest.raises(Unavailable) as excinfo:
            call()
        assert str(excinfo.value) == TRASH_UNAVAILABLE_TEXT
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "keep"

    # 回收站路径存在但不是目录：同样固定文案
    other = NotesStore(tmp_path / "data2")
    other.root.mkdir(parents=True, exist_ok=True)
    other.trash_root.write_text("not a dir", encoding="utf-8")
    for call in (
        lambda: other.trash_list_text(),
        lambda: other.restore("a.md"),
        lambda: other.trash_empty(confirm=True),
    ):
        with pytest.raises(Unavailable) as excinfo:
            call()
        assert str(excinfo.value) == TRASH_UNAVAILABLE_TEXT

    # 不存在仍是空回收站
    empty = NotesStore(tmp_path / "data3")
    assert empty.trash_list_text() == "回收站是空的"
    with pytest.raises(NotFound):
        empty.restore("a.md")
    assert empty.trash_empty(confirm=True) == "回收站已经是空的"


def test_trash_list_truncates_and_skips_corrupt_records(store, monkeypatch):
    for index in range(3):
        store.write(f"n{index}.md", "x")
        store.delete(f"n{index}.md")
    monkeypatch.setattr(config, "TRASH_LIST_MAX_ENTRIES", 2)
    text = store.trash_list_text()
    assert "回收站共 3 条记录" in text
    assert "还有 1 条未列出" in text
    assert len(text.splitlines()) == 1 + 2 + 1
    assert len(text) < 8000

    bad = store.trash_root / "20261221T999999Z-badbadba"
    bad.mkdir()
    (bad / "meta.json").write_text(json.dumps({
        "kind": "delete", "original_path": "../escape.md", "deleted_at": "坏时间",
    }), encoding="utf-8")
    broken = store.trash_root / "20261221T999998Z-brokenbr"
    broken.mkdir()
    (broken / "meta.json").write_text("{not json", encoding="utf-8")
    text2 = store.trash_list_text()
    assert "另有 1 条记录已损坏" in text2
    assert "../escape.md" not in text2
    assert len(text2) < 8000

    monkeypatch.setattr(config, "TRASH_LIST_MAX_ENTRIES", 100)
    monkeypatch.setattr(config, "TRASH_LIST_MAX_CHARS", 200)
    text3 = store.trash_list_text()
    assert len(text3) < 8000
    assert "还有" in text3


def test_corrupt_trash_meta_numbers_do_not_break_list_purge_or_write(store):
    store.write("a.md", "abc")
    store.delete("a.md")
    record = store._trash_records()[-1][2]
    meta_path = record / "meta.json"
    base = {
        "schema_version": 1, "kind": "delete", "original_path": "a.md",
        "deleted_at": "2099-01-01T00:00:00+00:00", "files": 1, "bytes": 3,
    }
    variants = [
        json.dumps({**base, "bytes": float("inf"), "files": float("inf")}),
        json.dumps({**base, "bytes": float("-inf"), "files": float("nan")}),
        json.dumps({**base, "bytes": "9" * 10000, "files": "9" * 10000}),
        json.dumps({**base, "bytes": 10 ** 1000, "files": ["x"]}),
        json.dumps({**base, "bytes": {"x": 1}, "files": None}),
    ]
    for index, text in enumerate(variants):
        meta_path.write_text(text, encoding="utf-8")
        listed = store.trash_list_text()
        assert isinstance(listed, str) and len(listed) < 8000
        assert "a.md" in listed
        store.purge_now()
        state_path = store.root / "state" / "notes.json"
        if state_path.exists():
            state_path.unlink()
        store.write(f"after{index}.md", "ok")
        assert store.read(f"after{index}.md")["content"] == "ok"
    # bytes 损坏不影响恢复本身（路径/类型仍合法）
    meta_path.write_text(
        json.dumps({**base, "bytes": float("inf")}), encoding="utf-8")
    assert "已恢复" in store.restore("a.md")
    assert store.read("a.md")["content"] == "abc"


def test_purge_skips_bad_record_and_cleans_expired_one(store):
    store.write("old.md", "old")
    store.delete("old.md")
    store.write("future.md", "f")
    store.delete("future.md")
    records = store._trash_records()
    assert len(records) == 2
    for _name, meta, path in records:
        if meta.get("original_path") == "future.md":
            meta["bytes"] = float("inf")
            meta["deleted_at"] = "2099-01-01T00:00:00+00:00"
            (path / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    store._clock = lambda: datetime(2099, 1, 2, tzinfo=timezone.utc)
    store.purge_now()
    remaining = store._trash_records()
    assert [meta.get("original_path") for _name, meta, _path in remaining] == [
        "future.md"]


def test_unexpected_purge_error_does_not_block_write(store, monkeypatch):
    def boom(_now):
        raise RuntimeError("意外错误")

    monkeypatch.setattr(store, "_purge_trash", boom)
    assert "已写入" in store.write("a.md", "内容")
    assert store.read("a.md")["content"] == "内容"


def test_trash_move_cross_device_is_unavailable_and_source_untouched(
        store, monkeypatch):
    store.write("a.md", "A")
    with monkeypatch.context() as patch:
        patch.setattr(paths, "_device_matches", lambda actual, expected: False)
        with pytest.raises(Unavailable) as excinfo:
            store.delete("a.md")
    message = str(excinfo.value)
    assert "同一文件系统" in message
    assert str(store.root) not in message
    assert (store.notes_root / "a.md").is_file()
    assert store._trash_records() == []
    if store.trash_root.is_dir():
        assert list(store.trash_root.iterdir()) == []


def test_trash_move_failure_cleans_created_record(store, monkeypatch):
    import src.notes.store as store_module

    store.write("a.md", "A")
    real_rename = store_module.os.rename

    def flaky(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if src_dir_fd != dst_dir_fd:
            raise OSError(errno.ENOSPC, "no space")
        return real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(store_module.os, "rename", flaky)
    with pytest.raises(Unavailable):
        store.delete("a.md")
    assert (store.notes_root / "a.md").is_file()
    assert store._trash_records() == []
    assert store.trash_root.is_dir()
    assert list(store.trash_root.iterdir()) == []


def test_failed_snapshot_leaves_no_record(store, monkeypatch):
    old = "旧" * 4000
    store.write("big.md", old)

    def boom(*args, **kwargs):
        raise Unavailable("注入快照失败")

    monkeypatch.setattr(store, "_atomic_replace", boom)
    with pytest.raises(Unavailable):
        store.write("big.md", "新")
    assert store.read("big.md")["content"] == old
    assert store._trash_records() == []
    assert store.trash_root.is_dir()
    assert list(store.trash_root.iterdir()) == []


def test_failed_overwrite_rolls_back_extra_snapshot(store, monkeypatch):
    old = "旧" * 4000
    store.write("big.md", old)
    real = store._atomic_replace
    calls = []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) >= 2:
            raise Unavailable("注入覆盖失败")
        return real(*args, **kwargs)

    monkeypatch.setattr(store, "_atomic_replace", flaky)
    with pytest.raises(Unavailable):
        store.write("big.md", "新")
    assert store.read("big.md")["content"] == old
    assert store._trash_records() == []
    assert store.trash_root.is_dir()
    assert list(store.trash_root.iterdir()) == []

def test_trash_move_rename_exdev_maps_to_unavailable(store, monkeypatch):
    import src.notes.store as store_module

    store.write("a.md", "A")
    real_rename = store_module.os.rename

    def flaky(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if src_dir_fd != dst_dir_fd:
            raise OSError(errno.EXDEV, "cross-device")
        return real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(store_module.os, "rename", flaky)
    with pytest.raises(Unavailable) as excinfo:
        store.delete("a.md")
    assert "同一文件系统" in str(excinfo.value)
    assert (store.notes_root / "a.md").is_file()
    assert store._trash_records() == []
    assert list(store.trash_root.iterdir()) == []

def _patch_rename_fsync(store_module, monkeypatch):
    """让第一次 rename 后的目录 fsync 失败一次（模拟 rename 成功、fsync 失败）。"""
    pending = [False]
    real_rename = store_module.os.rename
    real_fsync = store_module.os.fsync

    def fake_rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        result = real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
        if src_dir_fd != dst_dir_fd:
            pending[0] = True
        return result

    def fake_fsync(fd):
        if pending[0]:
            pending[0] = False
            raise OSError(errno.EIO, "模拟目录 fsync 失败")
        return real_fsync(fd)

    monkeypatch.setattr(store_module.os, "rename", fake_rename)
    monkeypatch.setattr(store_module.os, "fsync", fake_fsync)


def test_trash_move_fsync_failure_after_rename_keeps_record_and_reports_success(
        store, monkeypatch):
    import src.notes.store as store_module

    store.write("a.md", "A")
    with monkeypatch.context() as patch:
        _patch_rename_fsync(store_module, patch)
        message = store.delete("a.md")
    assert "已移入回收站" in message
    assert not (store.notes_root / "a.md").exists()
    records = store._trash_records()
    assert len(records) == 1
    assert records[0][1]["original_path"] == "a.md"
    assert (records[0][2] / "payload" / "a.md").read_text(encoding="utf-8") == "A"
    assert "已恢复" in store.restore("a.md")
    assert store.read("a.md")["content"] == "A"


def test_write_fsync_failure_after_rename_keeps_snapshot_and_reports_success(
        store, monkeypatch):
    import src.notes.store as store_module

    old = "旧" * 4000
    store.write("big.md", old)
    with monkeypatch.context() as patch:
        _patch_rename_fsync(store_module, patch)
        message = store.write("big.md", "新内容")
    assert "已写入" in message
    assert store.read("big.md")["content"] == "新内容"
    snapshots = [
        item for item in store._trash_records()
        if item[1].get("kind") == "prewrite"
    ]
    assert len(snapshots) == 1
    _, meta, path = snapshots[0]
    assert meta["original_path"] == "big.md"
    assert (path / "payload" / "big.md").read_text(encoding="utf-8") == old


def test_restore_fsync_failure_after_rename_reports_success_and_cleans_record(
        store, monkeypatch):
    import src.notes.store as store_module

    store.write("a.md", "A")
    store.delete("a.md")
    with monkeypatch.context() as patch:
        _patch_rename_fsync(store_module, patch)
        message = store.restore("a.md")
    assert "已恢复" in message
    assert store.read("a.md")["content"] == "A"
    assert store._trash_records() == []
    assert store.trash_root.is_dir()
    assert list(store.trash_root.iterdir()) == []


def test_scan_rejects_excessively_deep_subtree_deterministically(store):
    notes = store.notes_root
    current = notes / "deep"
    current.mkdir(parents=True)
    for index in range(config.MAX_DEPTH + 2):
        current = current / f"d{index}"
        current.mkdir()
    with pytest.raises(InvalidPath) as excinfo:
        store.move("deep", "moved")
    message = str(excinfo.value)
    assert "层级" in message and message != DIRTY_DIR_TEXT
    assert (notes / "deep" / "d0").is_dir()
    assert not (notes / "moved").exists()
    with pytest.raises(InvalidPath) as excinfo:
        store.delete("deep", recursive=True)
    assert "层级" in str(excinfo.value)


def test_restore_deep_payload_raises_deterministic_depth_error(store):
    rel = "deep"
    chain = "/".join(["deep"] + [f"d{i}" for i in range(config.MAX_DEPTH + 2)])
    _make_trash_record(store, "20261221T000001Z-aaaaaaaa", {
        "schema_version": 1, "kind": "delete", "original_path": rel,
        "deleted_at": "2026-12-21T00:00:01+00:00", "files": 1, "bytes": 0,
    }, payload_dirs=(chain,))
    with pytest.raises(InvalidPath) as excinfo:
        store.restore(rel)
    assert "层级" in str(excinfo.value)
    assert str(excinfo.value) != DIRTY_DIR_TEXT
    assert not (store.notes_root / rel).exists()


def test_trash_list_skips_extreme_deleted_at_as_corrupt(store):
    store.write("ok.md", "ok")
    store.delete("ok.md")
    for name, deleted_at in [
        ("20991231T235959Z-aaaaaaaa", "9999-12-31T23:59:59+00:00"),
        ("99991201T200000Z-bbbbbbbb", "9999-12-01T20:00:00+00:00"),
    ]:
        record = store.trash_root / name
        (record / "payload").mkdir(parents=True)
        (record / "meta.json").write_text(json.dumps({
            "schema_version": 1, "kind": "delete", "original_path": "x.md",
            "deleted_at": deleted_at, "files": 1, "bytes": 1,
        }), encoding="utf-8")
    text = store.trash_list_text()
    assert "回收站共 1 条记录" in text
    assert "ok.md" in text
    assert "另有 2 条记录已损坏" in text
    assert len(text) < 8000
