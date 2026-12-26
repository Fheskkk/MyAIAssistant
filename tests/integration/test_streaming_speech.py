"""逐句流式语音全链路（无 Docker；fake LLM 文本流 / TTS / 资产存储）。"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path
from types import SimpleNamespace

from src.adapters.web import WebAdapter, ws_contract
from src.speech.sentence import flush_remainder, split_sentences

SID = "ses_task13"


class FakeStorage:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.events: list = []

    async def append(self, event) -> None:
        self.events.append(event)


class FakeAssetStore:
    """可控资产存储：可阻塞（慢存储）或抛错（本地资产目录不可写）。"""

    def __init__(self, *, fail: bool = False,
                 release: threading.Event | None = None) -> None:
        self.fail = fail
        self.release = release
        self.save_started = threading.Event()
        self.saved: list[tuple[bytes, str, str]] = []
        self._blobs: dict[str, bytes] = {}
        self._lock = threading.Lock()

    def save(self, data: bytes, ext: str, *, source: str = "upload",
             asset_id=None) -> str:
        with self._lock:
            self.save_started.set()
            if self.release is not None:
                self.release.wait(5.0)
            if self.fail:
                raise OSError("local asset directory not writable")
            ast_id = f"ast_{len(self.saved):032d}"
            self.saved.append((data, ext, source))
            self._blobs[ast_id] = bytes(data)
            return ast_id

    def load(self, asset_id: str):
        return self._blobs.get(asset_id)


class FakeWS:
    def __init__(self) -> None:
        self.frames: list[dict] = []
        self.binary: list[bytes] = []

    async def send_text(self, text: str) -> None:
        self.frames.append(json.loads(text))

    async def send_bytes(self, data: bytes) -> None:
        self.binary.append(data)


class FakeTTS:
    provider = "fake-tts"
    model = "fake-tts-1"
    stream = True
    stream_sample_rate = 1000

    def __init__(self, *, fail_texts: tuple[str, ...] = ()) -> None:
        self.fail_texts = fail_texts
        self.calls: list[str] = []
        self.started: dict[str, threading.Event] = {}

    def _event(self, text: str) -> threading.Event:
        return self.started.setdefault(text, threading.Event())

    def synthesize_stream(self, text: str):
        self.calls.append(text)
        self._event(text).set()
        if any(text.startswith(prefix) for prefix in self.fail_texts):
            raise RuntimeError("tts boom")
        yield b"\x00\x01" * 8

    def synthesize(self, text: str):
        if any(text.startswith(prefix) for prefix in self.fail_texts):
            raise RuntimeError("tts boom")
        return b"\x00\x01" * 8, "wav"


def _params(*, stream: bool = True):
    return SimpleNamespace(
        sentence_min_chars=1,
        soft_flush_idle_s=0.0,
        max_concurrent=2,
        per_sentence_timeout_s=2.0,
        stream=stream,
        stream_sample_rate=1000,
        first_chunk_gap_ms=30,
    )


def _adapter(tmp_path: Path, tts, store, *, stream: bool = True) -> WebAdapter:
    adapter = WebAdapter(
        FakeStorage(tmp_path), asyncio.Queue(), tts_client=tts,
        asset_store=store, speech_params=_params(stream=stream),
        sentence_splitter=split_sentences, sentence_remainder=flush_remainder,
    )
    adapter._caps_table = {"channels": {"web": {"audio": True}}}
    return adapter


def _render(text: str):
    return SimpleNamespace(delta=text, call=None, citations=None)


def _frames(ws: FakeWS, kind: str) -> list[dict]:
    return [frame for frame in ws.frames if frame.get("type") == kind]


def _types(ws: FakeWS) -> list[str]:
    return [frame.get("type") for frame in ws.frames]


def test_first_stable_sentence_starts_tts_before_full_text(tmp_path):
    tts = FakeTTS()

    async def scenario():
        adapter = _adapter(tmp_path, tts, FakeAssetStore())
        ws = FakeWS()
        adapter.hub.register(ws)

        await adapter.render(_render("第一句。"), SID)
        deadline = asyncio.get_running_loop().time() + 2.0
        while "第一句。" not in tts.started and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        first = tts.started.get("第一句。")
        assert first is not None
        assert await asyncio.wait_for(asyncio.to_thread(first.wait, 1.0), 2.0)
        assert not tts.started.get("第二句。", threading.Event()).is_set()
        assert [frame["seq"] for frame in _frames(ws, "audio_done")] in ([], [0])

        await adapter.render(_render("第二句。"), SID)
        assets = await adapter.flush(SID)
        return tts, ws, assets

    tts, ws, assets = asyncio.run(scenario())

    assert tts.calls[:2] == ["第一句。", "第二句。"]
    assert len(_frames(ws, "chunk")) == 2
    assert [frame["seq"] for frame in _frames(ws, "audio_done")] == [0, 1]
    assert [frame["seq"] for frame in _frames(ws, "audio_chunk")] == [0, 1]
    assert [row["seq"] for row in assets or []] == [0, 1]


def test_text_without_sentence_mark_is_submitted_as_single_long_sentence(tmp_path):
    tts = FakeTTS()
    long_text = "这是一段没有句末标点但包含 3.14 和 e.g. 的长文本，直到 flush 才成句"

    async def scenario():
        adapter = _adapter(tmp_path, tts, FakeAssetStore())
        ws = FakeWS()
        adapter.hub.register(ws)
        await adapter.render(_render(long_text), SID)
        assert tts.calls == []  # 未成句：不抢跑
        assets = await adapter.flush(SID)
        return tts, ws, assets

    tts, ws, assets = asyncio.run(scenario())

    assert tts.calls == [long_text]
    assert len(_frames(ws, "audio_done")) == 1
    assert len(assets or []) == 1


def test_single_sentence_failure_keeps_text_and_later_audio(tmp_path):
    tts = FakeTTS(fail_texts=("坏句",))

    async def scenario():
        adapter = _adapter(tmp_path, tts, FakeAssetStore())
        ws = FakeWS()
        adapter.hub.register(ws)
        await adapter.render(_render("坏句。"), SID)
        await adapter.render(_render("好句。"), SID)
        assets = await adapter.flush(SID)
        return ws, assets

    ws, assets = asyncio.run(scenario())

    assert [frame["delta"] for frame in _frames(ws, "chunk")] == ["坏句。", "好句。"]
    assert [frame["seq"] for frame in _frames(ws, "audio_done")] == [1]
    assert [frame["seq"] for frame in _frames(ws, "audio_chunk")] == [1]
    assert [row["seq"] for row in assets or []] == [1]


def test_slow_asset_store_does_not_block_realtime_chunks(tmp_path):
    release = threading.Event()
    store = FakeAssetStore(release=release)
    tts = FakeTTS()

    async def scenario():
        adapter = _adapter(tmp_path, tts, store)
        ws = FakeWS()
        adapter.hub.register(ws)
        await adapter.render(_render("第一句。"), SID)
        flush_task = asyncio.create_task(adapter.flush(SID))

        deadline = asyncio.get_running_loop().time() + 2.0
        while not store.save_started.is_set() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)

        # 存储已阻塞，但实时块 / 句末帧已送达，flush 仍在等异步留档
        assert store.save_started.is_set()
        assert _frames(ws, "audio_chunk")
        assert _frames(ws, "audio_done")
        assert not flush_task.done()

        release.set()
        assets = await asyncio.wait_for(flush_task, 3.0)
        return ws, assets, store

    ws, assets, store = asyncio.run(scenario())

    assert len(store.saved) == 1
    assert len(_frames(ws, "audio")) == 1  # 完整对象异步落账后的回放帧
    assert [row["seq"] for row in assets or []] == [0]


def test_asset_store_failure_only_drops_archive_not_playback_or_text(tmp_path):
    tts = FakeTTS()

    async def scenario():
        adapter = _adapter(tmp_path, tts, FakeAssetStore(fail=True))
        ws = FakeWS()
        adapter.hub.register(ws)
        await adapter.render(_render("第一句。"), SID)
        await adapter.render(_render("第二句。"), SID)
        assets = await adapter.flush(SID)
        return ws, assets

    ws, assets = asyncio.run(scenario())

    assert [frame["delta"] for frame in _frames(ws, "chunk")] == ["第一句。", "第二句。"]
    assert [frame["seq"] for frame in _frames(ws, "audio_chunk")] == [0, 1]
    assert [frame["seq"] for frame in _frames(ws, "audio_done")] == [0, 1]
    assert _frames(ws, "audio") == []       # 不生成伪回放资产
    assert assets is None                    # 未落盘 = 无 delivery 资产引用


def test_tts_failures_emit_one_reason_notice_per_turn_and_keep_text(tmp_path):
    """保护：合成渠道密钥被拒时用户每轮听到一次明确原因，而不是无声失败或句句刷屏。"""
    import httpx

    class _AuthFailTTS(FakeTTS):
        stream = False

        def synthesize(self, text):
            self.calls.append(text)
            request = httpx.Request("POST", "https://tts.example.invalid/synth")
            response = httpx.Response(401, request=request)
            raise httpx.HTTPStatusError("401 unauthorized", request=request, response=response)

    tts = _AuthFailTTS()

    async def scenario():
        adapter = _adapter(tmp_path, tts, FakeAssetStore(), stream=False)
        ws = FakeWS()
        adapter.hub.register(ws)
        await adapter.render(_render("第一句。第二句。第三句。"), SID)
        await adapter.flush(SID)
        await adapter.render(_render("下一轮又一句。"), SID)
        await adapter.flush(SID)
        await asyncio.sleep(0)
        return ws

    ws = asyncio.run(scenario())
    notices = _frames(ws, "speech_notice")
    assert len(notices) == 2, (
        f"第一轮 3 句全败只应提示 1 次、第二轮再提示 1 次（共 2 条），实得 {len(notices)} 条：{notices}"
    )
    for notice in notices:
        assert notice["kind"] == "tts" and notice["code"] == "tts_auth_failed"
        assert ws_contract.frame_spec_errors(notice) == [], f"提示帧不合契约：{notice}"
    assert "".join(f["delta"] for f in _frames(ws, "chunk")) == "第一句。第二句。第三句。下一轮又一句。", (
        "语音播报失败绝不能影响文字回复内容完整投递"
    )
    assert len(_frames(ws, "done")) == 2


def test_tts_unbound_stays_silent_but_bound_unready_notifies(tmp_path):
    """保护：本来就没开语音合成不弹错误；配了语音合成却因密钥没填没启动时要提醒一次原因。"""
    async def scenario():
        adapter = _adapter(tmp_path, None, FakeAssetStore(), stream=False)
        ws = FakeWS()
        adapter.hub.register(ws)
        # 情况一：未绑定 TTS（_tts_unavailable_code 缺省 None）→ 静默
        await adapter.render(_render("纯文字对话。"), SID)
        await adapter.flush(SID)
        silent_count = len(_frames(ws, "speech_notice"))
        # 情况二：绑了 TTS 但密钥未填 → 告知原因
        adapter._tts_unavailable_code = "tts_not_ready"
        adapter._tts_unavailable_detail = "语音合成已绑定「dashscope」，但 API Key 未设置"
        await adapter.render(_render("这次该出声的。"), SID)
        await adapter.flush(SID)
        await asyncio.sleep(0)
        return silent_count, ws

    silent_count, ws = asyncio.run(scenario())
    assert silent_count == 0, "用户没绑定语音合成时不应弹播报错误"
    notices = _frames(ws, "speech_notice")
    assert len(notices) == 1 and notices[0]["code"] == "tts_not_ready"
    assert "API Key" in notices[0]["message"]


def test_tts_store_notice_only_when_sentence_never_played(tmp_path):
    """保护：流式已经出声只是留档没存盘时不误报「无法播放」；整段没播成且存盘失败才报存储原因。"""
    async def scenario():
        # 流式：已出块播放，仅后台留档失败 → 不弹播报失败
        stream_adapter = _adapter(tmp_path / "s", FakeTTS(), FakeAssetStore(fail=True), stream=True)
        stream_ws = FakeWS()
        stream_adapter.hub.register(stream_ws)
        await stream_adapter.render(_render("能出声的句子。"), SID)
        await stream_adapter.flush(SID)

        # 整段：合成出来但存盘失败，客户端拿不到任何音频 → 提示存储失败
        whole_adapter = _adapter(tmp_path / "w", FakeTTS(), FakeAssetStore(fail=True), stream=False)
        whole_ws = FakeWS()
        whole_adapter.hub.register(whole_ws)
        await whole_adapter.render(_render("播不出去的句子。"), SID)
        await whole_adapter.flush(SID)
        await asyncio.sleep(0)
        return stream_ws, whole_ws

    stream_ws, whole_ws = asyncio.run(scenario())
    assert _frames(stream_ws, "speech_notice") == [], "流式已出声的句子不应谎报播报失败"
    whole_notices = _frames(whole_ws, "speech_notice")
    assert [n.get("code") for n in whole_notices] == ["tts_store_failed"]


def test_persisted_assets_can_be_replayed_after_refresh(tmp_path):
    store = FakeAssetStore()
    tts = FakeTTS()

    async def scenario():
        adapter = _adapter(tmp_path, tts, store)
        ws = FakeWS()
        adapter.hub.register(ws)
        await adapter.render(_render("第一句。第二句。"), SID)
        assets = await adapter.flush(SID)
        return assets, store

    assets, store = asyncio.run(scenario())

    assert [row["seq"] for row in assets or []] == [0, 1]
    for row in assets or []:
        blob = store.load(row["asset_id"])
        assert blob is not None
        assert blob[:4] == b"RIFF"
        assert blob[8:12] == b"WAVE"


def test_playback_telemetry_carries_metrics_without_text(tmp_path, monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr("src.adapters.web.log_speech_call",
                        lambda **fields: calls.append(fields))
    tts = FakeTTS()

    async def scenario():
        adapter = _adapter(tmp_path, tts, FakeAssetStore())
        adapter.hub.register(FakeWS())
        await adapter.render(_render("第一句。第二句。"), SID)
        await adapter.flush(SID)

    asyncio.run(scenario())

    playback = [row for row in calls if row.get("kind") == "tts_playback"]
    assert [row["seq"] for row in playback] == [0, 1]
    assert isinstance(playback[0]["first_audio_ms"], (int, float))
    assert playback[1]["first_audio_ms"] is None  # 首音只记本轮第一句
    for row in playback:
        assert "gap_ms" in row and "prefetch_lag_ms" in row
        assert isinstance(row["underrun"], bool)
        assert row["sequence_ok"] is True
    assert "第一句" not in str(playback)
    assert "第二句" not in str(playback)
