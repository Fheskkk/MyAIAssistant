"""storage/extension.py ——file_search 装配槽（B1 接线面）。

 knowledge 与 tools/builtin 之间没有 import 依赖（knowledge 不 import
tools），但运行时协作需要两者接上：知识库大文件
入库后要按需注册 file_search 工具（三档处理表大档），file_search 工具执行时
要回调知识检索。本模块是中立的槽位（slot）：双方都只 import
storage（任何模块都可以 import storage），在各自导入/构造时点
登记，运行期经槽位解引用——依赖方向不变式由 import 面保证，协作由数据面
完成（builtin._RUNTIME 同款装配数据面）。

（web 感官的知识面自装不走本槽：经 kernel/assembly 桥取得，
见该模块 docstring。）

两个槽位：
- file_search 激活：知识库大文件首次入库时 request_file_search_activation()
  （按需注册，三档处理表大档）；tools/builtin 导入时 set_file_search_activator
  登记激活器并**冲账挂起请求**（上传先于 tools 导入的时序合法——注册表就绪
  后补注册）。激活幂等（REGISTRY 单名覆盖）。
- file_search 后端：知识库构造时 set_file_search_backend 登记检索回调（知识库
  自身的 file_search 检索方法）；工具运行期 file_search_backend() 取用，未登记 =
  工具返回降级说明文案（不炸执行边界，  同款循环不中断）。
"""

from __future__ import annotations

from typing import Callable

# 槽位状态（进程级装配数据面，与 tools/builtin._RUNTIME 同性质；测试经重复
# 登记以最新为准——同一进程内多 KB 实例/多数据根时，最后装配者持后端）
_fs_activator: Callable | None = None
_fs_pending: bool = False
_fs_backend: Callable | None = None


def request_file_search_activation() -> None:
    """大文件入库后的按需注册请求（幂等）：激活器已就绪 → 立即注册；未就绪
    （tools 尚未导入）→ 挂起，激活器登记时冲账。"""
    global _fs_pending
    if _fs_activator is not None:
        _fs_activator()
        return
    _fs_pending = True


def set_file_search_activator(activator: Callable) -> None:
    """登记激活器（tools/builtin 导入时）并冲账挂起的注册请求。"""
    global _fs_activator, _fs_pending
    _fs_activator = activator
    if _fs_pending:
        _fs_pending = False
        activator()


def set_file_search_backend(backend: Callable) -> None:
    """登记 file_search 检索后端（KnowledgeBase 构造时；最新登记者生效）。"""
    global _fs_backend
    _fs_backend = backend


def file_search_backend() -> Callable | None:
    """file_search 运行期取检索后端；未登记 → None（工具降级说明文案）。"""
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
