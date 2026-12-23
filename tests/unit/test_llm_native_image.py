"""主对话模型自带生图：模型库输出形态读取、请求参数与图片回包解析。"""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace

import httpx

from src.llm.providers import ChatModelConfig, OpenAICompatClient, load_chat_config


def _ctx():
    return SimpleNamespace(
        system="system", history=[], injected=[], tools=[],
        current=None, current_parts=[],
    )


def _sse(payload: dict) -> str:
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


def test_native_image_model_requests_image_modality_and_parses_streamed_images():
    bodies: list[dict] = []
    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nnative").decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        text = (
            _sse({"choices": [{"delta": {"content": "画好了："}}]})
            + _sse({"choices": [{"delta": {"images": [{
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{png_b64}"},
            }]}}]})
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})

    config = ChatModelConfig(
        provider="test-provider",
        base_url="https://example.test/v1",
        api_key="test-key",
        model="native-image-model",
        output_modalities=("文本", "图片"),
    )
    client = OpenAICompatClient(
        config, timeout=5, max_tokens=8, transport=httpx.MockTransport(handler))

    async def consume():
        deltas: list[str] = []
        images: list[dict] = []
        async for chunk in client.chat(_ctx()):
            if chunk.delta:
                deltas.append(chunk.delta)
            if chunk.images:
                images.extend(chunk.images)
        return deltas, images

    deltas, images = asyncio.run(consume())

    assert bodies[0]["modalities"] == ["text", "image"]
    assert deltas == ["画好了："]
    assert images == [{"data_b64": png_b64, "media_type": "image/png"}]


def test_native_image_model_accepts_content_part_array_images():
    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nparts").decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        text = (
            _sse({"choices": [{"delta": {"content": [
                {"type": "text", "text": "图来了"},
                {"type": "image_url", "image_url": {
                    "url": f"data:image/png;base64,{png_b64}"}},
            ]}}]})
            + "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=text, headers={"content-type": "text/event-stream"})

    config = ChatModelConfig(
        provider="test-provider", base_url="https://example.test/v1",
        api_key="test-key", model="native-image-model",
        output_modalities=("图片",),
    )
    client = OpenAICompatClient(
        config, timeout=5, max_tokens=8, transport=httpx.MockTransport(handler))

    async def consume():
        deltas: list[str] = []
        images: list[dict] = []
        async for chunk in client.chat(_ctx()):
            if chunk.delta:
                deltas.append(chunk.delta)
            if chunk.images:
                images.extend(chunk.images)
        return deltas, images

    deltas, images = asyncio.run(consume())
    assert deltas == ["图来了"]
    assert images[0]["data_b64"] == png_b64


def test_plain_text_model_does_not_send_modalities():
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            text=_sse({"choices": [{"delta": {"content": "ok"}}]}) + "data: [DONE]\n\n",
            headers={"content-type": "text/event-stream"},
        )

    config = ChatModelConfig(
        provider="test-provider", base_url="https://example.test/v1",
        api_key="test-key", model="plain-model",
        output_modalities=("文本",),
    )
    client = OpenAICompatClient(
        config, timeout=5, max_tokens=8, transport=httpx.MockTransport(handler))

    async def consume():
        return [chunk.delta async for chunk in client.chat(_ctx()) if chunk.delta]

    assert asyncio.run(consume()) == ["ok"]
    assert "modalities" not in bodies[0]


def test_load_chat_config_reads_output_modalities_from_model_library(tmp_path):
    path = tmp_path / "models.yaml"
    path.write_text(
        "config_version: 1\n"
        "providers:\n"
        "  p1:\n"
        "    base_url: https://example.test/v1\n"
        "    api_key: literal-key\n"
        "roles:\n"
        "  chat: p1/native-image-model\n"
        "model_library:\n"
        "  p1/native-image-model:\n"
        "    category: 视觉\n"
        "    output_modalities: [文本, 图片]\n",
        encoding="utf-8",
    )

    config = load_chat_config(path)

    assert config.output_modalities == ("文本", "图片")
