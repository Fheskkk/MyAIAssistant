"""聊天头像/品牌名持久化：managed 配置随独立名称记录、头像原子写、改名搬运与公开面。

名字的运行期权威是 src.brand.names.read_names（见 test_brand_names.py）。
"""

from __future__ import annotations

from pathlib import Path

from src.brand.store import BrandStore


def _templates(tmp_path) -> Path:
    root = tmp_path / "templates"
    root.mkdir()
    (root / "zero-头像.png").write_bytes(b"\x89PNG\r\n\x1a\nAI-DEFAULT")
    (root / "用户-头像.png").write_bytes(b"\x89PNG\r\n\x1a\nUSER-DEFAULT")
    return root


def test_ensure_seeds_default_avatars_without_touching_templates(tmp_path):
    templates = _templates(tmp_path)
    store = BrandStore(tmp_path / "brand", defaults_dir=templates)
    config = store.ensure({})
    assert (tmp_path / "brand" / "zero-头像.png").read_bytes() == b"\x89PNG\r\n\x1a\nAI-DEFAULT"
    assert (tmp_path / "brand" / "用户-头像.png").read_bytes() == b"\x89PNG\r\n\x1a\nUSER-DEFAULT"
    assert config["ai_avatar_custom"] is False
    assert config["user_avatar_custom"] is False
    assert config["ai_avatar_url"].startswith("/zero-头像.png?v=")
    # 仓库模板保持逐字节不变。
    assert (templates / "zero-头像.png").read_bytes() == b"\x89PNG\r\n\x1a\nAI-DEFAULT"

    # 已有自定义头像不被播种覆盖。
    custom = b"\x89PNG\r\n\x1a\nCUSTOM"
    store.save_avatar("ai", custom, {})
    again = store.ensure({})
    assert (tmp_path / "brand" / "zero-头像.png").read_bytes() == custom
    assert again["ai_avatar_custom"] is True
    assert (templates / "zero-头像.png").read_bytes() == b"\x89PNG\r\n\x1a\nAI-DEFAULT"


def test_delete_avatar_restores_seeded_default(tmp_path):
    templates = _templates(tmp_path)
    store = BrandStore(tmp_path / "brand", defaults_dir=templates)
    custom = b"\x89PNG\r\n\x1a\nCUSTOM"
    store.save_avatar("ai", custom, {})
    restored = store.delete_avatar("ai", {})
    assert restored["ai_avatar_custom"] is False
    assert restored["ai_avatar_url"].startswith("/zero-头像.png?v=")
    assert (tmp_path / "brand" / "zero-头像.png").read_bytes() == b"\x89PNG\r\n\x1a\nAI-DEFAULT"
