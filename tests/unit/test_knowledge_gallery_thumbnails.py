"""图库缩略图：服务端切图、EXIF/透明/损坏回退、派生缓存与 HTTP 路由。

用 Pillow 生成小图（也在 requirements.txt 里）；HTTP 层用 WebAdapter + 替身画廊服务，
不连接 PostgreSQL。
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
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

    # 调色板 + transparency（GIF/PNG 常见透明形态）
    palette = Image.new("P", (600, 300), 0)
    palette.putpalette([0, 0, 0, 255, 0, 0] + [0] * (256 * 3 - 6))
    palette_buffer = BytesIO()
    palette.save(palette_buffer, format="PNG", transparency=0)
    pal_data, pal_media = renderer.render(palette_buffer.getvalue(), "png")
    assert pal_media == "image/png"
    with Image.open(BytesIO(pal_data)) as image:
        assert image.mode == "RGBA"
        assert image.getpixel((10, 10))[3] == 0

    # LA（灰度 + alpha）
    la = _image_bytes((600, 300), mode="LA", color=(80, 0))
    la_data, la_media = renderer.render(la, "png")
    assert la_media == "image/png"
    with Image.open(BytesIO(la_data)) as image:
        assert image.mode == "RGBA"
        assert image.getpixel((10, 10))[3] == 0


def test_thumbnail_applies_exif_orientation(tmp_path):
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    rotated = _image_bytes((600, 300), fmt="JPEG", exif_orientation=6)

    data, media = renderer.render(rotated, "jpg")

    assert media == "image/jpeg"
    assert _size_of(data) == (240, 480)  # 旋转 90° 后长边仍是 480


def test_exif_transpose_runs_in_place_without_copying_whole_image(monkeypatch, tmp_path):
    from PIL import ImageOps

    calls: list[bool] = []
    original = ImageOps.exif_transpose

    def _tracking(image, *, in_place=False):
        calls.append(in_place)
        return original(image, in_place=in_place)

    monkeypatch.setattr(ImageOps, "exif_transpose", _tracking)
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    plain = _image_bytes((600, 300), fmt="JPEG")

    data, media = renderer.render(plain, "jpg")

    assert calls == [True]  # 无 EXIF 也不复制整图
    assert media == "image/jpeg" and _size_of(data) == (480, 240)


def test_thumbnail_uses_first_frame_of_animated_gif(tmp_path):
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    frames = [Image.new("RGB", (600, 300), color) for color in ((255, 0, 0), (0, 255, 0))]
    buffer = BytesIO()
    frames[0].save(buffer, format="GIF", save_all=True, append_images=frames[1:])

    data, media = renderer.render(buffer.getvalue(), "gif")

    assert media == "image/jpeg"
    assert _size_of(data) == (480, 240)
    with Image.open(BytesIO(data)) as image:
        red, green, blue = image.convert("RGB").getpixel((10, 10))
    assert red > 200 and green < 80 and blue < 80  # 首帧是红色，不是第二帧绿色


def test_thumbnail_uses_first_frame_of_animated_webp(tmp_path):
    try:
        from PIL import features

        if not features.check("webp"):
            pytest.skip("当前 Pillow 未编译 WebP 支持")
    except Exception:  # noqa: BLE001
        pytest.skip("无法检测 WebP 支持")
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    frames = [Image.new("RGB", (600, 300), color) for color in ((0, 0, 255), (0, 255, 0))]
    buffer = BytesIO()
    frames[0].save(buffer, format="WEBP", save_all=True, append_images=frames[1:])

    data, media = renderer.render(buffer.getvalue(), "webp")

    assert media == "image/jpeg"
    assert _size_of(data) == (480, 240)
    with Image.open(BytesIO(data)) as image:
        red, green, blue = image.convert("RGB").getpixel((10, 10))
    assert blue > 180 and green < 80 and red < 80  # 首帧是蓝色


def test_thumbnail_rejects_oversized_pixels(monkeypatch, tmp_path):
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    original = _image_bytes((40, 30))  # 1200 px
    monkeypatch.setattr(thumb_mod, "THUMBNAIL_MAX_PIXELS", 1000)

    data, media = renderer.render(original, "png")

    assert data == original and media == "image/png"
    cache_dir = tmp_path / "thumbnails"
    assert not cache_dir.exists() or not any(cache_dir.iterdir())


def test_pillow_decompression_bomb_warning_and_error_fall_back(monkeypatch, tmp_path):
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    original = _image_bytes((40, 30))  # 1200 px

    # 1000 < 1200 <= 2000：Pillow 只发 DecompressionBombWarning，这里升级为回退
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    warned_data, warned_media = renderer.render(original, "png")
    assert warned_data == original and warned_media == "image/png"

    # 1200 > 2 * 100：Pillow 直接抛 DecompressionBombError，同样只回退原图
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    bomb_data, bomb_media = renderer.render(original, "png")
    assert bomb_data == original and bomb_media == "image/png"


def test_corrupt_and_unknown_bytes_fall_back_to_original(tmp_path):
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    broken = b"\x89PNG\r\n\x1a\nnot-really-a-png"

    data, media = renderer.render(broken, "png")

    assert data == broken
    assert media == "image/png"


def test_svg_is_served_as_original_octet_stream(tmp_path):
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>'

    data, media = renderer.render(svg, "svg")

    assert data == svg
    # 与 /assets 一致：不内联为 image/svg+xml（避免同源脚本执行面）
    assert media == "application/octet-stream"


def test_missing_pillow_falls_back_to_original(monkeypatch, tmp_path):
    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    original = _image_bytes((100, 100))

    def _boom(_data, _edge):
        raise ImportError("no pillow")

    monkeypatch.setattr(thumb_mod, "_make_thumbnail", _boom)

    data, media = renderer.render(original, "png")

    assert data == original and media == "image/png"


def test_rendering_does_not_mutate_global_warning_filters(tmp_path):
    import warnings

    renderer = ThumbnailRenderer(ThumbnailCache(tmp_path / "thumbnails"))
    # 首次渲染（或运行框架重置 filters 后）补装一次永久过滤器
    renderer.render(_image_bytes((600, 300)), "png")
    assert any(entry[0] == "error" and entry[2] is Image.DecompressionBombWarning
               for entry in warnings.filters)

    before = list(warnings.filters)
    renderer.render(_image_bytes((600, 300)), "png")
    renderer.render(b"broken-image", "png")
    renderer.render(_image_bytes((40, 30), fmt="JPEG"), "jpg")

    assert list(warnings.filters) == before


def test_thumbnail_generation_concurrency_is_bounded(monkeypatch):
    active = 0
    max_active = 0
    lock = threading.Lock()

    def _slow_thumbnail(_data, _edge):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.15)
        with lock:
            active -= 1
        return b"thumb", "jpg"

    monkeypatch.setattr(thumb_mod, "_make_thumbnail", _slow_thumbnail)
    renderer = ThumbnailRenderer(None)
    barrier = threading.Barrier(6)
    results: list = []

    def _worker(index: int) -> None:
        barrier.wait()
        results.append(renderer.render(f"img-{index}".encode(), "png"))

    threads = [threading.Thread(target=_worker, args=(index,)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 6
    assert 1 <= max_active <= thumb_mod.THUMBNAIL_MAX_CONCURRENCY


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


def test_cache_hit_refreshes_last_used_and_protects_from_age_prune(tmp_path):
    root = tmp_path / "thumbnails"
    root.mkdir()
    cache = ThumbnailCache(root, max_bytes=0, max_age_seconds=30 * 86400)
    digest_a, digest_b = "a" * 64, "b" * 64
    path_a = root / f"{digest_a}-480.jpg"
    path_b = root / f"{digest_b}-480.jpg"
    path_a.write_bytes(b"aaaa")
    path_b.write_bytes(b"bbbb")
    old = time.time() - 40 * 86400
    os.utime(path_a, (old, old))
    os.utime(path_b, (old, old))

    hit = cache.get(digest_a, 480)

    assert hit == (b"aaaa", "image/jpeg")
    assert path_a.stat().st_mtime > time.time() - 60  # 命中也续期
    removed = cache.prune(now=time.time())
    assert removed == 1
    assert path_a.exists() and not path_b.exists()


def test_concurrent_same_key_renders_are_atomic_and_consistent(tmp_path):
    cache = ThumbnailCache(tmp_path / "thumbnails")
    renderer = ThumbnailRenderer(cache)
    original = _image_bytes((600, 300))
    barrier = threading.Barrier(6)
    results: list = []

    def _worker() -> None:
        barrier.wait()
        results.append(renderer.render(original, "png"))

    threads = [threading.Thread(target=_worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 6
    assert all(result == results[0] for result in results)
    files = list((tmp_path / "thumbnails").iterdir())
    assert not any(path.name.startswith(".tmp-") for path in files)
    assert [path.name.endswith("-480.jpg") for path in files].count(True) == 1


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

    unconfigured = GalleryService(
        _ItemStore(item), _Libraries(), writes=_Writes(), asset_store=None)
    with pytest.raises(GalleryError) as no_store:
        unconfigured.thumbnail_image("gallery", "kdoc_1")
    assert no_store.value.code == "asset_store_missing"
    assert no_store.value.status == 503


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
        if doc_id == "no-store":
            raise GalleryError("asset_store_missing", 503, "资产存储未装配")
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
    no_store = client.get(
        "/knowledge/libraries/gallery/items/no-store/thumbnail", headers=AUTH)

    assert ok.status_code == 200
    assert ok.content == b"thumb-bytes"
    assert ok.headers["content-type"] == "image/jpeg"
    assert ok.headers["cache-control"] == "private, max-age=3600"
    assert ok.headers["x-content-type-options"] == "nosniff"
    assert denied.status_code == 401
    assert missing.status_code == 404
    assert missing.json()["error"] == "item_not_found"
    assert no_store.status_code == 503
    assert no_store.json()["error"] == "asset_store_missing"
