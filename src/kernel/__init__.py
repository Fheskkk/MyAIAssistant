"""kernel/ ——认知内核：事件循环 · ContextBuilder · 压缩 · 崩溃恢复。

我是：唯一的认知循环（行为中心）。我不是：身份核心——全系统唯一无状态模块
（活跃会话是折叠态=T0 派生，灵魂记忆在 T2，规范在配置）。
实现分布：kernel/kernel.py（信箱循环 + 每会话串行锁 + 崩溃恢复扫描）与
kernel/context.py（ContextBuilder 最小版 + SemanticContext）；
kernel/compressor.py（ContextCompressor 上下文压缩）。

（arch -9）：本包任何文件模块顶层禁止可变赋值，常量 frozenset/tuple
除外——因此本 __init__ 只含 docstring，不设 __all__ 等可变量。
"""
