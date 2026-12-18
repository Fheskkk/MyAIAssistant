"""soul/ ——灵魂（T2 生产者）：3 个 MD 管理 · render_full() 每轮全文注入 · 夜间段落级重写。

三部分职责：identity.md（身份，极少变）、values.md（价值观，改动门槛高）、
relationship.md（关系，日常演化——重要事实、长期偏好与当前关系状态）。

我是：身份中心的一半。我不是：配置文件目录（soul/*.md 的读写走 storage；
每次自我改写留痕 soul_rewritten 事件）。
"""
