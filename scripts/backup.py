"""scripts/backup.py ——每日文件备份 / 联合备份。

    python scripts/backup.py [--root DATA_ROOT] [--config BACKUP_YAML]
    python scripts/backup.py --joint --root DATA_ROOT --out BACKUP_DIR [--configs DIR]
    # 或 python -m scripts.backup（cwd=仓库根）；--root 缺省读 ASSISTANT_DATA_DIR，
    # 再缺省 = 仓库根下的 data/

每日备份只镜像数据根下的文件，不含 PostgreSQL（事件、知识、向量都在数据库里，
用 --joint 或 scripts/scheduled_joint_backup.py 备份）。
备份集（源清单 + 增量，rsync -a --delete 精确镜像到目标）：
    assets/         本地资产目录
    soul/           灵魂（人格本体）
    soul_versions/  灵魂历史正文（按版本号存一份）
    configs/        非 secret 配置（models.yaml 等；.env 不备）
    state/          提炼位点（增量）——位点随备份一起恢复，恢复后无需重新提炼
    diary/          日记正文（AI 可读来源）
    diary_versions/ 日记证据快照（原文库续读依据）
    notes/          AI 文档区（AI 的笔记，用户只读）
    notes_trash/    AI 笔记回收站（删除记录与覆盖前快照，保留 30 天）

`--joint`（恢复用，不是每日镜像）：额外导出 PostgreSQL 逻辑 CSV、完整本地资产目录、
`avatars/`、`server_identity.json` 与非密钥配置，写入独立 `--out`
目录并附 `manifest.json`/`checksums.json`；恢复与对账见 `scripts/restore.py` 与
`deploy/backup-restore.md`。

不进备份：logs/、数据根下不在源清单里的内容（形象 avatars/、品牌 brand/、
记账库 accounting.db 只进 --joint 联合备份；AI 笔记临时区 notes_tmp/）、.env 与
一切密钥文件（configs/.env 也不备——排除面按文件名，密钥永不落备份集）。

目标（YAML 配置文件 backup: 段）：
    backup:
      local_dir: /path/to/backup      # 本地镜像根（各源直接置于其下）
      remote_dir: user@host:/path     # 可选，rsync over ssh 异地备份
配置通道：--config 显式 > 环境变量 ASSISTANT_BACKUP_YAML
> 本机覆盖 configs/backup.local.yaml（gitignored——真实备份路径等本机差异
走此层；存在才用）> 包锚定默认 configs/backup.yaml（tracked 出厂默认，
local_dir: backups）。CLI 不提供目标参数——目标仅由配置通道给定。
相对 local_dir 一律相对仓库根解析（与 CWD 无关）。

--delete 语义：目录源精确镜像（源删除/目标遗留物同步清除）；源侧整个目录
缺席时跳过不删目标（备份工具保守面：源文件整体消失更可能是事故而非意图，
不清空旧备份——与「rsync 失败保留上一次完整态」同向）。

日志：logs/backup.jsonl（数据根下）——每行 {ts, status, bytes, files,
duration_s, dest, remote[, error]}；失败（目标盘满等）→ 告警行 + 非零退出，
旧备份逐字节保留不删。传输本体：rsync 在 PATH 时走真 rsync（-a --delete +
排除面），缺席时回退纯 Python 等价镜像（行为语义同构，不锁定传输工具）。

红线：本脚本只读取备份源，只写备份目标与自身日志，不改动数据根里的业务数据。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1] # 仓库根
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))  # 脚本自举：src.* / scripts.* 可导入

DEFAULT_DATA_ROOT = REPO_ROOT / "data"  # 与 main._DATA_ROOT 同源推导
DEFAULT_CONFIG_PATH = REPO_ROOT / "configs" / "backup.yaml"
# 本机覆盖层（gitignored）：真实备份路径等本机差异走此文件，tracked 默认
# backup.yaml 保持出厂通用——git pull 与本机配置永不冲突（开源脱敏口径）
LOCAL_CONFIG_PATH = REPO_ROOT / "configs" / "backup.local.yaml"
CONFIG_ENV_VARS = ("ASSISTANT_BACKUP_YAML",)

# 备份集源清单：数据根下的目录源；数据根下没有 configs/ 时回退仓库 configs/。
# notes = AI 文档区（AI 的笔记，用户只读）；notes_trash = 笔记回收站（删除记录与
# 覆盖前快照，与联合备份同口径）；notes_tmp 临时区不备份。
# knowledge_trash = 知识资料/图库照片/自建库「最近删除」的原件目录：删除时原件已
# 从 assets 挪出，若不备份它，恢复后数据库里还有待恢复记录但原件缺失（与联合备份
# 的 _DATA_DIRS 同口径）。
DIR_SOURCES = (
    "assets", "soul", "soul_versions", "state", "diary", "diary_versions",
    "notes", "notes_trash", "knowledge_trash",
)
FALLBACK_DIR_SOURCES = {"configs": REPO_ROOT / "configs"}

# 排除面：密钥文件（.env 及 .env.* 前缀、secrets.local.yaml 及其锁/临时文件）。
# 源清单本不含它们，排除是纵深防御。
EXCLUDE_BASENAMES_EXACT = (
    ".env", "secrets.local.yaml", ".secrets.local.yaml.lock",
)
EXCLUDE_BASENAME_PREFIXES = (".env.", ".secrets.local.yaml.")
EXCLUDE_RSYNC_PATTERNS = (
    "--exclude=.env", "--exclude=.env.*",
    "--exclude=secrets.local.yaml", "--exclude=.secrets.local.yaml.lock",
    "--exclude=.secrets.local.yaml.*.tmp",
)


@dataclass(frozen=True)
class SourcePlan:
    """一个备份源的计划条目（name=目标内名字，src=源目录，fallback=是否为回退源）。"""

    name: str
    src: Path
    fallback: bool = False


def is_excluded(rel_parts: tuple[str, ...]) -> bool:
    """相对路径部件 → 是否排除（密钥文件不进备份集）。"""
    for part in rel_parts:
        if part in EXCLUDE_BASENAMES_EXACT:
            return True
        if any(part.startswith(prefix) for prefix in EXCLUDE_BASENAME_PREFIXES):
            return True
    return False


def plan_sources(root: Path) -> list[SourcePlan]:
    """数据根 → 备份源计划（数据根下不存在的源直接跳过；没有 configs/ 时回退仓库
    configs/——部署时 configs/ 通常不在数据根下；数据根下有 configs/ 则直接取它）。"""
    root = Path(root)
    plans: list[SourcePlan] = []
    for name in DIR_SOURCES:
        src = root / name
        if src.is_dir():
            plans.append(SourcePlan(name, src))
    for name, fallback in FALLBACK_DIR_SOURCES.items():
        src = root / name
        if src.is_dir():
            plans.append(SourcePlan(name, src))
        elif fallback.is_dir():
            plans.append(SourcePlan(name, fallback, fallback=True))
    return plans


def load_backup_config(path: str | Path | None) -> dict:
    """备份配置装载（YAML，backup: 段）→ {"local_dir", "remote_dir"}。

    通道：显式参数 > 环境变量（ASSISTANT_BACKUP_YAML）> 本机覆盖
    backup.local.yaml（存在才用；目录随 ASSISTANT_LOCAL_CONFIG_DIR）> 包锚定默认 backup.yaml。
    继承：自动发现的 backup.local.yaml 以 tracked backup: 段为底逐键覆盖；
    --config / 环境变量显式指定的文件 = 完整文件契约（不继承）。local_dir 缺失 =
    配置错误（冻结键，报错不猜）。相对 local_dir 相对仓库根解析。
    """
    import yaml

    resolved: Path | None = None
    inherit_from: Path | None = None  # 自动发现的覆盖层 → 逐键继承 tracked backup: 段
    if path is not None:
        resolved = Path(path)
    else:
        # 单点选择口径（src/common/config_sources——体检同源）：环境变量指名 >
        # 覆盖层（ASSISTANT_LOCAL_CONFIG_DIR 显式 → 其下；否则包锚定）> 包锚定默认
        from src.common import config_sources as _config_sources

        src = _config_sources.backup(default_path=DEFAULT_CONFIG_PATH,
                                     local_fallback_dir=LOCAL_CONFIG_PATH.parent)
        if src.explicit is not None:
            resolved = src.explicit
        elif src.local.is_file():
            resolved = src.local
            inherit_from = DEFAULT_CONFIG_PATH
        elif DEFAULT_CONFIG_PATH.is_file():
            resolved = DEFAULT_CONFIG_PATH
    if resolved is None or not resolved.is_file():
        raise RuntimeError(
            f"备份配置不可用：{resolved or '(未提供)'}（--config 指定，或设 "
            f"{'/'.join(CONFIG_ENV_VARS)}，或提供 {DEFAULT_CONFIG_PATH}）"
        )
    try:
        raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise RuntimeError(f"备份配置解析失败: {resolved}：{exc}") from None
    from src.common import config_version as _config_version

    _config_version.ensure_supported(raw, resolved)  # 未来版本拒绝（ConfigVersionError ⊂ RuntimeError）
    section = raw.get("backup") if isinstance(raw, dict) else None
    if inherit_from is not None and inherit_from.is_file():
        # 覆盖层继承：tracked backup: 段为底，覆盖层同段逐键覆盖（部分覆盖层只写
        # remote_dir 也能拿到出厂 local_dir；--config/环境变量指定的文件仍是完整文件契约）
        base_raw = yaml.safe_load(inherit_from.read_text(encoding="utf-8"))
        _config_version.ensure_supported(base_raw, inherit_from)
        base = base_raw.get("backup") if isinstance(base_raw, dict) else None
        if isinstance(base, dict):
            section = {**base, **(section if isinstance(section, dict) else {})}
    if not isinstance(section, dict):
        raise RuntimeError(f"备份配置缺 backup: 段（映射）：{resolved}")
    local_dir = section.get("local_dir")
    if not local_dir or not str(local_dir).strip():
        raise RuntimeError(f"backup.local_dir 缺失（冻结键）：{resolved}")
    local_path = Path(str(local_dir).strip())
    if not local_path.is_absolute():
        local_path = REPO_ROOT / local_path  # 相对路径锚定仓库根（与 CWD 无关）
    return {"local_dir": str(local_path), "remote_dir": str(section.get("remote_dir") or "")}


# ----------------------------------------------------------------- 镜像原语


def rsync_available() -> bool:
    return shutil.which("rsync") is not None


def mirror_tree(src: Path, dst: Path) -> None:
    """纯 Python 精确镜像（rsync 缺席的等价物，--delete 行为语义同构）：
    新增/更新复制、源侧删除同步删除、目标遗留物清除、排除面同一谓词。
    源里的符号链接一律跳过（不跟随、不复制），目标侧同名遗留物按键不存在清除。"""
    dst.mkdir(parents=True, exist_ok=True)
    src_entries = []
    for entry in src.iterdir():
        if entry.is_symlink() or is_excluded((entry.name,)):
            continue  # 符号链接与密钥排除物不进备份，也不跟随
        if not entry.is_dir() and not entry.is_file():
            continue  # FIFO/设备等特殊文件同样跳过
        src_entries.append(entry)
    src_names = {entry.name for entry in src_entries}
    for entry in dst.iterdir():  # 目标清理：遗留物、排除物与源侧链接的同名物一并清除
        if entry.name in src_names:
            continue
        if entry.is_symlink():
            entry.unlink()  # 只删链接本身，不跟随
        elif entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    for entry in src_entries:
        target = dst / entry.name
        if target.is_symlink():
            target.unlink()  # 目标侧同名符号链接先移除，避免经链接写到外部目录
        if entry.is_dir():
            mirror_tree(entry, target)
            continue
        if not entry.is_file():
            continue  # 特殊文件（FIFO/设备等）不进备份
        need = True
        if target.is_file() and not target.is_symlink():
            t_stat, s_stat = target.stat(), entry.stat()
            need = (t_stat.st_size != s_stat.st_size
                    or t_stat.st_mtime_ns != s_stat.st_mtime_ns)
        if need:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(entry, target)  # copy2 保留 mtime → 未变文件跨轮跳过


def mirror_dir(src: Path, dst: Path) -> None:
    """目录源 → 目标精确镜像（rsync -a --delete + 排除面；缺席回退纯 Python）。

    rsync 只自建目标路径的末段——父目录链（镜像根本体）须先建（真机缺陷面：
    首次备份目标不存在时 rsync 退码 11，pytest 子进程实测）。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if rsync_available():
        cmd = ["rsync", "-a", "--delete", *EXCLUDE_RSYNC_PATTERNS,
               f"{src}/", f"{dst}/"]
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        return
    mirror_tree(src, dst)


def sync_remote(dest: Path, remote: str) -> None:
    """异地备份（rsync over ssh）：备份目标整棵推到 remote_dir。"""
    dest.mkdir(parents=True, exist_ok=True)  # 零源根边界：dest 在场才可整棵推
    if not rsync_available():
        raise RuntimeError(f"rsync 不在 PATH：异地备份不可用（remote_dir={remote}）")
    cmd = ["rsync", "-a", "--delete", f"{dest}/", str(remote)]
    subprocess.run(cmd, check=True, capture_output=True, text=True)


# ----------------------------------------------------------------- 计量与日志


def measure(dest: Path, plans: list[SourcePlan]) -> tuple[int, int]:
    """备份集计量 → (字节数, 文件数)（按已镜像源清单盘点目标侧）。"""
    total_bytes = 0
    total_files = 0
    for plan in plans:
        target = dest / plan.name
        if not target.exists():
            continue
        for path in target.rglob("*"):
            if path.is_file() and not is_excluded(path.relative_to(dest).parts):
                total_bytes += path.stat().st_size
                total_files += 1
    return total_bytes, total_files


def append_backup_log(root: Path, record: dict) -> Path:
    """logs/backup.jsonl 追加一行（数据根下；运维日志非 T0/T2 数据文件）。"""
    path = Path(root) / "logs" / "backup.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
    return path


# ----------------------------------------------------------------- 主流程


def run_backup(root: Path, config: dict) -> dict:
    """跑一次备份 → 结果摘要（status/bytes/files/duration_s/error）。

    失败语义（错误与边界）：任一源镜像失败 → 告警日志行 + 非零退出，
    已镜像部分保留、旧备份不删（--delete 只在单源成功镜像内生效，失败即中止
    后续源——目标最多落后于源，绝不半删）。
    """
    root = Path(root)
    dest = Path(config["local_dir"])
    remote = config.get("remote_dir") or ""
    plans = plan_sources(root)
    started = time.monotonic()
    try:
        for plan in plans:
            mirror_dir(plan.src, dest / plan.name)
        if remote:
            sync_remote(dest, remote)
    except Exception as exc:  # noqa: BLE001 — 失败面全捕获转告警（错误边界②）
        record = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "status": "failed",
            "bytes": None,
            "files": None,
            "duration_s": round(time.monotonic() - started, 3),
            "dest": str(dest),
            "remote": remote,
            "error": f"{type(exc).__name__}: {exc}",
        }
        append_backup_log(root, record)
        return {"ok": False, **record}
    total_bytes, total_files = measure(dest, plans)
    record = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "status": "ok",
        "bytes": total_bytes,
        "files": total_files,
        "duration_s": round(time.monotonic() - started, 3),
        "dest": str(dest),
        "remote": remote,
    }
    append_backup_log(root, record)
    return {"ok": True, **record}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="assistant 每日备份（rsync 镜像）与联合备份"
    )
    parser.add_argument("root_pos", nargs="?", help="数据根（位置参数形态）")
    parser.add_argument("--root", dest="root", help="数据根")
    parser.add_argument("--config", dest="config", help="备份配置 YAML（backup: 段）")
    parser.add_argument(
        "--dry-run", action="store_true", help="只打印备份源计划，不执行镜像"
    )
    parser.add_argument(
        "--joint", action="store_true",
        help="联合备份：PG + 本地资产目录 + avatars + 身份 + 非密钥配置",
    )
    parser.add_argument("--out", help="联合备份输出目录（必须为空或不存在）")
    parser.add_argument("--configs", help="联合备份配置目录（缺省数据根/configs 或仓库 configs）")
    parser.add_argument(
        "--schema", default=os.environ.get("ASSISTANT_POSTGRES_SCHEMA", "public"),
        help="联合备份 PostgreSQL schema（缺省 public）",
    )
    args = parser.parse_args(argv)
    args.effective_root = (args.root or os.environ.get("ASSISTANT_DATA_DIR")
                           or args.root_pos or str(DEFAULT_DATA_ROOT))
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = Path(args.effective_root)
    if args.joint:
        # 联合备份（停写后执行；只读数据根/DB，只写 --out）。
        if not args.out:
            print("联合备份需要 --out 输出目录", file=sys.stderr)
            return 2
        from src.storage.joint_backup import create_backup

        dsn = os.environ.get("ASSISTANT_POSTGRES_DSN") or (
            "postgresql://assistant:assistant@127.0.0.1:55432/assistant"
        )
        try:
            manifest = create_backup(
                data_root=root,
                out_dir=args.out,
                dsn=dsn,
                schema=args.schema,
                configs_dir=args.configs,
            )
        except Exception as exc:  # noqa: BLE001 — CLI 失败面统一转非零退出
            print(f"联合备份失败：{type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        print(
            "联合备份完成：server_id={server_id} / PG 表 {tables} / 对象 {objects} / "
            "形象 {avatar} → {out}".format(
                server_id=manifest.get("server_id") or "",
                tables=len(manifest.get("pg", {}).get("tables") or {}),
                objects=manifest.get("filesystem", {}).get("objects", 0),
                avatar=manifest.get("avatars", {}).get("active_id") or "（无）",
                out=args.out,
            )
        )
        return 0
    if args.dry_run:
        for plan in plan_sources(root):
            mark = "（回退仓库 configs）" if plan.fallback else ""
            print(f"{plan.src}  →  {plan.name}/{mark}")
        return 0
    try:
        config = load_backup_config(args.config)
    except RuntimeError as exc:
        print(f"备份配置错误：{exc}", file=sys.stderr)
        return 2
    result = run_backup(root, config)
    if result["ok"]:
        remote_note = f"（异地备份 {result['remote']}）" if result["remote"] else ""
        print(
            "备份完成：{files} 个文件 / {bytes} 字节 / {duration_s}s → {dest}{note}"
            .format(note=remote_note, **result)
        )
        return 0
    print(f"备份失败（旧备份保留）：{result['error']}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
