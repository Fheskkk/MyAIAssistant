"""common/media.py ——音视频上传拦截的唯一判定（跨域共用，零依赖）。

知识库上传（新库接口与旧资料接口）都必须在**解析之前**判定「这是音视频」，
否则 `file_parser` 会把容器当成文本降级成乱码入库——那是静默失败，用户看不到
任何原因。本模块只做两件事：扩展名白名单判定 + 魔数嗅探，判定结果给路由层
映射成 415 `unsupported_media`。

我不是什么：不是格式识别服务，不做解码、不读元数据、不判断图片是否合法
（图片仍走 `storage.assets.sniff_image_ext`）。目录摄取的音频（mp3/m4a/wav →
ASR）是既有遗留能力，**不经过本模块**，见
.agent/docs/notes/design/knowledge-libraries-architecture.md §3.8。
"""

from __future__ import annotations

from pathlib import PurePosixPath

# 文档 / 图库接口明确拒收的音视频扩展名（即使字节不是合法容器也拒收，
# 不给解析器降级成乱码的机会）。
MEDIA_EXTS = frozenset({
    # 音频
    "mp3", "m4a", "aac", "wav", "flac", "ogg", "oga", "opus", "wma", "amr",
    "aiff", "aif", "ape", "mid", "midi", "ra", "mka",
    # 视频
    "mp4", "m4v", "mov", "mkv", "webm", "avi", "wmv", "flv", "mpg", "mpeg",
    "ts", "m2ts", "3gp", "3g2", "ogv", "rm", "rmvb", "vob",
})

# 用户能看懂的拒绝文案（产品口径；路由层直接透出，不另拼字符串）。
UNSUPPORTED_MEDIA_MESSAGE = "暂不支持音视频，请先转成文字或图片"

# 魔数前缀 → 容器族。命中任一即按音视频拒绝。
_MAGIC_PREFIXES: tuple[tuple[bytes, str], ...] = (
    (b"ID3", "audio"),              # MP3（带 ID3v2 标签）
    (b"OggS", "audio"),             # Ogg / Opus / Vorbis
    (b"fLaC", "audio"),             # FLAC
    (b"MThd", "audio"),             # MIDI
    (b"#!AMR", "audio"),            # AMR
    (b"\x1aE\xdf\xa3", "video"),    # Matroska / WebM
    (b"FLV", "video"),              # Flash Video
    (b"\x00\x00\x01\xba", "video"),  # MPEG-PS
    (b"\x00\x00\x01\xb3", "video"),  # MPEG-1/2 视频序列头
)

# RIFF 容器要再看 8..12 字节的子类型：WAVE 是音频，AVI 是视频，
# WEBP 是图片（放行——图片由图片路径自己判定）。
_RIFF_SUBTYPES = {b"WAVE": "audio", b"AVI ": "video", b"AVI\x00": "video"}

# ISO BMFF（MP4/MOV/M4A/3GP）：4..8 字节为 "ftyp"，品牌区分音频/视频。
_FTYP_BRANDS = frozenset({
    b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1",
    b"dash", b"M4V ", b"M4VH", b"M4VP", b"qt  ", b"3gp4", b"3gp5", b"3g2a",
    b"M4A ", b"M4B ", b"f4v ", b"MSNV",
})


def ext_of(filename: str) -> str:
    """扩展名（小写、不含点）；空文件名返回空串。"""
    return PurePosixPath(str(filename or "")).suffix.lower().lstrip(".")


def sniff_media_kind(data: bytes) -> str | None:
    """魔数嗅探：返回 ``"audio"`` / ``"video"``，非音视频返回 ``None``。

    只认容器头，不做完整解析；识别不了的字节返回 None（后续由扩展名白名单
    与解析器各自把关）。
    """
    head = bytes(data or b"")[:32]
    if not head:
        return None
    if head[:4] == b"RIFF":
        return _RIFF_SUBTYPES.get(head[8:12])
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"M4A ", b"M4B "):
            return "audio"
        return "video" if brand in _FTYP_BRANDS else None
    # WAV / AVI 的 RIFF 头已在上方处理；MP3 裸帧（0xFFF?）按音频处理。
    if head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return "audio"
    for prefix, kind in _MAGIC_PREFIXES:
        if head.startswith(prefix):
            return kind
    return None


def is_media_upload(filename: str, data: bytes) -> bool:
    """上传是否属于「音视频」：扩展名命中或魔数命中任一即 True。"""
    return ext_of(filename) in MEDIA_EXTS or sniff_media_kind(data) is not None


__all__ = [
    "MEDIA_EXTS",
    "UNSUPPORTED_MEDIA_MESSAGE",
    "ext_of",
    "is_media_upload",
    "sniff_media_kind",
]
