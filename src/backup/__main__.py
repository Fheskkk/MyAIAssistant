"""``python -m src.backup`` 命令行入口：恢复/校验备份快照。"""

from __future__ import annotations

import sys

from src.backup.restore import main


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))