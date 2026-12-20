"""common/paths.py ——运行时路径与环境身份的单点解析面（交付工作流收口）。

我是：数据根 / 日志根 / 本机覆盖层配置根 / .env 路径 / 运行身份（dev/test/prod）
的唯一解析函数集合，以及「测试身份不得落到仓库真实运行时目录」「生产身份必须显式
给出全部路径」的校验面。我不是：配置语义（各装载器自持合并/校验，见
src/common/config_lifecycle.py），不做任何写盘（标记文件写入只经显式调用）。

解析口径（显式参数 > 环境变量 > 缺省位置）：

  身份 ASSISTANT_PROFILE        dev（缺省）| test | prod
  运行根 ASSISTANT_RUNTIME_DIR    简单部署统一目录；未逐项显式设置时派生
                                  .env、configs/、data/、logs/（见下）
  数据根 ASSISTANT_DATA_DIR       缺省 data/（包锚定）
  日志根 ASSISTANT_LOG_DIR        缺省 cwd 相对 logs/
  覆盖层 ASSISTANT_LOCAL_CONFIG_DIR  *.local.yaml 所在目录；缺省 configs/
                                  （tracked 默认文件永远取自代码目录 configs/）
  .env   ASSISTANT_ENV_FILE       缺省 仓库根 .env

新装与旧部署的缺省差异（不让升级把数据搬家）：
  - 旧部署（仓库里已有 data/、logs/、.env）保持原有仓库内位置，不强制迁移；
    configs/*.local.yaml 不再单独作为判据（应用自身会写覆盖层），仅在统一运行根
    尚不存在时作为预置旧配置的兜底；
  - 全新安装（上述痕迹都不存在）使用代码目录外的统一运行根（Linux
    XDG_DATA_HOME 或 ~/.local/share/MyAIAssistant、macOS
    ~/Library/Application Support/MyAIAssistant、Windows
    %LOCALAPPDATA%\\MyAIAssistant），数据、配置、日志与 .env 都在其中；
  - 开发可在仓库根建 `.runtime/`（已 gitignore）作为统一运行根，优先级高于
    平台缺省（仍低于 ASSISTANT_RUNTIME_DIR 与逐项显式变量）；
  - prod 身份仍要求显式设置 ASSISTANT_RUNTIME_DIR 或四项路径（生产不猜位置）。

身份约束：
  - test：任一路径解析落在仓库真实运行时位置（data/、logs/、configs/ 作为覆盖层根、仓库根 .env、.runtime）→ RuntimePathError
    （fail-fast 哨兵；tests/conftest.py 的 autouse fixture 固定测试身份并把四项路径指向临时目录）；
  - prod：数据/日志/覆盖层/.env 四项必须显式设为绝对路径、两两不相等不嵌套
    （.env 不得位于数据/日志/覆盖层任一目录内；validate 报告问题，启动入口、
    doctor/plan/snapshot 据此拒绝）；
  - dev：不加额外约束，各路径取缺省位置。
  身份标记（可选纵深防线）：<数据根>/.assistant-profile 记录该数据根归属的身份；
  存在且与当前身份不符 → 拒绝（防止测试/开发进程误用生产数据根）。标记只经
  write_profile_marker 显式写入，绝不因环境变量自动「认领」数据根。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]  # 仓库根（src/ 在根）
TRACKED_CONFIG_DIR = REPO_ROOT / "configs"  # tracked 出厂默认（随代码发布）
DEFAULT_DATA_ROOT = REPO_ROOT / "data"
DEFAULT_ENV_FILE = REPO_ROOT / ".env"
# 开发用统一运行根（gitignored）：仓库根存在该目录即自动采用。
DEV_RUNTIME_DIR = REPO_ROOT / ".runtime"
APP_DIR_NAME = "MyAIAssistant"

PROFILES = ("dev", "test", "prod")
ENV_PROFILE = "ASSISTANT_PROFILE"
ENV_RUNTIME_DIR = "ASSISTANT_RUNTIME_DIR"
ENV_DATA_DIR = "ASSISTANT_DATA_DIR"
ENV_LOG_DIR = "ASSISTANT_LOG_DIR"
ENV_LOCAL_CONFIG_DIR = "ASSISTANT_LOCAL_CONFIG_DIR"
ENV_ENV_FILE = "ASSISTANT_ENV_FILE"
PROFILE_MARKER = ".assistant-profile"
_PATH_VARS = {
    "data_root": ENV_DATA_DIR,
    "log_dir": ENV_LOG_DIR,
    "local_config_dir": ENV_LOCAL_CONFIG_DIR,
    "env_file": ENV_ENV_FILE,
}


class RuntimePathError(RuntimeError):
    """路径/身份配置错误（消息只含路径与变量名，不含任何密钥值）。"""


def _env(name: str, environ=None) -> str:
    env = os.environ if environ is None else environ
    return (env.get(name) or "").strip()


def profile(environ=None) -> str:
    value = _env(ENV_PROFILE, environ).lower() or "dev"
    if value not in PROFILES:
        raise RuntimePathError(f"{ENV_PROFILE}={value!r} 不受支持（可选：{'/'.join(PROFILES)}）")
    return value


def protected_runtime_paths() -> tuple[Path, ...]:
    """仓库克隆内的真实运行时位置（测试身份禁止解析/写入落在其中）。"""
    return (
        DEFAULT_DATA_ROOT,
        REPO_ROOT / "logs",
        REPO_ROOT / "backup",
        REPO_ROOT / "backups",
        DEFAULT_ENV_FILE,
        DEV_RUNTIME_DIR,
    )


def _platform_runtime_root(environ=None) -> Path:
    """代码目录外的统一运行根（平台惯例；只做路径算术，不创建目录）。"""
    env = os.environ if environ is None else environ
    if os.name == "nt":
        base = (env.get("LOCALAPPDATA") or "").strip() or str(
            Path.home() / "AppData" / "Local")
        return Path(base) / APP_DIR_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    base = (env.get("XDG_DATA_HOME") or "").strip() or str(Path.home() / ".local" / "share")
    return Path(base) / APP_DIR_NAME


def legacy_layout_present() -> bool:
    """仓库里是否已有旧部署的**核心**痕迹（有则沿用原路径，绝不自动搬家）。

    强信号 = `data/`、`logs/`、仓库根 `.env`。`configs/*.local.yaml` 不算：应用
    自身（形象激活、语音模板播种、管理面写绑定）就会产生覆盖层，把它当旧部署会
    让运行中的路径翻转——覆盖层只在「统一运行根尚不存在」时作为旧部署兜底，
    见 default_runtime_root。
    """
    return _repo_core_legacy_present()


def _repo_core_legacy_present() -> bool:
    """旧部署核心痕迹：仓库 data/、logs/、根 .env（应用不会在仓库根新建这些）。"""
    return (
        DEFAULT_DATA_ROOT.exists()
        or DEFAULT_ENV_FILE.exists()
        or (REPO_ROOT / "logs").exists()
    )


def _repo_config_overlays_present() -> bool:
    """仓库 configs/ 下是否已有本机覆盖层（可能是旧部署预置，也可能是旧版本误写）。"""
    return any(TRACKED_CONFIG_DIR.glob("*.local.yaml"))


def default_runtime_root(environ=None) -> Path | None:
    """缺省统一运行根（dev 新装）；None = 保持旧位置/不适用。

    判定顺序保证「运行中不翻转」：
      1. 仓库已有 data/logs/.env = 旧部署 → 原路径；
      2. 统一运行根（显式 .runtime/ 或平台目录）已存在 → 一直用它（应用写盘只会
         创建它，不会反过来改变选择）；
      3. 运行根尚不存在但仓库已有覆盖层 = 旧部署预置配置 → 原路径；
      4. 否则新装 → 平台运行根。
    prod 必须显式给出运行位置（validate 会拒绝猜测）；test 由 conftest 显式
    指向临时目录，避免读写仓库真实运行时。
    """
    prof = profile(environ)
    if prof != "dev":
        return None
    if legacy_layout_present():
        return None
    root = DEV_RUNTIME_DIR if DEV_RUNTIME_DIR.is_dir() else _platform_runtime_root(environ)
    if root.is_dir():
        return root
    if _repo_config_overlays_present():
        return None
    return root


def _abs(path: Path) -> Path:
    """规范化：展开 ~、相对路径按 cwd 落绝对、**解析符号链接**（strict=False——
    路径尚不存在也可判定）。哨兵与分离校验都基于真实落点，经软链指向仓库
    运行时目录的「隔离根」同样被拒。"""
    return Path(os.path.expanduser(str(path))).resolve(strict=False)


def is_within(path: Path, root: Path) -> bool:
    try:
        _abs(path).relative_to(_abs(root))
        return True
    except ValueError:
        return False


def _guard_test(kind: str, path: Path, prof: str) -> Path:
    if prof != "test":
        return path
    for root in protected_runtime_paths():
        if is_within(path, root) or is_within(root, path):
            raise RuntimePathError(
                f"测试身份（{ENV_PROFILE}=test）下{kind}解析到仓库真实运行时位置 {root}"
                "——拒绝（测试要把运行时路径指向 tmp_path）"
            )
    return path


def runtime_dir(environ=None) -> Path | None:
    """可选统一运行根；未设置 = None（各路径逐项取缺省位置）。

    显式 ASSISTANT_RUNTIME_DIR 永远优先；其次 dev 新装缺省平台运行根（或已存在
    的仓库 `.runtime/`）；旧部署/prod/test 返回 None，各路径沿用原有缺省。"""
    value = _env(ENV_RUNTIME_DIR, environ)
    if value:
        return Path(value)
    return default_runtime_root(environ)


def _runtime_child(environ, var: str, default: Path, child: str) -> Path:
    """单项路径解析：显式变量 > 统一运行根 > 缺省位置。"""
    value = _env(var, environ)
    if value:
        return Path(value)
    root = runtime_dir(environ)
    return root / child if root is not None else default


def data_root(environ=None) -> Path:
    path = _runtime_child(environ, ENV_DATA_DIR, DEFAULT_DATA_ROOT, "data")
    return _guard_test("数据根", path, profile(environ))


def log_dir(environ=None) -> Path:
    path = _runtime_child(environ, ENV_LOG_DIR, Path("logs"), "logs")
    return _guard_test("日志根", path, profile(environ))


def local_config_dir(environ=None) -> Path:
    path = _runtime_child(environ, ENV_LOCAL_CONFIG_DIR, TRACKED_CONFIG_DIR, "configs")
    prof = profile(environ)
    if prof == "test" and (is_within(path, TRACKED_CONFIG_DIR) or is_within(TRACKED_CONFIG_DIR, path)):
        raise RuntimePathError(
            "测试身份下覆盖层配置根解析到仓库 configs/（会读写本机 *.local.yaml）——拒绝"
        )
    return path


def local_config_explicit(environ=None) -> bool:
    """覆盖层根是否外置（显式 LOCAL_CONFIG_DIR / RUNTIME_DIR，或已解析的统一运行根）。

    统一运行根即使来自**缺省**（新装平台目录 / 仓库 `.runtime/`）也算外置：否则
    各配置家族会回落到代码目录 configs/，造成「管理面/形象写运行根、装载器读
    仓库根」的两态漂移（P1：companion.local.yaml 写进代码目录）。
    """
    if _env(ENV_LOCAL_CONFIG_DIR, environ) or _env(ENV_RUNTIME_DIR, environ):
        return True
    return runtime_dir(environ) is not None


def local_overlay_path(name: str, fallback_dir, environ=None) -> Path:
    """覆盖层文件定位（各装载器共用）：外置覆盖层根 → 该目录下同名文件；
    否则 fallback_dir（各装载器自己的口径：包锚定/cwd 相对/家族目录变量）下
    同名文件。"""
    if local_config_explicit(environ):
        return local_config_dir(environ) / name
    return Path(fallback_dir) / name


def env_file(environ=None) -> Path:
    path = _runtime_child(environ, ENV_ENV_FILE, DEFAULT_ENV_FILE, ".env")
    return _guard_test(".env 路径", path, profile(environ))


@dataclass(frozen=True)
class RuntimePaths:
    profile: str
    data_root: Path
    log_dir: Path
    local_config_dir: Path
    env_file: Path
    tracked_config_dir: Path = TRACKED_CONFIG_DIR
    explicit: dict = field(default_factory=dict)
    runtime_dir: Path | None = None
    runtime_dir_explicit: bool = False

    def as_report(self, *, reveal_paths: bool = False) -> dict:
        """结构化摘要（无任何配置值）。缺省**脱敏**：路径只报「来源」——
        显式设置 → "<env:变量名>"，缺省（含新装平台运行根）→ "<default>"（本机
        绝对路径可能含用户名/目录结构，不得进入入库报告）。reveal_paths=True
        仅供本机终端诊断，输出不得粘贴进任何 tracked 文件。"""
        report: dict = {"profile": self.profile}
        for key, var in _PATH_VARS.items():
            if reveal_paths:
                report[key] = str(getattr(self, key))
            else:
                report[key] = f"<env:{var}>" if self.explicit.get(key) else "<default>"
        report["explicit"] = dict(self.explicit)
        if self.runtime_dir is not None:
            if reveal_paths:
                report["runtime_dir"] = str(self.runtime_dir)
            else:
                report["runtime_dir"] = (
                    f"<env:{ENV_RUNTIME_DIR}>" if self.runtime_dir_explicit
                    else "<default>"
                )
        return report


def resolve(environ=None) -> RuntimePaths:
    return RuntimePaths(
        profile=profile(environ),
        data_root=data_root(environ),
        log_dir=log_dir(environ),
        local_config_dir=local_config_dir(environ),
        env_file=env_file(environ),
        explicit={
            "data_root": bool(_env(ENV_DATA_DIR, environ)),
            "log_dir": bool(_env(ENV_LOG_DIR, environ)),
            "local_config_dir": bool(_env(ENV_LOCAL_CONFIG_DIR, environ)),
            "env_file": bool(_env(ENV_ENV_FILE, environ)),
        },
        runtime_dir=runtime_dir(environ),
        runtime_dir_explicit=bool(_env(ENV_RUNTIME_DIR, environ)),
    )


def _is_unified_layout(rp: RuntimePaths) -> bool:
    """是否为 ASSISTANT_RUNTIME_DIR 派生的标准布局（逐项显式覆盖后即不再是）。"""
    root = rp.runtime_dir
    if root is None or any(rp.explicit.values()):
        return False
    root = _abs(root)
    return (
        _abs(rp.env_file) == root / ".env"
        and _abs(rp.local_config_dir) == root / "configs"
        and _abs(rp.data_root) == root / "data"
        and _abs(rp.log_dir) == root / "logs"
    )


def validate(rp: RuntimePaths) -> list[str]:
    """身份约束检查 → 问题清单（空 = 通过）。

    prod 支持两种布局：①ASSISTANT_RUNTIME_DIR 标准统一布局；②四项显式绝对
    路径且两两分离的高级布局。无论哪种，都不得把运行状态写进代码仓库。
    """
    problems: list[str] = []
    if rp.profile == "prod":
        names = _PATH_VARS
        unified = _is_unified_layout(rp)
        if rp.runtime_dir is not None and not Path(rp.runtime_dir).is_absolute():
            problems.append(f"生产身份下 {ENV_RUNTIME_DIR} 必须是绝对路径")
        for key, var in names.items():
            path = Path(getattr(rp, key))
            if not path.is_absolute():
                problems.append(f"生产身份下 {var} 必须是绝对路径")
            if not unified and not rp.explicit.get(key):
                problems.append(
                    f"生产身份必须显式设置 {var}，或只设置 {ENV_RUNTIME_DIR} 使用统一目录"
                )
            if is_within(path, REPO_ROOT):
                problems.append(f"生产身份下 {names[key]} 不得位于代码仓库内")
        # 统一运行根的子目录天然嵌套；高级分离布局仍禁止组件重叠（快照同口径）。
        if not unified:
            dirs = ("data_root", "log_dir", "local_config_dir")
            for i, a in enumerate(dirs):
                for b in dirs[i + 1:]:
                    pa, pb = getattr(rp, a), getattr(rp, b)
                    if is_within(pa, pb) or is_within(pb, pa):
                        problems.append(f"生产身份下 {names[a]} 与 {names[b]} 必须分离（不得相等或嵌套）")
            for d in dirs:  # .env 不得落在任何运行时目录内
                if is_within(rp.env_file, getattr(rp, d)) or is_within(getattr(rp, d), rp.env_file):
                    problems.append(f"生产身份下 {ENV_ENV_FILE} 不得位于 {names[d]} 内")
    marker = read_profile_marker(rp.data_root)
    if marker is not None and marker != rp.profile:
        problems.append(
            f"数据根身份标记为 {marker!r}，与当前身份 {rp.profile!r} 不符——拒绝跨身份使用数据根"
        )
    return problems


def assert_valid(rp: RuntimePaths | None = None) -> RuntimePaths:
    rp = rp or resolve()
    problems = validate(rp)
    if problems:
        raise RuntimePathError("；".join(problems))
    return rp


def read_profile_marker(root: Path) -> str | None:
    path = Path(root) / PROFILE_MARKER
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise RuntimePathError(f"无法读取身份标记 {path}（{exc.__class__.__name__}）") from None
    return text.splitlines()[0].strip() if text else ""


def write_profile_marker(root: Path, prof: str) -> Path:
    """显式写入身份标记（只补缺：已存在且不同 → 拒绝，相同 → 无操作）。"""
    if prof not in PROFILES:
        raise RuntimePathError(f"未知身份：{prof!r}")
    existing = read_profile_marker(root)
    path = Path(root) / PROFILE_MARKER
    if existing is not None:
        if existing != prof:
            raise RuntimePathError(f"数据根已标记为 {existing!r}，拒绝改写为 {prof!r}")
        return path
    Path(root).mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(prof + "\n")
    return path
