"""服务端内置 Git 数据备份。

模块边界：
- ``categories``：用户可选的数据类别与存储映射；
- ``config``：备份设置（backup.local.yaml）读取/校验/原子写；
- ``schedule``：每天/每周调度与重试计算（纯函数）；
- ``repository``：裸 Git 仓库、路径/挂载校验、提交/标签/保留/导出；
- ``package``：按类别生成备份包并自检；
- ``restore``：按类别恢复与命令行入口；
- ``service``：运行、调度、状态、恢复启动编排。
"""

from __future__ import annotations

__all__ = [
    "categories",
    "config",
    "errors",
    "package",
    "repository",
    "restore",
    "schedule",
    "service",
]