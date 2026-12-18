"""只读资产目录对账，输出 JSON，不删除或移动任何文件。

    python scripts/reconcile_assets.py --root data
    python scripts/reconcile_assets.py --root data --stale-after-seconds 86400

目录是资产唯一权威；报告包含分类文件数、重复 ID、非法路径、
残留 incoming 和 trash 文件。完整 SHA-256 校验由联合备份/恢复流程负责。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.storage.assets import AssetStore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=None, help="数据根；缺省走统一路径")
    parser.add_argument("--stale-after-seconds", type=int, default=86400)
    args = parser.parse_args(argv)

    if args.root:
        root = Path(args.root)
    else:
        from src.common import paths

        root = paths.data_root()
    report = AssetStore(root).reconcile(
        stale_after_seconds=args.stale_after_seconds,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    abnormal = any(report.get(key) for key in (
        "duplicate_asset_ids", "invalid_names",
    ))
    return 1 if abnormal else 0


if __name__ == "__main__":
    raise SystemExit(main())
