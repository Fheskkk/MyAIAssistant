"""storage/file_parser.py ——上传文档解析器：PDF/MD/TXT → ParsedDoc。

我是：storage/ 内的纯解析引擎——bytes 进、ParsedDoc 出，不触库、不产事件、
不理解知识库语义（分档路由与入库归 knowledge 域）。我不是：事件读取路径
（按顺序读取事件归 reader.py）。

契约（冻结）：
    parse(file_bytes: bytes, filename: str) -> ParsedDoc
    ParsedDoc{text: str, title: str, sections: list[(标题, 段落)]}
支持 PDF（pypdf）/ MD（标题层级）/ TXT；解析失败 → **降级返回原始文本片段**
（不直接失败——定策：损坏 PDF 提取原始字节的可打印片段，上游上传 API
不炸）。

降级与红线口径：
- 图片 PDF / 无文本层：提取结果为空即返回空正文 ParsedDoc——不虚构正文
  （不做 OCR， 红线）；备形态（抛带说明异常）由 card 字面容忍-or，
  本实现取主形态（降级返回）。
- 档位判据消费方 = KnowledgeBase.ingest（text 字符数 <4K / 4-20K / >20K，
   三档处理表）——本模块只保证 text 完整保真（TXT 逐字、MD 原文、
  PDF 提取文本按页拼接）。

sections 语义（供中/大档「结构化摘要（标题层级+首句）」消费）：
- MD：标题行（ATX 1-6 级）开新节，(标题文本, 节内正文)；首个标题前的导语
  归 (文档 title, 导语) 节（无导语不产空节）；
- TXT：无标题语义，单节 (title, 全文)；
- PDF：无标题层级，按页切节 (第 N 页, 页文本)——条数即非空页数。
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field

# MD 标题行（ATX 1-6 级，行首 # + 空格；行尾收拢的闭合 # 容忍）
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
# 降级提取：latin-1 视角下连续可打印片段（≥4 字符才收——过滤控制字符噪声）
_PRINTABLE_RUN_RE = re.compile(r"[ -~一-鿿]{4,}")


@dataclass
class ParsedDoc:
    """解析产物（dataclass 字面：三字段冻结）。"""

    text: str
    title: str
    sections: list = field(default_factory=list)  # list[tuple[str, str]]


def _decode(file_bytes: bytes) -> str:
    """bytes → 文本（UTF-8 优先，坏字节替换不炸——TXT/MD 的宽容读面）。"""
    if not file_bytes:
        return ""
    try:
        return file_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return file_bytes.decode("utf-8", errors="replace")


def _stem(filename: str) -> str:
    """文件名 → 标题兜底（去扩展名；无名/裸扩展名回落固定占位）。"""
    name = str(filename or "").strip()
    stem = re.sub(r"\.[A-Za-z0-9]{1,8}$", "", name).strip()
    return stem or "未命名资料"


def _first_sentence(text: str, limit: int = 120) -> str:
    """段落/节正文的首句提取（中档结构化摘要的"首句"半边，纯规则不调 LLM）。"""
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        m = re.search(r"[。！？!?]", s)
        sent = s[: m.end()] if m else s
        return sent[:limit]
    return ""


def _parse_text(file_bytes: bytes, filename: str) -> ParsedDoc:
    """TXT（及未识别扩展名的兜底）：全文保真，单节 (title, 全文)。"""
    text = _decode(file_bytes)
    title = _stem(filename)
    sections = [(title, text)] if text.strip() else []
    return ParsedDoc(text=text, title=title, sections=sections)


def _parse_markdown(file_bytes: bytes, filename: str) -> ParsedDoc:
    """MD：H1 → title；标题层级进 sections（(标题, 段落) 配对，结构化摘要源）。
    首个标题前的导语归导语节——标题位在 H1 未知时占位，扫描终局回填文档 title
    （导语节与 H1 节共享 title 位，标题层级语义不受影响）。"""
    text = _decode(file_bytes)
    title = ""
    sections: list[tuple[str, str]] = []
    current_head: str | None = None
    preamble_at: int | None = None  # 导语节索引（title 未知时占位）
    buf: list[str] = []

    def flush() -> None:
        nonlocal preamble_at
        body = "\n".join(buf).strip()
        buf.clear()
        if current_head is None:
            if body:
                preamble_at = len(sections)
                sections.append(("", body))  # 标题位占位（H1 未现）
        else:
            sections.append((current_head, body))

    for line in text.splitlines():
        m = _HEADING_RE.match(line)
        if m is None:
            buf.append(line)
            continue
        flush()
        head = m.group(2).strip()
        if not title and len(m.group(1)) == 1:
            title = head  # H1 → title（首个）
        current_head = head
    flush()
    title = title or _stem(filename)
    if preamble_at is not None:
        sections[preamble_at] = (title, sections[preamble_at][1])  # 导语节回填 title
    return ParsedDoc(text=text, title=title, sections=sections)


def _parse_pdf(file_bytes: bytes, filename: str) -> ParsedDoc:
    """PDF（pypdf）：逐页提取拼接；无文本层返回空正文（不虚构、不做 OCR）；
    pypdf 解析失败 → 降级原始字节的可打印片段（定策，不直接失败）。"""
    title = _stem(filename)
    try:
        import pypdf
    except ImportError as exc: # 依赖缺失 ≠ 解析失败：给明确说明（的"报错说明"形态）
        raise RuntimeError(
            f"PDF 解析依赖 pypdf 未安装（pyproject dependencies 声明面）：{exc!r}"
        ) from exc
    try:
        reader = pypdf.PdfReader(io.BytesIO(bytes(file_bytes)))
        pages: list[str] = []
        for page in reader.pages:
            try:
                pages.append(page.extract_text() or "")
            except Exception:  # noqa: BLE001 — 单页提取失败不拖垮整档（空页占位）
                pages.append("")
    except Exception:
        return _degrade_raw(file_bytes, title)
    text = "\n".join(pages).strip()
    if not text:
        return ParsedDoc(text="", title=title, sections=[])  # 无文本层：空正文不虚构
    sections = [
        (f"第{i}页", page.strip())
        for i, page in enumerate(pages, start=1)
        if page.strip()
    ]
    return ParsedDoc(text=text, title=title, sections=sections)


def _degrade_raw(file_bytes: bytes, title: str) -> ParsedDoc:
    """降级定策（解析失败 → 原始文本片段，不直接失败）：损坏 PDF 的
    原始字节按 latin-1 视角提取连续可打印片段（ASCII 标记词保真，中文片段
    同样保留）；三字段形保持——上游分档路由依赖。"""
    raw = bytes(file_bytes).decode("latin-1", errors="ignore")
    runs = _PRINTABLE_RUN_RE.findall(raw)
    text = "\n".join(runs)
    sections = [(title, text)] if text.strip() else []
    return ParsedDoc(text=text, title=title, sections=sections)


def parse(file_bytes: bytes, filename: str) -> ParsedDoc:
    """上传文档解析入口（冻结契约：parse(file_bytes, filename) -> ParsedDoc）。

    分派按扩展名（大小写不敏感）：.pdf → pypdf 提取；.md/.markdown → 标题
    层级解析；其余（.txt 与未知类型）按纯文本全文保真。解析失败一律降级
    （损坏 PDF → 可打印片段），不向上抛解析异常。
    """
    name = str(filename or "")
    lower = name.lower()
    data = bytes(file_bytes or b"")
    if lower.endswith(".pdf"):
        return _parse_pdf(data, name)
    if lower.endswith(".md") or lower.endswith(".markdown"):
        return _parse_markdown(data, name)
    return _parse_text(data, name)
