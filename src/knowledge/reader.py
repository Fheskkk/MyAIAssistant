"""knowledge/reader.py —— 摄取目录的唯一只读访问单元。

我是：摄取根目录的**全部**文件系统读面——目录枚举（os.walk 剪枝）与文件内容
读取（open 显式 `"rb"`）。我不是：摄取语义（指纹比对/稳定窗/提取/落账归
`knowledge.ingest`），也不拥有任何写通道。

只读防线（AST + 动态双重断言）：
- 本文件内所有 `open` 模式的**字面量**只能是 `"r"` / `"rb"`（AST 扫描）；
- 本文件不出现 write_text/write_bytes/unlink/rename/replace/rmdir/remove/
  truncate/chmod/utime/mkdir/makedirs/touch/rmtree/copy/move 等写或变更原语；
- `ingest`/提取器不得绕过本单元直接 open 摄取目录（动态调用栈收敛守卫：
  对摄取目录的 open 调用栈必须含 `src.knowledge.reader`）。

扫描完整性：
- `scan` 只返回**完整**清单，或抛 `ScanIncomplete(OSError)`：目录枚举失败
  （权限/卸载/扫描期消失）与候选文件 `stat` 失败都向上暴露，绝不静默返回
  「少了一些文件」的结果——调用方据此跳过本轮，不得推断删除。

枚举纪律（零接触）：
- 内置黑名单目录 `.obsidian` / `.trash` / `.stfolder` / `.syncthing` 恒剪枝
  ——**在 os.walk topdown 阶段从 dirnames 移除，绝不 scandir 下钻**；
- 临时文件（`~` 开头 / `.tmp` 结尾）与自定义黑名单 glob（相对摄取根）零接触；
- `whitelist` 非空时只枚举白名单子目录（根目录文件不读，白名单外的目录不
  下钻）；空 = 全根（内置黑名单仍生效）。
- 符号链接不跟随（`os.stat(..., follow_symlinks=False)` 且仅接受常规文件），
  防经软链读出摄取根。

本模块是唯一读单元，故不 import 任何 `src.*` 业务模块（保持纯文件系统面）。
"""

from __future__ import annotations

import fnmatch
import os
import stat as _stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

# 内置默认黑名单目录（恒生效，用户配置不可关闭）
BUILTIN_BLACKLIST_DIRS = frozenset(
    {".obsidian", ".trash", ".stfolder", ".syncthing"}
)
_TEMP_PREFIX = "~"
_TEMP_SUFFIX = ".tmp"


@dataclass(frozen=True)
class ScannedFile:
    """一次扫描命中的常规文件（相对路径 POSIX + 绝对路径 + 秒级 mtime）。"""

    relative_path: str
    absolute_path: str
    mtime: float
    size: int


class ScanIncomplete(OSError):
    """扫描不完整（目录不可列出 / 候选文件 stat 失败 / 根不可达）。

    语义：`scan` 只返回**完整**清单；任何枚举或 stat 错误都汇总到本异常，
    绝不返回「少了一些文件」的部分结果。调用方（摄取轮/重建）必须按
    「本轮不可达」处理，不得把缺失文件推断为删除。
    """

    def __init__(self, errors) -> None:
        self.errors = tuple(str(error) for error in errors)
        detail = "; ".join(self.errors) or "unknown scan error"
        super().__init__(f"扫描不完整：{detail}")


def _is_temp_name(name: str) -> bool:
    """临时文件/目录名：`~` 开头或 `.tmp` 结尾（编辑器/同步器残留）。"""
    return name.startswith(_TEMP_PREFIX) or name.endswith(_TEMP_SUFFIX)


def _matches_pattern(relative_path: str, pattern: str) -> bool:
    """自定义黑名单 glob 匹配（相对摄取根 POSIX 路径）。

    同时接受 shell 风格（fnmatch，`notes/secret*`）与 pathlib 风格
    （`PurePosixPath.match`，支持 `**`）；任一命中即黑名单。
    """
    pat = str(pattern or "").strip().strip("/")
    if not pat:
        return False
    if fnmatch.fnmatchcase(relative_path, pat):
        return True
    try:
        return PurePosixPath(relative_path).match(pat)
    except ValueError:
        return False


def _custom_blacklisted(relative_path: str, blacklist) -> bool:
    return any(_matches_pattern(relative_path, pat) for pat in blacklist)


def _normalize_whitelist(whitelist) -> tuple[str, ...]:
    """白名单归一：去掉空项/`./`/尾部斜杠；`.` 或空串 = 全根（返回空元组）。"""
    out: list[str] = []
    for item in whitelist or ():
        text = str(item or "").strip()
        while text.startswith("./"):
            text = text[2:]
        text = text.strip("/")
        if not text or text == ".":
            return ()
        out.append(PurePosixPath(text).as_posix())
    return tuple(out)


def _join(relative_dir: str, name: str) -> str:
    return f"{relative_dir}/{name}" if relative_dir else name


def _relative_of(directory: str, root: str) -> str:
    rel = os.path.relpath(directory, root)
    if rel == ".":
        return ""
    return Path(rel).as_posix()


def _whitelist_allows_dir(relative_dir: str, whitelist: tuple[str, ...]) -> bool:
    """目录是否可下钻：白名单条目本身、其祖先/后代（祖先用于走到条目）。"""
    if not whitelist:
        return True
    for entry in whitelist:
        if (
            relative_dir == entry
            or relative_dir.startswith(entry + "/")
            or entry.startswith(relative_dir + "/")
        ):
            return True
    return False


def _whitelist_allows_file(relative_path: str, whitelist: tuple[str, ...]) -> bool:
    """文件是否可读：只允许白名单条目之下（非根目录文件）。"""
    if not whitelist:
        return True
    for entry in whitelist:
        if relative_path == entry or relative_path.startswith(entry + "/"):
            return True
    return False


def scan(root, *, whitelist=(), blacklist=()) -> list[ScannedFile]:
    """枚举摄取根下的可读常规文件（只枚举、不读内容；黑名单零下钻）。

    契约：返回按相对路径排序的**完整** ScannedFile 列表，或抛
    `ScanIncomplete`（OSError 子类）：
    - root 不存在/非目录/不可列举；
    - 任一子目录 scandir 失败（权限、卸载、扫描期消失）；
    - 任一候选文件 stat 失败（枚举与 stat 之间的竞态/权限）。
    绝不返回「静默少了若干文件」的部分结果——调用方据此跳过本轮，不得把
    缺失推断为删除。

    黑名单/白名单/临时文件剪枝语义不变：被剪枝的目录不 scandir、被剪枝的
    文件不 stat。
    """
    root_text = os.fspath(root)
    if not os.path.isdir(root_text):
        raise ScanIncomplete([f"摄取根不可达或不是目录：{root_text}"])
    whitelist_norm = _normalize_whitelist(whitelist)
    patterns = tuple(str(p) for p in (blacklist or ()))
    errors: list[str] = []

    def _on_walk_error(exc: OSError) -> None:
        # os.walk 默认吞 scandir 错误；这里必须留下证据（否则空清单会被
        # 误判为「全部文件消失」）。
        errors.append(f"目录枚举失败：{type(exc).__name__}: {exc}")

    found: list[ScannedFile] = []
    for dirpath, dirnames, filenames in os.walk(root_text, onerror=_on_walk_error):
        relative_dir = _relative_of(dirpath, root_text)
        kept: list[str] = []
        for name in sorted(dirnames):
            if _is_temp_name(name) or name in BUILTIN_BLACKLIST_DIRS:
                continue
            relative_sub = _join(relative_dir, name)
            if _custom_blacklisted(relative_sub, patterns):
                continue
            if not _whitelist_allows_dir(relative_sub, whitelist_norm):
                continue
            kept.append(name)
        dirnames[:] = kept  # topdown 剪枝：黑名单/白名单外目录绝不 scandir
        for name in sorted(filenames):
            if _is_temp_name(name):
                continue
            relative_path = _join(relative_dir, name)
            if _custom_blacklisted(relative_path, patterns):
                continue
            if not _whitelist_allows_file(relative_path, whitelist_norm):
                continue
            absolute_path = os.path.join(dirpath, name)
            try:
                info = os.stat(absolute_path, follow_symlinks=False)
            except OSError as exc:
                # 不静默丢弃：丢一个候选文件等价于把它当作「已删除」。
                errors.append(
                    f"stat 失败：{relative_path}：{type(exc).__name__}: {exc}"
                )
                continue
            if not _stat.S_ISREG(info.st_mode):
                continue  # 软链/目录/设备一律不读（防软链逃逸）
            found.append(
                ScannedFile(
                    relative_path=relative_path,
                    absolute_path=absolute_path,
                    mtime=float(info.st_mtime),
                    size=int(info.st_size),
                )
            )
    if errors:
        raise ScanIncomplete(errors)
    found.sort(key=lambda item: item.relative_path)
    return found


def read_bytes(absolute_path) -> bytes:
    """读取单个摄取文件的原始字节（唯一内容读入口；模式字面量 `"rb"`）。"""
    with open(os.fspath(absolute_path), "rb") as handle:
        return handle.read()


def read_head(absolute_path, max_bytes: int = 65536) -> bytes:
    """读取文件头部**有界**字节（backfill 排序用的轻量元数据读）。

    只用于 content_time 排序提示（frontmatter `date` / 文件名日期 / mtime），
    不替代 `read_bytes` 的整篇读取：调用方只解析头部 frontmatter，超长文件
    不整读。模式仍为字面量 `"rb"`，写原语零新增（只读防线不变）。
    """
    limit = max(0, int(max_bytes))
    with open(os.fspath(absolute_path), "rb") as handle:
        return handle.read(limit)
