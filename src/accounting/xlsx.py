"""极简 XLSX 读取与模板生成：只支持首个工作表，不依赖 openpyxl。

xlsx 本质是 ZIP + XML。这里仅解析共享字符串、内联字符串和数值单元格，
不执行公式/宏，也不解析外部实体；上传大小与解压规模由调用方和本模块共同限制。
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree as ET

from src.accounting.service import AccountingError

MAX_XLSX_ENTRIES = 64
MAX_XLSX_UNCOMPRESSED = 20 * 1024 * 1024
_XML_DECL_PREFIXES = (b"<!DOCTYPE", b"<!ENTITY")
_NS_MAIN = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_NS_REL_DOC = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_NS_REL_PKG = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_CELL_REF_RE = re.compile(r"^([A-Z]+)", re.IGNORECASE)


@dataclass(frozen=True)
class XlsxCell:
    text: str
    numeric: bool = False


def _parse_xml(raw: bytes) -> ET.Element:
    # XML 本身不需要 DTD；直接拒绝可声明实体的文档，避免实体展开风险。
    if any(marker in raw for marker in _XML_DECL_PREFIXES):
        raise AccountingError("XLSX 不得包含 DTD 或实体声明")
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise AccountingError("XLSX 的 XML 内容损坏") from exc


def _column_index(ref: str) -> int:
    match = _CELL_REF_RE.match(ref or "")
    if not match:
        return 0
    result = 0
    for char in match.group(1).upper():
        result = result * 26 + (ord(char) - ord("A") + 1)
    return max(result - 1, 0)


def _cell_text(cell: ET.Element, shared: list[str]) -> tuple[str, bool]:
    cell_type = cell.attrib.get("t", "")
    if cell_type == "inlineStr":
        text = "".join(node.text or "" for node in cell.iter(f"{_NS_MAIN}t"))
        return text, False
    value_node = cell.find(f"{_NS_MAIN}v")
    raw = value_node.text if value_node is not None and value_node.text is not None else ""
    if cell_type == "s":
        try:
            return shared[int(raw)], False
        except (ValueError, IndexError):
            return "", False
    if cell_type == "b":
        return ("1" if raw.strip() == "1" else "0"), True
    return raw, cell_type not in ("str", "e")


def _read_shared_strings(raw: bytes | None) -> list[str]:
    if raw is None:
        return []
    root = _parse_xml(raw)
    result: list[str] = []
    for item in root.findall(f"{_NS_MAIN}si"):
        result.append("".join(node.text or "" for node in item.iter(f"{_NS_MAIN}t")))
    return result


def _first_sheet_path(workbook: bytes | None, rels: bytes | None,
                      names: list[str]) -> str | None:
    if workbook is not None:
        root = _parse_xml(workbook)
        sheet = root.find(f"{_NS_MAIN}sheets/{_NS_MAIN}sheet")
        rel_id = sheet.attrib.get(f"{_NS_REL_DOC}id") if sheet is not None else None
        if rel_id and rels is not None:
            rel_root = _parse_xml(rels)
            for relationship in rel_root.findall(f"{_NS_REL_PKG}Relationship"):
                if relationship.attrib.get("Id") != rel_id:
                    continue
                target = relationship.attrib.get("Target", "")
                path = target.lstrip("/")
                if not path.startswith("xl/"):
                    path = "xl/" + path
                path = path.replace("../", "")
                if path in names:
                    return path
    for candidate in ("xl/worksheets/sheet1.xml",):
        if candidate in names:
            return candidate
    return next((name for name in names
                 if name.startswith("xl/worksheets/") and name.endswith(".xml")), None)


def read_first_sheet(content: bytes) -> list[tuple[int, list[XlsxCell]]]:
    """返回 (物理行号, 单元格列表)；空行保留行号但不产生数据行。"""
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise AccountingError("XLSX 文件损坏或不是有效的 .xlsx") from exc

    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_XLSX_ENTRIES:
            raise AccountingError("XLSX 条目过多")
        if sum(info.file_size for info in infos) > MAX_XLSX_UNCOMPRESSED:
            raise AccountingError("XLSX 解压后超过 20MB 上限")
        files: dict[str, bytes] = {}
        try:
            for info in infos:
                if info.is_dir():
                    continue
                raw = archive.read(info)
                if len(raw) > MAX_XLSX_UNCOMPRESSED:
                    raise AccountingError("XLSX 单个条目超过 20MB 上限")
                files[info.filename] = raw
        except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
            raise AccountingError("XLSX 压缩内容无法读取") from exc

    shared = _read_shared_strings(files.get("xl/sharedStrings.xml"))
    path = _first_sheet_path(
        files.get("xl/workbook.xml"), files.get("xl/_rels/workbook.xml.rels"),
        list(files))
    if path is None or path not in files:
        return []
    root = _parse_xml(files[path])
    rows: list[tuple[int, list[XlsxCell]]] = []
    fallback_number = 0
    for row in root.findall(f"{_NS_MAIN}sheetData/{_NS_MAIN}row"):
        fallback_number += 1
        try:
            row_number = int(row.attrib.get("r", fallback_number))
        except ValueError:
            row_number = fallback_number
        cells: list[XlsxCell] = []
        for cell in row.findall(f"{_NS_MAIN}c"):
            index = _column_index(cell.attrib.get("r", ""))
            while len(cells) <= index:
                cells.append(XlsxCell(""))
            text, numeric = _cell_text(cell, shared)
            cells[index] = XlsxCell(text, numeric)
        rows.append((row_number, cells))
    return rows


def excel_serial_to_iso(value: object) -> str:
    """Excel 1900 日期系统序列号 -> ISO 日期；1899-12-30 基准兼容其闰年缺陷。"""
    try:
        serial = Decimal(str(value).strip())
        if not serial.is_finite():
            raise InvalidOperation
        days = int(serial)
        result = date(1899, 12, 30) + timedelta(days=days)
    except (InvalidOperation, ValueError, OverflowError) as exc:
        raise AccountingError(f"XLSX 日期序列号无法识别：{value!r}") from exc
    return result.isoformat()


def numeric_amount_text(value: object) -> str:
    """数值单元格允许 Excel 浮点尾差，按分四舍五入；文本金额仍走严格校验。"""
    try:
        amount = Decimal(str(value).strip())
        if not amount.is_finite():
            raise InvalidOperation
        return format(amount.quantize(Decimal("0.01")), "f")
    except (InvalidOperation, ValueError) as exc:
        raise AccountingError(f"XLSX 金额无法识别：{value!r}") from exc


def _xml_escape(value: str) -> str:
    return (value.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _inline_cell(ref: str, value: str) -> str:
    return (f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">'
            f"{_xml_escape(value)}</t></is></c>")


def write_xlsx_template() -> bytes:
    """生成六列表头和一行示例；全部用内联字符串，避免共享字符串表。"""
    headers = ["日期", "类型", "一级分类", "二级分类", "金额(元)", "备注"]
    example = ["2026-12-05", "支出", "饮食", "餐饮", "25.80", "午饭"]
    rows = []
    for row_number, values in enumerate((headers, example), start=1):
        cells = "".join(
            _inline_cell(f"{chr(65 + index)}{row_number}", value)
            for index, value in enumerate(values))
        rows.append(f'<row r="{row_number}">{cells}</row>')
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<worksheet xmlns="{_NS_MAIN[1:-1]}"><sheetData>{"".join(rows)}</sheetData>'
        "</worksheet>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<workbook xmlns="{_NS_MAIN[1:-1]}" xmlns:r="{_NS_REL_DOC[1:-1]}">'
        '<sheets><sheet name="账目" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_REL_PKG[1:-1]}">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>'
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<Relationships xmlns="{_NS_REL_PKG[1:-1]}">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" '
        'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    )
    parts = {
        "[Content_Types].xml": content_types,
        "_rels/.rels": root_rels,
        "xl/workbook.xml": workbook,
        "xl/_rels/workbook.xml.rels": workbook_rels,
        "xl/worksheets/sheet1.xml": sheet,
    }
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, text in parts.items():
            archive.writestr(name, text.encode("utf-8"))
    return output.getvalue()
