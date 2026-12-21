"""storage/extension.py ——知识检索装配槽（B1 接线面）。

 knowledge 与 tools/builtin 之间没有 import 依赖（knowledge 不 import
tools），但运行时协作需要两者接上：知识库构造时登记大文件检索回调，
``knowledge_search(scope="files")`` 执行时回调知识检索。本模块是中立的槽位
（slot）：双方都只 import storage（任何模块都可以 import storage），在各自导入/
构造时点登记，运行期经槽位解引用——依赖方向不变式由 import 面保证，协作由数据
面完成（builtin._RUNTIME 同款装配数据面）。

（web 感官的知识面自装不走本槽：经 kernel/assembly 桥取得，
见该模块 docstring。）

旧 ``file_search`` 工具与其按需注册激活槽已下线：大文件检索统一为
``knowledge_search(scope="files")``，不再有第二个工具名。
"""

from __future__ import annotations

from typing import Callable

# 槽位状态（进程级装配数据面，与 tools/builtin._RUNTIME 同性质；测试经重复
# 登记以最新为准——同一进程内多 KB 实例/多数据根时，最后装配者持后端）
_fs_backend: Callable | None = None


def set_file_search_backend(backend: Callable) -> None:
    """登记大文件检索后端（KnowledgeBase 构造时；最新登记者生效）。"""
    global _fs_backend
    _fs_backend = backend


def file_search_backend() -> Callable | None:
    """运行期取大文件检索后端；未登记 → None（工具降级说明文案）。"""
    return _fs_backend


# --------------------------------------------------- knowledge_search 装配槽
#
# 知识域检索工具：装配根登记后端，工具运行期取用；未登记 = 可解释降级文案。
# 知识域→tools 仍无 import 边。

_ks_backend: Callable | None = None


def set_knowledge_search_backend(backend: Callable) -> None:
    """登记 knowledge_search 检索回调（装配根；最新登记者生效）。"""
    global _ks_backend
    _ks_backend = backend


def knowledge_search_backend() -> Callable | None:
    """knowledge_search 运行期取检索后端；未登记 → None（工具降级说明文案）。"""
    return _ks_backend


# knowledge_status 后端：知识库阅读进度只读投影（Spec 6.1 AI 可见已读/未读/待重读）。
_kstatus_backend: Callable | None = None


def set_knowledge_status_backend(backend: Callable) -> None:
    """登记 knowledge_status 进度回调（装配根；最新登记者生效）。"""
    global _kstatus_backend
    _kstatus_backend = backend


def knowledge_status_backend() -> Callable | None:
    """knowledge_status 运行期取进度后端；未登记 → None（工具降级说明文案）。"""
    return _kstatus_backend


# --------------------------------------------------- knowledge_read 装配槽
#
# 知识域续读工具：按 doc_id/seq 定位、续读已授权库当前版本的
# 相邻切块。装配根登记后端，工具运行期取用；未登记 = 可解释降级文案。

_kread_backend: Callable | None = None


def set_knowledge_read_backend(backend: Callable) -> None:
    """登记 knowledge_read 续读回调（装配根；最新登记者生效）。"""
    global _kread_backend
    _kread_backend = backend


def knowledge_read_backend() -> Callable | None:
    """knowledge_read 运行期取续读后端；未登记 → None（工具降级说明文案）。"""
    return _kread_backend


# --------------------------------------------------- knowledge_libraries 装配槽
#
# 知识库目录工具：只读列出 AI 访问已开启的库（名称/说明/类型/文档数/更新时间）。
# 装配根登记回调，工具运行期取用；未登记 = 可解释降级文案（目录不常驻 system 段，
# 只在模型调用本工具时返回）。

_klibs_backend: Callable | None = None


def set_knowledge_libraries_backend(backend: Callable) -> None:
    """登记 knowledge_libraries 目录回调（装配根；最新登记者生效）。"""
    global _klibs_backend
    _klibs_backend = backend


def knowledge_libraries_backend() -> Callable | None:
    """knowledge_libraries 运行期取目录后端；未登记 → None（工具降级说明文案）。"""
    return _klibs_backend


# --------------------------------------------------- file_search 库授权槽位
#
# file_search 检索长期保存的大文件（scope=
# 'permanent'）时按文档的 library_id 过滤已授权库；会话附件（scope='session'）
# 不是库，不受影响。knowledge 域构造 KnowledgeBase 早于 main 装配出
# LibraryAccess（见 main._build_library_access 的装配顺序注释），本槽位允许
# 装配根晚于 KnowledgeBase 构造完成后再补登记——file_search 运行期现查槽位，
# 不依赖构造期快照。

_library_access: object | None = None


def set_library_access(access) -> None:
    """登记库级 AI 访问授权对象（``LibraryAccess`` 鸭子面：``is_authorised``）；
    最新登记者生效。"""
    global _library_access
    _library_access = access


def library_access():
    """file_search 运行期取库授权对象；未登记 → None——`KnowledgeBase`
    据此口径：永久大文件一律不可检索（失败关闭，和"记录不可用"同一后果）。"""
    return _library_access
