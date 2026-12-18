"""存储装配公共缝：事件使用 PostgreSQL，资产使用本地文件系统目录。"""

from __future__ import annotations

import os
from pathlib import Path


def asset_backend_name(environ=None) -> str:
    env = os.environ if environ is None else environ
    name = str(env.get("ASSISTANT_ASSET_STORE") or "filesystem").strip().lower()
    if name in {"", "filesystem"}:
        return "filesystem"
    raise ValueError(f"ASSISTANT_ASSET_STORE 仅支持 filesystem；当前为 {name!r}")


def select_asset_store(*, data_root: Path | None = None, environ=None):
    from src.storage.assets import AssetStore

    asset_backend_name(environ)
    if data_root is None:
        from src.common import paths

        env = os.environ if environ is None else environ
        data_root = paths.data_root(env)
    return AssetStore(Path(data_root))
