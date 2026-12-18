"""llm/dialects.py ——OpenAI 兼容方言适配层（唯一面）。

各家 chat/completions 端点的请求形态差异（鉴权头、预算参数名、附加报文）只在本模块
适配；差异**数据**登记在 configs/provider_registry.yaml 的 dialects 段（llm/registry
装载，measured {vendor, version, why} 三键必填），本模块只做把数据落到请求上的机械面。
llm/ 内其他模块零鉴权头/零方言字面量。

实测注释纪律（来源见 README「致谢」）：每个适配分支上方写
  `# 方言实测[<适配点>]: 厂商=…；版本=…；为什么=…`
——静态扫描可审计；数据层的同款三键在注册表 measured 字段。

dialect=None = 基线（openai_strict 同形）：直接 new 客户端（测试/未经工厂的调用）
与工厂选中 openai_strict 的请求逐字一致。
"""

from __future__ import annotations

from src.llm.registry import Dialect

# 预算键在请求体里的基线名（OpenAICompatClient/LLMInjectionGuard/VisionClient 恒带）
BASE_MAX_TOKENS_KEY = "max_tokens"


def auth_headers(api_key: str, dialect: Dialect | None) -> dict:
    """鉴权头：空密钥 = 无头（本地端点哨兵/无密钥形态）。"""
    if not api_key:
        return {}
    if dialect is None or dialect.auth == "bearer":
        # 方言实测[auth=bearer]: 厂商=OpenAI 及兼容端（含 dashscope compatible-mode）；
        # 版本=chat/completions v1 官方文档；为什么=OpenAI 及兼容端的标准请求头（本实现离线未真机复验）
        return {"Authorization": f"Bearer {api_key}"}
    # 方言实测[auth=header]: 厂商=按注册表条目（如 Azure 式 api-key 头）；版本=以条目
    # measured.version 为准；为什么=部分兼容端不认 Bearer，头名由数据层声明（零代码扩展）
    return {dialect.auth_header: api_key}


def apply_body(body: dict, dialect: Dialect | None) -> dict:
    """请求体方言化（返回新 dict，不改入参）：预算键改名 + 附加报文合入。"""
    if dialect is None:
        return body
    out = dict(body)
    if dialect.max_tokens_param != BASE_MAX_TOKENS_KEY and BASE_MAX_TOKENS_KEY in out:
        # 方言实测[max_tokens_param]: 厂商=按注册表条目（如新一代推理型号端点只认
        # max_completion_tokens）；版本=以条目 measured.version 为准；为什么=预算必带，
        # 参数名不对 = 端点 400 或静默忽略预算
        out[dialect.max_tokens_param] = out.pop(BASE_MAX_TOKENS_KEY)
    if dialect.extra_body:
        # 方言实测[extra_body]: 厂商=按注册表条目；版本=以条目 measured.version 为准；
        # 为什么=能力开关类私有参数（如思考模式开关）只在声明它的端点下发；保留键不可覆盖
        # （registry 校验面拒绝），故此处只追加
        out.update(dict(dialect.extra_body))
    return out
