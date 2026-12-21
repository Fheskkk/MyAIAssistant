"""AI 文档区（笔记）存储语义：路径安全、配额、原子写、并发、回收站与清理。

只用合成数据与 ``tmp_path``：不读真实 ``data/``、不联网、不依赖 PG。
"""

from __future__ import annotations

import errno
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest

from src.notes import config, paths
from src.notes.errors import (
    BUSY_TEXT,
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
