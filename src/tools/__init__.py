"""tools/ ——行动器官：@ 注册表 + 权限白名单 + 内置工具。

我是：工具注册表，只被 kernel 循环调用（辐条）。我不是：公共服务——器官间
零横向调用，tools 不被 memory/soul/adapters 调用。
（实现分布：registry（注册表+执行边界）与
builtin（内置工具：待办/意图、只读文件、联网搜索、知识库检索、接力派发等）；
websearch（双渠道 provider）与 builtin 同包。）

import 顺序即装配序：websearch 先于 builtin（builtin 的 web_search 引用它），
builtin 的导入即完成内置工具的 @tool 注册（描述与实现同文件，防漂移）
——任何 `import src.tools.*` 都保证注册表就绪。
"""

from src.tools import websearch as _websearch  # noqa: F401 — 先于 builtin（装配序）
from src.tools import builtin as _builtin  # noqa: F401 — import 即注册内置工具
from src.tools import accounting_tools as _accounting_tools  # noqa: F401 — 账本工具注册
from src.tools import recall_tools as _recall_tools  # noqa: F401 — 对话原文检索/续读工具注册
from src.tools import notes_tools as _notes_tools  # noqa: F401 — AI 文档区工具注册
