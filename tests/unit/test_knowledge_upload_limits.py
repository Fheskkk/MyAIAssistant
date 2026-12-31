"""图片单张上传上限配置化：`knowledge.yaml` 的 `knowledge.image_max_bytes`
（默认 20 MiB；图库上传与对话 /images 共用）——装载 / 体检 / web 层取值回落 /
路由 413 门槛随注入值变化 / 报错文案按数值生成。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import yaml
from fastapi.testclient import TestClient

from src.adapters.web import WebAdapter, image_max_bytes, upload_limit_label
from src.common.config_lifecycle import semantic_problems
from src.knowledge import IMAGE_MAX_BYTES, load_knowledge_config

REPO_ROOT = Path(__file__).resolve().parents[2]
MIB = 1024 * 1024


def _write(path: Path, knowledge: dict) -> None:
    path.write_text(
        yaml.safe_dump({"config_version": 1, "knowledge": knowledge}, allow_unicode=True),
        encoding="utf-8")


class _Storage:
    """最小事件流鸭子面：落账走 append（/images 成功路径需要）。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.events: list = []

    async def append(self, event) -> None:
        self.events.append(event)


def test_default_is_20_mib_and_shipped_file_matches_code(tmp_path):
    assert IMAGE_MAX_BYTES == 20 * MIB
    tracked, local = tmp_path / "knowledge.yaml", tmp_path / "knowledge.local.yaml"
    _write(tracked, {"chunk_target_chars": 800})
    _write(local, {})
    # 键缺席 → 代码默认；仓库出厂文件与代码默认同值（两处漂移在此守卫）。
    assert load_knowledge_config(tracked_path=tracked, local_path=local).image_max_bytes == 20 * MIB
    shipped = yaml.safe_load((REPO_ROOT / "configs" / "knowledge.yaml").read_text(encoding="utf-8"))
    assert shipped["knowledge"]["image_max_bytes"] == IMAGE_MAX_BYTES


def test_local_override_wins_and_invalid_values_fall_back(tmp_path):
    tracked, local = tmp_path / "knowledge.yaml", tmp_path / "knowledge.local.yaml"
    _write(tracked, {"image_max_bytes": 30 * MIB, "chunk_target_chars": 900})
    _write(local, {"image_max_bytes": 8 * MIB})
    cfg = load_knowledge_config(tracked_path=tracked, local_path=local)
    # local 逐键覆盖 image_max_bytes，未覆盖的键仍继承 tracked。
    assert cfg.image_max_bytes == 8 * MIB
    assert cfg.chunk_target_chars == 900
    for bad in (0, -5, "8388608", True, 8.5):
        _write(local, {"image_max_bytes": bad})
        cfg = load_knowledge_config(tracked_path=tracked, local_path=local)
        # 非法 → 回落出厂默认（与既有语义一致：非法键不回退到 tracked 的值）。
        assert cfg.image_max_bytes == IMAGE_MAX_BYTES, bad


def test_lifecycle_accepts_positive_int_and_reports_invalid():
    assert semantic_problems("knowledge", {"knowledge": {"image_max_bytes": 1024}}, set()) == []
    problems = semantic_problems("knowledge", {"knowledge": {"image_max_bytes": 0}}, set())
    assert problems == ["knowledge.image_max_bytes 必须是正整数"]


def test_web_helper_falls_back_and_labels_limit():
    # 注入缝缺席 / 非法（bool、非正、非 int）→ 出厂默认；合法注入值照用。
    for broken in (None, 0, -1, True, "1024", 1.5):
        assert image_max_bytes(SimpleNamespace(_image_max_bytes=broken)) == IMAGE_MAX_BYTES, broken
    assert image_max_bytes(SimpleNamespace()) == IMAGE_MAX_BYTES
    assert image_max_bytes(SimpleNamespace(_image_max_bytes=3 * MIB)) == 3 * MIB
    assert upload_limit_label(20 * MIB) == "20MB"
    assert upload_limit_label(1_500_000) == "1.4MB"


def test_web_adapter_keeps_injected_limit_and_defaults(tmp_path):
    injected = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue(), image_max_bytes=1024)
    assert image_max_bytes(injected) == 1024
    default = WebAdapter(SimpleNamespace(root=tmp_path), asyncio.Queue())
    assert image_max_bytes(default) == IMAGE_MAX_BYTES


def test_images_route_limit_follows_injection_and_names_it(tmp_path):
    limit = 3 * MIB
    adapter = WebAdapter(
        _Storage(tmp_path), asyncio.Queue(),
        vision_client=SimpleNamespace(transcribe=lambda *_a, **_k: "一张测试图"),
        asset_store=SimpleNamespace(save=lambda *_args, **_kwargs: "ast_" + "0" * 32),
        image_max_bytes=limit,
    )
    client = TestClient(adapter.app)
    png_header = b"\x89PNG\r\n\x1a\n"
    response = client.post(
        "/images", files={"file": ("big.png", png_header + b"0" * limit, "image/png")})
    assert response.status_code == 413, response.text
    body = response.json()
    assert body["error"] == "file_too_large"
    assert body["detail"] == "图片超过上传上限 3MB"
    # 未超限 → 越过体积门槛，走完转写与落账（200）。
    response = client.post(
        "/images", files={"file": ("ok.png", png_header + b"0" * 16, "image/png")})
    assert response.status_code == 200, response.text
    assert response.json()["transcribed"] is True
