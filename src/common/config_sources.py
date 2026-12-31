"""common/config_sources.py ——各配置家族「实际读取哪些文件」的单点选择口径。

我是：models/speech/image/companion/mcp/backup/memory/proactive/knowledge/maintenance 十个家族的文件定位函数（显式文件环境
变量、家族配置目录变量、cwd 相对 configs/、ASSISTANT_LOCAL_CONFIG_DIR 覆盖层根、
包锚定默认）——运行时装载器、启动期版本预检（main）与 config_lifecycle /
delivery doctor 体检**共用同一函数**，体检看到的就是运行时实际读取的文件。
我不是：读取/解析/合并（装载器自持），不写盘（只做路径算术 + is_file/is_dir 判定，
src/llm/ 等禁写单元可安全导入）。

environ 缺省 = os.environ（调用时读取）；cwd 缺省 = 进程当前目录（相对路径
Path("configs") 按它解析）。各 default_* 参数是装载器模块常量的透传缝（测试
monkeypatch 装载器常量后仍生效）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from src.common import paths as _paths

MODELS_ENV_VAR = "ASSISTANT_MODELS_YAML"
SPEECH_ENV_VAR = "ASSISTANT_SPEECH_YAML"
IMAGE_ENV_VAR = "ASSISTANT_IMAGE_YAML"
COMPANION_ENV_VAR = "ASSISTANT_COMPANION_YAML"
MCP_ENV_VAR = "ASSISTANT_MCP_YAML"
BACKUP_ENV_VAR = "ASSISTANT_BACKUP_YAML"
# 家族配置目录变量（speech/image/companion/mcp 共用）
CONFIG_DIR_VAR = "ASSISTANT_CONFIG_DIR"
_DEFAULT_DIR = _paths.TRACKED_CONFIG_DIR


@dataclass(frozen=True)
class Sources:
    """一个家族的文件选择。explicit 非 None = 指名文件整体装载（不合成）；
    否则 tracked ⊕ local 按家族契约（local 不存在 = 只用 tracked）。"""

    family: str
    tracked: Path | None
    local: Path | None
    explicit: Path | None = None
    explicit_var: str | None = None

    def consumed(self) -> list[tuple[str, Path]]:
        """装载器可能读取的现存文件 [(层, 路径)]（版本预检/体检口径）。"""
        out: list[tuple[str, Path]] = []
        if self.explicit is not None:
            if self.explicit.is_file():
                out.append(("explicit", self.explicit))
            return out
        for layer, p in (("tracked", self.tracked), ("local", self.local)):
            if p is not None and p.is_file():
                out.append((layer, p))
        return out


def _env(environ) -> dict:
    return os.environ if environ is None else environ


def _get(environ, name: str) -> str:
    return (_env(environ).get(name) or "").strip()


def _rel(p: Path, cwd) -> Path:
    return p if cwd is None or p.is_absolute() else Path(cwd) / p


def models(environ=None, *, default_path: Path | None = None,
           local_fallback_dir: Path | None = None, cwd=None) -> Sources:
    """llm/providers 口径：ASSISTANT_MODELS_YAML（设了即指名，不查存在——缺席
    由装载器报错）> 覆盖层（存在才用；逐层继承 tracked）> 包锚定默认。"""
    tracked = Path(default_path) if default_path is not None else _DEFAULT_DIR / "models.yaml"
    fallback = Path(local_fallback_dir) if local_fallback_dir is not None else tracked.parent
    local = _paths.local_overlay_path("models.local.yaml", fallback, environ)
    value = _get(environ, MODELS_ENV_VAR)
    if value:
        return Sources("models", tracked, local, _rel(Path(value), cwd), MODELS_ENV_VAR)
    return Sources("models", tracked, local)


def _family_dir(environ, cwd, default_dir: Path, *, require_dir: bool = True,
                use_cwd: bool = True) -> tuple[Path, bool]:
    """→ (配置根, 是否由家族目录变量显式给出)。"""
    value = _get(environ, CONFIG_DIR_VAR)
    if value and (not require_dir or _rel(Path(value), cwd).is_dir()):
        return _rel(Path(value), cwd), True
    if use_cwd:
        cwd_configs = _rel(Path("configs"), cwd)
        if cwd_configs.is_dir():
            return cwd_configs, False
    return Path(default_dir), False


def speech(environ=None, *, default_dir: Path | None = None, cwd=None) -> Sources:
    """speech/providers 口径：ASSISTANT_SPEECH_YAML（存在才用）> 配置根（目录变量
    → cwd configs/ → 包锚定）下覆盖层（目录变量命中 = 同根；否则随
    ASSISTANT_LOCAL_CONFIG_DIR）> 同根 speech.yaml。"""
    root, by_var = _family_dir(environ, cwd, default_dir or _DEFAULT_DIR)
    local = (root / "speech.local.yaml" if by_var
             else _paths.local_overlay_path("speech.local.yaml", root, environ))
    value = _get(environ, SPEECH_ENV_VAR)
    if value and _rel(Path(value), cwd).is_file():
        return Sources("speech", root / "speech.yaml", local, _rel(Path(value), cwd), SPEECH_ENV_VAR)
    return Sources("speech", root / "speech.yaml", local)


def image(environ=None, *, default_dir: Path | None = None, cwd=None) -> Sources:
    """image/providers 口径（speech 同构）：ASSISTANT_IMAGE_YAML（存在才用）
    > 配置根下覆盖层 image.local.yaml > 同根 image.yaml。"""
    root, by_var = _family_dir(environ, cwd, default_dir or _DEFAULT_DIR)
    local = (root / "image.local.yaml" if by_var
             else _paths.local_overlay_path("image.local.yaml", root, environ))
    value = _get(environ, IMAGE_ENV_VAR)
    if value and _rel(Path(value), cwd).is_file():
        return Sources("image", root / "image.yaml", local, _rel(Path(value), cwd), IMAGE_ENV_VAR)
    return Sources("image", root / "image.yaml", local)


def companion(environ=None, *, default_dir: Path | None = None, cwd=None) -> Sources:
    """companion/skins 口径：文件变量（存在才用）→ base + 同目录覆盖层；目录变量
    （存在才用）→ 同根；否则 cwd configs/ 或包锚定 + ASSISTANT_LOCAL_CONFIG_DIR 覆盖层。
    companion 恒为合并契约（指名文件也叠加其姊妹覆盖层），故无 explicit。"""
    value = _get(environ, COMPANION_ENV_VAR)
    if value and _rel(Path(value), cwd).is_file():
        base = _rel(Path(value), cwd)
        return Sources("companion", base, base.with_name("companion.local.yaml"))
    root, by_var = _family_dir(environ, cwd, default_dir or _DEFAULT_DIR)
    if by_var:
        return Sources("companion", root / "companion.yaml", root / "companion.local.yaml")
    return Sources("companion", root / "companion.yaml",
                   _paths.local_overlay_path("companion.local.yaml", root, environ))


def mcp(environ=None, *, default_dir: Path | None = None, cwd=None) -> Sources:
    """tools/mcp_bridge 口径：文件变量（不查存在）→ tracked + 同目录覆盖层；目录
    变量（不查存在）→ 同根；否则包锚定 + ASSISTANT_LOCAL_CONFIG_DIR 覆盖层（不看 cwd）。"""
    value = _get(environ, MCP_ENV_VAR)
    if value:
        tracked = _rel(Path(value), cwd)
        return Sources("mcp", tracked, tracked.parent / "mcp.local.yaml")
    root, by_var = _family_dir(environ, cwd, default_dir or _DEFAULT_DIR,
                               require_dir=False, use_cwd=False)
    if by_var:
        return Sources("mcp", root / "mcp.yaml", root / "mcp.local.yaml")
    return Sources("mcp", root / "mcp.yaml", _paths.local_overlay_path("mcp.local.yaml", root, environ))


def backup(environ=None, *, default_path: Path | None = None,
           local_fallback_dir: Path | None = None, cwd=None) -> Sources:
    """scripts/backup.py 口径：ASSISTANT_BACKUP_YAML 指名（完整文件）>
    覆盖层（存在才用；backup: 段逐键继承 tracked）> 包锚定默认。"""
    tracked = Path(default_path) if default_path is not None else _DEFAULT_DIR / "backup.yaml"
    fallback = Path(local_fallback_dir) if local_fallback_dir is not None else tracked.parent
    local = _paths.local_overlay_path("backup.local.yaml", fallback, environ)
    value = _get(environ, BACKUP_ENV_VAR)
    if value:
        return Sources("backup", tracked, local, _rel(Path(value), cwd), BACKUP_ENV_VAR)
    return Sources("backup", tracked, local)


def memory(environ=None, *, default_path: Path | None = None,
           local_fallback_dir: Path | None = None, cwd=None) -> Sources:
    """retrieval/config 检索配置口径：包锚定 tracked + 覆盖层（存在才用；
    retrieval: 段逐键继承 tracked）。无指名文件变量、不看 cwd。
    家族名与文件名均为 memory（覆盖层 memory.local.yaml）。"""
    tracked = Path(default_path) if default_path is not None else _DEFAULT_DIR / "memory.yaml"
    fallback = Path(local_fallback_dir) if local_fallback_dir is not None else tracked.parent
    return Sources("memory", tracked, _paths.local_overlay_path("memory.local.yaml", fallback, environ))


def proactive(environ=None, *, default_path: Path | None = None,
              local_fallback_dir: Path | None = None, cwd=None) -> Sources:
    """proactive/config 主动性配置口径：memory 同型——包锚定 tracked +
    覆盖层（存在才用；proactive: 段逐键继承 tracked）。无指名文件变量。"""
    tracked = Path(default_path) if default_path is not None else _DEFAULT_DIR / "proactive.yaml"
    fallback = Path(local_fallback_dir) if local_fallback_dir is not None else tracked.parent
    return Sources("proactive", tracked, _paths.local_overlay_path("proactive.local.yaml", fallback, environ))


def knowledge(environ=None, *, default_path: Path | None = None,
              local_fallback_dir: Path | None = None, cwd=None) -> Sources:
    """knowledge/KnowledgeBase 配置口径：memory 同型——包锚定 tracked +
    覆盖层（存在才用；knowledge: 段逐键继承 tracked）。无指名文件变量、不看 cwd。"""
    tracked = Path(default_path) if default_path is not None else _DEFAULT_DIR / "knowledge.yaml"
    fallback = Path(local_fallback_dir) if local_fallback_dir is not None else tracked.parent
    return Sources("knowledge", tracked, _paths.local_overlay_path("knowledge.local.yaml", fallback, environ))


def maintenance(environ=None, *, default_path: Path | None = None,
                local_fallback_dir: Path | None = None, cwd=None) -> Sources:
    """maintenance 夜间整理时刻配置口径：proactive 同型——包锚定 tracked +
    覆盖层（存在才用；maintenance: 段逐键继承 tracked）。无指名文件变量。"""
    tracked = Path(default_path) if default_path is not None else _DEFAULT_DIR / "maintenance.yaml"
    fallback = Path(local_fallback_dir) if local_fallback_dir is not None else tracked.parent
    return Sources("maintenance", tracked,
                   _paths.local_overlay_path("maintenance.local.yaml", fallback, environ))


FAMILIES = {"models": models, "speech": speech, "image": image, "companion": companion, "mcp": mcp,
            "backup": backup, "memory": memory, "proactive": proactive, "knowledge": knowledge,
            "maintenance": maintenance}


def resolve(family: str, environ=None, *, cwd=None) -> Sources:
    return FAMILIES[family](environ, cwd=cwd)


def resolve_all(environ=None, *, cwd=None) -> dict[str, Sources]:
    return {name: fn(environ, cwd=cwd) for name, fn in FAMILIES.items()}
