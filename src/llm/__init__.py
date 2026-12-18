"""llm/ ——推理基底：providers 路由 · roles 解析 · model_caps · translate()。

我是：共享推理基础设施 + 协议翻译层。我不是：任何业务模块的私产（里
它悬在对话层，是反向依赖的根源）——谁都能调，不属于任何模块。
实现分布：chat.py（StreamChunk/ToolCallRequest 契约）、translate.py
（SemanticContext → OpenAI 兼容 messages）、providers.py（LLMClient 协议 +
models.yaml 两段式装载 + OpenAI 兼容流式客户端）。
"""
