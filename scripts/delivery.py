#!/usr/bin/env python3
"""scripts/delivery.py ——运维交付命令面：doctor / plan / snapshot / verify-snapshot。

    python scripts/delivery.py doctor [--production] [--frontend] [--target SHA] [--dev] [--show-paths]
    python scripts/delivery.py plan --target SHA [--frontend] [--backend-service NAME]
                                    [--proxy-service NAME] [--venv-root DIR] [--snapshot-dest DIR]
    python scripts/delivery.py snapshot --dest DIR --service-stopped [--include-logs]
                                        [--extra NAME=PATH ...] [--label TEXT] [--dry-run] [--show-paths]
    python scripts/delivery.py verify-snapshot SNAPSHOT_DIR [--show-paths]

（仓库根/ 下或任意目录执行均可；路径/身份取自 ASSISTANT_* 环境变量，见
src/common/paths.py。）

纪律：
  - **不自动部署**：本工具从不执行 git checkout/reset/fetch、包安装、服务启停；
    plan 只打印经校验的步骤，由运维者逐条执行；
  - 输出脱敏：缺省不打印绝对路径（只报来源 <env:变量>/<default>），--show-paths
    仅供本机终端诊断；从不打印配置值、密钥、远端 URL；
  - 生产只读克隆不要求开发者 hooks；`doctor --dev` 才校验隐私门禁 hooks；
  - snapshot 是**部署前**的不可变快照：要求显式 --service-stopped 声明（停服是
    运维者职责）；生产身份另持数据根咨询锁（src/common/runtime_lock）——常驻
    进程仍持锁即拒绝。不是 scripts/backup.py 的日常镜像（镜像 --delete 会随源
    变化，不能当回滚点）。

退出码：0 = 通过；1 = 通过但有提醒（doctor）；2 = 拒绝/失败。
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.common import paths  # noqa: E402 — 纯标准库模块（依赖缺席时 doctor 仍可报告）
from src.common import runtime_lock  # noqa: E402

MIN_PYTHON = (3, 11)
MIN_NODE = (20, 19)
REQUIRED_MODULES = ("yaml", "loguru", "httpx", "psycopg", "fastapi", "uvicorn", "websockets",
                    "pypdf", "multipart")
MANIFEST = "manifest.json"
MANIFEST_SUM = "manifest.sha256"
MANIFEST_FORMAT = 1
SNAPSHOT_PREFIX = "assistant-snapshot-"
_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
_UNIT_RE = re.compile(r"^[A-Za-z0-9@._:-]{1,128}$")
# 快照组件名（固定）；extras 落 extras/<name>/
COMPONENTS = ("data", "local-config", "env", "logs")


class DeliveryError(RuntimeError):
    """拒绝/失败（消息不含配置值与密钥）。"""


class Report:
    def __init__(self, out=print) -> None:
        self.out = out
        self.failures: list[str] = []
        self.warnings: list[str] = []

    def ok(self, msg: str) -> None:
        self.out(f"[ok]   {msg}")

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)
        self.out(f"[warn] {msg}")

    def fail(self, msg: str) -> None:
        self.failures.append(msg)
        self.out(f"[FAIL] {msg}")

    def code(self) -> int:
        return 2 if self.failures else (1 if self.warnings else 0)


# ---------------------------------------------------------------- git（只读）


def _git(args: list[str], repo: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          env=env, timeout=60)


def git_head(repo: Path) -> str | None:
    r = _git(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], repo)
    return r.stdout.strip() if r.returncode == 0 else None


def git_tracked_dirty(repo: Path) -> list[str]:
    """已跟踪文件的改动（含暂存）；ignored/untracked 不计（运行时数据与覆盖层不算脏）。"""
    r = _git(["status", "--porcelain=v1", "--untracked-files=no"], repo)
    if r.returncode != 0:
        raise DeliveryError("git status 失败（不是 git 克隆，或仓库损坏）")
    return [line[3:] for line in r.stdout.splitlines() if line.strip()]


def git_untracked_count(repo: Path) -> int:
    r = _git(["ls-files", "--others", "--exclude-standard"], repo)
    return len([x for x in r.stdout.splitlines() if x.strip()]) if r.returncode == 0 else 0


def resolve_target(repo: Path, target: str) -> str:
    """批准提交号 → 完整 SHA。只接受十六进制提交号（不接受分支/标签名——批准的
    是确切提交，不是「最新 main」）；本地对象缺席 → 拒绝（先 git fetch）。"""
    if not _SHA_RE.fullmatch(target or ""):
        raise DeliveryError("--target 必须是 7–40 位小写十六进制提交号（批准的确切提交，不接受分支/标签名）")
    r = _git(["rev-parse", "--verify", "--quiet", f"{target}^{{commit}}"], repo)
    if r.returncode != 0 or not r.stdout.strip():
        raise DeliveryError("目标提交在本地克隆中不存在：先 `git fetch --tags origin`，再重跑（本工具不联网）")
    full = r.stdout.strip()
    if not full.startswith(target):
        raise DeliveryError("目标提交号解析结果不一致——拒绝")
    return full


def is_ancestor(repo: Path, a: str, b: str) -> bool:
    return _git(["merge-base", "--is-ancestor", a, b], repo).returncode == 0


def changed_between(repo: Path, a: str, b: str, *pathspecs: str) -> list[str]:
    r = _git(["diff", "--name-only", a, b, "--", *pathspecs], repo)
    return [x for x in r.stdout.splitlines() if x.strip()] if r.returncode == 0 else []


# ---------------------------------------------------------------- doctor


def _version_tuple(text: str) -> tuple[int, ...]:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text or "")
    return tuple(int(x) for x in m.groups() if x is not None) if m else ()


def check_python(rep: Report) -> None:
    v = sys.version_info[:3]
    if v < MIN_PYTHON:
        rep.fail(f"Python {v[0]}.{v[1]} < {MIN_PYTHON[0]}.{MIN_PYTHON[1]}（用发布环境（conda）的解释器运行本命令）")
        return
    rep.ok(f"Python {v[0]}.{v[1]}.{v[2]}")
    missing = [m for m in REQUIRED_MODULES if importlib.util.find_spec(m) is None]
    if missing:
        rep.fail(f"Python 依赖缺失：{', '.join(missing)}（项目 conda 环境内 pip install -r requirements.txt）")
    else:
        rep.ok("Python 运行依赖齐全")


def check_node(rep: Report, frontend_dir: Path = REPO_ROOT / "frontend") -> None:
    node, npm = shutil.which("node"), shutil.which("npm")
    if not node or not npm:
        rep.fail("未找到 node/npm（前端构建需要 Node ≥ 20.19 与 npm）")
        return
    r = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=30)
    ver = _version_tuple(r.stdout)
    if not ver or ver[:2] < MIN_NODE:
        rep.fail(f"Node 版本 {r.stdout.strip() or '未知'} < {MIN_NODE[0]}.{MIN_NODE[1]}")
    else:
        rep.ok(f"Node {r.stdout.strip()}")
    if not (frontend_dir / "package-lock.json").is_file():
        rep.fail("frontend/package-lock.json 缺失（npm ci 需要锁文件）")
    if not (frontend_dir / "node_modules").is_dir():
        rep.warn("frontend/node_modules 缺失：构建前运行 `npm ci`")
    # 服务端不托管 frontend/dist（不含浏览器网页版）：产物是否已构建只影响
    # 客户端安装包打包，不是后端/反代的部署前置条件，因此这里不出告警。


def check_paths(rep: Report, *, production: bool, show_paths: bool, environ=None):
    try:
        rp = paths.resolve(environ)
    except paths.RuntimePathError as exc:
        rep.fail(f"路径/身份解析失败：{exc}")
        return None
    rep.ok(f"身份 {rp.profile}；路径 {rp.as_report(reveal_paths=show_paths)}")
    if production and rp.profile != "prod":
        rep.fail("--production 要求 ASSISTANT_PROFILE=prod")
    for p in paths.validate(rp):
        rep.fail(f"身份校验：{p}")
    if rp.profile == "prod":
        if not Path(rp.data_root).is_dir():
            rep.fail("数据根不存在（先建目录并 config_lifecycle init --soul --mark-profile）")
        elif paths.read_profile_marker(rp.data_root) != "prod":
            rep.warn("数据根缺少 prod 身份标记（config_lifecycle init --mark-profile）")
        if not Path(rp.env_file).is_file():
            rep.fail(".env 不存在于 ASSISTANT_ENV_FILE（config_lifecycle init --env 生成占位后手工填写）")
        else:
            mode = Path(rp.env_file).stat().st_mode & 0o077
            if mode:
                rep.warn(".env 权限对组/其他用户可读写：建议 chmod 600")
        if not Path(rp.local_config_dir).is_dir():
            rep.fail("覆盖层配置根不存在（mkdir 后按需放 *.local.yaml）")
        if runtime_lock.is_held(rp.data_root):
            rep.warn("数据根锁被持有：生产服务正在运行（部署/快照前须停服）")
    # 所有身份都验证管理面真实写能力；不只看 mode 位（root/挂载/原子替换语义不同）。
    try:
        from src.common import config_lifecycle as cl
        for label, reason in cl.check_writable_paths(rp):
            rep.fail(f"配置写入检查：{label}：{reason}")
    except ImportError:
        rep.warn("配置写入检查跳过：Python 依赖缺失")
    return rp


def check_config(rep: Report, rp, environ=None) -> None:
    try:
        from src.common import config_lifecycle as cl
    except ImportError:
        rep.fail("配置体检跳过：Python 依赖缺失")
        return
    env = os.environ if environ is None else environ
    try:
        selected = cl.select_runtime_sources(rp, env)  # 运行时实际选择（含 ASSISTANT_*_YAML 与 .env）
    except (OSError, UnicodeDecodeError) as exc:
        rep.fail(f"配置选择失败：{exc.__class__.__name__}")
        return
    rows = cl.status_for_sources(selected)
    for r in rows:
        label = f"{r.family}/{r.layer}"
        if r.state in (cl.INVALID, cl.FUTURE, cl.MISSING):
            rep.fail(f"配置 {label} 状态={r.state} 版本={r.version} {r.detail}".rstrip())
    if cl.check_exit_code(rows) == 2:
        rep.fail("配置存在硬错误：语义体检跳过（未来版本/结构非法须先处理）")
        return
    for family, source, problems in cl.effective_report(
            rp.tracked_config_dir, rp.local_config_dir, rp.env_file, env, selected):
        if not problems:
            rep.ok(f"配置 {family} 生效来源={source} 语义就绪")
        elif family == "models":
            rep.fail(f"配置 models（{source}）：" + "；".join(problems))
        else:
            rep.warn(f"配置 {family}（{source}）：" + "；".join(problems) + "（该功能降级）")


def check_repo(rep: Report, repo: Path, *, production: bool, target: str | None) -> str | None:
    head = git_head(repo)
    if head is None:
        rep.fail("代码目录不是可用的 git 克隆（无 HEAD）")
        return None
    rep.ok(f"代码 HEAD {head[:12]}")
    try:
        dirty = git_tracked_dirty(repo)
    except DeliveryError as exc:
        rep.fail(str(exc))
        return None
    if dirty:
        (rep.fail if production else rep.warn)(
            f"已跟踪文件有本地改动 {len(dirty)} 处（生产克隆必须干净：本机差异只进覆盖层）")
    else:
        rep.ok("已跟踪文件干净")
    n = git_untracked_count(repo)
    if n:
        rep.warn(f"未跟踪且未忽略的文件 {n} 个（生产克隆不应有；不影响已跟踪树）")
    if target is None:
        return None
    try:
        full = resolve_target(repo, target)
    except DeliveryError as exc:
        rep.fail(str(exc))
        return None
    if full == head:
        rep.ok("HEAD 即目标提交")
    elif is_ancestor(repo, head, full):
        rep.ok(f"目标 {full[:12]} 是 HEAD 的后继（前进部署）")
    elif is_ancestor(repo, full, head):
        rep.warn(f"目标 {full[:12]} 是 HEAD 的祖先（回滚代码；数据/配置兼容性自行核对）")
    else:
        rep.warn(f"目标 {full[:12]} 与 HEAD 分叉（确认它确是批准的提交）")
    return full


def check_dev_hooks(rep: Report, repo: Path) -> None:
    dev = repo / "dev"
    scanner = dev / "scripts" / "privacy_scan.py"
    if not scanner.is_file():
        rep.fail("dev/scripts/privacy_scan.py 缺失（开发面嵌套仓库不在场；"
                 "公开克隆无此目录属预期，--dev 体检仅面向开发者工作区）")
        return
    r = subprocess.run([sys.executable, str(scanner), "verify-hooks"], capture_output=True,
                       text=True, cwd=dev, timeout=120)
    if r.returncode == 0:
        rep.ok("开发者隐私门禁 hooks 已激活（dev/ 嵌套仓库）")
    elif r.returncode == 3:
        rep.fail("个人清单待初始化（dev/scripts/setup.sh 后 privacy_scan.py init-personal）")
    else:
        rep.fail("隐私门禁 hooks 未激活（运行 dev/scripts/setup.sh）")


def cmd_doctor(args, *, environ=None, out=print, repo: Path = paths.REPO_ROOT) -> int:
    rep = Report(out)
    check_python(rep)
    if args.frontend:
        check_node(rep, repo / "frontend")
    rp = check_paths(rep, production=args.production, show_paths=args.show_paths, environ=environ)
    if rp is not None and not any(f.startswith("身份") or f.startswith("路径") for f in rep.failures):
        check_config(rep, rp, environ)
    check_repo(rep, repo, production=args.production, target=args.target)
    if args.dev:
        check_dev_hooks(rep, repo)
    out({0: "doctor：全部通过", 1: "doctor：通过（有提醒，见 [warn]）",
         2: "doctor：未通过（见 [FAIL]）"}[rep.code()])
    return rep.code()


# ---------------------------------------------------------------- plan


def _plan_abs_dir(value: str | None, flag: str) -> Path | None:
    """plan 路径参数：必须是绝对路径（相对路径在步骤中 `cd` 之后会指向别处——拒绝而非
    猜测基准）；规范化 . / .. 分量；拒绝 NUL/换行（无法安全出现在单行命令里）。"""
    if value is None:
        return None
    if not value or any(c in value for c in "\x00\n\r"):
        raise DeliveryError(f"{flag} 含非法字符")
    if not os.path.isabs(value):
        raise DeliveryError(f"{flag} 必须是绝对路径（步骤中含 cd，相对路径会解析到别处）")
    return Path(os.path.normpath(value))


def cmd_plan(args, *, environ=None, out=print, repo: Path = paths.REPO_ROOT) -> int:
    """只读：校验后打印逐条可执行步骤（本工具不执行其中任何一步）。"""
    rep = Report(lambda _m: None)
    rp = check_paths(rep, production=True, show_paths=False, environ=environ)
    if rp is not None and not rep.failures:
        check_config(rep, rp, environ)
    full = check_repo(rep, repo, production=True, target=args.target)
    for name in (args.backend_service, args.proxy_service):
        if name and not _UNIT_RE.fullmatch(name):
            rep.fail("服务名含非法字符")
    if rep.failures or full is None:
        for f in rep.failures:
            out(f"拒绝：{f}")
        out("plan 拒绝：先修复上述问题（`delivery.py doctor --production` 查看详情）")
        return 2
    head = git_head(repo)
    try:
        venv_root_path = _plan_abs_dir(args.venv_root, "--venv-root")
        dest_path = _plan_abs_dir(args.snapshot_dest, "--snapshot-dest")
    except DeliveryError as exc:
        out(f"拒绝：{exc}")
        out("plan 拒绝：先修复上述问题")
        return 2
    # 所有插值一律 shlex.quote；未给出的值用**必须先设置**的 shell 变量（`:?` 守卫），
    # 绝不把 <占位符> 拼进可执行命令（< > 会被 shell 当重定向）。
    guards: list[str] = []

    def val(given: str | None, var: str, hint: str) -> str:
        if given:
            return shlex.quote(given)
        guards.append(f': "${{{var}:?{hint}}}"')
        return f'"${var}"'

    backend = val(args.backend_service, "BACKEND_SERVICE", "设为后端 systemd 单元名")
    proxy = val(args.proxy_service, "PROXY_SERVICE", "设为反代 systemd 单元名") if args.frontend else ""
    if venv_root_path is not None:
        venv = shlex.quote(str(venv_root_path / full[:12]))
        current = shlex.quote(str(venv_root_path / "current"))  # 服务单元 ExecStart 指向此链接
    else:
        guards.append(': "${VENV_ROOT:?设为每发布 conda 环境父目录的绝对路径}"')
        venv, current = f'"$VENV_ROOT/{full[:12]}"', '"$VENV_ROOT/current"'
    if dest_path is not None:
        dest = shlex.quote(str(dest_path))
    else:
        guards.append(': "${SNAPSHOT_DEST:?设为快照父目录的绝对路径（代码与数据根之外）}"')
        dest = '"$SNAPSHOT_DEST"'
    services = f"{proxy} {backend}" if args.frontend else backend
    rollback = head != full and is_ancestor(repo, full, head)
    deps_changed = changed_between(repo, head, full, "requirements.txt", "requirements.in")
    fe_changed = changed_between(repo, head, full, "frontend")
    cfg_changed = changed_between(repo, head, full, "configs", "src/common/config_version.py")
    q = '"$REPO"'
    py = f"{current}/bin/python"
    lines = [
        f"# 部署计划：{head[:12]} → {full[:12]}（{'代码回滚' if rollback else '前进'}；本工具不执行任何一步）",
        "# 前提：运维 shell 已载入非密钥运行环境（ASSISTANT_PROFILE=prod 与四个路径变量），",
        "#       REPO 设为生产克隆根的绝对路径；所有命令以服务运行用户执行（sudo 行除外）。",
        ': "${REPO:?设为生产克隆根的绝对路径}"',
        'case "$REPO" in /*) ;; *) echo "REPO 必须是绝对路径" >&2; false ;; esac',
        *guards,
        "",
        "## 1. 停服（运维者职责；snapshot 依赖此步）",
        f"sudo systemctl stop {services}",
        f"systemctl is-active {services}   # 期望全部 inactive",
        "",
        "## 2. 部署前不可变快照 + 校验",
        f"{py} {q}/scripts/delivery.py snapshot --service-stopped --dest {dest}",
        "SNAP_NAME=   # 填上一步输出的快照名（assistant-snapshot-…）",
        ': "${SNAP_NAME:?填上一步输出的快照名}"',
        f'{py} {q}/scripts/delivery.py verify-snapshot {dest}/"$SNAP_NAME"',
        "",
        "## 3. 代码：切到批准的确切提交（干净克隆；detached HEAD，不移动任何分支）",
        f"git -C {q} status --porcelain --untracked-files=no   # 必须为空",
        f"git -C {q} -c advice.detachedHead=false checkout --detach {full}",
        f"git -C {q} rev-parse HEAD   # 必须等于 {full}",
        "",
        "## 4. 依赖（每个发布一个独立 conda 环境，旧环境保留供回滚；需 conda 在 PATH）",
        f"conda create -p {venv} python=3.11 -y" + ("" if deps_changed else "   # 依赖清单未变，也可复用上一发布环境"),
        f"{venv}/bin/pip install -r {q}/requirements.txt",
        f"ln -sfn {venv} {current}   # 切换当前发布环境（旧环境目录保留）",
    ]
    if args.frontend:
        lines += [
            f"(cd {q}/frontend && npm ci && npm run build)"
            + ("" if fe_changed else "   # 前端未变，可跳过"),
        ]
    lines += [
        "",
        "## 5. 配置体检",
        f"(cd {q} && {venv}/bin/python -m src.common.config_lifecycle check)   # 期望退出码 0",
    ]
    if cfg_changed:
        lines.append(f"# 出厂配置/版本口径在区间内有变化（{len(cfg_changed)} 个文件）：务必审阅 config_lifecycle check 输出")
    lines += [
        f"{venv}/bin/python {q}/scripts/delivery.py doctor --production"
        + (" --frontend" if args.frontend else "") + f" --target {full}",
        "",
        "## 6. 启动与健康检查（端口取服务 EnvironmentFile 中的 ASSISTANT_WEB_PORT / ASSISTANT_PROXY_PORT）",
        f"sudo systemctl start {backend}",
        f"journalctl -u {backend} -n 50 --no-pager   # 无 Traceback / 拒绝启动信息",
        "curl -fsS -o /dev/null -w '%{http_code}\\n' http://127.0.0.1:${ASSISTANT_WEB_PORT}/memory/status   # 期望 200",
    ]
    if args.frontend:
        lines += [
            f"sudo systemctl start {proxy}",
            "curl -fsS -o /dev/null -w '%{http_code}\\n' http://127.0.0.1:${ASSISTANT_PROXY_PORT}/   # 期望 200（SPA）",
            "curl -fsS -o /dev/null -w '%{http_code}\\n' http://127.0.0.1:${ASSISTANT_PROXY_PORT}/sessions   # 期望 200（经反代到后端）",
        ]
    lines += [
        "# 冒烟：界面中打开既有会话（历史仍在 = 数据保留），再发一条消息并收到回复。",
        "",
        "## 回滚（需要时；破坏性步骤须运维者明确批准）",
        f"#  代码：git -C {q} -c advice.detachedHead=false checkout --detach {head}；"
        f"ln -sfn \"$PREV_VENV\" {current}   （PREV_VENV = 上一发布环境（conda）的绝对路径）",
        "#  数据：若新版本已写入旧代码不兼容的数据，按第 2 步快照手工恢复（先 verify-snapshot）",
    ]
    for line in lines:
        out(line)
    if rollback:
        out("# 注意：目标是 HEAD 的祖先（代码回滚）——确认数据/配置对旧代码兼容，必要时先恢复快照")
    return 0


# ---------------------------------------------------------------- snapshot


def _real(p) -> Path:
    return Path(os.path.realpath(os.path.expanduser(str(p))))


def _within(child: Path, root: Path) -> bool:
    try:
        child.relative_to(root)
        return True
    except ValueError:
        return False


def _canonical_dest(dest: str) -> Path:
    raw = Path(os.path.abspath(os.path.expanduser(dest)))
    real = _real(raw)
    if raw != real:
        raise DeliveryError("--dest 含符号链接分量：请直接给出规范（realpath）路径")
    if not real.is_dir():
        raise DeliveryError("--dest 必须是已存在的目录（本工具不创建快照父目录）")
    return real


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW | _CLOEXEC
# O_NONBLOCK：万一打开到 FIFO 也不阻塞（随后 fstat 判型拒绝）
_FILE_FLAGS = os.O_RDONLY | _NOFOLLOW | _CLOEXEC | getattr(os, "O_NONBLOCK", 0)


def _open_dir_nofollow(path: Path) -> int:
    """从 / 逐分量 openat(O_NOFOLLOW|O_DIRECTORY) 打开绝对目录 → 目录 fd。
    任一祖先分量在枚举后被换成符号链接/非目录 → OSError（ELOOP/ENOTDIR），不跟随。"""
    path = Path(path)
    if not path.is_absolute():
        raise DeliveryError("内部错误：目录路径必须是绝对路径")
    fd = os.open("/", _DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            nfd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nfd
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_rel_dir(root_fd: int, parts: tuple[str, ...]) -> int:
    """root_fd 下逐分量 nofollow 打开子目录（不消费 root_fd）。"""
    fd = os.dup(root_fd)
    try:
        for part in parts:
            nfd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nfd
    except BaseException:
        os.close(fd)
        raise
    return fd


def _list_dir(dfd: int, rel: str) -> list[str]:
    """目录 fd → 排序后的条目名；不可读即拒绝（不允许「部分枚举却显示完整」）。"""
    try:
        with os.scandir(dfd) as it:
            return sorted(e.name for e in it)
    except OSError as exc:
        raise DeliveryError(f"源目录不可读：{rel or '.'}（{exc.__class__.__name__}）——拒绝（快照会不完整）") from None


def _ident(st: os.stat_result) -> tuple[int, int, int]:
    """文件身份：(dev, ino, ctime_ns)——inode 号可被删除后立即复用，ctime 区分替换。"""
    return (st.st_dev, st.st_ino, st.st_ctime_ns)


def _walk_files(root: Path, *, skip=(), skip_dirs=()) -> list[tuple[str, tuple[int, int, int]]]:
    """源树 → [(相对路径, (st_dev, st_ino))]。经目录 fd 逐层 nofollow 枚举：
    符号链接/特殊文件 → 拒绝；任何子树不可读（含 scandir/打开失败）→ 拒绝。
    ``skip_dirs`` 是按相对路径整棵跳过的目录（如派生缓存 data/thumbnails）。"""
    out: list[tuple[str, tuple[int, int, int]]] = []

    def scan(dfd: int, prefix: str) -> None:
        for name in _list_dir(dfd, prefix.rstrip("/")):
            rel = prefix + name
            try:
                st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            except OSError as exc:
                raise DeliveryError(f"源条目不可读：{rel}（{exc.__class__.__name__}）——拒绝") from None
            if stat.S_ISLNK(st.st_mode):
                raise DeliveryError(f"源内含符号链接：{rel}——拒绝（避免越界拷贝）")
            if stat.S_ISDIR(st.st_mode):
                if rel in skip_dirs:
                    continue
                try:
                    sub = os.open(name, _DIR_FLAGS, dir_fd=dfd)
                except OSError as exc:
                    raise DeliveryError(f"源目录不可读：{rel}（{exc.__class__.__name__}）——拒绝（快照会不完整）") from None
                try:
                    scan(sub, rel + "/")
                finally:
                    os.close(sub)
            elif stat.S_ISREG(st.st_mode):
                if rel not in skip:
                    out.append((rel, _ident(st)))
            else:
                raise DeliveryError(f"源内含特殊文件：{rel}——拒绝")

    try:
        root_fd = _open_dir_nofollow(root)
    except OSError as exc:
        raise DeliveryError(f"快照源根不可打开（{exc.__class__.__name__}）——拒绝") from None
    try:
        scan(root_fd, "")
    finally:
        os.close(root_fd)
    return out


def _sources(rp, args) -> list[tuple[str, Path, bool]]:
    """→ [(组件名, 源根真实路径, 是否目录)]；必需项缺席 → 拒绝（生产身份）。"""
    prod = rp.profile == "prod"
    items: list[tuple[str, Path, bool]] = []

    def add(name: str, path: Path, is_dir: bool, required: bool) -> None:
        real = _real(path)
        exists = real.is_dir() if is_dir else real.is_file()
        if not exists:
            if required:
                raise DeliveryError(f"必需快照源 {name} 缺席或类型不符——拒绝")
            return
        items.append((name, real, is_dir))

    add("data", rp.data_root, True, True)
    add("local-config", rp.local_config_dir, True, prod)
    add("env", rp.env_file, False, prod)
    if args.include_logs:
        add("logs", rp.log_dir, True, False)
    for spec in args.extra or []:
        name, sep, value = spec.partition("=")
        if not sep or not _NAME_RE.fullmatch(name) or not value:
            raise DeliveryError("--extra 形如 NAME=PATH（NAME 为小写字母/数字/-/_）")
        p = _real(value)
        add(f"extras/{name}", p, p.is_dir(), True)
    names = [i[0] for i in items]
    if len(set(names)) != len(names):
        raise DeliveryError("快照组件名重复")
    for i, (a, pa, _da) in enumerate(items):
        for b, pb, _db in items[i + 1:]:
            if _within(pa, pb) or _within(pb, pa):
                raise DeliveryError(f"快照源 {a} 与 {b} 相互嵌套——拒绝（会重复拷贝）")
    return items


ENV_SNAPSHOT_NAME = ".env"  # env 组件在快照内的固定文件名（与源 basename 无关）


def _component_files(name: str, root: Path, is_dir: bool, rp) -> list[tuple[str, tuple]]:
    """→ [(快照内相对路径, 期望身份 (dev, ino, ctime_ns, size, sha256))]。

    枚举即经安全 fd 流式计算内容摘要：inode 号可被立即复用、ctime 只有内核时钟
    粒度（同一 tick 内删除重建可得完全相同的 (dev, ino, ctime)），故替换判定最终以
    内容为准，不只信元数据。"""
    if not is_dir:
        st = os.lstat(root)
        if not stat.S_ISREG(st.st_mode):
            raise DeliveryError(f"快照源 {name} 不是普通文件——拒绝")
        files = [(root.name, _ident(st))]
    else:
        skip = {runtime_lock.LOCK_NAME} if name == "data" else set()
        skip_dirs = {"thumbnails"} if name == "data" else set()
        if name == "local-config":
            skip.add(".secrets.local.yaml.lock")
        files = _walk_files(root, skip=skip, skip_dirs=skip_dirs)
        if name == "local-config" and _within(root, _real(paths.TRACKED_CONFIG_DIR)):
            # dev 缺省：覆盖层根 = 代码目录 configs——只取本机层，不拷 tracked 默认
            files = [(r, i) for r, i in files
                     if r.endswith(".local.yaml") and "/" not in r]
    out = []
    for rel, ident in files:
        fd = _open_source_file(root, is_dir, rel, ident)  # 逐个打开即关：fd 占用有界
        try:
            digest, size = _hash_fd(fd)
        finally:
            os.close(fd)
        out.append((ENV_SNAPSHOT_NAME if name == "env" else rel, ident + (size, digest)))
    return out


def _hash_fd(fd: int) -> tuple[str, int]:
    """从 fd 当前位置流式读到 EOF → (sha256, 字节数)；不整体缓冲。"""
    h = hashlib.sha256()
    size = 0
    while True:
        chunk = os.read(fd, 1 << 20)
        if not chunk:
            return h.hexdigest(), size
        h.update(chunk)
        size += len(chunk)


def _open_source_file(root: Path, is_dir: bool, rel: str, ident: tuple) -> int:
    """按枚举结果安全打开源文件 → fd：祖先目录经 dirfd nofollow 逐层打开，末级
    O_NOFOLLOW|O_NONBLOCK，fstat 必须是普通文件且 (dev, ino, ctime) 与枚举时一致——
    枚举后被替换成符号链接/其他文件/FIFO 一律拒绝（不读取替换目标）。
    ident 带 (size, sha256) 时（拷贝阶段）再在同一 fd 上流式核对内容，一致才把
    读位置倒回开头交给拷贝：元数据碰巧全同的替换文件在写入快照前即被拒绝。"""
    if is_dir:
        parts = tuple(rel.split("/"))
        base_fd = _open_dir_nofollow(root)
    else:
        parts = (root.name,)
        base_fd = _open_dir_nofollow(root.parent)
    try:
        dfd = _open_rel_dir(base_fd, parts[:-1])
    finally:
        os.close(base_fd)
    try:
        fd = os.open(parts[-1], _FILE_FLAGS, dir_fd=dfd)
    finally:
        os.close(dfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or _ident(st) != tuple(ident[:3]):
            raise DeliveryError(f"枚举后源文件被替换：{rel}——拒绝（确认服务已停、源目录无他人写入）")
        if len(ident) > 3:
            if st.st_size != ident[3] or _hash_fd(fd) != (ident[4], ident[3]):
                raise DeliveryError(f"枚举后源文件被替换（内容与枚举时不一致）：{rel}——拒绝（确认服务已停）")
            os.lseek(fd, 0, os.SEEK_SET)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _copy_file(src_fd: int, dst: Path, expected: tuple[str, int] | None = None) -> tuple[str, int]:
    """同一 fd 上 fstat 前后比对 + 读取（不按路径重开源文件）。src_fd 由调用方关闭。
    expected=(sha256, size)：拷贝结果须与枚举时内容一致。任何不一致 → 经本次 O_EXCL
    创建的写 fd 截断目标（不按路径操作），不在 partial 里留下变化后的源内容。"""
    h = hashlib.sha256()
    size = 0
    before = os.fstat(src_fd)
    fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as fout:
        while True:
            chunk = os.read(src_fd, 1 << 20)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
            fout.write(chunk)
        fout.flush()
        after = os.fstat(src_fd)
        problem = None
        if ((before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino)
                or size != after.st_size):
            problem = f"拷贝期间源文件变化（仍有写者？）：{dst.name}——拒绝，确认服务已停"
        elif expected is not None and (h.hexdigest(), size) != tuple(expected):
            problem = f"拷贝结果与枚举时内容不一致（仍有写者？）：{dst.name}——拒绝，确认服务已停"
        if problem:
            os.ftruncate(fout.fileno(), 0)
            os.fsync(fout.fileno())
            raise DeliveryError(problem)
        os.fsync(fout.fileno())
    return h.hexdigest(), size


def _fsync_dir(d: Path) -> None:
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _manifest_bytes(manifest: dict) -> bytes:
    return (json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8")


def take_snapshot(args, *, environ=None, out=print) -> int:
    if not args.service_stopped:
        out("拒绝：需要显式 --service-stopped（声明已经停止所有写数据根的服务与手动进程；"
            "停服是运维者职责，本工具只在生产身份下以数据根锁做纵深校验）")
        return 2
    try:
        rp = paths.resolve(environ)
        problems = paths.validate(rp)
        if problems:
            raise DeliveryError("身份校验失败：" + "；".join(problems))
        dest_parent = _canonical_dest(args.dest)
        if args.label and not _LABEL_RE.fullmatch(args.label):
            raise DeliveryError("--label 只允许字母/数字/._-（≤40）")
        sources = _sources(rp, args)
        forbidden = [_real(paths.REPO_ROOT)] + [s[1] for s in sources]
        for root in forbidden:
            if _within(dest_parent, root):
                raise DeliveryError("快照目标位于代码仓库或某个快照源之内——拒绝（递归/自我包含）")
        plan = [(name, root, is_dir, _component_files(name, root, is_dir, rp))
                for name, root, is_dir in sources]
    except (DeliveryError, paths.RuntimePathError, OSError) as exc:
        out(f"拒绝：{exc if not isinstance(exc, OSError) else exc.__class__.__name__}")
        return 2
    head = git_head(paths.REPO_ROOT)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    final_name = (f"{SNAPSHOT_PREFIX}{stamp}-{(head or 'nogit')[:12]}"
                  f"{'-' + args.label if args.label else ''}-{secrets.token_hex(3)}")
    total = sum(len(f) for _n, _r, _d, f in plan)
    dest_label = str(dest_parent) if args.show_paths else "<dest>"
    for name, _root, _is_dir, files in plan:
        out(f"组件 {name}：{len(files)} 个文件")
    if args.dry_run:
        held = rp.profile == "prod" and runtime_lock.is_held(rp.data_root)
        out(f"[dry-run] 将创建 {dest_label}/{final_name}（{total} 个文件；零写入）")
        if held:
            out("[dry-run] 注意：数据根锁当前被持有——实跑会拒绝（服务仍在运行）")
            return 2
        return 0
    lock_fd = None
    tmp: Path | None = None
    final_reserved: Path | None = None
    try:
        if rp.profile == "prod":
            lock_fd = runtime_lock.acquire(rp.data_root)
        else:
            out(f"提示：{rp.profile} 身份无写者锁——一致性仅依赖 --service-stopped 声明")
        candidate = dest_parent / f".{final_name}.partial"
        os.mkdir(candidate, 0o700)  # 已存在 → FileExistsError，且绝不清理非本次创建的目录
        tmp = candidate
        entries = []
        for name, root, is_dir, files in plan:
            base = tmp / name
            base.mkdir(parents=True, mode=0o700)
            for rel, ident in files:
                dst = base / rel
                dst.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                src_fd = _open_source_file(root, is_dir, rel, ident)  # 内容核对后倒回开头
                try:
                    digest, size = _copy_file(src_fd, dst, (ident[4], ident[3]))
                finally:
                    os.close(src_fd)
                entries.append({"path": f"{name}/{rel}", "size": size, "sha256": digest})
        for d, _dirs, _files in os.walk(tmp):
            os.chmod(d, 0o700)
        manifest = {
            "format": MANIFEST_FORMAT,
            "created_utc": stamp,
            "profile": rp.profile,
            "code_commit": head,
            "code_tracked_dirty": bool(head) and bool(git_tracked_dirty(paths.REPO_ROOT)),
            "components": {name: {"files": len(files), "source": rp.as_report().get(
                {"data": "data_root", "local-config": "local_config_dir", "env": "env_file",
                 "logs": "log_dir"}.get(name, ""), "<explicit --extra>")}
                for name, _r, _d, files in plan},
            "files": sorted(entries, key=lambda e: e["path"]),
        }
        data = _manifest_bytes(manifest)
        for fname, payload in ((MANIFEST, data),
                               (MANIFEST_SUM, (hashlib.sha256(data).hexdigest() + "  " + MANIFEST + "\n").encode())):
            fd = os.open(tmp / fname, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        _fsync_dir(tmp)
        final = dest_parent / final_name
        # 独占预占最终名（mkdir 原子；已存在 → FileExistsError），再把 partial rename 到
        # 本次预占的空目录上：同名目标被他人抢先创建/换成非空目录时 rename 失败而非覆盖。
        try:
            os.mkdir(final, 0o700)
        except FileExistsError:
            raise DeliveryError("快照目标名已存在——拒绝覆盖") from None
        final_reserved = final
        os.rename(tmp, final)
        tmp = final_reserved = None
        _fsync_dir(dest_parent)
    except (DeliveryError, runtime_lock.RuntimeLockError, OSError) as exc:
        # 失败时从不按路径删除任何目录（partial 与预占的最终名目录）：核对身份与删除
        # 之间目录可被替换（TOCTOU），按名删除可能删到他人目录。原样保留（0700），
        # 如实报告残留位置，由运维者人工核对属主与内容后清理。
        detail = str(exc) if not isinstance(exc, OSError) or isinstance(exc, runtime_lock.RuntimeLockError) \
            else exc.__class__.__name__
        left = [f"{dest_label}/{p.name}" for p in (tmp, final_reserved) if p is not None]
        residual = ("未留下部分产物" if not left else
                    f"可能残留目录 {'、'.join(left)}（未自动删除——请人工核对属主与内容后再删）")
        out(f"快照失败（{residual}）：{detail}")
        return 2
    finally:
        if lock_fd is not None:
            runtime_lock.release(lock_fd)
    out(f"快照完成：{dest_label}/{final_name}（{total} 个文件，manifest 含 sha256；目录 0700/文件 0600）")
    out(f"下一步：delivery.py verify-snapshot {dest_label}/{final_name}")
    return 0


# ---------------------------------------------------------------- verify-snapshot


MAX_MANIFEST_BYTES = 64 << 20  # manifest.json 上限（百万级文件条目仍远低于此）
MAX_SUM_BYTES = 4096
_SUM_RE = re.compile(r"^([0-9a-f]{64})  " + re.escape(MANIFEST) + r"\n?$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class _Reject(Exception):
    """verify-snapshot 内部拒绝（消息已脱敏，不含路径/内容）。"""


def _read_bounded(dfd: int, name: str, limit: int) -> bytes:
    """目录 fd 下 nofollow + 非阻塞打开 → 必须普通文件、大小 ≤ limit → 有界读取。"""
    try:
        fd = os.open(name, _FILE_FLAGS, dir_fd=dfd)
    except OSError as exc:
        raise _Reject(f"{name} 缺失或不可安全打开（{exc.__class__.__name__}）") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _Reject(f"{name} 不是普通文件")
        if st.st_size > limit:
            raise _Reject(f"{name} 超过大小上限")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, min(1 << 20, limit + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > limit:
                raise _Reject(f"{name} 超过大小上限")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _valid_rel(rel: object) -> bool:
    if not isinstance(rel, str) or not rel or "\x00" in rel or "\\" in rel or rel.startswith("/"):
        return False
    parts = rel.split("/")
    return all(part not in ("", ".", "..") for part in parts) and rel not in (MANIFEST, MANIFEST_SUM)


def _validate_manifest(manifest: object) -> list[dict]:
    """schema 校验（类型/取值），返回 files 条目；任何不符 → _Reject。"""
    if not isinstance(manifest, dict):
        raise _Reject("manifest 顶层不是对象")
    if manifest.get("format") != MANIFEST_FORMAT or isinstance(manifest.get("format"), bool):
        raise _Reject("manifest 格式版本不受支持")
    for key in ("profile", "code_commit", "created_utc"):
        if manifest.get(key) is not None and not isinstance(manifest.get(key), str):
            raise _Reject(f"manifest.{key} 类型非法")
    if not isinstance(manifest.get("components", {}), dict):
        raise _Reject("manifest.components 类型非法")
    files = manifest.get("files")
    if not isinstance(files, list):
        raise _Reject("manifest.files 必须是数组")
    seen: set[str] = set()
    for e in files:
        if not isinstance(e, dict) or not _valid_rel(e.get("path")):
            raise _Reject("manifest 含非法路径条目")
        size, digest = e.get("size"), e.get("sha256")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise _Reject("manifest 含非法大小条目")
        if not isinstance(digest, str) or not _HEX64_RE.fullmatch(digest):
            raise _Reject("manifest 含非法 sha256 条目")
        if e["path"] in seen:
            raise _Reject("manifest 含重复路径条目")
        seen.add(e["path"])
    return files


def _scan_snapshot(root_fd: int, problems: list[str]) -> tuple[dict[str, int], set[str]]:
    """快照树（dirfd nofollow）→ ({普通文件相对路径: 0}, 目录集合)；符号链接/特殊
    条目/不可读目录/权限过宽 → problems。"""
    files: dict[str, int] = {}
    dirs: set[str] = set()

    def scan(dfd: int, prefix: str) -> None:
        st = os.fstat(dfd)
        if st.st_mode & 0o077:
            problems.append(f"目录权限过宽：{prefix.rstrip('/') or '.'}")
        try:
            with os.scandir(dfd) as it:
                names = sorted(e.name for e in it)
        except OSError as exc:
            problems.append(f"目录不可读：{prefix.rstrip('/') or '.'}（{exc.__class__.__name__}）")
            return
        for name in names:
            rel = prefix + name
            est = os.stat(name, dir_fd=dfd, follow_symlinks=False)
            if stat.S_ISLNK(est.st_mode):
                problems.append(f"快照内含符号链接：{rel}")
            elif stat.S_ISDIR(est.st_mode):
                dirs.add(rel)
                sub = os.open(name, _DIR_FLAGS, dir_fd=dfd)
                try:
                    scan(sub, rel + "/")
                finally:
                    os.close(sub)
            elif stat.S_ISREG(est.st_mode):
                files[rel] = est.st_mode
            else:
                problems.append(f"快照内含特殊文件（FIFO/套接字/设备）：{rel}")

    scan(root_fd, "")
    return files, dirs


def _hash_entry(root_fd: int, rel: str) -> tuple[str, int, int]:
    parts = tuple(rel.split("/"))
    dfd = _open_rel_dir(root_fd, parts[:-1])
    try:
        fd = os.open(parts[-1], _FILE_FLAGS, dir_fd=dfd)
    finally:
        os.close(dfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _Reject(f"非普通文件：{rel}")
        h = hashlib.sha256()
        size = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            h.update(chunk)
            size += len(chunk)
        return h.hexdigest(), size, st.st_mode
    finally:
        os.close(fd)


def verify_snapshot(path: str, *, out=print, show_paths: bool = False) -> int:
    """完整性校验（不是真实性证明：能写快照目录的人可同时改写 manifest 与校验和）。
    任何内部错误一律以脱敏消息返回 2，不抛栈。"""
    problems: list[str] = []
    raw = Path(os.path.abspath(os.path.expanduser(path)))
    snap = _real(raw)
    label = str(snap) if show_paths else f"<snapshot>/{snap.name}"
    try:
        if raw != snap:
            raise _Reject("快照路径须为规范路径（无符号链接分量）且是目录")
        try:
            root_fd = _open_dir_nofollow(snap)
        except OSError:
            raise _Reject("快照路径须为规范路径（无符号链接分量）且是目录") from None
        try:
            data = _read_bounded(root_fd, MANIFEST, MAX_MANIFEST_BYTES)
            sum_text = _read_bounded(root_fd, MANIFEST_SUM, MAX_SUM_BYTES).decode("ascii", "strict")
            m = _SUM_RE.fullmatch(sum_text)
            if m is None:
                raise _Reject(f"{MANIFEST_SUM} 格式非法")
            if hashlib.sha256(data).hexdigest() != m.group(1):
                raise _Reject("manifest 校验和不符（manifest 被改动或损坏）")
            try:
                manifest = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                raise _Reject(f"{MANIFEST} 不是合法 JSON") from None
            entries = _validate_manifest(manifest)
            actual, _dirs = _scan_snapshot(root_fd, problems)
            listed: set[str] = set()
            for e in entries:
                rel = e["path"]
                listed.add(rel)
                if rel not in actual:
                    problems.append(f"缺文件或非普通文件：{rel}")
                    continue
                digest, size, mode = _hash_entry(root_fd, rel)
                if size != e["size"] or digest != e["sha256"]:
                    problems.append(f"内容不符：{rel}")
                if mode & 0o077:
                    problems.append(f"权限过宽（组/其他可访问）：{rel}")
            for rel in sorted(set(actual) - listed - {MANIFEST, MANIFEST_SUM}):
                problems.append(f"manifest 外的多余文件：{rel}")
        finally:
            os.close(root_fd)
    except _Reject as exc:
        out(f"[FAIL] {exc}")
        out(f"verify-snapshot：{label} 拒绝（未通过）")
        return 2
    except (OSError, UnicodeDecodeError, DeliveryError) as exc:
        out(f"[FAIL] 校验过程出错（{exc.__class__.__name__}）")
        out(f"verify-snapshot：{label} 拒绝（未通过）")
        return 2
    for p in problems:
        out(f"[FAIL] {p}")
    if problems:
        out(f"verify-snapshot：{label} 未通过（{len(problems)} 项）")
        return 2
    out(f"verify-snapshot：{label} 通过（{len(listed)} 个文件，代码提交 "
        f"{str(manifest.get('code_commit') or '未知')[:12]}，身份 {manifest.get('profile')}；"
        "校验和只证明完整性，不证明来源真实性）")
    return 0


# ---------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="delivery.py", description="运维交付：doctor / plan / snapshot / verify-snapshot（不自动部署）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("doctor", help="环境/配置/代码体检（只读）")
    d.add_argument("--production", action="store_true", help="按生产口径（prod 身份、克隆必须干净）")
    d.add_argument("--frontend", action="store_true", help="同时检查 Node/npm 与前端构建")
    d.add_argument("--target", help="批准的提交号（校验本地存在与前进/回滚关系）")
    d.add_argument("--dev", action="store_true", help="开发克隆：校验隐私门禁 hooks")
    d.add_argument("--show-paths", action="store_true", help="输出真实路径（仅本机诊断）")
    p = sub.add_parser("plan", help="打印经校验的部署步骤（只读，不执行）")
    p.add_argument("--target", required=True, help="批准的提交号")
    p.add_argument("--frontend", action="store_true", help="包含前端构建与反代服务")
    p.add_argument("--backend-service", help="后端 systemd 单元名（缺省打印占位）")
    p.add_argument("--proxy-service", help="反代 systemd 单元名（缺省打印占位）")
    p.add_argument("--venv-root", help="每发布独立 conda 环境的父目录（缺省打印占位）")
    p.add_argument("--snapshot-dest", help="快照父目录（缺省打印占位）")
    s = sub.add_parser("snapshot", help="部署前不可变快照（须先停服）")
    s.add_argument("--dest", required=True, help="快照父目录（已存在；代码与数据根之外）")
    s.add_argument("--service-stopped", action="store_true", help="声明：所有写数据根的服务/进程已停止")
    s.add_argument("--include-logs", action="store_true", help="同时快照日志根（缺省不含）")
    s.add_argument("--extra", action="append", metavar="NAME=PATH", help="额外文件/目录（如私有 brand、服务单元）")
    s.add_argument("--label", help="快照名附加标签")
    s.add_argument("--dry-run", action="store_true", help="只报告，零写入")
    s.add_argument("--show-paths", action="store_true", help="输出真实路径（仅本机诊断）")
    v = sub.add_parser("verify-snapshot", help="校验快照 manifest/校验和/路径安全")
    v.add_argument("snapshot")
    v.add_argument("--show-paths", action="store_true")
    return parser


def main(argv: list[str] | None = None, *, environ=None, out=print, repo: Path = paths.REPO_ROOT) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "doctor":
        return cmd_doctor(args, environ=environ, out=out, repo=repo)
    if args.cmd == "plan":
        return cmd_plan(args, environ=environ, out=out, repo=repo)
    if args.cmd == "snapshot":
        return take_snapshot(args, environ=environ, out=out)
    return verify_snapshot(args.snapshot, out=out, show_paths=args.show_paths)


if __name__ == "__main__":
    sys.exit(main())
