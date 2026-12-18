"""read_file/list_files 的库授权 allow-list。

只测 src.tools.registry 的 LibraryReadGate / resolve_gated_path / list_gated_files
三件：不经 ToolExecutor，直接验证闸本身的判定逻辑（授权子树、未授权、内部
目录、点开头、符号链接越狱、访问对象缺席/异常全部失败关闭、重新授权立即
生效）。ToolExecutor/builtin.read_file/list_files 的接线面另见
tests/unit/test_tools_builtin_access_gate.py。
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from loguru import logger

from src.tools.registry import (
    LibraryReadGate,
    ToolRejected,
    _ACCESS_DENIED_TEXT,
    list_gated_files,
    path_within_whitelist,
    resolve_gated_path,
    resolve_roots,
)


def _gate(tmp_path, *, authorised=(), libraries=None, diary=True, ingest=True):
    diary_dir = tmp_path / "data" / "diary"
    ingest_root = tmp_path / "ingest"
    authorised_set = set(authorised)

    def is_authorised(library_id):
        return library_id in authorised_set

    return LibraryReadGate(
        is_authorised=is_authorised,
        library_rows=(lambda: libraries or {}),
        diary_dir=diary_dir if diary else None,
        ingest_root=ingest_root if ingest else None,
    )


def _roots(tmp_path):
    return resolve_roots((tmp_path / "data", tmp_path / "ingest"), base=tmp_path)


def test_authorised_diary_subtree_is_allowed(tmp_path):
    diary_dir = tmp_path / "data" / "diary"
    diary_dir.mkdir(parents=True)
    (diary_dir / "2026-10.md").write_text("正文", encoding="utf-8")
    gate = _gate(tmp_path, authorised={"diary"})

    target = resolve_gated_path(
        str(diary_dir / "2026-10.md"), _roots(tmp_path), gate, base=tmp_path)

    assert target == (diary_dir / "2026-10.md").resolve()


def test_unauthorised_diary_is_denied_with_generic_text(tmp_path):
    diary_dir = tmp_path / "data" / "diary"
    diary_dir.mkdir(parents=True)
    (diary_dir / "2026-10.md").write_text("正文", encoding="utf-8")
    gate = _gate(tmp_path, authorised=())  # diary 未授权

    with pytest.raises(ToolRejected) as excinfo:
        resolve_gated_path(
            str(diary_dir / "2026-10.md"), _roots(tmp_path), gate, base=tmp_path)
    assert str(excinfo.value) == _ACCESS_DENIED_TEXT


def test_authorised_non_retired_ingest_library_subtree_is_allowed(tmp_path):
    lib_dir = tmp_path / "ingest" / "notes"
    lib_dir.mkdir(parents=True)
    (lib_dir / "a.md").write_text("正文", encoding="utf-8")
    gate = _gate(
        tmp_path, authorised={"notes"},
        libraries={"notes": {"path": "notes", "retired": False}},
        diary=False,
    )

    target = resolve_gated_path(
        str(lib_dir / "a.md"), _roots(tmp_path), gate, base=tmp_path)

    assert target == (lib_dir / "a.md").resolve()


def test_retired_library_is_denied_even_if_authorised(tmp_path):
    lib_dir = tmp_path / "ingest" / "notes"
    lib_dir.mkdir(parents=True)
    (lib_dir / "a.md").write_text("正文", encoding="utf-8")
    gate = _gate(
        tmp_path, authorised={"notes"},
        libraries={"notes": {"path": "notes", "retired": True}},
        diary=False,
    )

    with pytest.raises(ToolRejected):
        resolve_gated_path(str(lib_dir / "a.md"), _roots(tmp_path), gate, base=tmp_path)


def test_unauthorised_ingest_library_is_denied(tmp_path):
    lib_dir = tmp_path / "ingest" / "notes"
    lib_dir.mkdir(parents=True)
    (lib_dir / "a.md").write_text("正文", encoding="utf-8")
    gate = _gate(
        tmp_path, authorised=(),
        libraries={"notes": {"path": "notes", "retired": False}},
        diary=False,
    )

    with pytest.raises(ToolRejected):
        resolve_gated_path(str(lib_dir / "a.md"), _roots(tmp_path), gate, base=tmp_path)


def test_internal_directory_outside_any_subtree_is_denied_even_inside_root(tmp_path):
    """state/、soul/、assets/ 等即使在白名单根内也不属于任何授权子树。"""
    state_dir = tmp_path / "data" / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "library_access.json").write_text("{}", encoding="utf-8")
    gate = _gate(tmp_path, authorised={"diary"})  # diary 已授权，但 state/ 不是 diary

    with pytest.raises(ToolRejected):
        resolve_gated_path(
            str(state_dir / "library_access.json"), _roots(tmp_path), gate, base=tmp_path)


def test_dotfile_component_is_denied_even_inside_an_authorised_subtree(tmp_path):
    diary_dir = tmp_path / "data" / "diary"
    diary_dir.mkdir(parents=True)
    (diary_dir / ".env").write_text("SECRET=1", encoding="utf-8")
    gate = _gate(tmp_path, authorised={"diary"})

    with pytest.raises(ToolRejected) as excinfo:
        resolve_gated_path(str(diary_dir / ".env"), _roots(tmp_path), gate, base=tmp_path)
    assert str(excinfo.value) == _ACCESS_DENIED_TEXT


@pytest.mark.skipif(os.name == "nt", reason="符号链接在 Windows 需要额外权限，WSL 验证")
def test_symlink_escaping_the_authorised_subtree_is_denied(tmp_path):
    """链接目标在白名单根之外：由外层根判定（path_within_whitelist）拦截，
    不经过授权子树二次判定。目标仍在同一白名单根之内的链接见下面几个用例。"""
    diary_dir = tmp_path / "data" / "diary"
    diary_dir.mkdir(parents=True)
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()
    (secret_dir / "token.txt").write_text("token", encoding="utf-8")
    (diary_dir / "escape").symlink_to(secret_dir, target_is_directory=True)
    gate = _gate(tmp_path, authorised={"diary"})

    with pytest.raises(ToolRejected) as excinfo:
        resolve_gated_path(
            str(diary_dir / "escape" / "token.txt"), _roots(tmp_path), gate, base=tmp_path)
    # 越出白名单根同样只给统一文案：不带 allowed_read_roots 的绝对路径清单
    assert str(excinfo.value) == _ACCESS_DENIED_TEXT


@pytest.mark.skipif(os.name == "nt", reason="符号链接在 Windows 需要额外权限，WSL 验证")
def test_symlink_to_an_internal_file_in_the_same_whitelist_root_is_denied(tmp_path):
    """data/diary/leak.md -> data/state/x.json：目标仍在白名单根 data/ 之内，外层根
    判定放行；只有"resolve 后必须落在某个授权子树内"的二次判定能拦住它。"""
    diary_dir = tmp_path / "data" / "diary"
    state_dir = tmp_path / "data" / "state"
    diary_dir.mkdir(parents=True)
    state_dir.mkdir(parents=True)
    (state_dir / "x.json").write_text('{"internal": 1}', encoding="utf-8")
    (diary_dir / "leak.md").symlink_to(state_dir / "x.json")
    gate = _gate(tmp_path, authorised={"diary"})
    roots = _roots(tmp_path)
    # 前提：外层根判定确实放行（否则本用例会退化成又一次覆盖外层判定）
    assert path_within_whitelist(diary_dir / "leak.md", roots, base=tmp_path) == (
        state_dir / "x.json").resolve()

    for path in (str(diary_dir / "leak.md"), "data/diary/leak.md"):
        with pytest.raises(ToolRejected) as excinfo:
            resolve_gated_path(path, roots, gate, base=tmp_path)
        assert str(excinfo.value) == _ACCESS_DENIED_TEXT


@pytest.mark.skipif(os.name == "nt", reason="符号链接在 Windows 需要额外权限，WSL 验证")
def test_symlinked_directory_to_an_internal_directory_in_the_same_root_is_denied(tmp_path):
    diary_dir = tmp_path / "data" / "diary"
    state_dir = tmp_path / "data" / "state"
    diary_dir.mkdir(parents=True)
    state_dir.mkdir(parents=True)
    (state_dir / "x.json").write_text('{"internal": 1}', encoding="utf-8")
    (diary_dir / "linked").symlink_to(state_dir, target_is_directory=True)
    gate = _gate(tmp_path, authorised={"diary"})
    roots = _roots(tmp_path)
    assert path_within_whitelist(diary_dir / "linked", roots, base=tmp_path) == state_dir.resolve()

    for path in (diary_dir / "linked", diary_dir / "linked" / "x.json"):
        with pytest.raises(ToolRejected) as excinfo:
            resolve_gated_path(str(path), roots, gate, base=tmp_path)
        assert str(excinfo.value) == _ACCESS_DENIED_TEXT


@pytest.mark.skipif(os.name == "nt", reason="符号链接在 Windows 需要额外权限，WSL 验证")
def test_symlink_from_an_authorised_library_into_an_unauthorised_one_is_denied(tmp_path):
    """同一摄取根下两个库：已授权库里的链接不能读到未授权库的内容。"""
    notes_dir = tmp_path / "ingest" / "notes"
    private_dir = tmp_path / "ingest" / "private"
    notes_dir.mkdir(parents=True)
    private_dir.mkdir(parents=True)
    (private_dir / "secret.md").write_text("私密", encoding="utf-8")
    (notes_dir / "leak.md").symlink_to(private_dir / "secret.md")
    gate = _gate(
        tmp_path, authorised={"notes"}, diary=False,
        libraries={"notes": {"path": "notes", "retired": False},
                   "private": {"path": "private", "retired": False}},
    )
    roots = _roots(tmp_path)
    assert path_within_whitelist(notes_dir / "leak.md", roots, base=tmp_path) == (
        private_dir / "secret.md").resolve()

    with pytest.raises(ToolRejected) as excinfo:
        resolve_gated_path(str(notes_dir / "leak.md"), roots, gate, base=tmp_path)
    assert str(excinfo.value) == _ACCESS_DENIED_TEXT


def test_access_object_raising_is_denied(tmp_path):
    diary_dir = tmp_path / "data" / "diary"
    diary_dir.mkdir(parents=True)
    (diary_dir / "2026-10.md").write_text("正文", encoding="utf-8")

    def boom(_library_id):
        raise RuntimeError("授权记录读取失败")

    gate = LibraryReadGate(is_authorised=boom, diary_dir=diary_dir, ingest_root=None)

    with pytest.raises(ToolRejected):
        resolve_gated_path(
            str(diary_dir / "2026-10.md"), _roots(tmp_path), gate, base=tmp_path)


def test_no_access_object_denies_everything(tmp_path):
    diary_dir = tmp_path / "data" / "diary"
    diary_dir.mkdir(parents=True)
    (diary_dir / "2026-10.md").write_text("正文", encoding="utf-8")

    with pytest.raises(ToolRejected):
        resolve_gated_path(
            str(diary_dir / "2026-10.md"), _roots(tmp_path), None, base=tmp_path)


def test_reauthorising_takes_effect_immediately_without_rebuilding_the_gate(tmp_path):
    diary_dir = tmp_path / "data" / "diary"
    diary_dir.mkdir(parents=True)
    (diary_dir / "2026-10.md").write_text("正文", encoding="utf-8")
    authorised = set()
    gate = LibraryReadGate(
        is_authorised=lambda library_id: library_id in authorised,
        diary_dir=diary_dir, ingest_root=None,
    )

    with pytest.raises(ToolRejected):
        resolve_gated_path(
            str(diary_dir / "2026-10.md"), _roots(tmp_path), gate, base=tmp_path)

    authorised.add("diary")  # 同一个 gate 实例，运行时现查，不缓存

    target = resolve_gated_path(
        str(diary_dir / "2026-10.md"), _roots(tmp_path), gate, base=tmp_path)
    assert target == (diary_dir / "2026-10.md").resolve()


@pytest.mark.skipif(os.name == "nt", reason="符号链接在 Windows 需要额外权限，WSL 验证")
def test_list_gated_files_skips_symlinked_entries(tmp_path):
    lib_dir = tmp_path / "ingest" / "notes"
    lib_dir.mkdir(parents=True)
    (lib_dir / "a.md").write_text("甲", encoding="utf-8")
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()
    (secret_dir / "token.txt").write_text("token", encoding="utf-8")
    (lib_dir / "linked_dir").symlink_to(secret_dir, target_is_directory=True)
    (lib_dir / "linked_file.md").symlink_to(secret_dir / "token.txt")

    found = list_gated_files(lib_dir)

    assert found == [lib_dir / "a.md"]


# ------------------------------------ 嵌套库：包含目标的"最深"登记库决定可读性
#
# LibraryRegistry 允许库嵌套（library_for 取最长路径前缀）。读闸沿用同一条规则：
# 已授权父库目录里的未授权/已退役子库不可读；未授权父库里已授权的子库仍可读。

_NESTED_ROWS = {  # LibraryRegistry.libraries() 的行形态：{库标识: {name, path, retired}}
    "notes": {"name": "notes", "path": "notes", "retired": False},
    "private": {"name": "private", "path": "notes/private", "retired": False},
}


def _nested_world(tmp_path):
    """notes/（父库）里嵌着 notes/private/（子库），子库里再嵌着 shared/。"""
    notes_dir = tmp_path / "ingest" / "notes"
    (notes_dir / "private" / "shared").mkdir(parents=True)
    files = {
        "public": notes_dir / "public.md",
        "secret": notes_dir / "private" / "secret.md",
        "shared": notes_dir / "private" / "shared" / "x.md",
    }
    for name, file in files.items():
        file.write_text(name, encoding="utf-8")
    return files


def _readable(tmp_path, gate, file) -> bool:
    """经 resolve_gated_path 判定；拒绝时顺带断言只有统一文案。"""
    try:
        resolve_gated_path(str(file), _roots(tmp_path), gate, base=tmp_path)
    except ToolRejected as exc:
        assert str(exc) == _ACCESS_DENIED_TEXT
        return False
    return True


def test_unauthorised_nested_library_is_unreadable_inside_an_authorised_parent(tmp_path):
    files = _nested_world(tmp_path)
    gate = _gate(tmp_path, authorised={"notes"}, libraries=_NESTED_ROWS, diary=False)

    assert _readable(tmp_path, gate, files["public"])
    assert not _readable(tmp_path, gate, files["secret"])
    assert not _readable(tmp_path, gate, files["secret"].parent)  # 子库目录本身也不可读


def test_authorised_nested_library_is_reachable_while_its_parent_is_not(tmp_path):
    files = _nested_world(tmp_path)
    gate = _gate(tmp_path, authorised={"private"}, libraries=_NESTED_ROWS, diary=False)

    assert not _readable(tmp_path, gate, files["public"])
    assert _readable(tmp_path, gate, files["secret"])
    assert gate.snapshot().allowed == (files["secret"].parent.resolve(),)


def test_retired_nested_library_is_unreadable_inside_an_authorised_parent(tmp_path):
    files = _nested_world(tmp_path)
    rows = {**_NESTED_ROWS, "private": {**_NESTED_ROWS["private"], "retired": True}}
    gate = _gate(tmp_path, authorised={"notes", "private"}, libraries=rows, diary=False)

    assert _readable(tmp_path, gate, files["public"])
    assert not _readable(tmp_path, gate, files["secret"])


def test_the_deepest_registered_library_decides_across_three_levels(tmp_path):
    files = _nested_world(tmp_path)
    rows = {**_NESTED_ROWS,
            "shared": {"name": "shared", "path": "notes/private/shared", "retired": False}}
    gate = _gate(tmp_path, authorised={"notes", "shared"}, libraries=rows, diary=False)

    assert _readable(tmp_path, gate, files["public"])
    assert not _readable(tmp_path, gate, files["secret"])  # 中间一层 private 未授权
    assert _readable(tmp_path, gate, files["shared"])  # 最深的 shared 已授权，由它决定


def test_nested_library_whose_authorisation_check_raises_is_unreadable(tmp_path):
    files = _nested_world(tmp_path)

    def is_authorised(library_id):
        if library_id == "private":
            raise RuntimeError("授权记录读取失败")
        return True

    gate = LibraryReadGate(
        is_authorised=is_authorised, library_rows=lambda: _NESTED_ROWS,
        diary_dir=None, ingest_root=tmp_path / "ingest")

    assert _readable(tmp_path, gate, files["public"])
    assert not _readable(tmp_path, gate, files["secret"])  # 查询失败 = 未授权，不回退到父库


def test_a_directory_registered_twice_with_conflicting_state_is_unreadable(tmp_path):
    """同一目录登记了两次、一个可读一个已退役：不能让可读的那条盖过去（失败关闭）。"""
    files = _nested_world(tmp_path)
    rows = {
        "notes": {"name": "notes", "path": "notes", "retired": False},
        "old_notes": {"name": "old", "path": "notes", "retired": True},
    }
    gate = _gate(tmp_path, authorised={"notes", "old_notes"}, libraries=rows, diary=False)

    assert not _readable(tmp_path, gate, files["public"])


def test_the_diary_directory_counts_as_a_library_in_the_deepest_owner_rule(tmp_path):
    diary_dir = tmp_path / "data" / "diary"
    (diary_dir / "shelf").mkdir(parents=True)
    (diary_dir / "2026-10.md").write_text("日记", encoding="utf-8")
    (diary_dir / "shelf" / "a.md").write_text("书架", encoding="utf-8")
    rows = {"shelf": {"name": "shelf", "path": "shelf", "retired": False}}

    def gate_for(authorised):
        return LibraryReadGate(
            is_authorised=lambda library_id: library_id in authorised,
            library_rows=lambda: rows, diary_dir=diary_dir, ingest_root=diary_dir)

    diary_only = gate_for({"diary"})
    assert _readable(tmp_path, diary_only, diary_dir / "2026-10.md")
    assert not _readable(tmp_path, diary_only, diary_dir / "shelf" / "a.md")
    shelf_only = gate_for({"shelf"})
    assert not _readable(tmp_path, shelf_only, diary_dir / "2026-10.md")
    assert _readable(tmp_path, shelf_only, diary_dir / "shelf" / "a.md")


def test_blocked_nested_library_is_matched_regardless_of_letter_case(tmp_path):
    """大小写不敏感的文件系统（WSL 下的 /mnt/c、macOS）上 notes/Private 就是
    notes/private：不可读子树按忽略大小写匹配，宁可多拦（失败关闭）。这里只判定闸的
    决定——目标文件在大小写敏感的文件系统上并不存在，判定发生在读取之前。"""
    files = _nested_world(tmp_path)
    gate = _gate(tmp_path, authorised={"notes"}, libraries=_NESTED_ROWS, diary=False)
    notes_dir = tmp_path / "ingest" / "notes"

    for spelling in ("Private", "PRIVATE", "pRiVaTe"):
        assert not _readable(tmp_path, gate, notes_dir / spelling / "secret.md"), spelling
    assert _readable(tmp_path, gate, files["public"])


def test_snapshot_lists_every_registered_library_as_allowed_or_blocked(tmp_path):
    diary_dir = tmp_path / "data" / "diary"
    rows = {
        "notes": {"path": "notes", "retired": False},  # 已授权 -> allowed
        "private": {"path": "notes/private", "retired": False},  # 未授权 -> blocked
        "old": {"path": "old", "retired": True},  # 已退役 -> blocked（不必再查授权）
        "bad": {"path": "bad", "retired": False},  # 授权查询抛错 -> blocked
        "nopath": {"path": "", "retired": False},  # 没有路径：不占任何目录
        "junk": "oops",  # 行形态不对：忽略
    }
    asked = []

    def is_authorised(library_id):
        asked.append(library_id)
        if library_id == "bad":
            raise RuntimeError("授权记录读取失败")
        return library_id in {"diary", "notes"}

    gate = LibraryReadGate(
        is_authorised=is_authorised, library_rows=lambda: rows,
        diary_dir=diary_dir, ingest_root=tmp_path / "ingest")

    view = gate.snapshot()

    ingest = (tmp_path / "ingest").resolve()
    assert view.allowed == (diary_dir.resolve(), ingest / "notes")
    assert view.blocked == (ingest / "notes" / "private", ingest / "old", ingest / "bad")
    # 一份视图里每个需要判定的库只查一次授权；已退役、没有路径、行形态不对的不查
    assert asked == ["diary", "notes", "private", "bad"]


def test_gate_that_raises_while_being_read_is_unreadable(tmp_path):
    files = _nested_world(tmp_path)

    def boom():
        raise RuntimeError("访问闸读取失败")

    # 没有 snapshot 的闸与读取时抛错的闸一样，一律不可读（失败关闭）
    for gate in (SimpleNamespace(), SimpleNamespace(snapshot=boom)):
        assert not _readable(tmp_path, gate, files["public"])


def test_registry_read_failure_leaves_only_the_diary_subtree(tmp_path):
    files = _nested_world(tmp_path)
    diary_dir = tmp_path / "data" / "diary"
    diary_dir.mkdir(parents=True)
    (diary_dir / "2026-10.md").write_text("日记", encoding="utf-8")

    def broken():
        raise RuntimeError("登记表读取失败")

    gate = LibraryReadGate(
        is_authorised=lambda library_id: True, library_rows=broken,
        diary_dir=diary_dir, ingest_root=tmp_path / "ingest")

    assert _readable(tmp_path, gate, diary_dir / "2026-10.md")
    assert not _readable(tmp_path, gate, files["public"])


def test_list_gated_files_skips_nested_blocked_subtrees(tmp_path):
    files = _nested_world(tmp_path)
    notes_dir = tmp_path / "ingest" / "notes"
    blocked = [(notes_dir / "private").resolve()]

    assert list_gated_files(notes_dir, blocked) == [files["public"]]


def test_list_gated_files_skips_a_blocked_subtree_spelled_with_other_letter_case(tmp_path):
    """登记表里的写法与磁盘上的大小写不一致（大小写不敏感的文件系统上很常见）：
    磁盘上是 Mixed，登记成 mixed/MIXED/Mixed 都要跳过。"""
    notes_dir = tmp_path / "ingest" / "notes"
    (notes_dir / "Mixed").mkdir(parents=True)
    (notes_dir / "Mixed" / "secret.md").write_text("私密", encoding="utf-8")
    (notes_dir / "public.md").write_text("公开", encoding="utf-8")

    for registered in ("mixed", "MIXED", "Mixed"):
        found = list_gated_files(notes_dir, [notes_dir / registered])
        assert found == [notes_dir / "public.md"], registered


def test_list_gated_files_skips_dotted_entries_at_every_level(tmp_path):
    """与 read_file 的点开头规则一致：任一层的点开头目录/文件都不列。"""
    lib_dir = tmp_path / "ingest" / "notes"
    (lib_dir / ".git" / "objects").mkdir(parents=True)
    (lib_dir / "sub" / ".cache").mkdir(parents=True)
    for file in (lib_dir / "a.md", lib_dir / ".env", lib_dir / ".git" / "objects" / "o1",
                 lib_dir / "sub" / "b.md", lib_dir / "sub" / ".cache" / "c"):
        file.write_text("x", encoding="utf-8")

    assert list_gated_files(lib_dir) == [lib_dir / "a.md", lib_dir / "sub" / "b.md"]


def test_path_outside_the_roots_is_denied_with_the_generic_text_and_logged(tmp_path):
    outside = tmp_path / "outside" / "secret.txt"
    outside.parent.mkdir()
    outside.write_text("token", encoding="utf-8")
    gate = _gate(tmp_path, authorised={"diary"})
    roots = _roots(tmp_path)
    messages = []
    sink = logger.add(messages.append, level="WARNING", format="{message}")
    try:
        for path in ("/etc/passwd", str(outside), "outside/secret.txt", "../outside/secret.txt"):
            with pytest.raises(ToolRejected) as excinfo:
                resolve_gated_path(path, roots, gate, base=tmp_path)
            assert str(excinfo.value) == _ACCESS_DENIED_TEXT, path
    finally:
        logger.remove(sink)

    # 细节（根目录清单）只进日志，不进返回给模型的文案
    assert any(str(roots[0]) in message for message in messages)


# ------------------------------------ 解析出错：同样只给统一文案，不带服务器路径
#
# expanduser()/resolve() 在越界判定之前就可能抛异常（未知用户的 "~name"、符号链接环、
# NUL 字节……）。异常文本带绝对路径或区分原因，不能原样回给模型；细节只写 warning 日志。


@contextlib.contextmanager
def _captured_warnings():
    """捕获 WARNING 及以上的日志记录（loguru record 字典）。"""
    records = []
    sink = logger.add(lambda message: records.append(message.record), level="WARNING")
    try:
        yield records
    finally:
        logger.remove(sink)


def _symlink_loop(path):
    """path 是指向自己的符号链接：resolve() 时 ELOOP。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(path.name)
    return path


@pytest.mark.skipif(os.name == "nt", reason="Windows 的 expanduser 对未知用户不抛 RuntimeError")
def test_unknown_home_user_is_denied_with_the_generic_text_and_the_detail_is_logged(tmp_path):
    """'~nosuchuser/x'：expanduser() 抛 RuntimeError('Could not determine home
    directory.')，而 '~root/x' 走统一拒绝——两者必须同一句，否则能探测系统里有哪些账号。"""
    gate = _gate(tmp_path, authorised={"diary"})

    with _captured_warnings() as records:
        with pytest.raises(ToolRejected) as excinfo:
            resolve_gated_path("~nosuchuser/x", _roots(tmp_path), gate, base=tmp_path)

    assert str(excinfo.value) == _ACCESS_DENIED_TEXT
    assert any("RuntimeError" in record["message"] for record in records)  # 细节只在日志里


@pytest.mark.parametrize("name", ["a\x00b", "data/diary/a\x00b", "data/diary/x\x00"])
def test_a_nul_byte_in_the_path_is_denied_with_the_generic_text(tmp_path, name):
    gate = _gate(tmp_path, authorised={"diary"})

    with pytest.raises(ToolRejected) as excinfo:
        resolve_gated_path(name, _roots(tmp_path), gate, base=tmp_path)

    assert str(excinfo.value) == _ACCESS_DENIED_TEXT


def test_an_oserror_while_resolving_is_denied_with_the_generic_text(tmp_path, monkeypatch):
    """resolve() 本身的系统调用失败（I/O 错误、权限等）：同样统一拒绝，不外抛。"""
    real_resolve = Path.resolve

    def resolve(self, strict=False):
        if self.name == "boom":
            raise OSError(5, "Input/output error", str(self))
        return real_resolve(self, strict=strict)

    roots = _roots(tmp_path)
    gate = _gate(tmp_path, authorised={"diary"})
    monkeypatch.setattr(Path, "resolve", resolve)

    with pytest.raises(ToolRejected) as excinfo:
        resolve_gated_path("data/diary/boom", roots, gate, base=tmp_path)

    assert str(excinfo.value) == _ACCESS_DENIED_TEXT


@pytest.mark.skipif(os.name == "nt", reason="符号链接在 Windows 需要额外权限，WSL 验证")
@pytest.mark.parametrize("where", ["data/state/loop", "data/diary/loop", "outside/loop"],
                         ids=["denied-area", "authorised-area", "outside-every-root"])
def test_a_symlink_loop_is_denied_with_the_generic_text_and_no_server_path(tmp_path, where):
    """resolve() 遇到符号链接环抛 RuntimeError("Symlink loop from '<绝对路径>'")：
    无论环在未授权目录、已授权目录还是白名单根之外，对外都是统一文案。"""
    (tmp_path / "data" / "diary").mkdir(parents=True)
    _symlink_loop(tmp_path / where)
    gate = _gate(tmp_path, authorised={"diary"})

    with pytest.raises(ToolRejected) as excinfo:
        resolve_gated_path(where, _roots(tmp_path), gate, base=tmp_path)

    assert str(excinfo.value) == _ACCESS_DENIED_TEXT
    assert str(tmp_path) not in str(excinfo.value)


def test_list_gated_files_skips_and_logs_entries_it_cannot_read(tmp_path, monkeypatch):
    """权限不足等 OSError：这一支跳过并写 warning 日志，其余照常列出，异常不外抛
    （外抛的话 builtin 会把带绝对路径的异常文本回给模型）。"""
    lib_dir = tmp_path / "ingest" / "notes"
    for name in ("fine", "locked", "odd"):
        (lib_dir / name).mkdir(parents=True)
        (lib_dir / name / "x.md").write_text("x", encoding="utf-8")
    real_iterdir, real_is_dir = Path.iterdir, Path.is_dir

    def iterdir(self):
        if self.name == "locked":
            raise PermissionError(13, "Permission denied", str(self))
        return real_iterdir(self)

    def is_dir(self):
        if self.name == "odd":
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_dir(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    monkeypatch.setattr(Path, "is_dir", is_dir)

    with _captured_warnings() as records:
        found = list_gated_files(lib_dir)

    assert found == [lib_dir / "fine" / "x.md"]
    messages = [record["message"] for record in records]
    assert any("locked" in message for message in messages)  # 目录读不了
    assert any("odd" in message for message in messages)  # 条目判不了类型


def test_list_gated_files_of_a_plain_file_or_a_missing_directory_is_empty_and_quiet(tmp_path):
    """把文件或不存在的目录当 subdir 传入不是故障：没有可列的东西，也不写 warning。"""
    lib_dir = tmp_path / "ingest" / "notes"
    lib_dir.mkdir(parents=True)
    (lib_dir / "a.md").write_text("正文", encoding="utf-8")

    with _captured_warnings() as records:
        assert list_gated_files(lib_dir / "a.md") == []
        assert list_gated_files(lib_dir / "nope") == []

    assert records == []


def _make_raw_entry(directory: Path, name: bytes, *, is_dir=False):
    """在 directory 下按原始字节造一个条目（名字可以不是合法 UTF-8）；文件系统不接受就跳过。"""
    raw = os.fsencode(str(directory)) + b"/" + name
    try:
        if is_dir:
            os.mkdir(raw)
        else:
            with open(raw, "wb") as handle:
                handle.write(b"x")
    except OSError as exc:
        pytest.skip(f"文件系统不接受非 UTF-8 文件名：{exc}")
    return raw


@pytest.mark.skipif(os.name == "nt", reason="Windows 文件名总是合法 Unicode，WSL 验证")
def test_list_gated_files_skips_entries_whose_name_is_not_valid_utf8_and_logs_them(tmp_path):
    """名字含非法 UTF-8 字节的条目（GBK 压缩包解压到 ext4 之类）：os.fsdecode 给出孤立代理
    字符，写进 tool_result 会 UnicodeEncodeError。walker 跳过它并写 warning；目录整支跳过
    （连同里面名字合法的文件），同级的合法文件照常列出。"""
    lib_dir = tmp_path / "ingest" / "notes"
    lib_dir.mkdir(parents=True)
    (lib_dir / "ok.md").write_text("正文", encoding="utf-8")
    (lib_dir / "sub").mkdir()
    (lib_dir / "sub" / "inner.md").write_text("正文", encoding="utf-8")
    _make_raw_entry(lib_dir, b"bad\xff.md")
    _make_raw_entry(lib_dir, b".dot\xff.md")  # 点开头的条目先被静默跳过，不记 UTF-8 warning
    bad_dir = _make_raw_entry(lib_dir, b"dir\xfe", is_dir=True)
    with open(bad_dir + b"/inner.md", "wb") as handle:
        handle.write(b"x")

    with _captured_warnings() as records:
        found = list_gated_files(lib_dir)

    assert found == [lib_dir / "ok.md", lib_dir / "sub" / "inner.md"]
    for path in found:
        str(path).encode("utf-8")  # 每个候选都能写进 tool_result
    skipped = [record["message"] for record in records if "UTF-8" in record["message"]]
    assert len(skipped) == 2  # 一个文件 + 一个目录，各一条（点开头的那个不算）
    assert not any("inner.md" in message for message in skipped)  # 目录里的孩子不单独记


@pytest.mark.skipif(os.name == "nt", reason="Windows 文件名总是合法 Unicode，WSL 验证")
@pytest.mark.parametrize("below", [False, True],
                         ids=["alias-is-the-bad-directory", "alias-is-below-the-bad-directory"])
def test_list_gated_files_of_a_symlink_alias_to_a_non_utf8_directory_is_empty_and_logged(
        tmp_path, below):
    """list_files(subdir=别名)：resolve_gated_path 解析符号链接，别名名字干净、指向的真实目录
    路径却含不是合法 UTF-8 的名字（别名指到坏名字目录本身，或它里面名字干净的子目录）时，
    遍历根的路径自己就带孤立代理字符，里面名字合法的文件也写不进 tool_result
    （UnicodeEncodeError 会带崩 ToolExecutor.execute）。遍历根先过同一道 UTF-8 判定（整条
    路径，不只看最后一段）：整支跳过并写 warning，列表为空。"""
    lib_dir = tmp_path / "ingest" / "notes"
    lib_dir.mkdir(parents=True)
    bad_dir = _make_raw_entry(lib_dir, b"bad\xfe", is_dir=True)
    target_dir = bad_dir + b"/sub" if below else bad_dir
    if below:
        os.mkdir(target_dir)
    with open(target_dir + b"/inner.md", "wb") as handle:
        handle.write(b"x")
    os.symlink(target_dir, lib_dir / "link", target_is_directory=True)
    gate = _gate(tmp_path, authorised={"notes"}, diary=False,
                 libraries={"notes": {"path": "notes", "retired": False}})
    target = resolve_gated_path("ingest/notes/link", _roots(tmp_path), gate, base=tmp_path)
    with pytest.raises(UnicodeEncodeError):
        str(target).encode("utf-8")  # 前提：解析后的遍历根路径本身就不是合法 UTF-8

    with _captured_warnings() as records:
        found = list_gated_files(target)

    assert found == []
    skipped = [record["message"] for record in records if "UTF-8" in record["message"]]
    assert len(skipped) == 1


# ------------------------------- 日记目录嵌在已授权库里：日记未授权时按日记自己的状态算


def test_an_unauthorised_diary_directory_stays_blocked_inside_an_authorised_library(tmp_path):
    """库 'data' 登记在 data/，日记目录 data/diary/ 落在它里面：'diary' 未授权时，
    日记文件读不到（最深的登记库是 diary），库里的其它文件仍可读，列表也不含日记。"""
    data_dir = tmp_path / "data"
    (data_dir / "diary").mkdir(parents=True)
    (data_dir / "state").mkdir()
    (data_dir / "diary" / "2026-10.md").write_text("日记", encoding="utf-8")
    (data_dir / "state" / "x.json").write_text("{}", encoding="utf-8")
    gate = LibraryReadGate(
        is_authorised=lambda library_id: library_id == "data",
        library_rows=lambda: {"data": {"name": "data", "path": "data", "retired": False}},
        diary_dir=data_dir / "diary", ingest_root=tmp_path)

    assert not _readable(tmp_path, gate, data_dir / "diary" / "2026-10.md")
    assert not _readable(tmp_path, gate, data_dir / "diary")
    assert _readable(tmp_path, gate, data_dir / "state" / "x.json")
    assert list_gated_files(data_dir, gate.snapshot().blocked) == [data_dir / "state" / "x.json"]
