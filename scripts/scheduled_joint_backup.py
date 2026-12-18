"""定时在线联合备份（PostgreSQL + 本地资产 + 身份/配置）。

    python scripts/scheduled_joint_backup.py \
      --root data --configs configs \
      --out-root /path/to/joint-backups --retention-days 7

行为：
- 每次生成 ``joint-YYYYMMDD-HHMMSS`` 独立目录，调用 ``create_backup``；
- 生成后立即 ``verify_backup`` 校验包完整性，成功才在 ``.verified/`` 写标记；
- 只清理**已校验且超过保留期**的联合备份目录，失败/未校验目录永不自动删除；
- 进程间文件锁防止重叠执行；任何失败非零退出，便于 systemd/monitoring 告警；
- 在线备份使用 PostgreSQL ``REPEATABLE READ`` 单快照导出；本地资产文件仍在
  事务外复制。需要严格的文件/数据库一致时，先停写再备份，见
  ``deploy/backup-restore.md``。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.storage.joint_backup import create_backup, verify_backup  # noqa: E402

try:  # Linux 生产面提供跨进程锁；无 fcntl 平台退化为无锁（文档要求单实例）
    import fcntl
except ImportError:  # pragma: no cover — Windows 兼容降级面
    fcntl = None

DEFAULT_DSN = "postgresql://assistant:assistant@127.0.0.1:55432/assistant"
_DIR_RE = re.compile(r"^joint-\d{8}-\d{6}$")
_VERIFIED_DIR = ".verified"
_LOCK_FILE = ".scheduled-joint-backup.lock"


def _timestamp(now: datetime | None = None) -> str:
    return (now or datetime.now().astimezone()).strftime("%Y%m%d-%H%M%S")


def _marker_path(out_root: Path, name: str) -> Path:
    return out_root / _VERIFIED_DIR / f"{name}.json"


def prune_verified(out_root: Path, retention_days: int, *,
                   now: float | None = None, keep: str | None = None) -> list[str]:
    """删除超过保留期的已校验联合备份；返回被删除目录名（保序）。"""
    if retention_days <= 0:
        return []
    current = time.time() if now is None else float(now)
    cutoff = current - retention_days * 86400
    removed: list[str] = []
    for path in sorted(out_root.iterdir()):
        if not path.is_dir() or not _DIR_RE.fullmatch(path.name):
            continue
        if keep and path.name == keep:
            continue
        if not _marker_path(out_root, path.name).is_file():
            continue  # 失败/未校验目录不自动清理
        if path.stat().st_mtime >= cutoff:
            continue
        shutil.rmtree(path)
        _marker_path(out_root, path.name).unlink(missing_ok=True)
        removed.append(path.name)
    return removed


def _lock(out_root: Path):
    handle = open(out_root / _LOCK_FILE, "a+", encoding="utf-8")
    if fcntl is None:
        return handle
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="定时在线联合备份")
    parser.add_argument("--root", default=None, help="数据根；缺省走统一路径")
    parser.add_argument("--configs")
    parser.add_argument(
        "--out-root",
        default=os.environ.get("ASSISTANT_JOINT_BACKUP_DIR")
        or str(REPO_ROOT / "backup" / "joint"),
    )
    parser.add_argument(
        "--retention-days", type=int,
        default=int(os.environ.get("ASSISTANT_BACKUP_RETENTION_DAYS") or 7),
    )
    parser.add_argument("--schema", default=os.environ.get("ASSISTANT_POSTGRES_SCHEMA") or "public")
    parser.add_argument("--dsn", default=os.environ.get("ASSISTANT_POSTGRES_DSN") or DEFAULT_DSN)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    if args.root:
        data_root = Path(args.root)
    else:
        from src.common import paths

        data_root = paths.data_root()
    out_root = Path(args.out_root)
    out_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = f"joint-{_timestamp()}"
    target = out_root / name
    plan = {
        "action": "joint-backup",
        "root": str(data_root),
        "out": str(target),
        "schema": args.schema,
        "retention_days": args.retention_days,
        "dry_run": bool(args.dry_run),
    }
    if args.dry_run:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        return 0
    if target.exists():
        print(json.dumps({**plan, "ok": False, "error": "目标目录已存在"},
                         ensure_ascii=False), file=sys.stderr)
        return 1

    lock = _lock(out_root)
    if lock is None:
        print(json.dumps({**plan, "ok": False, "error": "另一备份进程正在运行"},
                         ensure_ascii=False), file=sys.stderr)
        return 1
    try:
        manifest = create_backup(
            data_root=data_root,
            out_dir=target,
            dsn=args.dsn,
            schema=args.schema,
            configs_dir=args.configs,
        )
        verify_backup(target)
        marker = _marker_path(out_root, name)
        marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        marker.write_text(json.dumps({
            "ok": True,
            "verified_at": datetime.now().astimezone().isoformat(),
            "server_id": manifest.get("server_id") or "",
            "schema_versions": manifest.get("schema_versions") or [],
            "pg_tables": len(manifest.get("pg", {}).get("tables") or {}),
            "assets": manifest.get("filesystem", {}).get("objects", 0),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        removed = prune_verified(out_root, args.retention_days, keep=name)
        print(json.dumps({
            **plan,
            "ok": True,
            "server_id": manifest.get("server_id") or "",
            "pg_tables": len(manifest.get("pg", {}).get("tables") or {}),
            "assets": manifest.get("filesystem", {}).get("objects", 0),
            "pruned": removed,
        }, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:  # noqa: BLE001 — 定时任务失败必须非零退出
        failed = target.with_name(f"{name}-failed")
        if target.exists():
            try:
                os.replace(target, failed)
            except OSError:
                failed = target
        print(json.dumps({
            **plan,
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "failed_dir": str(failed),
        }, ensure_ascii=False), file=sys.stderr)
        return 1
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
