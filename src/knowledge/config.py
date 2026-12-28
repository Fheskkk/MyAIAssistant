"""knowledge/config.py ——知识面配置（configs/knowledge.yaml 的 knowledge: 段）。

装载语义与 memory.yaml 同款：
- 文件定位经 config_sources.knowledge（包锚定 tracked `configs/knowledge.yaml`
  + 覆盖层 `knowledge.local.yaml`，覆盖层存在才用、不引入新环境变量）；
- tracked ⊕ 覆盖层的 `knowledge:` 段**逐键继承**（覆盖层只写差异键）；
- 全部键带代码级出厂默认，文件缺席 / 键缺席 / 值非法一律回落出厂默认；
  非法值落日志且**只报键名**，不回显配置值；
- 未来版本经 config_version.ensure_supported 拒绝装载（不可降级，与 memory
  同口径）。

配置读取时点 = KnowledgeBase 构造期（每次构造重新装载——覆盖层在构造前
落盘即生效；模块导入期零缓存）。配置缺席 = 全部取出厂默认。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

from src.common import config_sources, config_version, paths
from src.common.library import DEFAULT_LIBRARY_ID
from src.knowledge.libraries import valid_library_id

# ---------------------------------------------------------------- 出厂默认
# 代码级出厂默认值（与 configs/knowledge.yaml 的出厂默认逐项一致）
SMALL_TIER_MAX_CHARS = 4_000    # < 4K：全文注入，不进库
LARGE_TIER_MIN_CHARS = 20_000   # > 20K：RAG + file_search

CHUNK_TARGET_CHARS = 800        # 切片装箱目标
CHUNK_HARD_MAX_CHARS = 1200     # 单片硬上限（超长段落按句边界切）
SUMMARY_MAX_CHARS = 2_000       # 结构化摘要上限（injected 预算保护）
SUMMARY_MAX_SECTIONS = 24       # 摘要收录的节 headings 上限
PENDING_LIMIT = 50              # 待注入态条数上限（洪泛保护，超出淘汰最旧）
FILE_SEARCH_K = 3               # file_search 每文件召回数
INGEST_BACKFILL_LIMIT = 50      # backfill 每轮最多摄取文件数
INGEST_PREWARM_MONTHS = 3       # 首次 backfill 近 N 月预热窗口（0=关）
TRASH_RETENTION_DAYS = 30       # 最近删除保留天数（正整数；到期清理）

# 逐库策略覆盖键（缺省继承全局 chunk_target_chars /
# chunk_hard_max_chars；未知键按非法拒绝）
LIBRARY_POLICY_KEYS = ("chunk_target_chars", "chunk_hard_max_chars")

# 逐库条目可选的展示名键（definitions 名称来源，不参与切块策略）
LIBRARY_NAME_KEY = "name"

# 逐库检索/生成方案键（本架构新增；装载时与全局默认逐键合并）
LIBRARY_RETRIEVAL_KEY = "retrieval"
LIBRARY_GENERATION_KEY = "generation"


@dataclass(frozen=True)
class RetrievalPlan:
    """知识检索方案（全局默认或逐库覆盖合并后的完整值）。"""

    bm25: bool = True
    vector: bool = True
    rrf_k: int = 60
    bm25_k1: float = 1.5
    bm25_b: float = 0.75
    rerank: bool = True
    rerank_candidates: int = 10
    rerank_oversample: int = 3
    top_k: int = 5


@dataclass(frozen=True)
class GenerationPlan:
    """知识生成方案（角色名 / 追加提示词 / 知识上下文预算）。"""

    role: str = "chat"
    system_prompt: str = ""
    max_context_chars: int = 4000


@dataclass(frozen=True)
class LibraryPlan:
    """逻辑知识库的完整生效方案。"""

    library_id: str
    name: str
    retrieval: RetrievalPlan
    generation: GenerationPlan


@dataclass(frozen=True)
class KnowledgeConfig:
    """知识面配置（knowledge.yaml `knowledge:` 段；全部键带出厂默认）。"""

    small_tier_max_chars: int = SMALL_TIER_MAX_CHARS
    large_tier_min_chars: int = LARGE_TIER_MIN_CHARS
    chunk_target_chars: int = CHUNK_TARGET_CHARS
    chunk_hard_max_chars: int = CHUNK_HARD_MAX_CHARS
    summary_max_chars: int = SUMMARY_MAX_CHARS
    summary_max_sections: int = SUMMARY_MAX_SECTIONS
    pending_limit: int = PENDING_LIMIT
    file_search_k: int = FILE_SEARCH_K
    # A8：中档资料摘要改用模型（默认关闭；关闭 = 纯规则摘要，行为不变）。
    summary_model: bool = False


@dataclass(frozen=True)
class IngestConfig:
    """摄取面配置（knowledge.yaml `knowledge.ingest` 子段）。

    `backfill_limit` 只被调度/装配面消费；`prewarm_months` 决定调度 backfill
    摄取序（近窗段先行），0 = 关闭；装载 `KnowledgeConfig`
    时忽略 ingest 子段。

    `libraries` = `knowledge.libraries` 逐库策略（已继承全局
    chunk_target_chars / chunk_hard_max_chars 的完整策略映射；空 = 无逻辑库
    覆盖）。键集 `{library_id: {chunk_target_chars, chunk_hard_max_chars}}`。
    """

    root: str = ""
    whitelist: tuple[str, ...] = ()
    blacklist: tuple[str, ...] = ()
    backfill_limit: int = INGEST_BACKFILL_LIMIT
    prewarm_months: int = INGEST_PREWARM_MONTHS
    libraries: dict = field(default_factory=dict)


@dataclass(frozen=True)
class TrashConfig:
    """最近删除（回收站）配置（knowledge.yaml `knowledge.trash` 子段）。"""

    retention_days: int = TRASH_RETENTION_DAYS


def _read_yaml(path: Path | None) -> dict:
    """单层读取：缺席/损坏/非映射 → {}（损坏落日志）；未来版本 → ConfigVersionError。"""
    if path is None or not Path(path).is_file():
        return {}
    import yaml  # 装配期依赖（pyproject 声明）

    try:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        logger.warning("知识库配置不可读，按出厂默认（{}）：{}",
                       exc.__class__.__name__, Path(path).name)
        return {}
    if not isinstance(doc, dict):
        return {}
    config_version.ensure_supported(doc, path)  # 未来版本拒绝装载（不可降级）
    return doc


def _positive_int(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value > 0


# 键 → 合法性（与 config_lifecycle.semantic_problems 的 knowledge 段同口径）
CHECKS = {
    "small_tier_max_chars": _positive_int,
    "large_tier_min_chars": _positive_int,
    "chunk_target_chars": _positive_int,
    "chunk_hard_max_chars": _positive_int,
    "summary_max_chars": _positive_int,
    "summary_max_sections": _positive_int,
    "pending_limit": _positive_int,
    "file_search_k": _positive_int,
    "summary_model": lambda v: isinstance(v, bool),
}


def load_knowledge_config(environ=None, *, tracked_path: Path | None = None,
                          local_path: Path | None = None) -> KnowledgeConfig:
    """knowledge 家族装载：tracked ⊕ local 的 knowledge: 段逐键继承 → KnowledgeConfig。

    文件定位经 config_sources.knowledge（体检同源）；路径参数为测试缝。非法值
    逐键回落出厂默认并落日志（只报键名不回显值）。"""
    tracked_path, local_path = _resolve_config_paths(
        environ, tracked_path, local_path)
    if tracked_path is None or local_path is None:
        return KnowledgeConfig()
    section: dict = {}
    for doc in (_read_yaml(tracked_path), _read_yaml(local_path)):
        part = doc.get("knowledge")
        if isinstance(part, dict):
            section.update(part)
    defaults = KnowledgeConfig()
    values: dict = {}
    for key, ok in CHECKS.items():
        if key not in section:
            continue
        if ok(section[key]):
            values[key] = section[key]
        else:
            logger.warning("知识库配置 knowledge.{} 非法，回落出厂默认", key)
    return KnowledgeConfig(**{**defaults.__dict__, **values})


def _resolve_config_paths(environ, tracked_path: Path | None,
                          local_path: Path | None) -> tuple[Path | None, Path | None]:
    """tracked/local 路径解析（装载器共用；路径解析失败 = 配置不可定位）。"""
    if tracked_path is not None and local_path is not None:
        return Path(tracked_path), Path(local_path)
    try:
        src = config_sources.knowledge(environ)
    except paths.RuntimePathError as exc:
        # 路径解析失败（如测试身份下覆盖层根与 tracked 根重合）= 配置不可
        # 定位，按「配置缺席」处理：回落出厂默认，不让构造崩（降级口径）。
        # 只报异常类名与变量语义，不回显路径值。
        logger.warning("知识库配置路径解析失败，按出厂默认（{}）",
                       exc.__class__.__name__)
        return None, None
    return (
        Path(tracked_path) if tracked_path is not None else src.tracked,
        Path(local_path) if local_path is not None else src.local,
    )


def _string_list(value) -> tuple[str, ...] | None:
    """字符串列表归一；非法形态 → None（调用方回落出厂默认）。"""
    if not isinstance(value, (list, tuple)):
        return None
    if not all(isinstance(item, str) for item in value):
        return None
    return tuple(value)


def _positive_int_or_default(value, default: int) -> int:
    """正整数归一；bool/非 int/非正 → default（只报键名由调用方处理）。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return int(default)
    return int(value)


def _library_policies(raw, *, default_target: int,
                      default_hard: int) -> dict:
    """`knowledge.libraries` 逐库策略归一。

    - 库标识非法（空 / 路径分隔符 / `..`）→ 跳过并落日志（只报库标识形态）；
    - 可选 `name`（展示名）只接受非空字符串；
    - 逐库条目必须是映射；未知策略键 / 非正数值 → 跳过该键并落日志（只报
      键名，不回显值）；
    - 缺省键继承全局 `chunk_target_chars` / `chunk_hard_max_chars`。
    """
    out: dict = {}
    if raw is None:
        return out
    if not isinstance(raw, Mapping):
        logger.warning("知识库配置 knowledge.libraries 非法（必须是映射），忽略")
        return out
    for key, entry in raw.items():
        # 非字符串库标识（整数/布尔/列表结构）拒绝装载——不得 `str()`
        # 归一后静默造库（`123` → "123"、`True` → "True" 均非法）。
        if not isinstance(key, str):
            logger.warning(
                "知识库配置 knowledge.libraries 库标识必须是字符串，跳过非字符串键（{!r}）",
                key,
            )
            continue
        library_id = key.strip()
        if not valid_library_id(library_id):
            logger.warning(
                "知识库配置 knowledge.libraries 库标识非法（空/路径分隔符/..），跳过"
            )
            continue
        if entry is not None and not isinstance(entry, Mapping):
            logger.warning(
                "知识库配置 knowledge.libraries.%s 非法（必须是映射），跳过",
                library_id,
            )
            continue
        entry = entry if isinstance(entry, Mapping) else {}
        policy = {
            "chunk_target_chars": int(default_target),
            "chunk_hard_max_chars": int(default_hard),
        }
        for policy_key, value in entry.items():
            if policy_key == LIBRARY_NAME_KEY:
                text = value.strip() if isinstance(value, str) else ""
                if text:
                    policy[LIBRARY_NAME_KEY] = text
                else:
                    logger.warning(
                        "知识库配置 knowledge.libraries.%s.name 非法（空），忽略",
                        library_id,
                    )
                continue
            if policy_key in (LIBRARY_RETRIEVAL_KEY, LIBRARY_GENERATION_KEY):
                continue  # 检索/生成方案由 load_library_plans 消费
            if policy_key not in LIBRARY_POLICY_KEYS:
                logger.warning(
                    "知识库配置 knowledge.libraries.%s 含未知策略键，跳过",
                    policy_key,
                )
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                logger.warning(
                    "知识库配置 knowledge.libraries.%s.%s 非法（正整数），"
                    "回落全局默认", library_id, policy_key,
                )
                continue
            policy[policy_key] = int(value)
        out[library_id] = policy
    return out


def load_libraries_config(environ=None, *, tracked_path: Path | None = None,
                          local_path: Path | None = None) -> dict:
    """`knowledge.libraries` 逐库策略装载。

    与 `load_knowledge_config` 同一 tracked ⊕ local 路径解析与逐键覆盖语义；
    返回已继承全局 chunk_target_chars / chunk_hard_max_chars 的逐库策略映射
    （值 = {"chunk_target_chars": int, "chunk_hard_max_chars": int}）。
    """
    tracked_path, local_path = _resolve_config_paths(
        environ, tracked_path, local_path)
    if tracked_path is None or local_path is None:
        return {}
    knowledge = _merged_knowledge_section(tracked_path, local_path)
    default_target = _positive_int_or_default(
        knowledge.get("chunk_target_chars"), CHUNK_TARGET_CHARS)
    default_hard = _positive_int_or_default(
        knowledge.get("chunk_hard_max_chars"), CHUNK_HARD_MAX_CHARS)
    return _library_policies(
        knowledge.get("libraries"),
        default_target=default_target,
        default_hard=default_hard,
    )


def _merged_knowledge_section(tracked_path: Path,
                              local_path: Path) -> dict:
    """tracked ⊕ local 的 knowledge: 段逐键继承（装载器共用真值源）。"""
    section: dict = {}
    for doc in (_read_yaml(tracked_path), _read_yaml(local_path)):
        part = doc.get("knowledge")
        if isinstance(part, dict):
            section.update(part)
    return section


def load_ingest_config(environ=None, *, tracked_path: Path | None = None,
                       local_path: Path | None = None) -> IngestConfig:
    """knowledge.ingest 子段装载（调度/装配面消费）。

    与 `load_knowledge_config` 同一 tracked ⊕ local 路径解析与逐键覆盖语义：
    `root` / `whitelist` / `blacklist` / `backfill_limit` / `prewarm_months`
    均带出厂默认，非法值逐键回落并落日志（只报键名不回显值）。
    `prewarm_months` 允许 0（关闭），负数/非整数回落出厂默认。
    `KnowledgeConfig` 字段集不受影响。
    """
    tracked_path, local_path = _resolve_config_paths(
        environ, tracked_path, local_path)
    if tracked_path is None or local_path is None:
        return IngestConfig()
    knowledge_section = _merged_knowledge_section(tracked_path, local_path)
    ingest = knowledge_section.get("ingest")
    section: dict = dict(ingest) if isinstance(ingest, dict) else {}

    root = section.get("root", "")
    if not isinstance(root, str):
        logger.warning("知识库配置 knowledge.ingest.root 非法，回落出厂默认")
        root = ""
    whitelist = _string_list(section.get("whitelist", []))
    if whitelist is None:
        logger.warning("知识库配置 knowledge.ingest.whitelist 非法，回落出厂默认")
        whitelist = ()
    blacklist = _string_list(section.get("blacklist", []))
    if blacklist is None:
        logger.warning("知识库配置 knowledge.ingest.blacklist 非法，回落出厂默认")
        blacklist = ()
    limit = section.get("backfill_limit", INGEST_BACKFILL_LIMIT)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        logger.warning("知识库配置 knowledge.ingest.backfill_limit 非法，回落出厂默认")
        limit = INGEST_BACKFILL_LIMIT
    prewarm = section.get("prewarm_months", INGEST_PREWARM_MONTHS)
    if isinstance(prewarm, bool) or not isinstance(prewarm, int) or prewarm < 0:
        logger.warning(
            "知识库配置 knowledge.ingest.prewarm_months 非法（非负整数；0=关闭），"
            "回落出厂默认"
        )
        prewarm = INGEST_PREWARM_MONTHS
    return IngestConfig(
        root=root.strip(),
        whitelist=whitelist,
        blacklist=blacklist,
        backfill_limit=int(limit),
        prewarm_months=int(prewarm),
        libraries=_library_policies(
            knowledge_section.get("libraries"),
            default_target=_positive_int_or_default(
                knowledge_section.get("chunk_target_chars"),
                CHUNK_TARGET_CHARS),
            default_hard=_positive_int_or_default(
                knowledge_section.get("chunk_hard_max_chars"),
                CHUNK_HARD_MAX_CHARS),
        ),
    )


def load_trash_config(environ=None, *, tracked_path: Path | None = None,
                      local_path: Path | None = None) -> TrashConfig:
    """knowledge.trash 子段装载（回收站保留天数）。

    与 `load_ingest_config` 同一 tracked ⊕ local 路径解析与逐键覆盖语义：
    `retention_days` 必须是正整数，非法/缺席回落出厂默认 30（只报键名不回显值）。
    """
    tracked_path, local_path = _resolve_config_paths(
        environ, tracked_path, local_path)
    if tracked_path is None or local_path is None:
        return TrashConfig()
    knowledge_section = _merged_knowledge_section(tracked_path, local_path)
    raw = knowledge_section.get("trash")
    if raw is None:
        return TrashConfig()
    if not isinstance(raw, Mapping):
        logger.warning("知识库配置 knowledge.trash 非法（必须是映射），回落出厂默认")
        return TrashConfig()
    days = raw.get("retention_days", TRASH_RETENTION_DAYS)
    if isinstance(days, bool) or not isinstance(days, int) or days <= 0:
        logger.warning(
            "知识库配置 knowledge.trash.retention_days 非法（正整数），回落出厂默认")
        days = TRASH_RETENTION_DAYS
    return TrashConfig(retention_days=int(days))


# ---------------------------------------------------------------- 逐库检索/生成方案

_RETRIEVAL_CHECKS = {
    "bm25": lambda value: isinstance(value, bool),
    "vector": lambda value: isinstance(value, bool),
    "rrf_k": _positive_int,
    "bm25_k1": lambda value: (not isinstance(value, bool)
                              and isinstance(value, (int, float)) and value >= 0),
    "bm25_b": lambda value: (not isinstance(value, bool)
                             and isinstance(value, (int, float)) and 0 <= value <= 1),
    "rerank": lambda value: isinstance(value, bool),
    "rerank_candidates": _positive_int,
    "rerank_oversample": _positive_int,
    "top_k": _positive_int,
}

_GENERATION_CHECKS = {
    "role": lambda value: isinstance(value, str) and bool(value.strip()),
    "system_prompt": lambda value: isinstance(value, str),
    "max_context_chars": _positive_int,
}


def _retrieval_plan(raw, base: RetrievalPlan, *, where: str) -> RetrievalPlan:
    if raw is None:
        return base
    if not isinstance(raw, Mapping):
        logger.warning("知识库配置 %s 非法（必须是映射），回落继承", where)
        return base
    values: dict = {}
    for key, value in raw.items():
        check = _RETRIEVAL_CHECKS.get(str(key))
        if check is None:
            logger.warning("知识库配置 %s 含未知检索键，跳过", where)
            continue
        if check(value):
            values[str(key)] = value
        else:
            logger.warning("知识库配置 %s.%s 非法，回落继承", where, key)
    return RetrievalPlan(**{**base.__dict__, **values})


def _generation_plan(raw, base: GenerationPlan, *, where: str) -> GenerationPlan:
    if raw is None:
        return base
    if not isinstance(raw, Mapping):
        logger.warning("知识库配置 %s 非法（必须是映射），回落继承", where)
        return base
    values: dict = {}
    for key, value in raw.items():
        check = _GENERATION_CHECKS.get(str(key))
        if check is None:
            logger.warning("知识库配置 %s 含未知生成键，跳过", where)
            continue
        if not check(value):
            logger.warning("知识库配置 %s.%s 非法，回落继承", where, key)
            continue
        values[str(key)] = value.strip() if str(key) == "role" else value
    return GenerationPlan(**{**base.__dict__, **values})


def _base_plans(knowledge: Mapping) -> tuple[RetrievalPlan, GenerationPlan]:
    """全局默认检索/生成方案（`knowledge.retrieval` / `knowledge.generation` 覆盖）。"""
    base_retrieval = _retrieval_plan(
        knowledge.get(LIBRARY_RETRIEVAL_KEY), RetrievalPlan(), where="knowledge.retrieval")
    base_generation = _generation_plan(
        knowledge.get(LIBRARY_GENERATION_KEY), GenerationPlan(),
        where="knowledge.generation")
    return base_retrieval, base_generation


def load_global_plan(environ=None, *, tracked_path: Path | None = None,
                     local_path: Path | None = None) -> LibraryPlan:
    """全局默认检索/生成方案（不属于任何库实体；``library_id`` 恒为空串）。

    ``knowledge.retrieval`` / ``knowledge.generation`` 的全局覆盖；default 库已退役，
    它不再是一个库方案，只作为「不限定库」时的默认参数来源。
    """
    tracked_path, local_path = _resolve_config_paths(
        environ, tracked_path, local_path)
    knowledge: dict = {}
    if tracked_path is not None and local_path is not None:
        knowledge = _merged_knowledge_section(tracked_path, local_path)
    base_retrieval, base_generation = _base_plans(knowledge)
    return LibraryPlan(
        library_id="", name="",
        retrieval=base_retrieval, generation=base_generation,
    )


def load_library_plans(environ=None, *, tracked_path: Path | None = None,
                       local_path: Path | None = None) -> dict[str, LibraryPlan]:
    """`knowledge.retrieval` / `knowledge.generation` + 逐库覆盖 → 生效方案。

    只返回显式配置的逐库方案（全局默认参数由 ``load_global_plan`` 提供，不再
    伪造成一个 ``default`` 库）；逐库条目只写差异键，其余继承全局默认。
    ``default`` 已退役：配置里残留的 ``knowledge.libraries.default`` 被忽略并告警。
    非法库标识/非映射条目跳过并留日志（只报键名/库标识形态，不回显值）。
    """
    tracked_path, local_path = _resolve_config_paths(
        environ, tracked_path, local_path)
    if tracked_path is None or local_path is None:
        knowledge: dict = {}
    else:
        knowledge = _merged_knowledge_section(tracked_path, local_path)
    base_retrieval, base_generation = _base_plans(knowledge)
    plans: dict[str, LibraryPlan] = {}
    libraries = knowledge.get("libraries")
    if isinstance(libraries, Mapping):
        for raw_key, entry in libraries.items():
            if not isinstance(raw_key, str):
                continue
            library_id = raw_key.strip()
            if not valid_library_id(library_id):
                continue
            if library_id == DEFAULT_LIBRARY_ID:
                logger.warning(
                    "知识库配置 knowledge.libraries.default 已废弃（默认知识库已取消），忽略")
                continue
            if entry is not None and not isinstance(entry, Mapping):
                logger.warning(
                    "知识库配置 knowledge.libraries.%s 非法（必须是映射），跳过",
                    library_id,
                )
                continue
            entry = entry if isinstance(entry, Mapping) else {}
            name = str(entry.get(LIBRARY_NAME_KEY) or "").strip() or library_id
            plans[library_id] = LibraryPlan(
                library_id=library_id,
                name=name,
                retrieval=_retrieval_plan(
                    entry.get(LIBRARY_RETRIEVAL_KEY), base_retrieval,
                    where=f"knowledge.libraries.{library_id}.retrieval"),
                generation=_generation_plan(
                    entry.get(LIBRARY_GENERATION_KEY), base_generation,
                    where=f"knowledge.libraries.{library_id}.generation"),
            )
    return plans
