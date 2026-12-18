"""从联合备份恢复到干净环境（默认只校验，--apply 才写入）。

    python scripts/restore.py --backup BACKUP_DIR --root DATA_ROOT           # 只校验包
    python scripts/restore.py --backup BACKUP_DIR --root DATA_ROOT --apply   # 恢复 + 对账

恢复顺序：包校验 → 本地资产/文件 → PostgreSQL（migrations + COPY）→ 当前形象 →
全量对账。只有对账全部通过才写 ``<DATA_ROOT>/restore-complete.json``；任何失败都不写成功标记，命令返回非零。

目标环境应是干净安装：schema 可由 migrations 创建，资产目录由恢复程序创建。
恢复不删除真实用户数据以外的对象；请先停写后端并完成一次可回退的备份。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.knowledge.backup_check import verify_knowledge  # noqa: E402
from src.storage.joint_backup import (  # noqa: E402
    JointBackupError,
    restore_backup,
    verify_backup,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="assistant 联合备份恢复")
    parser.add_argument("--backup", required=True, help="联合备份目录")
    parser.add_argument("--root", required=True, help="恢复目标数据根")
    parser.add_argument("--configs", help="恢复目标配置目录（缺省 <root>/configs）")
    parser.add_argument(
        "--schema", default=os.environ.get("ASSISTANT_POSTGRES_SCHEMA", "public"),
        help="PostgreSQL schema（缺省 public）",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="实际写入；缺省只校验备份包并打印恢复计划",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    backup = Path(args.backup)
    try:
        manifest = verify_backup(backup)
    except JointBackupError as exc:
        print(f"备份包不可用：{exc}", file=sys.stderr)
        return 2

    if not args.apply:
        print(json.dumps({
            "mode": "verify-only",
            "backup": str(backup),
            "server_id": manifest.get("server_id"),
            "schema_versions": manifest.get("schema_versions") or [],
            "objects": manifest.get("filesystem", {}).get("objects", 0),
            "avatars": manifest.get("avatars", {}).get("active_id") or "",
            "next": "确认后加 --apply 执行恢复（目标环境应已停写）",
        }, ensure_ascii=False, indent=2))
        return 0

    dsn = os.environ.get("ASSISTANT_POSTGRES_DSN") or (
        "postgresql://assistant:assistant@127.0.0.1:55432/assistant"
    )
    try:
        report = restore_backup(
            backup_dir=backup,
            data_root=Path(args.root),
            dsn=dsn,
            schema=args.schema,
            configs_dir=args.configs,
            marker_path=Path(args.root) / "restore-complete.json",
            knowledge_check=verify_knowledge,
        )
    except Exception as exc:  # noqa: BLE001 — CLI 失败面统一转非零退出
        print(f"恢复失败（未写成功标记）：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report.get("ok"):
        print(
            "对账失败（未写成功标记）：" + ", ".join(report.get("failed") or []),
            file=sys.stderr,
        )
        return 1
    print("恢复完成：全部对账通过，已写 restore-complete.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
