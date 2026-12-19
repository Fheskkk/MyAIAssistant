"""默认形象下载测试共用件：合成 Live2D ZIP + 本地假 HTTP 源 + 隔离 companion 配置。"""

from __future__ import annotations

import hashlib
import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_MANIFEST = {
    "id": "hiyori",
    "display_name": "日和",
    "model_dir": "hiyori",
    "model_entry": "index.model3.json",
    "canvas": {"scale": 0.08, "x": 0, "y": 0},
    "params": {"mouth_open": "ParamMouthOpenY"},
    "states": {"idle": {"group": "Idle", "index": 0}},
    "emotions": {},
    "hit_areas": ["Body"],
}

MODEL_DOC = {
    "Version": 3,
    "FileReferences": {
        "Moc": "model.moc3",
        "Textures": ["textures/texture_00.png"],
    },
}


def avatar_zip(avatar_id: str = "hiyori", display_name: str = "日和") -> bytes:
    """单层包裹目录的合法 Live2D ZIP（含 avatar.json / 模型入口 / 引用文件）。"""
    manifest = {**DEFAULT_MANIFEST, "id": avatar_id, "display_name": display_name}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        prefix = f"{avatar_id}/"
        archive.writestr(prefix + "avatar.json", json.dumps(manifest, ensure_ascii=False))
        archive.writestr(prefix + "index.model3.json", json.dumps(MODEL_DOC))
        archive.writestr(prefix + "model.moc3", b"moc")
        archive.writestr(prefix + "textures/texture_00.png", b"png")
    return buffer.getvalue()


def official_sample_zip() -> bytes:
    """按官方 hiyori_zh-Hans.zip 结构构造的合成包（两个顶层根、无 avatar.json）。

    只保留验证所需的最小文件；结构对应真实包：
      hiyori_free/runtime/hiyori_free_t08.model3.json
      hiyori_free/runtime/hiyori_free_t08.moc3
      hiyori_free/runtime/hiyori_free_t08.2048/texture_00.png
      hiyori_free/runtime/motion/hiyori_m01.motion3.json
      以及一个会被预设忽略的 hiyori_pro/ 根。
    """
    free_model = {
        "Version": 3,
        "FileReferences": {
            "Moc": "hiyori_free_t08.moc3",
            "Textures": ["hiyori_free_t08.2048/texture_00.png"],
            "Motions": {
                "Idle": [{"File": "motion/hiyori_m01.motion3.json"}],
            },
        },
        "Groups": [
            {"Target": "Parameter", "Name": "LipSync", "Ids": ["ParamMouthOpenY"]},
        ],
        "HitAreas": [{"Id": "HitArea", "Name": "Body"}],
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("hiyori_free/ReadMe.txt", "sample")
        archive.writestr(
            "hiyori_free/runtime/hiyori_free_t08.model3.json",
            json.dumps(free_model),
        )
        archive.writestr("hiyori_free/runtime/hiyori_free_t08.moc3", b"moc")
        archive.writestr(
            "hiyori_free/runtime/hiyori_free_t08.2048/texture_00.png", b"png"
        )
        archive.writestr(
            "hiyori_free/runtime/motion/hiyori_m01.motion3.json", "{}"
        )
        archive.writestr("hiyori_pro/ReadMe.txt", "ignored")
        archive.writestr("hiyori_pro/runtime/hiyori_pro_t11.model3.json", "{}")
    return buffer.getvalue()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_avatar(root, avatar_id: str = "hiyori") -> None:
    """手工放一个合法形象目录（模拟用户已上传）。"""
    directory = root / avatar_id
    directory.mkdir(parents=True)
    manifest = {**DEFAULT_MANIFEST, "id": avatar_id}
    (directory / "avatar.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    (directory / "index.model3.json").write_text(json.dumps(MODEL_DOC), encoding="utf-8")
    (directory / "model.moc3").write_bytes(b"moc")
    (directory / "textures").mkdir()
    (directory / "textures" / "texture_00.png").write_bytes(b"png")


def write_companion_configs(
    tmp_path,
    *,
    server_url: str = "",
    payload: bytes = b"",
    size_bytes: int | None = None,
    digest: str | None = None,
    default_enabled: bool = True,
    avatar_id: str = "hiyori",
    active_skin: str = "",
    archive_root: str = "",
    model_entry: str = "",
    license_name: str = "Live2D Cubism Sample Data Terms of Use",
    source_url: str = "https://www.live2d.com/en/learn/sample/momose-hiyori/",
) -> Path:
    """写隔离 companion.yaml（默认 enable 下载），返回 configs 目录。"""
    configs = Path(tmp_path) / "configs"
    configs.mkdir(parents=True, exist_ok=True)
    if size_bytes is None:
        size_bytes = len(payload)
    if digest is None:
        digest = sha256(payload) if payload else ""
    preset_lines = ""
    if archive_root or model_entry:
        preset_lines = (
            f"  archive_root: \"{archive_root}\"\n"
            f"  model_entry: \"{model_entry}\"\n"
        )
    text = (
        "config_version: 1\n"
        "enabled: false\n"
        'active_skin: ""\n'
        "default_avatar:\n"
        f"  enabled: {str(default_enabled).lower()}\n"
        f"  id: {avatar_id}\n"
        '  display_name: "日和"\n'
        '  version: "test-1"\n'
        f'  download_url: "{server_url}"\n'
        f"  size_bytes: {size_bytes}\n"
        f'  sha256: "{digest}"\n'
        f'  license: "{license_name}"\n'
        '  license_url: "https://www.live2d.com/eula/live2d-sample-model-terms_en.html"\n'
        '  author: "Live2D Inc."\n'
        f'  source_url: "{source_url}"\n'
        f"{preset_lines}"
    )
    (configs / "companion.yaml").write_text(text, encoding="utf-8")
    if active_skin:
        (configs / "companion.local.yaml").write_text(
            "config_version: 1\n"
            "enabled: true\n"
            f'active_skin: "{active_skin}"\n',
            encoding="utf-8",
        )
    return configs


class FakeHTTPServer:
    """本地假下载源（ThreadingHTTPServer；可置状态码/延迟/Content-Length/闸门）。

    仅监听 127.0.0.1，供测试使用；生产下载地址由配置强制 https。
    """

    def __init__(
        self,
        payload: bytes = b"",
        *,
        status: int = 200,
        delay: float = 0.0,
        content_length: int | None = None,
        gate: threading.Event | None = None,
    ) -> None:
        self.payload = payload
        self.status = status
        self.delay = delay
        self.content_length = content_length
        self.gate = gate
        self.hits = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_port}/avatar.zip"

    def __enter__(self) -> "FakeHTTPServer":
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 — http.server 约定
                with outer._lock:
                    outer.hits += 1
                if outer.gate is not None:
                    outer.gate.wait(timeout=10)
                if outer.delay:
                    import time

                    time.sleep(outer.delay)
                body = outer.payload if outer.status == 200 else b"error"
                self.send_response(outer.status)
                length = (
                    outer.content_length
                    if outer.content_length is not None
                    else len(body)
                )
                self.send_header("Content-Length", str(length))
                self.send_header("Content-Type", "application/zip")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args, **_kwargs):
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="fake-avatar-http", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
