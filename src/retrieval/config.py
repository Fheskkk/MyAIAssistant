"""retrieval/config.py ——共享检索配置：重排协议/开关与预算、embedding 批量上限。

我是：configs/memory.yaml `retrieval:` 段的唯一装载点——装配根据此构造重排客户端
（协议、路径、鉴权、超时）与总开关。我不是：各领域检索器自己的参数（RRF 常数、
BM25 各腿参数归各领域，知识库的在 knowledge.yaml）；也不是配置体检与迁移
（归 src/common/config_lifecycle）。

重排协议键（全部带出厂默认，缺省 = 不做重排，绝不偷偷回退聊天模型）：
  rerank            总开关（false = 用户关闭，零调用、状态报 off）
  rerank_protocol   重排协议：""（未配置）/ cohere / tei；空 = 未配置（状态报
                    unconfigured；注册表能按模型名认出协议时以注册表为准）
  rerank_path       路径覆盖（拼在渠道 base_url 之后；空 = 按协议缺省：
                    cohere → /v1/rerank，tei → /rerank）
  rerank_auth       鉴权：bearer（缺省）/ header（自定义头名）/ none
  rerank_auth_header  auth=header 时的头名（如 api-key）

来源与覆盖语义：tracked（configs/memory.yaml）⊕ 本机覆盖层（memory.local.yaml，
v1 部分覆盖层）的 retrieval: 段逐键继承，文件定位经 config_sources.memory（体检
同源）。全部键带出厂默认——文件缺席/键缺席/值非法一律回落代码内同值默认（升级不
要求本机改配置）；非法值只落日志、只报键名不回显值；声明了未来 config_version 的
文件拒绝装载（ConfigVersionError，不可降级）。

rerank 是全局总开关：关闭 = 装配根不构造重排客户端，融合序直出；逐库方案与设置页
开关在其之外另行叠加（见 src/main.py 与 knowledge/retrieve_pg）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from src.common import config_sources, config_version

# 重排协议/鉴权值域（与 src/llm/rerank 同口径；此处复刻避免反向依赖）
RERANK_PROTOCOLS = ("cohere", "tei")
RERANK_AUTH_MODES = ("bearer", "header", "none")

# 切块字符上界相对 embedding 模型输入词元上限的余量：项目沿用「1 char ≈ 1 token」
# 的保守上界（中文为主内容 tokens ≤ chars；BGE 类 BERT 分词逐字覆盖），再留 10%
# 给 [CLS]/[SEP] 等特殊标记与分词差异。512 token 上限 → 460 字符上界。
EMBEDDING_CHAR_BUDGET_RATIO = 0.9


@dataclass(frozen=True)
class RetrievalConfig:
    """共享检索配置（memory.yaml retrieval: 段；全部键带出厂默认）。"""

    rerank: bool = True              # 重排总开关（默认 = 开启；协议未配置时状态报 unconfigured）
    rerank_candidates: int = 10      # 送重排的候选上限（融合序截断）
    rerank_oversample: int = 3       # 重排在场时每腿召回 k × 本值
    rerank_timeout: float = 8.0      # 重排墙钟护栏（秒）
    rerank_protocol: str = ""        # 重排协议："" 未配置 / cohere / tei
    rerank_path: str = ""            # 路径覆盖（空 = 按协议缺省）
    rerank_auth: str = "bearer"      # 鉴权：bearer / header / none
    rerank_auth_header: str = ""     # auth=header 时的头名
    embedding_batch_size: int = 1    # 单次 /embeddings 请求的文本条数上限（出厂 1）
    # 绑定 embedding 模型的单条输入词元上限（出厂按 BGE-large-zh-v1.5 的 512）：
    # 对话/知识切片按此留余量换算字符上界，避免长片段被 400 拒收。
    embedding_max_input_tokens: int = 512
    # A8 知识零点击召回：只在未显式选库的轮、对已授权库做小 k 检索。
    # 默认关闭——关闭时行为与今天完全一致；未授权库永不检索。
    auto_recall: bool = False
    auto_recall_k: int = 3           # 零点击召回条数（正数；小 k 防噪声与成本）


def _read_yaml(path: Path | None) -> dict:
    """单层读取：缺席/损坏/非映射 → {}（损坏落日志）；未来版本 → ConfigVersionError。"""
    if path is None or not Path(path).is_file():
        return {}
    import yaml  # 装配期依赖（pyproject 声明）

    try:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        logger.warning("检索配置不可读，按出厂默认（{}）：{}", exc.__class__.__name__, Path(path).name)
        return {}
    if not isinstance(doc, dict):
        return {}
    config_version.ensure_supported(doc, path)  # 未来版本拒绝装载（不可降级）
    return doc


_SECTIONS = ("retrieval",)


def _positive_int(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value > 0


def _text(value) -> bool:
    return isinstance(value, str)


_CHECKS = {
    "rerank": lambda v: isinstance(v, bool),
    "rerank_candidates": _positive_int,
    "rerank_oversample": _positive_int,
    "rerank_timeout": lambda v: not isinstance(v, bool) and isinstance(v, (int, float)) and v > 0,
    "rerank_protocol": lambda v: _text(v) and (v == "" or v in RERANK_PROTOCOLS),
    "rerank_path": lambda v: _text(v) and (v == "" or v.startswith("/")),
    "rerank_auth": lambda v: _text(v) and v in RERANK_AUTH_MODES,
    "rerank_auth_header": _text,
    "embedding_batch_size": _positive_int,
    "embedding_max_input_tokens": _positive_int,
    "auto_recall": lambda v: isinstance(v, bool),
    "auto_recall_k": _positive_int,
}


def load_sections(environ=None, *, tracked_path: Path | None = None,
                  local_path: Path | None = None) -> dict[str, dict]:
    """memory 家族的顶层映射段（目前只有 retrieval:）：tracked ⊕ 本机覆盖层逐键继承
    （覆盖层同名键胜出）。

    文件定位经 config_sources.memory（体检同源）；路径参数为测试缝。段缺席或不是
    映射按 {} 处理。"""
    if tracked_path is None or local_path is None:
        src = config_sources.memory(environ)
        tracked_path = tracked_path if tracked_path is not None else src.tracked
        local_path = local_path if local_path is not None else src.local
    sections: dict[str, dict] = {name: {} for name in _SECTIONS}
    for doc in (_read_yaml(tracked_path), _read_yaml(local_path)):
        for name in _SECTIONS:
            part = doc.get(name)
            if isinstance(part, dict):
                sections[name].update(part)
    return sections


def config_from_section(section: dict) -> RetrievalConfig:
    """已逐键继承的 retrieval: 段 → RetrievalConfig：非法值逐键回落出厂默认并落日志
    （只报键名不回显值）；本模块不认识的键原样忽略。"""
    values: dict = {}
    for key, ok in _CHECKS.items():
        if key not in section:
            continue
        if ok(section[key]):
            values[key] = section[key]
        else:
            logger.warning("检索配置 retrieval.{} 非法，回落出厂默认", key)
    return RetrievalConfig(**values)


def load_retrieval_config(environ=None, *, tracked_path: Path | None = None,
                          local_path: Path | None = None) -> RetrievalConfig:
    """memory 家族装载：tracked ⊕ local 的 retrieval: 段逐键继承 → RetrievalConfig。"""
    sections = load_sections(environ, tracked_path=tracked_path, local_path=local_path)
    return config_from_section(sections["retrieval"])


def embedding_input_char_budget(max_input_tokens: int | None = None) -> int:
    """embedding 单条输入的保守字符上界（切块用；必须 ≤ 模型输入 token 上限）。

    ``max_input_tokens`` 缺省读 memory.yaml retrieval.embedding_max_input_tokens；
    显式传入时不再读配置（供调用方一次装载后逐次复用）。"""
    if max_input_tokens is None:
        max_input_tokens = load_retrieval_config().embedding_max_input_tokens
    if isinstance(max_input_tokens, bool) or not isinstance(max_input_tokens, int) \
            or max_input_tokens <= 0:
        raise ValueError(f"embedding_max_input_tokens 必须是正整数：{max_input_tokens!r}")
    return max(1, int(max_input_tokens * EMBEDDING_CHAR_BUDGET_RATIO))
