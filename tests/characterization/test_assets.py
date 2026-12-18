"""资产引用基线（data/assets/ claim-check 契约）。

冻结的行为：
- AssetStore.save 产出 ast_ + 32 位十六进制 ID，可读回原始字节与扩展名；
- 非法 ast_id 不拼出可达路径（路径穿越闸）；
- ext 白名单拒绝路径注入；
- 同字节保存两次得到同一个 ID，只存一份；
- 图片魔数嗅探与 media type 映射稳定。
"""

from __future__ import annotations

import re

import pytest

from src.storage.assets import (
    AssetStore,
    image_media_type,
    sniff_image_ext,
)

AST_ID_RE = re.compile(r"^ast_[0-9a-f]{32}$")


def test_save_and_load_asset_roundtrip(data_root):
    store = AssetStore(data_root)
    ast_id = store.save(b"RIFF....WAVE", "wav")

    assert AST_ID_RE.fullmatch(ast_id)
    assert store.find(ast_id) is not None
    assert store.load(ast_id) == (b"RIFF....WAVE", "wav")


@pytest.mark.parametrize("ext", ["../evil", "a/b", ".mp3", "", "wav "])
def test_ext_whitelist_rejects_injection(data_root, ext):
    with pytest.raises(ValueError):
        AssetStore(data_root).save(b"x", ext)


def test_content_addressed_asset_is_deduplicated(data_root):
    store = AssetStore(data_root)
    first = store.save(b"same-bytes", "png")
    second = store.save(b"same-bytes", "png")

    assert first == second
    assert store.find(first) is not None
    assert len(list((data_root / "assets" / "image").rglob(f"{first}.png"))) == 1


def test_image_magic_sniffing_and_media_types():
    assert sniff_image_ext(b"\x89PNG\r\n\x1a\n" + b"rest") == "png"
    assert sniff_image_ext(b"\xff\xd8\xff\xe0" + b"rest") == "jpg"
    assert sniff_image_ext(b"RIFF" + b"\x00" * 4 + b"WEBP" + b"rest") == "webp"
    assert sniff_image_ext(b"GIF89a" + b"rest") == "gif"
    assert sniff_image_ext(b"not-an-image") is None

    assert image_media_type("PNG") == "image/png"
    assert image_media_type("jpeg") == "image/jpeg"
    assert image_media_type("txt") is None


def test_directory_store_uses_category_and_asset_id_shards_without_database(tmp_path):
    store = AssetStore(tmp_path)
    ast_id = "ast_" + "0123456789abcdef" * 2

    assert store.save(b"audio-bytes", "WAV", asset_id=ast_id) == ast_id
    path = store.find(ast_id)

    assert path is not None
    assert path.relative_to(store.assets_root).as_posix() == (
        f"audio/01/23/{ast_id}.wav"
    )
    assert store.load(ast_id) == (b"audio-bytes", "wav")
    assert store.save(b"audio-bytes", "wav", asset_id=ast_id) == ast_id


def test_directory_delete_moves_asset_to_trash_and_hides_it(tmp_path):
    store = AssetStore(tmp_path)
    ast_id = store.save(b"delete-me", "png")
    original = store.find(ast_id)

    assert store.delete(ast_id) is True
    assert store.load(ast_id) is None
    assert not original.exists()
    assert list((store.assets_root / "trash").rglob(f"{ast_id}.png"))
    assert store.delete(ast_id) is True


def test_same_bytes_with_different_extensions_do_not_conflict(tmp_path):
    store = AssetStore(tmp_path)
    first = store.save(b"same-text", "txt")
    second = store.save(b"same-text", "md")

    assert first != second
    assert store.load(first) == (b"same-text", "txt")
    assert store.load(second) == (b"same-text", "md")


def test_directory_store_rejects_invalid_ids_and_relative_paths(tmp_path):
    from src.storage.assets import normalize_asset_relative_path

    store = AssetStore(tmp_path)

    assert store.find("../../etc/passwd") is None
    assert store.find("ast_" + "a" * 31) is None
    assert store.find("ast_" + "z" * 32) is None
    assert store.load("ast_not-valid") is None
    assert store.load("not-an-asset") is None
    for unsafe in ("", "/absolute", "../x.png", "image/../x.png", r"image\01\x.png"):
        with pytest.raises(ValueError):
            normalize_asset_relative_path(unsafe)
