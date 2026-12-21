"""llm/embedding_status.py ——embedding 的状态声明：客户端自述的模型标签。

我是：状态面（/config/capabilities 的 embedding 段）用的只读辅助——
embedding_model_label 给出客户端自述的模型名。我不是：embedding 客户端（归
src/llm/embedding）、向量库（落库与向量空间命名归 storage / knowledge）或换模型后的
重嵌执行者（知识库向量空间的建立、切换与重建走 /knowledge/embeddings/* 管理面）。
"""

from __future__ import annotations


def embedding_model_label(client) -> str:
    """状态面展示的 embedding 模型名：客户端在场 = 自述模型名；缺席 = unconfigured。"""
    if client is None:
        return "unconfigured"
    return str(getattr(client, "model", "") or "unknown")
