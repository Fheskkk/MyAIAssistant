"""common/config_lifecycle.py ——配置生命周期：check / init 命令面。

我是：tracked 出厂默认（configs/*.yaml）+ 本机覆盖层（*.local.yaml，
目录由 paths.local_config_dir() 解析）的版本体检与缺席项初始化。我不是：装载语义
（各装载器自持；版本拒绝经 config_version.ensure_supported），不改写 tracked 文件。

用法（仓库根执行；路径/身份取自环境变量，见 src/common/paths.py）：
    python -m src.common.config_lifecycle check        # 版本体检 + 有效配置语义体检
    python -m src.common.config_lifecycle init --all [--dry-run]
    python -m src.common.config_lifecycle init [--env] [--soul] [--mark-profile] [--dry-run]
    任一子命令可加 --show-paths（本机诊断：输出真实路径，勿粘贴进入库文档）

`init --all` = 一次性生成首次安装所需的全部本地文件：缺席的 `.env`（0600，
来自 `.env.example`）、有模板的覆盖层（含 `models.local.yaml`）、soul 模板与
数据根身份标记。全部只补缺、永不覆盖，重复执行幂等。

纪律：
  - 只补缺、永不覆盖：init 只创建缺席文件（独占创建，竞态时尊重对方）；
  - --dry-run 零写盘（不建目录、不写标记）；
  - 初始化模板只增改顶层 config_version 行，注释与其余内容逐字保留；写前以
    解析结果校验「仅版本键变化」，不符即拒绝；
  - 输出只含家族名/层级/版本/状态，绝不回显配置值或 .env 内容。

退出码：0 = 全部就绪；1 = 有待处理项（缺环境变量 / 绑定悬空）；
2 = 错误/拒绝（版本不受支持、结构非法、出厂默认缺失、身份校验失败）。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from src.common import config_layers as layers
from src.common import config_io
from src.common import config_sources as sources
from src.common import config_version as cv
from src.common import paths
from src.common import runtime_secrets

OK, FUTURE, INVALID, ABSENT, MISSING = (
    "ok", "future", "invalid", "absent", "missing",
)
ENV_TEMPLATE = paths.REPO_ROOT / ".env.example"
_VERSION_LINE = re.compile(rf"^{cv.CONFIG_VERSION_KEY}\s*:.*$", re.M)
_TOP_LEVEL_KEY = re.compile(r"^[A-Za-z_][^\n]*:", re.M)


@dataclass(frozen=True)
class FileStatus:
    family: str
    layer: str  # tracked | local
    path: Path
    state: str
    version: int | None = None
    detail: str = ""

    def label(self, show_paths: bool) -> str:
        if show_paths:
            return str(self.path)
        return f"<{self.layer}>/{self.path.name}"


def _inspect(family: str, layer: str, path: Path) -> FileStatus:
    if not path.is_file():
        return FileStatus(family, layer, path, MISSING if layer == "tracked" else ABSENT)
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        return FileStatus(family, layer, path, INVALID, detail=exc.__class__.__name__)
    if doc is not None and not isinstance(doc, dict):
        return FileStatus(family, layer, path, INVALID, detail="顶层不是映射")
    try:
        version = cv.doc_version(doc, path.name)
    except cv.ConfigVersionError:
        return FileStatus(family, layer, path, INVALID, detail="config_version 非法")
    if version > cv.CURRENT_CONFIG_VERSION:
        return FileStatus(family, layer, path, FUTURE, version)
    if version < cv.CURRENT_CONFIG_VERSION:
        return FileStatus(family, layer, path, INVALID, version, "config_version 已不受支持")
    return FileStatus(family, layer, path, OK, version)


def status(tracked_dir: Path, local_dir: Path) -> list[FileStatus]:
    out: list[FileStatus] = []
    for family, (tracked_name, local_name) in cv.MANAGED_FAMILIES.items():
        out.append(_inspect(family, "tracked", Path(tracked_dir) / tracked_name))
        out.append(_inspect(family, "local", Path(local_dir) / local_name))
    return out


def status_for_sources(selected: dict) -> list[FileStatus]:
    """按运行时实际文件选择（config_sources）体检：指名文件（ASSISTANT_*_YAML 等）
    单列 explicit 层；家族目录变量改道的 tracked 缺席只算缺席（装载器降级），
    代码目录出厂默认缺席才是发布错误（MISSING）。"""
    out: list[FileStatus] = []
    tracked_root = paths._abs(paths.TRACKED_CONFIG_DIR)
    for family in cv.MANAGED_FAMILIES:
        src = selected[family]
        row = _inspect(family, "tracked", src.tracked)
        if row.state == MISSING and paths._abs(src.tracked).parent != tracked_root:
            row = FileStatus(family, "tracked", src.tracked, ABSENT)
        out.append(row)
        out.append(_inspect(family, "local", src.local))
        if src.explicit is not None:
            row = _inspect(family, "local", src.explicit)
            out.append(FileStatus(family, "explicit", src.explicit,
                                  MISSING if row.state == ABSENT else row.state,
                                  row.version, row.detail or f"<env:{src.explicit_var}>"))
    return out


def runtime_environ(env_file: Path | None, environ) -> dict:
    """运行时选择视图：进程环境 ⊕ .env（setdefault 语义，与 main._load_dotenv 同口径）。
    值只用于路径选择，绝不输出。"""
    view = dict(_dotenv_items(env_file))
    view.update(environ)
    return view


def check_writable_paths(rp: paths.RuntimePaths) -> list[tuple[str, str]]:
    """实际探测管理面写盘能力 → [(组件, 安全原因)]；空列表 = 可写。

    探测不修改现有配置/YAML；目录尚不存在时验证最近祖先是否允许创建。
    .env 由管理员维护，不要求客户端可写；运行时 Key 探测独立 secrets 文件。
    """
    problems: list[tuple[str, str]] = []
    for label, path in (
        ("secrets.local.yaml（客户端运行时 API Key）",
         Path(rp.local_config_dir) / "secrets.local.yaml"),
        ("models.local.yaml（渠道与用途配置）", Path(rp.local_config_dir) / "models.local.yaml"),
        ("speech.local.yaml（语音渠道与参数配置）", Path(rp.local_config_dir) / "speech.local.yaml"),
        ("backup.local.yaml（服务端备份设置）", Path(rp.local_config_dir) / "backup.local.yaml"),
    ):
        reason = config_io.probe_writable(path)
        if reason:
            problems.append((label, reason))
    return problems


def check_exit_code(rows: list[FileStatus]) -> int:
    if any(r.state in (INVALID, FUTURE, MISSING) for r in rows):
        return 2
    return 0


# ---------------------------------------------------------------- 初始化模板版本行


def set_version_text(text: str, version: int) -> str:
    """初始化模板时设定顶层 config_version（已有行 → 原位替换；否则插在首个
    顶层键之前；全注释文档 → 追加到末尾）。写前校验仅版本键变化。"""
    line = f"{cv.CONFIG_VERSION_KEY}: {version}"
    if _VERSION_LINE.search(text):
        new = _VERSION_LINE.sub(line, text, count=1)
    else:
        m = _TOP_LEVEL_KEY.search(text)
        if m:
            new = text[:m.start()] + line + "\n" + text[m.start():]
        else:
            new = text + ("" if text.endswith("\n") or not text else "\n") + line + "\n"
    before = yaml.safe_load(text) or {}
    after = yaml.safe_load(new)
    if not isinstance(before, dict) or after != {**before, cv.CONFIG_VERSION_KEY: version}:
        raise cv.ConfigVersionError("模板版本行校验失败（解析结果出现版本键以外的变化）——拒绝写入")
    return new


# ---------------------------------------------------------------- 有效配置与语义体检
#
# 按各装载器自己的契约复刻「运行时实际生效的文档」（不是统一深合并）：
#   models/speech/image  tracked ⊕ local 逐层继承（config_layers.compose 与运行时
#            同一函数）；显式指名文件仍整体装载；
#   backup  自动发现的覆盖层 backup: 段逐键继承 tracked（scripts/backup.py 同语义）；
#   companion  顶层逐键叠加；mcp  servers 按 name 合并 + deleted 影删；
#   memory/proactive/knowledge  覆盖层各自段（retrieval/proactive/knowledge）
#             逐键继承 tracked（装载器同语义）。

_ENV_REF = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")


def _load_doc(path: Path) -> dict:
    if not path.is_file():
        return {}
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    return doc if isinstance(doc, dict) else {}


def effective_document(family: str, tracked_path: Path, local_path: Path,
                       explicit: Path | None = None) -> tuple[dict, str]:
    """→ (有效文档, 来源说明)。来源只是层级名，不含路径。explicit = 指名文件
    （ASSISTANT_MODELS_YAML / ASSISTANT_SPEECH_YAML / ASSISTANT_IMAGE_YAML / backup
    变量）整体装载。"""
    tracked, local = _load_doc(tracked_path), _load_doc(local_path)
    has_local = local_path.is_file()
    if explicit is not None and family in ("models", "speech", "image", "backup"):
        if not explicit.is_file():
            raise FileNotFoundError(explicit.name)
        # 指名文件 = 完整文件契约：装配根不经管理桥视图兜底（装载失败即拒绝启动）
        return _load_doc(explicit), "explicit（指名文件整体装载）"
    if family in layers.LAYERED_FAMILIES:
        doc, mode = layers.compose(family, tracked, local if has_local else None, local_path.name)
        if mode == layers.LAYERED:
            return doc, "tracked⊕local（逐层继承）"
        return doc, "tracked"
    if family == "backup":  # 与 scripts/backup.py 同语义：backup: 段逐键继承 tracked
        if not has_local:
            return tracked, "tracked"
        doc = {**tracked, **local}
        section = {**(tracked.get("backup") or {}), **(local.get("backup") or {})}
        doc["backup"] = section
        return doc, "tracked⊕local（backup 段逐键继承）"
    if family == "memory":  # 与 retrieval/config.load_retrieval_config 同语义：retrieval: 段逐键继承
        if not has_local:
            return tracked, "tracked"
        doc = {**tracked, **local}
        doc["retrieval"] = {**(tracked.get("retrieval") or {}), **(local.get("retrieval") or {})}
        return doc, "tracked⊕local（retrieval 段逐键继承）"
    if family == "proactive":  # 与 proactive/config.load_proactive_policy 同语义：proactive: 段逐键继承
        if not has_local:
            return tracked, "tracked"
        doc = {**tracked, **local}
        doc["proactive"] = {**(tracked.get("proactive") or {}), **(local.get("proactive") or {})}
        return doc, "tracked⊕local（proactive 段逐键继承）"
    if family == "knowledge":  # 与 knowledge/config.load_knowledge_config 同语义：knowledge: 段逐键继承
        if not has_local:
            return tracked, "tracked"
        doc = {**tracked, **local}
        doc["knowledge"] = {**(tracked.get("knowledge") or {}), **(local.get("knowledge") or {})}
        return doc, "tracked⊕local（knowledge 段逐键继承）"
    if family == "companion":
        doc = {**tracked, **local}
        # default_avatar 子块逐键合并（与 skins._merge_overlay 同语义：本机只改
        # 下载地址/开关时不丢出厂许可与来源信息）。
        tracked_default = tracked.get("default_avatar")
        local_default = local.get("default_avatar")
        if isinstance(tracked_default, dict) and isinstance(local_default, dict):
            doc["default_avatar"] = {**tracked_default, **local_default}
        return doc, "tracked⊕local" if has_local else "tracked"
    if family == "mcp":
        servers = {}
        for doc in (tracked, local):
            for item in doc.get("servers") or []:
                if isinstance(item, dict) and item.get("name"):
                    servers[str(item["name"])] = item
        live = [s for s in servers.values() if not s.get("deleted")]
        return {"servers": live}, "tracked⊕local" if has_local else "tracked"
    raise KeyError(family)


def _dotenv_items(env_file: Path | None) -> dict[str, str]:
    """.env 键值（与 main._read_dotenv 同解析口径：首个同名键生效、成对引号剥除）。
    只供本模块内部判定（变量是否设置 / 路径选择），绝不输出。"""
    out: dict[str, str] = {}
    if env_file is None or not Path(env_file).is_file():
        return out
    for line in Path(env_file).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in out:
            out[key] = value
    return out


def _env_names(env_file: Path | None, environ) -> set[str]:
    """已设置（非空）的环境变量名集合：进程环境 + .env 文件（只取键名与是否为空，
    不保留值）。与 main._load_dotenv 同解析口径（真环境变量优先）。"""
    names = {k for k, v in environ.items() if v}
    names |= {k for k, v in _dotenv_items(env_file).items() if v and k not in environ}
    return names


def _missing_env(raw_key: object, env_names: set[str]) -> str | None:
    m = _ENV_REF.fullmatch(str(raw_key or ""))
    return m.group(1) if m and m.group(1) not in env_names else None


# provider 视觉覆盖键值域（与 src/llm/capabilities.VISION_OVERRIDES 对账）
_VISION_OVERRIDES = ("auto", "always", "never")


def _provider_reference_problems(entry: dict, family: str, provider: str) -> list[str]:
    from src.common import runtime_secrets

    try:
        runtime_secrets.api_key_ref(entry)
    except runtime_secrets.SecretReferenceError as exc:
        return [f"{family} providers.{provider} 的 api_key 引用非法：{exc}"]
    return []


def _provider_key_problems(entry: dict, env_names: set[str], family: str,
                           provider: str, role: str, secret_store) -> list[str]:
    """只报告缺失引用名，不输出 Key；runtime 与 env 引用互斥。"""
    from src.common import runtime_secrets

    reference_problems = _provider_reference_problems(entry, family, provider)
    if reference_problems:
        return reference_problems
    runtime_ref = runtime_secrets.api_key_ref(entry)
    if runtime_ref:
        try:
            present = bool(secret_store.get(runtime_ref))
        except runtime_secrets.SecretStoreError:
            return [f"运行时密钥文件不可读（{family} providers.{provider}）"]
        if not present:
            return [f"缺运行时密钥 {runtime_ref}（providers.{provider}，{role} 使用）"]
        return []
    var = _missing_env(entry.get("api_key"), env_names)
    return [f"缺环境变量 {var}（providers.{provider}，{role} 使用）"] if var else []


def _models_problems(doc: dict, env_names, *, check_env: bool = True,
                     secret_store=None) -> list[str]:
    """复刻 llm/providers.load_chat_config/_bind_role 的拒绝口径（零网络、只报键名）：
    providers 非空且每条（墓碑外）为含 base_url 的映射；roles.chat 必备；显式
    "provider/model" 的渠道不在（墓碑剔除后）表中 = 悬空（**不**回退
    default_provider）；裸名经 default_provider > 唯一 provider 解析；routing.enabled
    为真 = 启动守卫拒绝。enabled（渠道/模型库）只接受布尔（缺省 true）；角色绑定
    到已停用的渠道或模型时报告停用（启用后恢复，不再重复报缺环境变量）。"""
    raw_providers = doc.get("providers")
    out: list[str] = []
    providers: dict = {}
    if not isinstance(raw_providers, dict) or not raw_providers:
        out.append("providers 段缺失或为空")
        raw_providers = {}
    for n, b in raw_providers.items():
        if isinstance(b, dict) and b.get("deleted"):
            continue
        if not isinstance(b, dict):
            out.append(f"providers.{n} 必须是映射")
            continue
        if not str(b.get("base_url") or "").strip():
            out.append(f"providers.{n}.base_url 缺失")
        #  视觉能力覆盖键（llm/capabilities.VISION_OVERRIDES 同口径——common
        # 不 import llm，值域在此复刻；缺键 = auto）
        if "vision" in b and b.get("vision") not in _VISION_OVERRIDES:
            out.append(f"providers.{n}.vision 值非法（合法 auto/always/never，缺键 = auto）")
        if "enabled" in b and not isinstance(b.get("enabled"), bool):
            out.append(f"providers.{n}.enabled 必须是布尔（true/false）")
        if "billing" in b and b.get("billing") not in ("api", "plan"):
            out.append(f"providers.{n}.billing 值非法（合法 api/plan，缺键 = api）")
        providers[str(n)] = b
        out.extend(_provider_reference_problems(b, "models", str(n)))
    library = doc.get("model_library")
    if library is not None:
        if not isinstance(library, dict):
            out.append("model_library 段必须是映射")
            library = {}
        else:
            for ref, entry in library.items():
                if isinstance(entry, dict) and "enabled" in entry and not isinstance(
                        entry.get("enabled"), bool):
                    out.append(f"model_library[{ref}].enabled 必须是布尔（true/false）")
                price = entry.get("price") if isinstance(entry, dict) else None
                if isinstance(price, dict):
                    currency = price.get("currency")
                    if currency is not None and currency not in ("CNY", "USD"):
                        out.append(
                            f"model_library[{ref}].price.currency 值非法（合法 CNY/USD，缺键 = CNY）")
                    off_peak = price.get("off_peak")
                    if off_peak is not None and not isinstance(off_peak, dict):
                        out.append(f"model_library[{ref}].price.off_peak 必须是映射")
    library = library if isinstance(library, dict) else {}
    roles = doc.get("roles") if isinstance(doc.get("roles"), dict) else {}
    if "chat" not in roles:
        out.append("缺 roles.chat")
    default = doc.get("default_provider")
    default = None if default is None else str(default)
    for role, value in roles.items():
        if isinstance(value, dict):
            out.append(f"roles.{role} 不能是映射")
            continue
        ref = str(value or "").strip()
        if not ref:
            out.append(f"roles.{role} 为空")
            continue
        head, _, rest = ref.partition("/")
        if rest and head in providers:
            name, model_name = head, rest
        elif rest and providers:
            out.append(f"roles.{role} 绑定的渠道不存在（或已影删；显式绑定不回退 default_provider）")
            continue
        elif default is None and len(providers) == 1:
            name, model_name = next(iter(providers)), ref
        elif default is None:
            out.append(f"roles.{role} 绑定的渠道不存在或无法推断（补 default_provider 或写 provider/model）")
            continue
        elif default not in providers:
            out.append(f"roles.{role} 绑定的渠道不存在（default_provider 指向的渠道缺席或已影删）")
            continue
        else:
            name, model_name = default, ref
        if isinstance(providers[name], dict) and providers[name].get("enabled") is False:
            out.append(f"roles.{role} 绑定的渠道 {name} 已停用（重新启用或改绑后恢复）")
            continue
        lib_entry = library.get(f"{name}/{model_name}")
        if isinstance(lib_entry, dict) and lib_entry.get("enabled") is False:
            out.append(f"roles.{role} 绑定的模型 {name}/{model_name} 已停用（重新启用或改绑后恢复）")
            continue
        if check_env:
            out.extend(_provider_key_problems(
                providers[name], env_names, "models", name, f"roles.{role}", secret_store))
    routing = doc.get("routing")
    if routing is not None and (not isinstance(routing, dict)
                                or routing.get("enabled", False) is not False):
        out.append("routing.enabled 必须为 false（路由消费者未实现，启动守卫会拒绝）")
    out.extend(_budget_problems(doc.get("budgets")))
    return sorted(set(out))


def _budget_problems(section: object) -> list[str]:
    """复刻 llm/providers._lookup_budget 的拒绝口径（段缺席合法）：
    defaults / roles.<role> 为映射，键只认 max_tokens（正整数）/ timeout（正数）。"""
    if section is None:
        return []
    if not isinstance(section, dict):
        return ["budgets 段必须是映射"]
    out: list[str] = []
    layers = [("budgets.defaults", section.get("defaults"))]
    role_map = section.get("roles")
    if role_map is not None and not isinstance(role_map, dict):
        out.append("budgets.roles 必须是映射")
    elif role_map:
        layers += [(f"budgets.roles.{r}", v) for r, v in role_map.items()]
    for where, layer in layers:
        if layer is None:
            continue
        if not isinstance(layer, dict):
            out.append(f"{where} 必须是映射")
            continue
        for key, value in layer.items():
            integral = key == "max_tokens"
            if key not in ("max_tokens", "timeout"):
                out.append(f"{where} 含未知键 {key}")
            elif (isinstance(value, bool) or not isinstance(value, (int,) if integral else (int, float))
                  or value <= 0):
                out.append(f"{where}.{key} 必须是{'正整数' if integral else '正数'}")
    return out


def semantic_problems(family: str, doc: dict, env_names: set[str],
                      secret_store=None) -> list[str]:
    """有效文档语义体检（零网络；只报告键名/变量名，不回显任何值）。"""
    if secret_store is None:
        secret_store = runtime_secrets.RuntimeSecretStore(
            paths.local_config_dir() / "secrets.local.yaml")
    if family == "models":
        return _models_problems(doc, env_names, secret_store=secret_store)
    if family == "speech":
        out = []
        providers = doc.get("providers") or {}
        if not isinstance(providers, dict):
            return ["providers 段必须是映射"]
        for provider_name, entry in providers.items():
            if isinstance(entry, dict) and not entry.get("deleted"):
                out.extend(_provider_reference_problems(
                    entry, "speech", str(provider_name)))
        for role, ref in (doc.get("roles") or {}).items():
            head, _, rest = str(ref or "").partition("/")
            if not rest or head not in providers:
                out.append(f"roles.{role} 绑定的渠道不存在")
                continue
            out.extend(_provider_key_problems(
                providers[head] or {}, env_names, "speech", head,
                f"roles.{role}", secret_store))
        return sorted(set(out))
    if family == "image":
        return _image_problems(doc, env_names)
    if family == "backup":
        section = doc.get("backup")
        if not isinstance(section, dict):
            return ["缺 backup 段"]
        out: list[str] = []
        if not str(section.get("local_dir") or "").strip():
            out.append("缺 backup.local_dir")
        if "repository_dir" in section and not isinstance(section.get("repository_dir"), str):
            out.append("backup.repository_dir 必须是字符串")
        enabled = section.get("schedule_enabled", False)
        if not isinstance(enabled, bool):
            out.append("backup.schedule_enabled 必须是布尔值")
        if "schedule_frequency" in section and section.get("schedule_frequency") not in ("daily", "weekly"):
            out.append("backup.schedule_frequency 仅支持 daily/weekly")
        if "schedule_time" in section:
            value = section.get("schedule_time")
            if not isinstance(value, str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value):
                out.append("backup.schedule_time 必须是 HH:MM")
        if "schedule_weekday" in section:
            value = section.get("schedule_weekday")
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 7:
                out.append("backup.schedule_weekday 必须是 1..7")
        if "retention_keep" in section:
            value = section.get("retention_keep")
            if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 3650:
                out.append("backup.retention_keep 必须是 0..3650 的整数")
        if "categories" in section:
            value = section.get("categories")
            valid = {
                "account", "avatar", "conversation", "knowledge", "notes", "soul", "accounting",
            }
            if not isinstance(value, list) or not value or any(
                    not isinstance(item, str) or item not in valid for item in value) \
                    or len(set(value)) != len(value):
                out.append("backup.categories 必须是非空且不重复的合法类别列表")
        if enabled and not str(section.get("repository_dir") or "").strip():
            out.append("启用自动备份需要先设置 backup.repository_dir")
        return out
    if family == "companion":
        out = []
        if doc.get("enabled") and not str(doc.get("active_skin") or "").strip():
            out.append("enabled 为真但 active_skin 为空")
        out.extend(_default_avatar_problems(doc))
        return out
    if family == "mcp":
        bad = [s.get("name") for s in doc.get("servers") or [] if not s.get("command")]
        return [f"servers.{n} 缺 command" for n in bad]
    if family == "memory":
        return _memory_problems(doc)
    if family == "proactive":
        return _proactive_problems(doc)
    if family == "knowledge":
        return _knowledge_problems(doc)
    return []


def _default_avatar_problems(doc: dict) -> list[str]:
    """``default_avatar`` 子块体检（与 companion/default_avatar.py 同口径复刻——
    common 不反向依赖 companion；只报告键名/问题码，不回显下载地址以外的值）。"""
    section = doc.get("default_avatar")
    if section is None:
        return []
    if not isinstance(section, dict):
        return ["default_avatar 段必须是映射"]
    allowed = {
        "enabled", "id", "display_name", "version", "download_url",
        "size_bytes", "sha256", "license", "license_url", "author", "source_url",
        "archive_root", "model_entry",
    }
    out = [f"default_avatar 含未知键 {key}" for key in sorted(set(section) - allowed)]
    enabled = section.get("enabled", False)
    if not isinstance(enabled, bool):
        out.append("default_avatar.enabled 必须是布尔")
        enabled = False
    for key in ("id", "display_name", "version", "download_url", "sha256",
                "license", "license_url", "author", "source_url",
                "archive_root", "model_entry"):
        if key in section and not isinstance(section[key], str):
            out.append(f"default_avatar.{key} 必须是字符串")
    size = section.get("size_bytes", 0)
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        out.append("default_avatar.size_bytes 必须是非负整数")
        size = 0
    avatar_id = section.get("id", "hiyori")
    if not isinstance(avatar_id, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", avatar_id
    ):
        out.append("default_avatar.id 必须是安全的形象目录名")
    archive_root = str(section.get("archive_root") or "").strip()
    model_entry = str(section.get("model_entry") or "").strip()
    if bool(archive_root) != bool(model_entry):
        out.append("default_avatar.archive_root 与 model_entry 必须同时填写或同时留空")
    elif archive_root:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", archive_root):
            out.append("default_avatar.archive_root 必须是单一安全目录名")
        if (
            model_entry.startswith("/") or "\\" in model_entry
            or "://" in model_entry
            or any(part == ".." for part in model_entry.split("/"))
            or not model_entry.lower().endswith(".model3.json")
        ):
            out.append("default_avatar.model_entry 必须是包内安全的 .model3.json 相对路径")
    if not enabled:
        return out

    if not str(section.get("display_name") or "").strip():
        out.append("default_avatar.display_name 启用时不能为空")
    if size <= 0:
        out.append("default_avatar.size_bytes 启用时必须是正整数")
    sha = str(section.get("sha256") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        out.append("default_avatar.sha256 启用时必须是 64 位小写十六进制")
    url = str(section.get("download_url") or "").strip()
    parts = urlsplit(url)
    loopback_http = (
        parts.scheme == "http"
        and (parts.hostname or "").strip().lower()
        in ("127.0.0.1", "::1", "localhost")
    )
    if not url or not parts.netloc or not (parts.scheme == "https" or loopback_http):
        out.append("default_avatar.download_url 启用时必须是 https（回环地址可用 http）")
    if not str(section.get("license") or "").strip():
        out.append("default_avatar.license 启用时不能为空")
    source_url = str(section.get("source_url") or "").strip()
    if not source_url.startswith("https://"):
        out.append("default_avatar.source_url 启用时必须是 https 链接")
    return out


def _proactive_problems(doc: dict) -> list[str]:
    """proactive: 段键域体检（与 proactive/contracts.POLICY_CHECKS 同口径复刻——
    common 不反向依赖器官；非法值运行时回落出厂默认，体检如实报告键名）。"""
    section = doc.get("proactive")
    if section is None:
        return []
    if not isinstance(section, dict):
        return ["proactive 段必须是映射"]

    def num(v):
        return not isinstance(v, bool) and isinstance(v, (int, float)) and v == v and abs(v) != float("inf")

    def quiet(v):
        if not isinstance(v, list):
            return False
        for item in v:
            m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", item) if isinstance(item, str) else None
            if m is None:
                return False
            h1, m1, h2, m2 = (int(g) for g in m.groups())
            if not (h1 <= 23 and h2 <= 23 and m1 <= 59 and m2 <= 59) or (h1, m1) == (h2, m2):
                return False
        return True

    checks = {
        "enabled": (lambda v: isinstance(v, bool), "必须是布尔"),
        "timezone": (lambda v: isinstance(v, str) and bool(v), "必须是 IANA 时区名"),
        "quiet_hours": (quiet, "必须是 HH:MM-HH:MM 列表（起止不同）"),
        "half_life_days": (lambda v: num(v) and v > 0, "必须是正数"),
        "hard_skip_hours": (lambda v: num(v) and v >= 0, "必须是非负数"),
        "forget_probability": (lambda v: num(v) and 0 <= v <= 1, "必须在 [0, 1]"),
        "min_score": (lambda v: num(v) and 0 <= v <= 1, "必须在 [0, 1]"),
        "fresh_floor": (lambda v: num(v) and 0 <= v <= 1, "必须在 [0, 1]"),
        "max_per_day": (lambda v: not isinstance(v, bool) and isinstance(v, int) and v >= 0, "必须是非负整数"),
        "topic_window_hours": (lambda v: num(v) and v >= 0, "必须是非负数"),
        "topic_similarity": (lambda v: num(v) and 0 < v <= 1, "必须在 (0, 1]"),
        "interval_minutes": (lambda v: num(v) and v >= 1, "必须是 ≥ 1 的数"), #  巡检间隔
    }
    out: list[str] = []
    for key, value in section.items():
        if key not in checks:
            out.append(f"proactive 含未知键 {key}")
        elif not checks[key][0](value):
            out.append(f"proactive.{key} {checks[key][1]}")
    return out


def _memory_problems(doc: dict) -> list[str]:
    """retrieval: 段键域体检（与装载器同口径——非法值运行时回落出厂默认，
    体检如实报告键名）。"""
    out: list[str] = []
    section = doc.get("retrieval", {})
    if not isinstance(section, dict):
        return out + ["retrieval 段必须是映射"]
    for key, value in section.items():
        if key == "rerank": #  精排/embedding 键（装载器同口径）
            if not isinstance(value, bool):
                out.append("retrieval.rerank 必须是布尔")
        elif key in ("rerank_candidates", "rerank_oversample", "embedding_batch_size",
                     "embedding_max_input_tokens", "auto_recall_k"):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                out.append(f"retrieval.{key} 必须是正整数")
        elif key == "auto_recall":
            if not isinstance(value, bool):
                out.append("retrieval.auto_recall 必须是布尔")
        elif key == "rerank_timeout":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                out.append("retrieval.rerank_timeout 必须是正数")
        elif key == "rerank_protocol":
            if not isinstance(value, str) or value not in ("", "cohere", "tei"):
                out.append("retrieval.rerank_protocol 只能是空 / cohere / tei")
        elif key == "rerank_path":
            if not isinstance(value, str) or (value and not value.startswith("/")):
                out.append("retrieval.rerank_path 必须为空或以 / 开头")
        elif key == "rerank_auth":
            if not isinstance(value, str) or value not in ("bearer", "header", "none"):
                out.append("retrieval.rerank_auth 只能是 bearer / header / none")
        elif key == "rerank_auth_header":
            if not isinstance(value, str):
                out.append("retrieval.rerank_auth_header 必须是字符串")
        else:
            out.append(f"retrieval 含未知键 {key}")
    return out


def _knowledge_problems(doc: dict) -> list[str]:
    """knowledge: 段键域体检（与 knowledge/config.load_knowledge_config 同口径
    ——非法值运行时逐键回落出厂默认，体检如实报告键名；common 不反向依赖
    器官，校验表在此复刻）。含 `ingest` 子段（摄取目录接入面）。"""
    section = doc.get("knowledge")
    if section is None:
        return []
    if not isinstance(section, dict):
        return ["knowledge 段必须是映射"]
    checks = {
        "small_tier_max_chars": "必须是正整数",
        "large_tier_min_chars": "必须是正整数",
        "chunk_target_chars": "必须是正整数",
        "chunk_hard_max_chars": "必须是正整数",
        "summary_max_chars": "必须是正整数",
        "summary_max_sections": "必须是正整数",
        "pending_limit": "必须是正整数",
        "file_search_k": "必须是正整数",
        "summary_model": "必须是布尔",
    }
    out: list[str] = []
    for key, value in section.items():
        if key == "ingest":
            out.extend(_knowledge_ingest_problems(value))
        elif key == "trash":
            out.extend(_knowledge_trash_problems(value))
        elif key == "libraries":
            out.extend(_knowledge_libraries_problems(value))
        elif key == "retrieval":
            out.extend(_knowledge_retrieval_problems(value, where="knowledge.retrieval"))
        elif key == "generation":
            out.extend(_knowledge_generation_problems(value, where="knowledge.generation"))
        elif key not in checks:
            out.append(f"knowledge 含未知键 {key}")
        elif key == "summary_model":
            if not isinstance(value, bool):
                out.append(f"knowledge.{key} {checks[key]}")
        elif isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            out.append(f"knowledge.{key} {checks[key]}")
    return out


def _knowledge_libraries_problems(value) -> list[str]:
    """knowledge.libraries 逐库策略段体检（与 load_libraries_config
    同口径）：库标识非空/不含路径分隔符/`..`；条目为映射；键只认
    chunk_target_chars / chunk_hard_max_chars / name（展示名，非空字符串）；
    策略值必须正整数。"""
    if not isinstance(value, dict):
        return ["knowledge.libraries 必须是映射"]
    out: list[str] = []
    for raw_key, entry in value.items():
        # 库标识必须是字符串——整数/布尔键不得 `str()` 归一后静默造库。
        if not isinstance(raw_key, str):
            out.append(
                f"knowledge.libraries.{raw_key} 库标识必须是字符串"
                f"（非字符串键拒绝：{type(raw_key).__name__}）"
            )
            continue
        key = raw_key
        if not key or "/" in key or "\\" in key or ".." in key:
            if key:
                out.append(
                    f"knowledge.libraries.{key} 库标识非法（不得为空/含路径"
                    f"分隔符/..）"
                )
            else:
                out.append("knowledge.libraries 库标识非法（空）")
            continue
        if entry is not None and not isinstance(entry, dict):
            out.append(f"knowledge.libraries.{key} 必须是映射")
            continue
        for policy_key, policy_value in (entry or {}).items():
            where = f"knowledge.libraries.{key}.{policy_key}"
            if policy_key == "name":
                if not isinstance(policy_value, str) or not policy_value.strip():
                    out.append(
                        f"knowledge.libraries.{key}.name 必须是非空字符串"
                    )
            elif policy_key == "retrieval":
                out.extend(_knowledge_retrieval_problems(policy_value, where=where))
            elif policy_key == "generation":
                out.extend(_knowledge_generation_problems(policy_value, where=where))
            elif policy_key not in ("chunk_target_chars", "chunk_hard_max_chars"):
                out.append(
                    f"knowledge.libraries.{key} 含未知键 {policy_key}"
                )
            elif (isinstance(policy_value, bool)
                  or not isinstance(policy_value, int)
                  or policy_value <= 0):
                out.append(
                    f"knowledge.libraries.{key}.{policy_key} 必须是正整数"
                )
    return out


def _knowledge_retrieval_problems(value, *, where: str) -> list[str]:
    """逐库/全局检索方案体检（与 knowledge/config.load_library_plans 同口径）。"""
    if not isinstance(value, dict):
        return [f"{where} 必须是映射"]
    allowed = {
        "bm25": "必须是布尔",
        "vector": "必须是布尔",
        "rrf_k": "必须是正整数",
        "bm25_k1": "必须是非负数",
        "bm25_b": "必须是 [0,1] 数值",
        "rerank": "必须是布尔",
        "rerank_candidates": "必须是正整数",
        "rerank_oversample": "必须是正整数",
        "top_k": "必须是正整数",
    }
    out: list[str] = []
    for key, raw in value.items():
        if key not in allowed:
            out.append(f"{where} 含未知键 {key}")
            continue
        ok = (
            isinstance(raw, bool) if key in ("bm25", "vector", "rerank")
            else isinstance(raw, int) and not isinstance(raw, bool) and raw > 0
            if key in ("rrf_k", "rerank_candidates", "rerank_oversample", "top_k")
            else isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw >= 0
            if key == "bm25_k1"
            else isinstance(raw, (int, float)) and not isinstance(raw, bool) and 0 <= raw <= 1
        )
        if not ok:
            out.append(f"{where}.{key} {allowed[key]}")
    return out


def _knowledge_generation_problems(value, *, where: str) -> list[str]:
    """逐库/全局生成方案体检。"""
    if not isinstance(value, dict):
        return [f"{where} 必须是映射"]
    allowed = {
        "role": "必须是非空字符串",
        "system_prompt": "必须是字符串",
        "max_context_chars": "必须是正整数",
    }
    out: list[str] = []
    for key, raw in value.items():
        if key not in allowed:
            out.append(f"{where} 含未知键 {key}")
            continue
        if key == "role":
            ok = isinstance(raw, str) and bool(raw.strip())
        elif key == "system_prompt":
            ok = isinstance(raw, str)
        else:
            ok = isinstance(raw, int) and not isinstance(raw, bool) and raw > 0
        if not ok:
            out.append(f"{where}.{key} {allowed[key]}")
    return out


def _knowledge_ingest_problems(value) -> list[str]:
    """knowledge.ingest 子段体检（root 字符串 / 名单字符串列表 / backfill_limit
    正整数；prewarm_months 非负整数 = 近窗预热月数，0 = 关闭）。"""
    if not isinstance(value, dict):
        return ["knowledge.ingest 必须是映射"]
    allowed = {"root", "whitelist", "blacklist", "backfill_limit", "prewarm_months"}
    out: list[str] = []
    unknown = sorted(set(value) - allowed)
    out.extend(f"knowledge.ingest 含未知键 {key}" for key in unknown)
    root = value.get("root")
    if root is not None and not isinstance(root, str):
        out.append("knowledge.ingest.root 必须是字符串")
    for key in ("whitelist", "blacklist"):
        items = value.get(key)
        if items is None:
            continue
        if not isinstance(items, list) or not all(
            isinstance(item, str) for item in items
        ):
            out.append(f"knowledge.ingest.{key} 必须是字符串列表")
    limit = value.get("backfill_limit")
    if limit is not None and (
        isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0
    ):
        out.append("knowledge.ingest.backfill_limit 必须是正整数")
    prewarm = value.get("prewarm_months")
    if prewarm is not None and (
        isinstance(prewarm, bool) or not isinstance(prewarm, int) or prewarm < 0
    ):
        out.append("knowledge.ingest.prewarm_months 必须是非负整数")
    return out


def _knowledge_trash_problems(value) -> list[str]:
    """knowledge.trash 子段体检（与 knowledge/config.load_trash_config 同口径：
    映射；只认 retention_days 正整数）。"""
    if not isinstance(value, dict):
        return ["knowledge.trash 必须是映射"]
    out: list[str] = []
    unknown = sorted(set(value) - {"retention_days"})
    out.extend(f"knowledge.trash 含未知键 {key}" for key in unknown)
    days = value.get("retention_days")
    if days is not None and (
        isinstance(days, bool) or not isinstance(days, int) or days <= 0
    ):
        out.append("knowledge.trash.retention_days 必须是正整数")
    return out


def _image_problems(doc: dict, env_names: set[str]) -> list[str]:
    """复刻 image/providers 装配口径（零网络、只报键名/变量名）：generate
    缺席 = 合法出厂缺席（零问题）；绑定须为 "provider/model" 且渠道在表（墓碑
    剔除后）、渠道声明 vendor、${VAR} 引用已设置。vendor 是否在注册表内由运行时
    装配判定（缺席降级 None + 日志），体检不复制注册表。"""
    providers = doc.get("providers")
    if providers is None:
        providers = {}
    if not isinstance(providers, dict):
        return ["providers 段必须是映射"]
    out: list[str] = []
    live = {}
    for name, body in providers.items():
        if isinstance(body, dict) and body.get("deleted"):
            continue
        if not isinstance(body, dict):
            out.append(f"providers.{name} 必须是映射")
            continue
        if not str(body.get("vendor") or "").strip():
            out.append(f"providers.{name}.vendor 缺失")
        live[str(name)] = body
    ref = doc.get("generate")
    if ref is None:
        return sorted(set(out))
    head, _, model = str(ref).partition("/")
    if not head or not model.strip():
        out.append("generate 必须写成 provider/model")
    elif head not in live:
        out.append("generate 绑定的渠道不存在（或已影删）")
    else:
        var = _missing_env(live[head].get("api_key"), env_names)
        if var:
            out.append(f"缺环境变量 {var}（providers.{head}，generate 使用）")
    return sorted(set(out))


def effective_report(tracked_dir: Path, local_dir: Path, env_file: Path | None,
                     environ, selected: dict | None = None) -> list[tuple[str, str, list[str]]]:
    """selected = config_sources.resolve_all(...) 的结果（运行时实际选择）；缺省
    按 tracked_dir/local_dir 两层（供单元测试）。"""
    env_names = _env_names(env_file, environ)
    rows = []
    for family, (tracked_name, local_name) in cv.MANAGED_FAMILIES.items():
        if selected is not None:
            src = selected[family]
            args = (src.tracked, src.local, src.explicit)
        else:
            args = (Path(tracked_dir) / tracked_name, Path(local_dir) / local_name, None)
        try:
            doc, source = effective_document(family, *args)
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            rows.append((family, "不可读", [exc.__class__.__name__]))
            continue
        secret_store = runtime_secrets.RuntimeSecretStore(
            Path(local_dir) / "secrets.local.yaml")
        rows.append((family, source, semantic_problems(
            family, doc, env_names, secret_store=secret_store)))
    return rows


def select_runtime_sources(rp: paths.RuntimePaths, environ) -> dict:
    """运行时实际文件选择（服务单元 WorkingDirectory = 仓库根，cwd 相对 configs/
    按此解析）；环境 = 进程环境 ⊕ .env。"""
    return sources.resolve_all(runtime_environ(rp.env_file, environ), cwd=paths.REPO_ROOT)


# ---------------------------------------------------------------- 初始化


def _create_exclusive(target: Path, data: bytes, mode: int = 0o600) -> bool:
    """独占创建（已存在——含悬空软链——→ False，不覆盖）；落盘经 config_io
    原子面（tmp + fsync + link，零截断窗口）。"""
    return config_io.atomic_write_bytes(target, data, mode, exclusive=True)


def seed_soul(soul_dir: Path, template_dir: Path, *, dry_run: bool = False) -> list[str]:
    """soul 只补缺：逐文件创建缺席的模板 .md（已存在——含空文件/目录/软链——
    一律不碰）。soul_dir 被非目录占据 → NotADirectoryError（调用方降级）。
    返回（将）创建的文件名清单。"""
    templates = sorted(Path(template_dir).glob("*.md")) if Path(template_dir).is_dir() else []
    if not templates:
        return []
    if soul_dir.exists() and not soul_dir.is_dir():
        raise NotADirectoryError(f"soul 路径不是目录：{soul_dir.name}")
    missing = [t for t in templates
               if not ((soul_dir / t.name).exists() or (soul_dir / t.name).is_symlink())]
    if dry_run or not missing:
        return [t.name for t in missing]
    soul_dir.mkdir(parents=True, exist_ok=True)
    created = []
    for t in missing:
        if _create_exclusive(soul_dir / t.name, t.read_bytes(), 0o644):
            created.append(t.name)
    return created


def init(rp: paths.RuntimePaths, *, env: bool = False, soul: bool = False,
         mark_profile: bool = False, dry_run: bool = False, out=print,
         env_template: Path | None = None) -> int:
    tag = "[dry-run] 将" if dry_run else "已"
    local_dir = Path(rp.local_config_dir)
    out("覆盖层按需：出厂默认（tracked）即生效；只需本机差异时写 config_version: 1 的"
        "部分覆盖层（models/speech/image 逐层继承，其余家族按各自合并契约）——init 不生成整份拷贝")
    # 1) 覆盖层：仅对存在 <覆盖层名>.example 模板的家族，缺席才创建（写入当前版本号）
    for family, (_tracked, local_name) in cv.MANAGED_FAMILIES.items():
        template = Path(rp.tracked_config_dir) / f"{local_name}.example"
        target = local_dir / local_name
        if not template.is_file():
            continue
        if target.exists():
            out(f"跳过 {family}：<local>/{local_name} 已存在（永不覆盖）")
            continue
        template_text = template.read_text(encoding="utf-8")
        cv.ensure_supported(yaml.safe_load(template_text), template.name)
        text = set_version_text(template_text, cv.CURRENT_CONFIG_VERSION)
        if not dry_run:
            local_dir.mkdir(parents=True, exist_ok=True)
            if not _create_exclusive(target, text.encode("utf-8")):
                out(f"跳过 {family}：<local>/{local_name} 已存在（永不覆盖）")
                continue
        out(f"{tag}创建 <local>/{local_name}（来自 tracked 模板）")
    # 2) .env：只在显式 --env 时生成（模板 .env.example，0600，缺席才创建）
    if env:
        template = Path(env_template or ENV_TEMPLATE)
        target = Path(rp.env_file)
        if target.exists():
            out("跳过 .env：目标已存在（永不覆盖）")
        elif not template.is_file():
            out("拒绝 .env：模板 .env.example 缺席")
            return 2
        else:
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                if not _create_exclusive(target, template.read_bytes(), 0o600):
                    out("跳过 .env：目标已存在（永不覆盖）")
                    template = None
            if template is not None:
                out(f"{tag}创建 .env（0600，内容 = 模板占位，真实密钥请手工填写）")
    # 3) soul：只补缺
    if soul:
        try:
            names = seed_soul(Path(rp.data_root) / "soul",
                              paths.TRACKED_CONFIG_DIR / "soul.example", dry_run=dry_run)
        except OSError as exc:
            out(f"拒绝 soul：{exc.__class__.__name__}")
            return 2
        out(f"{tag}补缺 soul 模板 {len(names)} 个" if names else "跳过 soul：无缺席文件")
    # 4) 身份标记：显式才写（已存在且不同 → 拒绝）
    if mark_profile:
        existing = paths.read_profile_marker(rp.data_root)
        if existing is not None and existing != rp.profile:
            out(f"拒绝：数据根已标记为 {existing!r}，与当前身份 {rp.profile!r} 不符")
            return 2
        if existing == rp.profile:
            out("跳过身份标记：已存在且一致")
        else:
            if not dry_run:
                paths.write_profile_marker(rp.data_root, rp.profile)
            out(f"{tag}写入数据根身份标记 {rp.profile!r}")
    return 0


# ---------------------------------------------------------------- CLI


def main(argv: list[str] | None = None, *, environ=None, out=print) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.common.config_lifecycle",
                                     description="配置生命周期：check / init")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("check", "init"):
        sp = sub.add_parser(name)
        sp.add_argument("--show-paths", action="store_true", help="输出真实路径（仅本机诊断）")
        if name != "check":
            sp.add_argument("--dry-run", action="store_true", help="只报告计划，零写盘")
        if name == "init":
            sp.add_argument("--all", action="store_true",
                            help="一次生成 .env、覆盖层模板、soul 模板与身份标记（只补缺）")
            sp.add_argument("--env", action="store_true", help="缺席时从 .env.example 生成 .env")
            sp.add_argument("--soul", action="store_true", help="soul 模板只补缺")
            sp.add_argument("--mark-profile", action="store_true", help="写入数据根身份标记")
    args = parser.parse_args(argv)
    try:
        rp = paths.resolve(environ)
    except paths.RuntimePathError as exc:
        out(f"路径/身份配置错误：{exc}")
        return 2
    problems = paths.validate(rp)
    if problems:
        for p in problems:
            out(f"身份校验失败：{p}")
        return 2
    out(f"身份 {rp.profile}；路径来源 {rp.as_report(reveal_paths=args.show_paths)}")
    env = os.environ if environ is None else environ
    if args.cmd == "check":
        writable_problems = check_writable_paths(rp)
        for label, reason in writable_problems:
            out(f"写入检查失败：{label}：{reason}")
        if writable_problems:
            out("管理面无法持久化配置：请以实际服务用户检查 secrets/覆盖层目录所有权与挂载方式"
                "（不要使用 chmod 777；.env 可只读，配置父目录须支持原子替换）")
            return 2
        out("写入检查通过：secrets.local.yaml 与 LLM/语音覆盖层可由当前用户原子更新；.env 不要求客户端可写")
        selected = select_runtime_sources(rp, env)
        rows = status_for_sources(selected)
        for r in rows:
            out(f"{r.family:<10} {r.layer:<8} {r.state:<8} "
                f"v{'-' if r.version is None else r.version}  {r.label(args.show_paths)} {r.detail}".rstrip())
        code = check_exit_code(rows)
        if code == 2:
            out("存在错误：版本不受支持/结构非法/出厂默认缺失（语义体检跳过）")
            return 2
        semantic_bad = False
        for family, source, problems in effective_report(
                rp.tracked_config_dir, rp.local_config_dir, rp.env_file, env, selected):
            out(f"{family:<10} 生效来源={source}  " + ("语义就绪" if not problems else "；".join(problems)))
            semantic_bad = semantic_bad or bool(problems)
        if semantic_bad:
            out("有效配置存在待处理项（缺环境变量/绑定悬空等，见上）")
            return 1
        out("全部就绪")
        return code
    all_in_one = bool(getattr(args, "all", False))
    return init(rp, env=args.env or all_in_one, soul=args.soul or all_in_one,
                mark_profile=args.mark_profile or all_in_one,
                dry_run=args.dry_run, out=out)


if __name__ == "__main__":
    sys.exit(main())
