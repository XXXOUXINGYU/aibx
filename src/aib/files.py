"""
多格式本地与内存文件预处理管线（兼容 Python 3.7+，脱离 Harness 穿透任意中转站）。

支持的输入形式：
- 本地文件路径：str / pathlib.Path
- 内存字节流或文件对象元组：(filename, bytes | bytearray | BytesIO | file-like)
- 网络图片 URL：以 http:// 或 https:// 开头的字符串

支持的主流文件类型：
- 图片：.png / .jpg / .jpeg / .webp / .gif / .bmp -> Base64 内联图片块
- PDF：.pdf -> 原生 Base64 文档块 或 pypdf 本地文本提取（纯内存解析）
- Word：.docx -> 标准库 OOXML 解析（支持内容控件 SDT、跳过删除修订与重复文本框副本）
- Excel / 表格：.xlsx / .csv / .tsv -> 标准库 OOXML / CSV 解析转 Markdown 表格（支持大表行数保护）
- PowerPoint：.pptx -> 标准库 OOXML 按页提取幻灯片文本
- 纯文本 / 代码：.txt / .md / .json / .yaml / .py / .sql / .log 等（自适应 UTF-8 / GB18030）
"""

import base64
import csv
import io
import mimetypes
import posixpath
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Optional, Tuple, Union
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
import zipfile


# 允许的文件入参类型：路径、URL 或 (文件名, 字节/文件流) 元组
FileInput = Union[str, Path, Tuple[str, Union[bytes, bytearray, BinaryIO]]]

# 默认安全护栏配置
DEFAULT_MAX_FILE_SIZE_MB = 30.0
DEFAULT_MAX_TABLE_ROWS = 1000

# 常见后缀到标准 MIME 的确定性映射（避免 Windows 注册表缺失导致识别错误）
MIME_OVERRIDES: Dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".pdf": "application/pdf",
    ".mp3": "audio/mp3",
    ".wav": "audio/wav",
}

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
AUDIO_EXTENSIONS = {".mp3", ".wav"}

TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".rst", ".json", ".jsonl",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env",
    ".xml", ".html", ".htm", ".css", ".js", ".jsx", ".ts", ".tsx",
    ".py", ".java", ".c", ".cpp", ".h", ".hpp", ".cs", ".go", ".rs",
    ".rb", ".php", ".swift", ".kt", ".scala", ".sql", ".sh", ".bash",
    ".bat", ".ps1", ".log", ".tex", ".vue", ".svelte",
}

BINARY_REJECT_EXTENSIONS = {
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".iso",
    ".pyc", ".pyo", ".pyd", ".class", ".jar", ".whl",
}

OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ZIP_MAGIC = b"PK\x03\x04"


@dataclass
class PreparedFile:
    """预处理后的统一文件中间表示。"""

    kind: str  # "image" | "image_url" | "pdf" | "audio" | "text"
    filename: str
    mime_type: str
    path: Optional[Path] = None
    base64_data: Optional[str] = None
    text_content: Optional[str] = None
    url: Optional[str] = None
    raw_bytes: Optional[bytes] = None

    def to_tagged_text(self) -> str:
        """将文本类文件内容包装为清晰的文件名标签块。"""
        body = self.text_content or ""
        return '<file name="{0}">\n{1}\n</file>'.format(self.filename, body)


def guess_mime_type(name_or_path: Union[str, Path]) -> str:
    """推断文件名的标准 MIME 类型。"""
    ext = Path(str(name_or_path)).suffix.lower()
    if ext in MIME_OVERRIDES:
        return MIME_OVERRIDES[ext]
    guessed, _ = mimetypes.guess_type(str(name_or_path))
    return guessed or "application/octet-stream"


def decode_text_bytes(raw: bytes) -> str:
    """
    自适应解码已知文本文件的字节流。

    依次尝试 utf-8-sig -> utf-8 -> gb18030，解决中文 Windows 下 GBK/ANSI 文本乱码问题。
    """
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _try_decode_unknown_as_text(raw: bytes) -> Optional[str]:
    """
    严格检测未知后缀文件是否为可读纯文本文件。

    拒绝包含空字节或大量不可打印控制字符的二进制流（避免小体积压缩/二进制文件被误解码为乱码）。
    """
    if not raw:
        return ""
    if b"\x00" in raw[:8192]:
        return None

    decoded: Optional[str] = None
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            decoded = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue

    if decoded is None:
        return None

    sample = decoded[:4096]
    if not sample:
        return decoded

    allowed_ctrl = {"\n", "\r", "\t", "\f", "\b"}
    bad_ctrl_count = sum(1 for ch in sample if ord(ch) < 32 and ch not in allowed_ctrl)
    if bad_ctrl_count / float(len(sample)) > 0.02:
        return None
    return decoded


def _format_markdown_table(
    rows: List[List[str]],
    max_rows: Optional[int] = None,
) -> str:
    """
    将二维字符串列表格式化为紧凑的 Markdown 表格。

    若传入 max_rows 且非空总行数超出上限，则保留前 max_rows 行并在末尾附注截断说明。
    """
    cleaned_rows: List[List[str]] = []
    max_cols = 0
    for row in rows:
        normalized = [
            cell.replace("\r\n", " ").replace("\n", " ").replace("|", "\\|").strip()
            for cell in row
        ]
        if any(normalized):
            cleaned_rows.append(normalized)
            if len(normalized) > max_cols:
                max_cols = len(normalized)

    if not cleaned_rows or max_cols == 0:
        return ""

    total_rows = len(cleaned_rows)
    truncated_count = 0
    if max_rows is not None and max_rows > 0 and total_rows > max_rows:
        truncated_count = total_rows - max_rows
        cleaned_rows = cleaned_rows[:max_rows]

    padded = [r + [""] * (max_cols - len(r)) for r in cleaned_rows]
    header = "| " + " | ".join(padded[0]) + " |"
    divider = "| " + " | ".join(["---"] * max_cols) + " |"
    lines = [header, divider]
    for r in padded[1:]:
        lines.append("| " + " | ".join(r) + " |")

    result = "\n".join(lines)
    if truncated_count > 0:
        result += (
            "\n\n[注意：该表共 {0} 行，已按 max_table_rows={1} 截断，剩余 {2} 行已省略]".format(
                total_rows, max_rows, truncated_count
            )
        )
    return result


def _local_tag(tag: str) -> str:
    """剥离 XML 命名空间前缀，获取本地标签名。"""
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def extract_docx_text_from_bytes(raw_bytes: bytes, filename: str = "document.docx") -> str:
    """
    从字节流中解析 .docx 文件，按原始排版顺序提取段落与表格。

    支持现代 Word 内容控件 (<w:sdt>)，并自动跳过删除修订 (<w:del>) 与兼容副本 (<mc:Fallback>)。
    """
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            if "word/document.xml" not in zf.namelist():
                raise ValueError("无效的 .docx 文件：缺少 word/document.xml")
            xml_bytes = zf.read("word/document.xml")
    except zipfile.BadZipFile as exc:
        raise ValueError("无法解析 Word 文件 '{0}'：文件不是有效的 .docx (ZIP) 格式".format(filename)) from exc

    root = ET.fromstring(xml_bytes)
    skip_tags = {"Fallback", "del", "instrText"}

    def _collect_inline_text(node: ET.Element, out_parts: List[str]) -> None:
        lname = _local_tag(node.tag)
        if lname in skip_tags:
            return
        if lname == "t" and node.text:
            out_parts.append(node.text)
            return
        if lname == "tab":
            out_parts.append("\t")
            return
        if lname in ("br", "cr"):
            out_parts.append("\n")
            return
        for child in node:
            _collect_inline_text(child, out_parts)

    def _extract_paragraph(p_elem: ET.Element) -> str:
        parts: List[str] = []
        _collect_inline_text(p_elem, parts)
        return "".join(parts).strip()

    def _extract_table(tbl_elem: ET.Element) -> str:
        table_rows: List[List[str]] = []
        for child in tbl_elem:
            row_tag = _local_tag(child.tag)
            if row_tag in skip_tags:
                continue
            if row_tag == "tr":
                row_cells: List[str] = []
                for tc in child:
                    if _local_tag(tc.tag) == "tc":
                        cell_blocks: List[str] = []
                        _walk_blocks(tc, cell_blocks)
                        row_cells.append(" ".join(b for b in cell_blocks if b))
                if row_cells:
                    table_rows.append(row_cells)
        return _format_markdown_table(table_rows)

    def _walk_blocks(container: ET.Element, out_blocks: List[str]) -> None:
        for child in container:
            lname = _local_tag(child.tag)
            if lname in skip_tags:
                continue
            if lname == "p":
                para_text = _extract_paragraph(child)
                if para_text:
                    out_blocks.append(para_text)
            elif lname == "tbl":
                tbl_md = _extract_table(child)
                if tbl_md:
                    out_blocks.append(tbl_md)
            else:
                _walk_blocks(child, out_blocks)

    blocks: List[str] = []
    body_elem = None
    for child in root:
        if _local_tag(child.tag) == "body":
            body_elem = child
            break
    _walk_blocks(body_elem if body_elem is not None else root, blocks)
    return "\n\n".join(blocks)


def extract_docx_text(path: Path) -> str:
    """使用 Python 标准库从磁盘路径解析 .docx 文件。"""
    resolved = Path(path)
    return extract_docx_text_from_bytes(resolved.read_bytes(), filename=resolved.name)


def _col_ref_to_index(cell_ref: str) -> Optional[int]:
    """将 Excel 单元格引用（如 'C12' 或 'AA5'）转换为 0 基列索引。"""
    letters = []
    for ch in cell_ref:
        if "A" <= ch <= "Z":
            letters.append(ch)
        elif "a" <= ch <= "z":
            letters.append(ch.upper())
        else:
            break
    if not letters:
        return None
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _resolve_opc_target(base_dir: str, target: str) -> str:
    """按 OPC 规范解析关系路径（兼容前导 '/' 与相对 '../' 路径）。"""
    normalized = target.replace("\\", "/").strip()
    if normalized.startswith("/"):
        return posixpath.normpath(normalized.lstrip("/"))
    return posixpath.normpath(posixpath.join(base_dir, normalized))


def extract_xlsx_text_from_bytes(
    raw_bytes: bytes,
    filename: str = "workbook.xlsx",
    max_table_rows: Optional[int] = DEFAULT_MAX_TABLE_ROWS,
) -> str:
    """
    从字节流中解析 .xlsx 工作簿，将所有非空工作表转换为 Markdown 表格。
    """
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            names = set(zf.namelist())
            if "xl/workbook.xml" not in names:
                raise ValueError("无效的 .xlsx 文件：缺少 xl/workbook.xml")

            shared_strings: List[str] = []
            if "xl/sharedStrings.xml" in names:
                ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in ss_root:
                    if _local_tag(si.tag) == "si":
                        fragments = [
                            t.text for t in si.iter()
                            if _local_tag(t.tag) == "t" and t.text
                        ]
                        shared_strings.append("".join(fragments))

            rel_map: Dict[str, str] = {}
            rels_path = "xl/_rels/workbook.xml.rels"
            if rels_path in names:
                rels_root = ET.fromstring(zf.read(rels_path))
                for rel in rels_root:
                    rid = rel.attrib.get("Id")
                    target = rel.attrib.get("Target", "")
                    if rid and target:
                        rel_map[rid] = _resolve_opc_target("xl", target)

            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            sheet_entries: List[Tuple[str, str]] = []
            sheet_idx = 1
            for elem in wb_root.iter():
                if _local_tag(elem.tag) == "sheet":
                    sheet_name = elem.attrib.get("name", "Sheet{0}".format(sheet_idx))
                    rid = None
                    for k, v in elem.attrib.items():
                        if k.endswith("}id") or k == "r:id":
                            rid = v
                            break
                    xml_target = rel_map.get(rid or "", "xl/worksheets/sheet{0}.xml".format(sheet_idx))
                    if xml_target in names:
                        sheet_entries.append((sheet_name, xml_target))
                    sheet_idx += 1

            sheet_outputs: List[str] = []
            for sheet_name, xml_target in sheet_entries:
                ws_root = ET.fromstring(zf.read(xml_target))
                rows_data: List[List[str]] = []

                for elem in ws_root.iter():
                    if _local_tag(elem.tag) != "row":
                        continue
                    row_cells: List[str] = []
                    for c_elem in elem:
                        if _local_tag(c_elem.tag) != "c":
                            continue
                        cell_ref = c_elem.attrib.get("r", "")
                        col_idx = _col_ref_to_index(cell_ref)
                        cell_type = c_elem.attrib.get("t", "")

                        val_text = ""
                        if cell_type == "inlineStr":
                            t_parts = [
                                sub.text for sub in c_elem.iter()
                                if _local_tag(sub.tag) == "t" and sub.text
                            ]
                            val_text = "".join(t_parts)
                        else:
                            v_elem = None
                            for sub in c_elem:
                                if _local_tag(sub.tag) == "v":
                                    v_elem = sub
                                    break
                            raw_val = (
                                v_elem.text.strip()
                                if (v_elem is not None and v_elem.text is not None)
                                else ""
                            )
                            if cell_type == "s" and raw_val.isdigit():
                                s_idx = int(raw_val)
                                if 0 <= s_idx < len(shared_strings):
                                    val_text = shared_strings[s_idx]
                                else:
                                    val_text = raw_val
                            elif cell_type == "b":
                                val_text = "TRUE" if raw_val == "1" else "FALSE"
                            else:
                                val_text = raw_val

                        if col_idx is not None:
                            while len(row_cells) < col_idx:
                                row_cells.append("")
                            if col_idx == len(row_cells):
                                row_cells.append(val_text)
                            else:
                                row_cells[col_idx] = val_text
                        else:
                            row_cells.append(val_text)

                    if any(cell.strip() for cell in row_cells):
                        rows_data.append(row_cells)

                md_table = _format_markdown_table(rows_data, max_rows=max_table_rows)
                if md_table:
                    sheet_outputs.append("### Sheet: {0}\n{1}".format(sheet_name, md_table))

            return "\n\n".join(sheet_outputs)
    except zipfile.BadZipFile as exc:
        raise ValueError("无法解析 Excel 文件 '{0}'：文件不是有效的 .xlsx (ZIP) 格式".format(filename)) from exc


def extract_xlsx_text(
    path: Path,
    max_table_rows: Optional[int] = DEFAULT_MAX_TABLE_ROWS,
) -> str:
    """使用 Python 标准库从磁盘路径解析 .xlsx 工作簿。"""
    resolved = Path(path)
    return extract_xlsx_text_from_bytes(
        resolved.read_bytes(),
        filename=resolved.name,
        max_table_rows=max_table_rows,
    )


def extract_pptx_text_from_bytes(raw_bytes: bytes, filename: str = "slides.pptx") -> str:
    """使用 Python 标准库从字节流中按幻灯片顺序提取 .pptx 文本内容。"""
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as zf:
            slide_files: List[Tuple[int, str]] = []
            for name in zf.namelist():
                match = re.match(r"^ppt/slides/slide(\d+)\.xml$", name)
                if match:
                    slide_files.append((int(match.group(1)), name))
            slide_files.sort(key=lambda item: item[0])

            slides_out: List[str] = []
            for slide_num, slide_xml_name in slide_files:
                s_root = ET.fromstring(zf.read(slide_xml_name))
                paras: List[str] = []
                for elem in s_root.iter():
                    if _local_tag(elem.tag) == "p":
                        runs = [
                            sub.text for sub in elem.iter()
                            if _local_tag(sub.tag) == "t" and sub.text
                        ]
                        line = "".join(runs).strip()
                        if line:
                            paras.append(line)
                if paras:
                    slides_out.append("[Slide {0}]\n{1}".format(slide_num, "\n".join(paras)))
            return "\n\n".join(slides_out)
    except zipfile.BadZipFile as exc:
        raise ValueError("无法解析 PPT 文件 '{0}'：文件不是有效的 .pptx (ZIP) 格式".format(filename)) from exc


def extract_pptx_text(path: Path) -> str:
    """使用 Python 标准库从磁盘路径解析 .pptx 文件。"""
    resolved = Path(path)
    return extract_pptx_text_from_bytes(resolved.read_bytes(), filename=resolved.name)


def extract_csv_text(
    raw: bytes,
    delimiter: str = ",",
    max_table_rows: Optional[int] = DEFAULT_MAX_TABLE_ROWS,
) -> str:
    """解析 CSV / TSV 字节流并转换为 Markdown 表格（支持大表行数保护）。"""
    text = decode_text_bytes(raw)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = [list(row) for row in reader]
    md = _format_markdown_table(rows, max_rows=max_table_rows)
    return md if md else text


def extract_pdf_text_from_bytes(raw_bytes: bytes) -> str:
    """使用 pypdf 从内存字节流按页提取 PDF 文本内容。"""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(raw_bytes))
    pages_out: List[str] = []
    for idx, page in enumerate(reader.pages, start=1):
        page_text = (page.extract_text() or "").strip()
        if page_text:
            pages_out.append("[Page {0}]\n{1}".format(idx, page_text))
    return "\n\n".join(pages_out)


def extract_pdf_text(path: Path) -> str:
    """使用 pypdf 从磁盘路径按页提取 PDF 文本内容。"""
    return extract_pdf_text_from_bytes(Path(path).read_bytes())


def _check_file_size(byte_size: int, filename: str, max_file_size_mb: Optional[float]) -> None:
    """前置校验文件体积，防止超大文件引发内存暴涨或网关 HTTP 413 拒绝。"""
    if max_file_size_mb is None or max_file_size_mb <= 0:
        return
    max_bytes = int(max_file_size_mb * 1024 * 1024)
    if byte_size > max_bytes:
        actual_mb = byte_size / (1024.0 * 1024.0)
        raise ValueError(
            "File '{0}' size ({1:.2f} MB) exceeds max_file_size_mb limit ({2} MB). "
            "Pass a larger max_file_size_mb or None to override.".format(
                filename, actual_mb, max_file_size_mb
            )
        )


def _is_http_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    lower = value.strip().lower()
    return lower.startswith("http://") or lower.startswith("https://")


def _prepare_from_bytes(
    filename: str,
    raw_bytes: bytes,
    pdf_mode: str = "auto",
    max_file_size_mb: Optional[float] = DEFAULT_MAX_FILE_SIZE_MB,
    max_table_rows: Optional[int] = DEFAULT_MAX_TABLE_ROWS,
    resolved_path: Optional[Path] = None,
) -> PreparedFile:
    """统一的字节级文件解析与编码分发器（磁盘文件与内存流共用）。"""
    _check_file_size(len(raw_bytes), filename, max_file_size_mb)

    ext = Path(filename).suffix.lower()
    mime_type = guess_mime_type(filename)

    # 1. 图片类
    if ext in IMAGE_EXTENSIONS or mime_type.startswith("image/"):
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        return PreparedFile(
            kind="image",
            filename=filename,
            mime_type=mime_type,
            path=resolved_path,
            base64_data=b64,
        )

    # 2. 音频类
    if ext in AUDIO_EXTENSIONS or mime_type.startswith("audio/"):
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        return PreparedFile(
            kind="audio",
            filename=filename,
            mime_type=mime_type,
            path=resolved_path,
            base64_data=b64,
        )

    # 3. PDF 文档
    if ext == ".pdf" or mime_type == "application/pdf":
        if pdf_mode not in ("auto", "base64", "text"):
            raise ValueError("Invalid pdf_mode '{0}'. Must be 'auto', 'base64', or 'text'.".format(pdf_mode))
        if pdf_mode == "text":
            extracted = extract_pdf_text_from_bytes(raw_bytes)
            return PreparedFile(
                kind="text",
                filename=filename,
                mime_type="text/plain",
                path=resolved_path,
                text_content=extracted,
            )
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        return PreparedFile(
            kind="pdf",
            filename=filename,
            mime_type="application/pdf",
            path=resolved_path,
            base64_data=b64,
            raw_bytes=raw_bytes,
        )

    # 4. Word 文档 (.docx / .doc)
    if ext == ".docx":
        return PreparedFile(
            kind="text",
            filename=filename,
            mime_type="text/plain",
            path=resolved_path,
            text_content=extract_docx_text_from_bytes(raw_bytes, filename=filename),
        )
    if ext == ".doc":
        if raw_bytes.startswith(ZIP_MAGIC):
            return PreparedFile(
                kind="text",
                filename=filename,
                mime_type="text/plain",
                path=resolved_path,
                text_content=extract_docx_text_from_bytes(raw_bytes, filename=filename),
            )
        if raw_bytes.startswith(OLE2_MAGIC):
            raise ValueError(
                "暂不支持旧版二进制 .doc 格式 ('{0}')，请先将其另存为 .docx 或 .pdf 格式。".format(filename)
            )
        return PreparedFile(
            kind="text",
            filename=filename,
            mime_type="text/plain",
            path=resolved_path,
            text_content=decode_text_bytes(raw_bytes),
        )

    # 5. Excel、PPT 与结构化表格 (.xlsx / .xls / .pptx / .csv / .tsv)
    if ext == ".xlsx":
        return PreparedFile(
            kind="text",
            filename=filename,
            mime_type="text/plain",
            path=resolved_path,
            text_content=extract_xlsx_text_from_bytes(
                raw_bytes,
                filename=filename,
                max_table_rows=max_table_rows,
            ),
        )
    if ext == ".xls":
        if raw_bytes.startswith(ZIP_MAGIC):
            return PreparedFile(
                kind="text",
                filename=filename,
                mime_type="text/plain",
                path=resolved_path,
                text_content=extract_xlsx_text_from_bytes(
                    raw_bytes,
                    filename=filename,
                    max_table_rows=max_table_rows,
                ),
            )
        if raw_bytes.startswith(OLE2_MAGIC):
            raise ValueError(
                "暂不支持旧版二进制 .xls 格式 ('{0}')，请先将其另存为 .xlsx 或 .csv 格式。".format(filename)
            )
        return PreparedFile(
            kind="text",
            filename=filename,
            mime_type="text/plain",
            path=resolved_path,
            text_content=decode_text_bytes(raw_bytes),
        )
    if ext == ".pptx":
        return PreparedFile(
            kind="text",
            filename=filename,
            mime_type="text/plain",
            path=resolved_path,
            text_content=extract_pptx_text_from_bytes(raw_bytes, filename=filename),
        )
    if ext == ".ppt":
        if raw_bytes.startswith(ZIP_MAGIC):
            return PreparedFile(
                kind="text",
                filename=filename,
                mime_type="text/plain",
                path=resolved_path,
                text_content=extract_pptx_text_from_bytes(raw_bytes, filename=filename),
            )
        raise ValueError(
            "暂不支持旧版二进制 .ppt 格式 ('{0}')，请先将其另存为 .pptx 或 .pdf 格式。".format(filename)
        )
    if ext == ".csv":
        return PreparedFile(
            kind="text",
            filename=filename,
            mime_type="text/csv",
            path=resolved_path,
            text_content=extract_csv_text(raw_bytes, delimiter=",", max_table_rows=max_table_rows),
        )
    if ext == ".tsv":
        return PreparedFile(
            kind="text",
            filename=filename,
            mime_type="text/tab-separated-values",
            path=resolved_path,
            text_content=extract_csv_text(raw_bytes, delimiter="\t", max_table_rows=max_table_rows),
        )

    # 6. 拦截明确的压缩包/可执行二进制后缀
    if ext in BINARY_REJECT_EXTENSIONS:
        raise ValueError(
            "Unsupported binary file format: '{0}'. Supported formats: images, pdf, docx, xlsx, pptx, csv, txt/code.".format(
                filename
            )
        )

    # 7. 已知文本后缀直接自适应解码；未知后缀须通过严格可读文本校验
    if ext in TEXT_EXTENSIONS:
        return PreparedFile(
            kind="text",
            filename=filename,
            mime_type="text/plain",
            path=resolved_path,
            text_content=decode_text_bytes(raw_bytes),
        )

    strict_text = _try_decode_unknown_as_text(raw_bytes)
    if strict_text is not None:
        return PreparedFile(
            kind="text",
            filename=filename,
            mime_type="text/plain",
            path=resolved_path,
            text_content=strict_text,
        )

    raise ValueError(
        "Unsupported binary file format: '{0}'. Supported formats: images, pdf, docx, xlsx, pptx, csv, txt/code.".format(
            filename
        )
    )


def prepare_file(
    file_input: FileInput,
    pdf_mode: str = "auto",
    max_file_size_mb: Optional[float] = DEFAULT_MAX_FILE_SIZE_MB,
    max_table_rows: Optional[int] = DEFAULT_MAX_TABLE_ROWS,
) -> PreparedFile:
    """
    校验并预处理单个文件输入。

    Args:
        file_input: 支持三种形态：
            1. 本地文件路径（str 或 pathlib.Path）
            2. 内存字节流元组 (filename, bytes | bytearray | BytesIO | file-like)
            3. 网络图片 URL（http:// 或 https:// 开头）
        pdf_mode: PDF 处理策略（'auto' | 'base64' | 'text'）。
        max_file_size_mb: 最大允许文件大小（MB），默认 30MB；传 None 不限。
        max_table_rows: Excel / CSV 单表最大保留行数，默认 1000；传 None 不限。
    """
    # 形态 1：内存字节流或类文件对象元组 (filename, bytes | BytesIO)
    if isinstance(file_input, tuple):
        if len(file_input) != 2 or not isinstance(file_input[0], str) or not file_input[0].strip():
            raise ValueError("Memory file tuple must be (filename: str, data: bytes | file-like).")
        filename, source = file_input
        if isinstance(source, (bytes, bytearray)):
            raw_bytes = bytes(source)
        elif hasattr(source, "read"):
            data = source.read()
            if isinstance(data, str):
                raw_bytes = data.encode("utf-8")
            elif isinstance(data, (bytes, bytearray)):
                raw_bytes = bytes(data)
            else:
                raise ValueError("File-like object read() must return bytes or str.")
        else:
            raise ValueError("Unsupported memory file data type for '{0}'.".format(filename))
        return _prepare_from_bytes(
            filename=Path(filename).name,
            raw_bytes=raw_bytes,
            pdf_mode=pdf_mode,
            max_file_size_mb=max_file_size_mb,
            max_table_rows=max_table_rows,
            resolved_path=None,
        )

    # 形态 2：网络图片 URL（免落地，OpenAI / Anthropic 原生直传，Gemini 按需转内联）
    if _is_http_url(file_input):
        url_str = str(file_input).strip()
        url_path = urlsplit(url_str).path
        url_filename = Path(url_path).name or "remote_image"
        mime_type = guess_mime_type(url_filename)
        if not mime_type.startswith("image/"):
            mime_type = "image/jpeg"
        return PreparedFile(
            kind="image_url",
            filename=url_filename,
            mime_type=mime_type,
            url=url_str,
        )

    # 形态 3：本地磁盘路径
    path = Path(file_input)
    if not path.exists():
        raise FileNotFoundError("File not found: {0}".format(file_input))
    if not path.is_file():
        raise ValueError("Path is not a file: {0}".format(file_input))

    resolved = path.resolve()
    # 读取前先通过 stat 拦截超大文件，避免先读爆内存
    _check_file_size(resolved.stat().st_size, resolved.name, max_file_size_mb)
    raw_bytes = resolved.read_bytes()
    return _prepare_from_bytes(
        filename=resolved.name,
        raw_bytes=raw_bytes,
        pdf_mode=pdf_mode,
        max_file_size_mb=max_file_size_mb,
        max_table_rows=max_table_rows,
        resolved_path=resolved,
    )
