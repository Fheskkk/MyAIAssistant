"""后端服务端版本号的唯一定义源（三段式 X.Y.Z）。

同时声明可选的客户端最低版本门槛（GET /version 的 min_pc_version /
min_android_version 键，空串 = 不限制）。代码声明是缺省值；本机差异可经
环境变量 ASSISTANT_MIN_PC_VERSION / ASSISTANT_MIN_ANDROID_VERSION 覆盖
（适配器读取，优先级 env > 本文件常量）。
"""

from __future__ import annotations

SERVER_VERSION = "0.11.0"

# 客户端最低版本（三段式；空串 = 不限制）。只声明不强制：服务端不做拒绝，
# 由客户端自行比较并提示升级——升级期两端必须保持可连接（向后兼容）。
MIN_PC_VERSION = ""
MIN_ANDROID_VERSION = ""

__all__ = ["SERVER_VERSION", "MIN_PC_VERSION", "MIN_ANDROID_VERSION"]
