"""图库缩略图：服务端切图、EXIF/透明/损坏回退、派生缓存与 HTTP 路由。

用 Pillow 生成小图（也在 requirements.txt 里）；HTTP 层用 WebAdapter + 替身画廊服务，
不连接 PostgreSQL。
"""

from __future__ import annotations

import asyncio
import os
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from src.adapters.web import WebAdapter
from src.knowledge.gallery import GalleryError, GalleryService
from src.knowledge.gallery import thumbnails as thumb_mod
from src.knowledge.gallery.thumbnails import (
    ThumbnailCache,
    ThumbnailRenderer,
)

AUTH = {"Authorization": "Bearer secret"}


def _image_bytes(size: tuple[int, int], *, mode: str = "RGB",
                 color=(200, 120, 80), fmt: str = "PNG",
                 exif_orientation: int | None = None) -> bytes:
    image = Image.new(mode, size, color)
    buffer = BytesIO()
    kwargs: dict = {}
    if exif_orientation is not None:
        exif = Image.Exif()
        exif[0x0112] = exif_orientation
        kwargs["exif"] = exif
    image.save(buffer, format=fmt, **kwargs)
    return buffer.getvalue()


def _size_of(data: bytes) -> tuple[int, int]:
    with Image.open(BytesIO(data)) as image:
        return image.size


# ---------------------------------------------------------------- 切图规则


def test_thumbnail_shrinks_longest_edge_to_480_without_upscaling(tmp_path):
    cache = ThumbnailCache(tmp_path / "thumbnails")
    renderer = ThumbnailRenderer(cache)

    wide = _image_bytes((1000, 500))
    data, media = renderer.render(wide, "png")

    assert media == "image/jpeg"
    assert _size_of(data) == (480, 240)
    assert len(data) < len(wide)

    small = _image_bytes((120, 80))
    small_thumb, _ = renderer.render(small, "png")
    assert _size_of(small_thumb) == (120, 80)  # 不放大


def test_thumbnail_keeps_transparency_as_png(tmp_path):
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    transparent = _image_bytes((600, 300), mode="RGBA", color=(0, 0, 0, 0))

    data, media = renderer.render(transparent, "png")

    assert media == "image/png"
    assert _size_of(data) == (480, 240)
    with Image.open(BytesIO(data)) as image:
        assert image.mode == "RGBA"
        assert image.getpixel((10, 10))[3] == 0


def test_thumbnail_applies_exif_orientation(tmp_path):
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    rotated = _image_bytes((600, 300), fmt="JPEG", exif_orientation=6)

    data, media = renderer.render(rotated, "jpg")

    assert media == "image/jpeg"
    assert _size_of(data) == (240, 480)  # 旋转 90° 后长边仍是 480


def test_thumbnail_uses_first_frame_of_animated_gif(tmp_path):
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    frames = [Image.new("RGB", (600, 300), color) for color in ((255, 0, 0), (0, 255, 0))]
    buffer = BytesIO()
    frames[0].save(buffer, format="GIF", save_all=True, append_images=frames[1:])

    data, media = renderer.render(buffer.getvalue(), "gif")

    assert media == "image/jpeg"
    assert _size_of(data) == (480, 240)


def test_corrupt_and_unknown_bytes_fall_back_to_original(tmp_path):
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    broken = b"\x89PNG\r\n\x1a\nnot-really-a-png"

    data, media = renderer.render(broken, "png")

    assert data == broken
    assert media == "image/png"


def test_svg_is_served_as_original(tmp_path):
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>'

    data, media = renderer.render(svg, "svg")

    assert data == svg
    assert media == "image/svg+xml"


def test_missing_pillow_falls_back_to_original(monkeypatch, tmp_path):
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    original = _image_bytes((100, 100))

    def _boom(_data, _edge):
        raise ImportError("no pillow")

    monkeypatch.setattr(thumb_mod, "_make_thumbnail", _boom)

    data, media = renderer.render(original, "png")

    assert data == original and media == "image/png"


# ---------------------------------------------------------------- 缓存


def test_thumbnail_cache_hit_skips_regeneration(tmp_path, monkeypatch):
    cache = ThumbnailCache(tmp_path / "thumbnails")
    renderer = ThumbnailRenderer(cache)
    original = _image_bytes((800, 400))
    first, media = renderer.render(original, "png")
    files = list((tmp_path / "thumbnails").iterdir())
    assert len(files) == 1 and files[0].name.endswith("-480.jpg")

    calls: list = []

    def _should_not_run(_data, _edge):
        calls.append(1)
        raise AssertionError("缓存命中后不应重新切图")

    monkeypatch.setattr(thumb_mod, "_make_thumbnail", _should_not_run)

    second, second_media = renderer.render(original, "png")

    assert calls == []
    assert second == first and second_media == media


def test_cache_rejects_unsafe_keys_and_recovers_from_missing_entry(tmp_path):
    cache = ThumbnailCache(tmp_path / "thumbnails")

    assert cache.get("../escape", 480) is None
    assert cache.put("../escape", 480, b"x", "jpg") is False
    assert cache.get("0" * 64, 480) is None
    assert list(tmp_path.rglob("*")) == []


def test_cache_prunes_expired_stale_temps_and_oldest_by_size(tmp_path):
    root = tmp_path / "thumbnails"
    root.mkdir()
    now = 2_000_000_000.0
    entries = []
    for index, age in enumerate((100, 20_000, 40_000)):
        path = root / f"{index:064x}-480.jpg"
        path.write_bytes(b"x" * 100)
        stamp = now - age
        os.utime(path, (stamp, stamp))
        entries.append((path, stamp))
    stale_temp = root / ".tmp-stale"
    stale_temp.write_bytes(b"partial")
    os.utime(stale_temp, (now - 7200, now - 7200))
    fresh_temp = root / ".tmp-fresh"
    fresh_temp.write_bytes(b"partial")
    os.utime(fresh_temp, (now - 10, now - 10))
    (root / "notes.txt").write_text("not cache", encoding="utf-8")

    cache = ThumbnailCache(root, max_bytes=150, max_age_seconds=30_000)

    removed = cache.prune(now=now)

    assert not stale_temp.exists()
    assert fresh_temp.exists()
    # 过期的最旧一条（40000s）被删；剩余两条共 200B 超 150B → 再删更旧的一条（20000s）
    assert not entries[2][0].exists()
    assert not entries[1][0].exists()
    assert entries[0][0].exists()
    assert (root / "notes.txt").exists()  # 不碰非缓存文件
    assert removed == 3


def test_cache_write_triggers_size_eviction(tmp_path):
    cache = ThumbnailCache(
        tmp_path / "thumbnails", max_bytes=50, max_age_seconds=0,
        prune_every_bytes=1)
    digest_a = "a" * 64
    digest_b = "b" * 64

    assert cache.put(digest_a, 480, b"x" * 40, "jpg")
    first_path = tmp_path / "thumbnails" / f"{digest_a}-480.jpg"
    os.utime(first_path, (1_000_000, 1_000_000))  # 确定更旧，先被淘汰
    assert cache.put(digest_b, 480, b"y" * 40, "jpg")

    remaining = [path.name for path in (tmp_path / "thumbnails").iterdir()]
    assert len(remaining) == 1
    assert remaining[0] == f"{digest_b}-480.jpg"


# ---------------------------------------------------------------- 服务与路由


class _ItemStore:
    """GalleryStore 的最小替身：item 表 + 无 PG 写面。"""

    dsn = "postgresql://u:p@127.0.0.1:1/db"
    schema = "public"

    def __init__(self, item):
        self.item = item

    def get_item(self, library_id, doc_id):
        if doc_id != self.item["doc_id"]:
            return None
        return dict(self.item)


class _Libraries:
    def require_library(self, library_id):
        return {"library_id": library_id, "type": "image", "status": "active"}


class _Writes:
    pass


class _FakeAssetStore:
    def __init__(self, mapping):
        self.mapping = mapping

    def load(self, asset_id):
        return self.mapping.get(asset_id)


def _service(store, assets, tmp_path):
    return GalleryService(
        store, _Libraries(), writes=_Writes(), asset_store=assets,
        thumbnail_cache=ThumbnailCache(tmp_path / "thumbnails"),
    )


def test_service_generates_thumbnail_and_maps_missing(tmp_path):
    original = _image_bytes((1000, 500))
    item = {"doc_id": "kdoc_1", "asset_id": "ast_one"}
    service = _service(
        _ItemStore(item), _FakeAssetStore({"ast_one": (original, "png")}), tmp_path)

    data, media = service.thumbnail_image("gallery", "kdoc_1")

    assert media == "image/jpeg" and _size_of(data) == (480, 240)

    with pytest.raises(GalleryError) as missing_item:
        service.thumbnail_image("gallery", "kdoc_missing")
    assert missing_item.value.code == "item_not_found"

    service_no_asset = _service(
        _ItemStore(item), _FakeAssetStore({}), tmp_path)
    with pytest.raises(GalleryError) as missing_asset:
        service_no_asset.thumbnail_image("gallery", "kdoc_1")
    assert missing_asset.value.code == "asset_not_found"


def test_service_caches_thumbnail_under_asset_store_data_root(tmp_path):
    from src.storage.assets import AssetStore

    data_root = tmp_path / "data"
    assets = AssetStore(data_root)
    asset_id = assets.save(_image_bytes((900, 300)), "png", source="gallery")
    item = {"doc_id": "kdoc_1", "asset_id": asset_id}
    service = GalleryService(
        _ItemStore(item), _Libraries(), writes=_Writes(), asset_store=assets)

    first, media = service.thumbnail_image("gallery", "kdoc_1")
    cached = list((data_root / "thumbnails").glob("*-480.jpg"))

    assert media == "image/jpeg" and _size_of(first) == (480, 160)
    assert len(cached) == 1
    assert cached[0].read_bytes() == first
    second, _ = service.thumbnail_image("gallery", "kdoc_1")
    assert second == first  # 第二次走缓存（内容一致）


class _GalleryRoutes:
    def __init__(self, data: bytes, media: str):
        self.data = data
        self.media = media

    def thumbnail_image(self, library_id, doc_id):
        if doc_id == "missing":
            raise GalleryError("item_not_found", 404, "图库条目不存在")
        return self.data, self.media


def _client(tmp_path, gallery=None) -> TestClient:
    adapter = WebAdapter(
        SimpleNamespace(root=tmp_path), asyncio.Queue(), assets_root=tmp_path,
        gallery_service=gallery,
    )
    adapter.api_token = "secret"
    return TestClient(adapter.app)


def test_thumbnail_route_serves_bytes_with_auth_and_404(tmp_path):
    gallery = _GalleryRoutes(b"thumb-bytes", "image/jpeg")
    client = _client(tmp_path, gallery)

    ok = client.get("/knowledge/libraries/gallery/items/kdoc_1/thumbnail", headers=AUTH)
    denied = client.get("/knowledge/libraries/gallery/items/kdoc_1/thumbnail")
    missing = client.get(
        "/knowledge/libraries/gallery/items/missing/thumbnail", headers=AUTH)

    assert ok.status_code == 200
    assert ok.content == b"thumb-bytes"
    assert ok.headers["content-type"] == "image/jpeg"
    assert ok.headers["cache-control"] == "private, max-age=3600"
    assert denied.status_code == 401
    assert missing.status_code == 404
    assert missing.json()["error"] == "item_not_found"
