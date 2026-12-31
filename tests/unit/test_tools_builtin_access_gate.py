"""read_file/list_files 工具面的库授权 allow-list 接线。

经真实 ToolExecutor.execute() 调用，验证 access_policy= 构造参数如何落到
builtin.read_file/list_files——闸本身的判定逻辑见
tests/unit/test_tools_registry_access_gate.py。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import re
from pathlib import Path

import pytest
from loguru import logger

from src.events import TOOL_RESULT_MAX_CHARS
from src.tools import builtin
from src.tools.registry import (
    _ACCESS_DENIED_TEXT,
    REGISTRY,
    LibraryReadGate,
    ToolEntry,
    ToolExecutor,
    ToolSchema,
)


class MemoryStorage:
    def __init__(self, root):
        self.root = root
        self.events = []

    async def append(self, event):
        self.events.append(event)


@pytest.fixture(autouse=True)
def _restore_runtime():
    """_RUNTIME 是模块级全局：每个用例结束后清空，避免串到下一个用例。"""
    snapshot = dict(builtin._RUNTIME)
    yield
    builtin._RUNTIME.clear()
    builtin._RUNTIME.update(snapshot)


def _executor(tmp_path, *, authorised=()):
    """日记目录闸执行器（目录摄取已下线：读取闸只剩日记子树，白名单根只有数据根）。"""
    data_root = tmp_path / "data"
    data_root.mkdir(exist_ok=True)
    authorised_set = set(authorised)
    gate = LibraryReadGate(
        is_authorised=lambda library_id: library_id in authorised_set,
        diary_dir=data_root / "diary",
    )
    storage = MemoryStorage(data_root)
    return ToolExecutor(storage, base=tmp_path, allowed_roots=(data_root,), access_policy=gate)


def _ungated_executor(tmp_path):
    """没有 access_policy、缺省根的执行器（main.py 里 dialogue_executor 的形态，
    但不带工具白名单——这样 read_file 真正执行到访问闸，而不是被白名单挡掉）。"""
    data_root = tmp_path / "data"
    data_root.mkdir(exist_ok=True)
    return ToolExecutor(MemoryStorage(data_root))


async def _call(executor, name, **args):
    return await executor.execute(
        call_id="call_x", tool_name=name, args=args, session_id=None,
    )


def _make_world(tmp_path):
    """日记文件 + state/ 内部文件；返回 (diary_file, state_file)。"""
    diary_dir = tmp_path / "data" / "diary"
    state_dir = tmp_path / "data" / "state"
    diary_dir.mkdir(parents=True)
    state_dir.mkdir(parents=True)
    diary_file = diary_dir / "2026-10.md"
    diary_file.write_text("今天天气不错", encoding="utf-8")
    state_file = state_dir / "library_access.json"
    state_file.write_text('{"internal": "state-secret"}', encoding="utf-8")
    return diary_file, state_file


def test_read_file_reaches_authorised_diary_text(tmp_path):
    diary_dir = tmp_path / "data" / "diary"
    diary_dir.mkdir(parents=True)
    (diary_dir / "2026-10.md").write_text("今天天气不错", encoding="utf-8")
    executor = _executor(tmp_path, authorised={"diary"})

    event = asyncio.run(_call(executor, "read_file", path=str(diary_dir / "2026-10.md")))

    assert event.payload["ok"] is True
    assert "今天天气不错" in event.payload["result"]


def test_read_file_denies_unauthorised_diary(tmp_path):
    diary_dir = tmp_path / "data" / "diary"
    diary_dir.mkdir(parents=True)
    (diary_dir / "2026-10.md").write_text("今天天气不错", encoding="utf-8")
    executor = _executor(tmp_path, authorised=())

    event = asyncio.run(_call(executor, "read_file", path=str(diary_dir / "2026-10.md")))

    assert event.payload["ok"] is False
    assert "今天天气不错" not in event.payload["result"]


def test_read_file_denies_internal_state_directory_even_without_access_policy(tmp_path):
    """没有装配 access_policy 的执行器（缺省 None）：read_file 一律拒绝，
    不会退化为"物理白名单根内皆可读"——allow-list 设计下没有访问闸
    等价于零可读子树。"""
    data_root = tmp_path / "data"
    state_dir = data_root / "state"
    state_dir.mkdir(parents=True)
    (state_dir / "library_access.json").write_text("{}", encoding="utf-8")
    storage = MemoryStorage(data_root)
    executor = ToolExecutor(storage, base=tmp_path, allowed_roots=(data_root,))

    event = asyncio.run(_call(executor, "read_file", path=str(state_dir / "library_access.json")))

    assert event.payload["ok"] is False


# ------------------------------------------------- 每个执行器用自己的文件作用域
#
# builtin._RUNTIME 是进程级全局槽位：每次构造 ToolExecutor 都会覆盖它。main.py 先建
# 带访问闸的主执行器、再建无 access_policy 的 dialogue_executor，之后 Kernel 内部再建
# 接力/定时执行器——全局槽位里留下的永远是"最后建的那个"。执行期必须读执行器自己的
# 作用域（registry._CURRENT_FILE_SCOPE），不能读这个全局槽位。


@pytest.mark.parametrize("gated_first", [True, False], ids=["gated-first", "gated-last"])
def test_each_executor_keeps_its_own_file_scope_whatever_the_construction_order(
        tmp_path, gated_first):
    diary_file, state_file = _make_world(tmp_path)
    if gated_first:  # 生产顺序：主执行器在前，无闸的 dialogue_executor 在后
        gated = _executor(tmp_path, authorised={"diary"})
        ungated = _ungated_executor(tmp_path)
    else:
        ungated = _ungated_executor(tmp_path)
        gated = _executor(tmp_path, authorised={"diary"})

    diary_read = asyncio.run(_call(gated, "read_file", path=str(diary_file)))
    state_read = asyncio.run(_call(gated, "read_file", path=str(state_file)))
    gated_listing = asyncio.run(_call(gated, "list_files"))
    ungated_read = asyncio.run(_call(ungated, "read_file", path=str(diary_file)))
    ungated_listing = asyncio.run(_call(ungated, "list_files"))

    assert diary_read.payload["ok"] is True
    assert "今天天气不错" in diary_read.payload["result"]
    assert state_read.payload["ok"] is False
    assert "state-secret" not in state_read.payload["result"]
    assert "2026-10.md" in gated_listing.payload["result"]
    assert ungated_read.payload["ok"] is False
    assert "今天天气不错" not in ungated_read.payload["result"]
    assert "2026-10.md" not in ungated_listing.payload["result"]


def _register_probe(monkeypatch, fn):
    """临时登记一个测试工具（用例结束自动撤销）。"""
    monkeypatch.setitem(REGISTRY, "scope_probe", ToolEntry(
        schema=ToolSchema("scope_probe", "测试探针", {"type": "object", "properties": {}}),
        fn=fn,
    ))


def test_concurrent_executors_each_see_their_own_scope(tmp_path, monkeypatch):
    """两个执行器并发执行：探针工具在读 read_file 之前两次让出事件循环，期间另一个
    执行器的 execute 已设置/复位过它自己的作用域——各自读到的仍必须是自己的。"""
    diary_file, _ = _make_world(tmp_path)
    gated = _executor(tmp_path, authorised={"diary"})
    ungated = _ungated_executor(tmp_path)  # 后建：全局槽位此刻属于它

    async def probe(path: str) -> str:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return builtin.read_file(path)

    _register_probe(monkeypatch, probe)

    async def scenario(first, second):
        return await asyncio.gather(
            _call(first, "scope_probe", path=str(diary_file)),
            _call(second, "scope_probe", path=str(diary_file)),
        )

    gated_event, ungated_event = asyncio.run(scenario(gated, ungated))
    ungated_event_2, gated_event_2 = asyncio.run(scenario(ungated, gated))

    for event in (gated_event, gated_event_2):
        assert event.payload["ok"] is True
        assert "今天天气不错" in event.payload["result"]
    for event in (ungated_event, ungated_event_2):
        assert event.payload["ok"] is False
        assert "今天天气不错" not in event.payload["result"]


# ------------------------------------------------ 符号链接：目标仍在同一白名单根内
#
# 授权子树里的符号链接指向"同一白名单根之内、但不在任何授权子树里"的内部目录
# （例如 data/diary/leak.md -> data/state/x.json）。外层根判定看到的目标仍在 data/
# 之内，会放行；只有 resolve 后必须落在某个授权子树内的二次判定能拦住它。目标在
# 白名单根之外的越狱由外层根判定拦截（见 test_tools_registry_access_gate.py），
# 不能代表这里的风险。


def _link_internal_targets(tmp_path):
    """diary/ 里放两个链接（一个文件、一个目录），目标都在 data/state/（同一白名单根、
    不在任何授权子树）。"""
    diary_file, state_file = _make_world(tmp_path)
    diary_dir = diary_file.parent
    (diary_dir / "leak.md").symlink_to(state_file)
    (diary_dir / "linked").symlink_to(state_file.parent, target_is_directory=True)
    return diary_dir


@pytest.mark.skipif(os.name == "nt", reason="符号链接在 Windows 需要额外权限，WSL 验证")
def test_read_file_denies_a_symlink_into_an_internal_directory_of_the_same_root(tmp_path):
    diary_dir = _link_internal_targets(tmp_path)
    executor = _executor(tmp_path, authorised={"diary"})

    for path in (str(diary_dir / "leak.md"), "data/diary/leak.md",
                 str(diary_dir / "linked" / "library_access.json")):
        event = asyncio.run(_call(executor, "read_file", path=path))

        assert event.payload["ok"] is False, path
        assert event.payload["result"] == _ACCESS_DENIED_TEXT, path


@pytest.mark.skipif(os.name == "nt", reason="符号链接在 Windows 需要额外权限，WSL 验证")
def test_list_files_denies_a_symlinked_directory_into_an_internal_directory(tmp_path):
    diary_dir = _link_internal_targets(tmp_path)
    executor = _executor(tmp_path, authorised={"diary"})

    for subdir in (str(diary_dir / "linked"), "data/diary/linked"):
        event = asyncio.run(_call(executor, "list_files", subdir=subdir))

        assert event.payload["ok"] is False, subdir
        assert event.payload["result"] == _ACCESS_DENIED_TEXT, subdir


@pytest.mark.skipif(os.name == "nt", reason="符号链接在 Windows 需要额外权限，WSL 验证")
def test_list_files_without_subdir_does_not_follow_symlinks_into_internal_directories(tmp_path):
    _link_internal_targets(tmp_path)
    executor = _executor(tmp_path, authorised={"diary"})

    event = asyncio.run(_call(executor, "list_files"))

    assert event.payload["ok"] is True
    assert "2026-10.md" in event.payload["result"]
    for leaked in ("library_access.json", "leak.md", "linked"):
        assert leaked not in event.payload["result"]


def _lines(event):
    """list_files 成功结果按行拆开（失败时断言信息里带整个 payload）。"""
    assert event.payload["ok"] is True, event.payload
    return event.payload["result"].splitlines()


def _assert_denied(event, label=""):
    assert event.payload["ok"] is False, label
    assert event.payload["result"] == _ACCESS_DENIED_TEXT, label


_NOTICE_PATTERN = re.compile(r"（另有 (\d+) 个文件未列出，请用 subdir 缩小范围）")


def _omitted_notice(count):
    """list_files 结果过长（条数上限或 8000 字符）时，末行交代没列出的文件数。"""
    return f"（另有 {count} 个文件未列出，请用 subdir 缩小范围）"


# 读文件时的 OSError（不存在、是目录、名字过长……）对外只给这一句，不带路径、不区分原因
_READ_FAILED_TEXT = "（文件不存在或无法读取）"


@contextlib.contextmanager
def _captured_warnings():
    """捕获 WARNING 及以上的日志记录（loguru record 字典）。"""
    records = []
    sink = logger.add(lambda message: records.append(message.record), level="WARNING")
    try:
        yield records
    finally:
        logger.remove(sink)


@contextlib.contextmanager
def _captured_logs():
    """捕获所有级别的日志记录（loguru record 字典）：断言"没有这一行"时不能只看 WARNING。"""
    records = []
    sink = logger.add(lambda message: records.append(message.record), level="DEBUG")
    try:
        yield records
    finally:
        logger.remove(sink)


# ToolExecutor._invoke 的安全审计日志行（"工具调用被白名单拒绝…"）的标签：任何别的日志行都不能带它
_WHITELIST_REJECTION_LABEL = "白名单拒绝"


def _mentions_a_server_path(text, tmp_path):
    return any(root in text for root in (str(tmp_path), str(tmp_path.resolve()), tmp_path.as_posix()))


def _mentions_a_server_path(text, tmp_path):
    return any(root in text for root in (str(tmp_path), str(tmp_path.resolve()), tmp_path.as_posix()))


# ------------------------------------------------ 嵌套库：最深的登记库决定可读性
#


def _registry_rows(tmp_path, *library_paths):
    registry = LibraryRegistry(
        tmp_path / "data", definitions=build_library_definitions(list(library_paths)))
    return registry.libraries


def _make_nested_world(tmp_path):
    notes_dir = tmp_path / "data" / "diary" / "notes"
    (notes_dir / "private").mkdir(parents=True)
    (notes_dir / "public.md").write_text("公开正文", encoding="utf-8")
    (notes_dir / "private" / "secret.md").write_text("私密正文", encoding="utf-8")
    return notes_dir


# ------------------------------------------------------- list_files 的输出写法
#
# 每行 = 相对执行器解析基点（base）的 POSIX 路径，可以原样传给 read_file；点开头的
# 目录/文件不列（read_file 对它们一律拒绝），条数上限在这层过滤之后再取。


def test_list_files_prints_paths_relative_to_the_executor_base(tmp_path):
    diary_dir = tmp_path / "data" / "diary"
    lib_dir = tmp_path / "data" / "diary" / "notes"
    diary_dir.mkdir(parents=True)
    lib_dir.mkdir(parents=True)
    (diary_dir / "2026-10.md").write_text("日记", encoding="utf-8")
    (lib_dir / "a.md").write_text("笔记", encoding="utf-8")
    executor = _executor(
        tmp_path, authorised={"diary"})

    assert _lines(asyncio.run(_call(executor, "list_files"))) == [
        "data/diary/2026-10.md", "data/diary/notes/a.md"]
    for subdir, expected in (("data/diary", ["data/diary/2026-10.md", "data/diary/notes/a.md"]),
                             (str(lib_dir), ["data/diary/notes/a.md"])):
        event = asyncio.run(_call(executor, "list_files", subdir=subdir))
        assert _lines(event) == expected, subdir


def test_every_listed_line_is_accepted_by_read_file(tmp_path):
    diary_dir = tmp_path / "data" / "diary"
    for directory in (diary_dir / "sub" / ".cache", diary_dir / ".git" / "objects", diary_dir / "empty"):
        directory.mkdir(parents=True)
    for file in (diary_dir / "2026-10.md", diary_dir / ".hidden", diary_dir / "sub" / "b.md",
                 diary_dir / "sub" / ".cache" / "c", diary_dir / ".git" / "objects" / "o1",
                 diary_dir / ".env"):
        file.write_text("正文", encoding="utf-8")
    if os.name != "nt":  # 符号链接在 Windows 需要额外权限
        (diary_dir / "link.md").symlink_to(diary_dir / "2026-10.md")
    executor = _executor(tmp_path, authorised={"diary"})
    expected = {"data/diary/2026-10.md", "data/diary/sub/b.md"}

    listed = _lines(asyncio.run(_call(executor, "list_files")))
    assert set(listed) == expected and len(listed) == len(expected)
    for args in ({}, {"subdir": "data/diary"}, {"subdir": "data/diary/sub"}):
        lines = _lines(asyncio.run(_call(executor, "list_files", **args)))
        assert lines and set(lines) <= expected, (args, lines)
        for line in lines:
            read = asyncio.run(_call(executor, "read_file", path=line))
            assert read.payload["ok"] is True, (line, read.payload)


def test_dotted_directories_do_not_crowd_real_files_out_of_the_cap(tmp_path):
    lib_dir = tmp_path / "data" / "diary" / "notes"
    objects = lib_dir / ".git" / "objects"
    objects.mkdir(parents=True)
    for index in range(210):  # 排在 real.md 前面，若不过滤点目录，200 条上限全被它占满
        (objects / f"o{index:03d}").write_text("x", encoding="utf-8")
    (lib_dir / "real.md").write_text("正文", encoding="utf-8")
    executor = _executor(tmp_path, authorised={"diary"})

    event = asyncio.run(_call(executor, "list_files", subdir="data/diary/notes"))

    assert _lines(event) == ["data/diary/notes/real.md"]


def test_list_files_without_an_access_policy_denies_a_subdir_and_lists_nothing_otherwise(
        tmp_path):
    _make_world(tmp_path)
    executor = ToolExecutor(MemoryStorage(tmp_path / "data"), base=tmp_path)  # 没有 access_policy

    _assert_denied(asyncio.run(_call(executor, "list_files", subdir="data/diary")))
    nothing = asyncio.run(_call(executor, "list_files"))
    assert nothing.payload["ok"] is True
    assert nothing.payload["result"] == "（暂无已授权的可读目录）"


# ------------------------------------------------ 越出白名单根：同样只给统一拒绝文案


@pytest.mark.parametrize("tool, argument", [("read_file", "path"), ("list_files", "subdir")])
def test_paths_outside_the_roots_get_the_generic_denial_text(tmp_path, tool, argument):
    """绝对路径、相对路径、../ 越界都一样：不带 allowed_read_roots 的服务器路径清单。"""
    _make_world(tmp_path)
    outside = tmp_path / "outside" / "secret.txt"
    outside.parent.mkdir()
    outside.write_text("token", encoding="utf-8")
    executor = _executor(tmp_path, authorised={"diary"})

    for path in ("/etc/passwd", str(outside), "outside/secret.txt", "../outside/secret.txt"):
        _assert_denied(asyncio.run(_call(executor, tool, **{argument: path})), path)


@pytest.mark.skipif(os.name == "nt", reason="符号链接在 Windows 需要额外权限，WSL 验证")
def test_symlink_pointing_outside_every_root_gets_the_generic_denial_text(tmp_path):
    diary_file, _ = _make_world(tmp_path)
    secret_dir = tmp_path / "secret"
    secret_dir.mkdir()
    (secret_dir / "token.txt").write_text("token", encoding="utf-8")
    (diary_file.parent / "escape").symlink_to(secret_dir, target_is_directory=True)
    executor = _executor(tmp_path, authorised={"diary"})

    _assert_denied(asyncio.run(_call(executor, "read_file", path="data/diary/escape/token.txt")))
    _assert_denied(asyncio.run(_call(executor, "list_files", subdir="data/diary/escape")))


# ------------------------------------------ 白名单根与解析基点也来自正在执行的执行器


def test_roots_and_base_come_from_the_executing_executor(tmp_path):
    """上面按构造顺序的用例只区分"有没有访问闸"：缺省根（data/data、data/diary）恰好
    也盖住日记文件。这里用一个缺省根盖不到的摄取库：只有读本执行器自己的根和基点，
    绝对路径与相对路径（按 base=tmp_path 解析）才都读得到。"""
    lib_dir = tmp_path / "data" / "diary" / "notes"
    lib_dir.mkdir(parents=True)
    (lib_dir / "a.md").write_text("笔记", encoding="utf-8")
    gated = _executor(tmp_path, authorised={"diary"})
    # 后建的无闸执行器独占 builtin._RUNTIME：根 = data/data、data/diary，基点 = data/
    _ungated_executor(tmp_path)

    absolute = asyncio.run(_call(gated, "read_file", path=str(lib_dir / "a.md")))
    relative = asyncio.run(_call(gated, "read_file", path="data/diary/notes/a.md"))
    listing = asyncio.run(_call(gated, "list_files", subdir="data/diary/notes"))

    for event in (absolute, relative):
        assert event.payload["ok"] is True, event.payload
        assert "笔记" in event.payload["result"]
    assert listing.payload["ok"] is True, listing.payload
    assert "a.md" in listing.payload["result"]


# ------------------------------- 解析/读取出错：不带服务器路径，不区分原因（授权区之外）
#
# expanduser()/resolve() 在授权判定之前就可能抛异常，read_text 也可能抛 OSError；
# 这些异常文本原样回给模型会带绝对路径（或让模型探测有哪些系统账号、哪些路径存在）。


@pytest.mark.parametrize("tool, argument", [("read_file", "path"), ("list_files", "subdir")])
def test_resolution_errors_get_the_generic_denial_text_and_no_server_path(
        tmp_path, tool, argument):
    _make_world(tmp_path)
    executor = _executor(tmp_path, authorised={"diary"})
    cases = {"~nosuchuser/x": {_ACCESS_DENIED_TEXT}, "data/diary/a\x00b": {_ACCESS_DENIED_TEXT},
             "a\x00b": {_ACCESS_DENIED_TEXT},
             # 名字过长：解析本身不报错，由授权闸判定；只有已授权区内才轮到读取/列目录失败
             "data/state/" + "a" * 300: {_ACCESS_DENIED_TEXT},
             "data/diary/" + "a" * 300: {_READ_FAILED_TEXT, "（目录不存在）"}}
    if os.name != "nt":  # 符号链接在 Windows 需要额外权限
        for where in ("data/state/loop", "data/diary/loop", "outside/loop"):
            (tmp_path / where).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / where).symlink_to("loop")
        cases["data/state/loop"] = {_ACCESS_DENIED_TEXT}  # 未授权目录里的环
        cases["outside/loop"] = {_ACCESS_DENIED_TEXT}  # 白名单根之外的环
        # 已授权目录里的环：Python 3.13 之前 resolve() 抛 RuntimeError（统一拒绝）；之后
        # resolve() 不再抛，随后读取/列目录失败——两种写法都只能是不带路径的固定文案
        cases["data/diary/loop"] = {_ACCESS_DENIED_TEXT, _READ_FAILED_TEXT, "（目录不存在）"}

    for path, allowed in cases.items():
        event = asyncio.run(_call(executor, tool, **{argument: path}))

        assert event.payload["result"] in allowed, (path, event.payload)
        assert not _mentions_a_server_path(event.payload["result"], tmp_path), path
        assert "Error" not in event.payload["result"], path


@pytest.mark.skipif(os.name == "nt", reason="Windows 的 expanduser 对未知用户不抛 RuntimeError")
def test_a_resolution_error_is_logged_with_its_detail_bound_to_the_call(tmp_path):
    _make_world(tmp_path)
    executor = _executor(tmp_path, authorised={"diary"})

    with _captured_warnings() as records:
        event = asyncio.run(_call(executor, "read_file", path="~nosuchuser/x"))

    _assert_denied(event)
    detail = [record for record in records if "RuntimeError" in record["message"]]
    assert detail and all(record["extra"].get("call_id") == "call_x" for record in detail)


def test_read_failures_inside_an_authorised_library_say_so_without_a_server_path(tmp_path):
    """已授权目录里的读取失败（不存在、是目录、名字过长）：ok=false，一句不带路径、
    不带异常类型的固定文案；异常细节只写 warning 日志（绑定本次调用的 call_id）。"""
    lib_dir = tmp_path / "data" / "diary" / "notes"
    (lib_dir / "sub").mkdir(parents=True)
    executor = _executor(tmp_path, authorised={"diary"})
    directory_error = "PermissionError" if os.name == "nt" else "IsADirectoryError"
    cases = [("data/diary/notes/nope.md", "FileNotFoundError", "nope.md"),
             (str(lib_dir / "nope.md"), "FileNotFoundError", "nope.md"),
             ("data/diary/notes/sub", directory_error, "sub"),
             ("data/diary/notes/" + "a" * 300 + ".md", "Error", "a" * 100)]  # Linux: [Errno 36]

    for path, error, name in cases:
        with _captured_warnings() as records:
            event = asyncio.run(_call(executor, "read_file", path=path))

        assert event.payload["ok"] is False, path
        assert event.payload["result"] == _READ_FAILED_TEXT, path
        # 异常细节（类型/原文，含具体路径）只在日志里，并绑定本次调用的 call_id
        detail = [record for record in records if error in record["message"] and name in record["message"]]
        assert detail, (path, [record["message"] for record in records])
        assert all(record["extra"].get("call_id") == "call_x" for record in detail), path


def test_a_readable_file_is_still_returned_after_the_read_failure_handling(tmp_path):
    lib_dir = tmp_path / "data" / "diary" / "notes"
    lib_dir.mkdir(parents=True)
    (lib_dir / "a.md").write_text("正文\n", encoding="utf-8")
    (lib_dir / "bad.md").write_bytes(b"ok \xff\xfe tail")  # 非法 UTF-8 仍按 replace 读出
    executor = _executor(tmp_path, authorised={"diary"})

    good = asyncio.run(_call(executor, "read_file", path="data/diary/notes/a.md"))
    odd = asyncio.run(_call(executor, "read_file", path="data/diary/notes/bad.md"))

    assert good.payload["ok"] is True and good.payload["result"] == "正文\n"
    assert odd.payload["ok"] is True and odd.payload["result"].startswith("ok ")
    assert odd.payload["result"].endswith(" tail")


# ------------------------------- 读不到文件不是越权：不进"白名单拒绝"的安全审计日志
#
# ToolExecutor._invoke 把每个 ToolRejected 记成"工具调用被白名单拒绝"（负空间的审计痕迹）。
# 授权区内读不到文件（不存在、是目录）是普通失败：结果仍是 ok=false 加固定文案，但不能把
# 它混进审计痕迹里，否则审计里的"拒绝"数会被模型写错的路径淹没。


def test_a_failed_read_inside_an_authorised_library_is_not_logged_as_a_whitelist_rejection(
        tmp_path):
    (tmp_path / "data" / "diary" / "notes" / "sub").mkdir(parents=True)
    executor = _executor(tmp_path, authorised={"diary"})

    for path in ("data/diary/notes/nope.md", "data/diary/notes/sub"):  # 不存在、是目录
        with _captured_logs() as records:
            event = asyncio.run(_call(executor, "read_file", path=path))

        assert event.payload["ok"] is False, path
        assert event.payload["result"] == _READ_FAILED_TEXT, path
        messages = [record["message"] for record in records]
        assert not any(_WHITELIST_REJECTION_LABEL in message for message in messages), path
        # 失败原因仍在 read_file 自己的 warning 里（绑定本次调用的 call_id）
        assert any("read_file 读取失败" in record["message"]
                   and record["extra"].get("call_id") == "call_x" for record in records), path


def test_a_real_denial_is_still_logged_as_a_whitelist_rejection(tmp_path):
    _make_world(tmp_path)
    executor = _executor(tmp_path, authorised={"diary"})

    with _captured_logs() as records:
        event = asyncio.run(_call(executor, "read_file", path="data/state/library_access.json"))

    _assert_denied(event)
    denials = [record for record in records if _WHITELIST_REJECTION_LABEL in record["message"]]
    assert len(denials) == 1
    assert denials[0]["level"].name == "WARNING"
    assert denials[0]["extra"].get("call_id") == "call_x"
    assert denials[0]["extra"].get("tool") == "read_file"


# ------------------------------------ list_files 的显式 subdir：存在性只在授权区内可见
#
# 已授权区里不存在的目录说「目录不存在」（授权区内的存在性不是秘密，模型写错路径要能
# 分辨）；已存在的空目录说「目录为空」；未授权/越界/内部目录一律统一拒绝文案，
# 不能让"不存在"变成探测未授权区目录结构的侧信道。


def test_list_files_of_a_missing_subdir_inside_an_authorised_area_says_it_does_not_exist(tmp_path):
    (tmp_path / "data" / "diary").mkdir(parents=True)
    (tmp_path / "data" / "diary" / "notes").mkdir(parents=True)
    executor = _executor(tmp_path, authorised={"diary"})

    for subdir in ("data/diary/notes/nope", "data/diary/nope", "data/diary/notes/nope/deeper",
                   "data/diary/notes/" + "a" * 300):
        event = asyncio.run(_call(executor, "list_files", subdir=subdir))

        assert event.payload["ok"] is True, subdir
        assert event.payload["result"] == "（目录不存在）", subdir


def test_list_files_of_an_existing_empty_directory_or_a_file_still_says_empty(tmp_path):
    notes_dir = tmp_path / "data" / "diary" / "notes"
    (notes_dir / "empty").mkdir(parents=True)
    (notes_dir / "a.md").write_text("正文", encoding="utf-8")
    executor = _executor(tmp_path, authorised={"diary"})

    for subdir in ("data/diary/notes/empty", "data/diary/notes/a.md"):
        event = asyncio.run(_call(executor, "list_files", subdir=subdir))

        assert event.payload["ok"] is True, subdir
        assert event.payload["result"] == "（目录为空）", subdir


def test_list_files_does_not_tell_missing_from_existing_outside_the_authorised_area(tmp_path):
    _make_world(tmp_path)  # data/diary（已授权）、data/state（存在但未授权）
    executor = _executor(tmp_path, authorised={"diary"})

    for subdir in ("data/state", "data/nope", "data/state/nope", "nope", "../nope",
                   "/nonexistent/dir"):
        _assert_denied(asyncio.run(_call(executor, "list_files", subdir=subdir)), subdir)


# ------------------------------------------ list_files 结果不超过 tool_result 字符上限
#
# 每行是相对 base 的路径，路径深时 200 行远超 8000 字符，执行边界的 truncate_result 会
# 在某一行中间切断（末行成了半截路径，而且模型不知道丢了多少）。list_files 自己按整行
# 取，末行写明有多少个文件没列出。


def _make_deep_library(tmp_path, count, pad):
    """count 个文件，每行 = "data/diary/notes/" + pad 个 x + 3 位序号 + ".md"。"""
    lib_dir = tmp_path / "data" / "diary" / "notes"
    lib_dir.mkdir(parents=True)
    for index in range(count):
        (lib_dir / f"{'x' * pad}{index:03d}.md").write_text("正文", encoding="utf-8")
    return _executor(tmp_path, authorised={"diary"})


# 行长 84（pad 61 + 23）和 103（pad 80 + 23，每行连换行正好 104，最后一行落在末行
# 交代需要的空间里：不给交代留位的话总长会超过上限）
@pytest.mark.parametrize("pad", [61, 80], ids=["80-char-lines", "99-char-lines"])
def test_list_files_never_exceeds_the_result_cap_with_a_partial_last_line(tmp_path, pad):
    executor = _make_deep_library(tmp_path, 200, pad)

    event = asyncio.run(_call(executor, "list_files", subdir="data/diary/notes"))

    assert event.payload["ok"] is True
    text = event.payload["result"]
    assert len(text) <= TOOL_RESULT_MAX_CHARS
    assert "[truncated]" not in text  # 执行边界没有再截一刀
    *listed, notice = text.split("\n")
    matched = _NOTICE_PATTERN.fullmatch(notice)
    assert matched, notice
    assert 70 <= len(listed) < 200 and len(listed) + int(matched.group(1)) == 200
    # 列出的是排序后的前缀（中间不缺），且每一行都能原样交给 read_file
    assert listed == [f"data/diary/notes/{'x' * pad}{index:03d}.md" for index in range(len(listed))]
    for line in listed:
        read = asyncio.run(_call(executor, "read_file", path=line))
        assert read.payload["ok"] is True, (line, read.payload)


def test_list_files_result_of_exactly_the_cap_length_is_not_shortened(tmp_path):
    """63 行 x 126 个字符（"data/diary/notes/" 17 + 103 个 x + 序号与后缀 6）+ 62 个换行
    = 8000：恰好等于上限，不算超限，不加交代。"""
    executor = _make_deep_library(tmp_path, 63, 103)

    text = asyncio.run(_call(executor, "list_files", subdir="data/diary/notes")).payload["result"]

    assert len(text) == TOOL_RESULT_MAX_CHARS
    assert len(text.split("\n")) == 63 and not _NOTICE_PATTERN.search(text)


def test_the_two_hundred_entry_cap_is_global_across_subdirectories(tmp_path):
    diary_dir = tmp_path / "data" / "diary"
    for name in ("alpha", "beta"):
        (diary_dir / name).mkdir(parents=True)
        for index in range(150):
            (diary_dir / name / f"f{index:03d}.md").write_text("x", encoding="utf-8")
    executor = _executor(tmp_path, authorised={"diary"})

    lines = _lines(asyncio.run(_call(executor, "list_files")))

    assert len(lines) == 201  # 200 个文件 + 一句交代；不是每个子目录各取 200
    assert lines[0] == "data/diary/alpha/f000.md" and lines[149] == "data/diary/alpha/f149.md"
    assert lines[150] == "data/diary/beta/f000.md" and lines[199] == "data/diary/beta/f049.md"
    assert lines[200] == _omitted_notice(100)

def test_list_files_without_subdir_skips_and_logs_a_subdirectory_it_cannot_stat(
        tmp_path, monkeypatch):
    """日记目录下某个子目录判不了类型（权限等 OSError）：这个子目录不列、写 warning，
    别的照常列，异常文本不回给模型。"""
    diary_dir = tmp_path / "data" / "diary"
    for name in ("locked", "open"):
        (diary_dir / name).mkdir(parents=True)
        (diary_dir / name / "a.md").write_text("正文", encoding="utf-8")
    executor = _executor(tmp_path, authorised={"diary"})
    real_is_dir = Path.is_dir

    def is_dir(self):
        if self.name == "locked":
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", is_dir)

    with _captured_warnings() as records:
        event = asyncio.run(_call(executor, "list_files"))

    assert _lines(event) == ["data/diary/open/a.md"]
    assert any("locked" in record["message"] and record["extra"].get("call_id") == "call_x"
               for record in records)

def test_list_files_without_subdir_says_so_when_the_authorised_directory_does_not_exist_yet(tmp_path):
    """全新安装：日记目录还没创建，已授权也没有东西可列。"""
    executor = _executor(tmp_path, authorised={"diary"})
    assert not (tmp_path / "data" / "diary").exists()

    event = asyncio.run(_call(executor, "list_files"))

    assert event.payload["ok"] is True
    assert event.payload["result"] == "（暂无已授权的可读目录）"

def test_list_files_skips_a_file_name_that_is_not_valid_utf8_and_the_sibling_stays_readable(
        tmp_path):
    lib_dir = tmp_path / "data" / "diary" / "notes"
    lib_dir.mkdir(parents=True)
    (lib_dir / "ok.md").write_text("正文", encoding="utf-8")
    bad_file = os.fsencode(str(lib_dir)) + b"/bad\xff.md"
    bad_dir = os.fsencode(str(lib_dir)) + b"/dir\xfe"
    try:
        with open(bad_file, "wb") as handle:
            handle.write(b"x")
        os.mkdir(bad_dir)
        with open(bad_dir + b"/inner.md", "wb") as handle:
            handle.write(b"x")
    except OSError as exc:
        pytest.skip(f"文件系统不接受非 UTF-8 文件名：{exc}")
    executor = _executor(tmp_path, authorised={"diary"})

    for args in ({}, {"subdir": "data/diary/notes"}):
        with _captured_warnings() as records:
            event = asyncio.run(_call(executor, "list_files", **args))  # 不抛 UnicodeEncodeError

        assert _lines(event) == ["data/diary/notes/ok.md"], args
        event.payload["result"].encode("utf-8")
        skipped = [record for record in records if "UTF-8" in record["message"]]
        assert len(skipped) == 2 and all(
            record["extra"].get("call_id") == "call_x" for record in skipped), args
    read = asyncio.run(_call(executor, "read_file", path="data/diary/notes/ok.md"))
    assert read.payload["ok"] is True and read.payload["result"] == "正文"


# 显式 subdir 经符号链接别名落进路径含非法 UTF-8 名字的目录：执行器层同样不抛异常，
# 返回（目录为空），只记一条绑定 call_id 的 warning。


@pytest.mark.skipif(os.name == "nt", reason="Windows 文件名总是合法 Unicode，WSL 验证")
@pytest.mark.parametrize("below", [False, True], ids=["alias-is-the-bad-directory", "alias-is-below-it"])
def test_list_files_of_a_symlink_alias_to_a_non_utf8_directory_is_empty_and_logged(tmp_path, below):
    lib_dir = tmp_path / "data" / "diary" / "notes"
    lib_dir.mkdir(parents=True)
    bad_dir = os.fsencode(str(lib_dir)) + b"/bad\xfe"
    target = bad_dir + b"/sub" if below else bad_dir
    try:
        os.mkdir(bad_dir)
        if below:
            os.mkdir(target)
        with open(target + b"/inner.md", "wb") as handle:
            handle.write(b"x")
        os.symlink(target, lib_dir / "link", target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"文件系统不接受非 UTF-8 文件名：{exc}")
    executor = _executor(tmp_path, authorised={"diary"})

    with _captured_warnings() as records:
        event = asyncio.run(_call(executor, "list_files", subdir="data/diary/notes/link"))  # 不抛 UnicodeEncodeError

    assert event.payload["ok"] is True and event.payload["result"] == "（目录为空）"
    event.payload["result"].encode("utf-8")
    skipped = [record for record in records if "UTF-8" in record["message"]]
    assert len(skipped) == 1 and skipped[0]["extra"].get("call_id") == "call_x"
