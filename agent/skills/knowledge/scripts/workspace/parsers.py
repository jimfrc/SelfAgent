# -*- coding: utf-8 -*-
"""Attachment parsers: raw bytes -> ordered anchored text blocks.

Every supported format is normalized into a list of :class:`Block` objects
carrying ``block_id``, ``type``, ``text`` and an ``anchor`` (page number,
paragraph number or transcript timestamp) plus the heading ``section_path``.
"""
from __future__ import annotations

import html as html_lib
import io
import re
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from xml.etree import ElementTree

from agent.dictionary import estimate_tokens

SUPPORTED_EXTENSIONS = {
    ".pdf",
    ".txt",
    ".md",
    ".markdown",
    ".html",
    ".htm",
    ".docx",
    ".srt",
    ".vtt",
    ".csv",
    ".json",
}

KIND_BY_EXT = {
    ".pdf": "PDF",
    ".txt": "文本",
    ".md": "Markdown",
    ".markdown": "Markdown",
    ".html": "HTML",
    ".htm": "HTML",
    ".docx": "Word",
    ".srt": "转写稿",
    ".vtt": "转写稿",
    ".csv": "表格",
    ".json": "数据",
}

_TIMESTAMP_RE = re.compile(
    r"^\s*(?:\[(?P<b>\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d+)?)\]|"
    r"(?P<s>\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?)\s*-->)",
)
_BRACKET_TIME_RE = re.compile(r"^\s*\[(\d{1,2}:\d{2}(?::\d{2})?)\]\s*(.*)$")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")
_NUM_HEADING_RE = re.compile(
    r"^(第[一二三四五六七八九十百千0-9]+[章节部分条篇]|[一二三四五六七八九十]+、|"
    r"[（(][一二三四五六七八九十0-9]+[）)]|[0-9]+(?:\.[0-9]+){1,3}\.?\s+\S)"
)
_LIST_RE = re.compile(r"^\s*(?:[-*+•·]\s+|\d+[.)、]\s+|[（(]\d+[）)]\s*)")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")


@dataclass
class Block:
    block_id: int
    type: str  # heading | paragraph | list | table | transcript | code
    text: str
    anchor: str
    section_path: str = ""
    page: int | None = None
    ocr: bool = False

    def to_dict(self) -> dict:
        return {
            "block_id": self.block_id,
            "type": self.type,
            "text": self.text,
            "anchor": self.anchor,
            "section_path": self.section_path,
            "page": self.page,
            "ocr": self.ocr,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Block":
        return cls(
            block_id=int(data.get("block_id", 0)),
            type=str(data.get("type", "paragraph")),
            text=str(data.get("text", "")),
            anchor=str(data.get("anchor", "")),
            section_path=str(data.get("section_path", "")),
            page=data.get("page"),
            ocr=bool(data.get("ocr", False)),
        )


@dataclass
class ParsedDocument:
    filename: str
    kind: str
    ext: str
    pages: int
    blocks: list[Block] = field(default_factory=list)
    ocr_suspected: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n\n".join(block.text for block in self.blocks)


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030", "utf-16"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _heading_level(text: str, md_level: int | None = None) -> int:
    if md_level is not None:
        return md_level
    stripped = text.strip()
    if re.match(r"^第[一二三四五六七八九十百千0-9]+[章篇]", stripped):
        return 1
    if re.match(r"^第[一二三四五六七八九十百千0-9]+[节部分条]", stripped):
        return 2
    if re.match(r"^[一二三四五六七八九十]+、", stripped):
        return 2
    if re.match(r"^[（(][一二三四五六七八九十0-9]+[）)]", stripped):
        return 3
    dotted = re.match(r"^(\d+(?:\.\d+)+)", stripped)
    if dotted:
        return min(4, dotted.group(1).count(".") + 1)
    return 3


def _section_label(heading_text: str) -> str:
    """Compact label used inside anchors (e.g. ``3.2`` or ``二``)."""
    stripped = heading_text.strip()
    dotted = re.match(r"^(\d+(?:\.\d+)+)", stripped)
    if dotted:
        return dotted.group(1)
    upper = re.match(r"^([一二三四五六七八九十]+)、", stripped)
    if upper:
        return upper.group(1)
    chap = re.match(r"^(第[一二三四五六七八九十百千0-9]+[章节部分条篇])", stripped)
    if chap:
        return chap.group(1)
    paren = re.match(r"^([（(][一二三四五六七八九十0-9]+[）)])", stripped)
    if paren:
        return paren.group(1).strip("()（）")
    return stripped[:12]


def _looks_like_heading(line: str) -> bool:
    stripped = line.strip()
    if not stripped or len(stripped) > 48:
        return False
    if stripped.endswith(("。", "；", ";", "，", ",", "：", ":")):
        return False
    if _LIST_RE.match(stripped) and not _NUM_HEADING_RE.match(stripped):
        return False
    return bool(_NUM_HEADING_RE.match(stripped))


def _blocks_from_lines(
    lines: list[str],
    *,
    page: int | None = None,
    start_id: int = 0,
    allow_markdown_headings: bool = True,
    base_paragraph: int = 0,
) -> tuple[list[Block], int, int]:
    """Parse plain lines into blocks. Returns (blocks, next_id, paragraph_count)."""
    blocks: list[Block] = []
    next_id = start_id
    paragraph_no = base_paragraph
    heading_stack: list[tuple[int, str]] = []

    def section_path() -> str:
        return " > ".join(title for _, title in heading_stack)

    def anchor_for(paragraph: int) -> str:
        # Use the compact section label of the deepest heading.
        compact = _section_label(heading_stack[-1][1]) if heading_stack else ""
        if page is not None:
            base = f"p.{page}"
            return f"{base} §{compact}" if compact else base
        if compact:
            return f"§{compact} 段{paragraph}"
        return f"段{paragraph}"

    def add(block_type: str, text: str, paragraph: int | None = None) -> None:
        nonlocal next_id
        anchor = anchor_for(paragraph if paragraph is not None else paragraph_no)
        blocks.append(
            Block(
                block_id=next_id,
                type=block_type,
                text=text.strip(),
                anchor=anchor,
                section_path=section_path(),
                page=page,
            ),
        )
        next_id += 1

    buffer: list[str] = []
    buffer_type = "paragraph"
    in_code = False
    code_lines: list[str] = []

    def flush() -> None:
        nonlocal buffer, paragraph_no
        if not buffer:
            return
        if buffer_type == "paragraph":
            paragraph_no += 1
        add(buffer_type, "\n".join(buffer), paragraph_no)
        buffer = []

    for raw_line in lines:
        line = raw_line.rstrip("\n")
        stripped = line.strip()

        if in_code:
            if stripped.startswith("```"):
                in_code = False
                if code_lines:
                    paragraph_no += 1
                    add("code", "\n".join(code_lines), paragraph_no)
                    code_lines = []
            else:
                code_lines.append(line)
            continue

        if allow_markdown_headings and stripped.startswith("```"):
            flush()
            in_code = True
            continue

        if not stripped:
            flush()
            continue

        md = _MD_HEADING_RE.match(stripped) if allow_markdown_headings else None
        if md or _looks_like_heading(stripped):
            flush()
            level = _heading_level(stripped, len(md.group(1)) if md else None)
            title = md.group(2).strip() if md else stripped
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, title))
            add("heading", stripped, paragraph_no)
            continue

        if _TABLE_SEP_RE.match(line) and buffer and buffer_type == "table":
            # Separator row of a markdown table: drop it, continue the table.
            continue

        if stripped.startswith("|") and stripped.count("|") >= 2:
            if buffer_type != "table":
                flush()
                buffer_type = "table"
            buffer.append(stripped)
            continue

        if _LIST_RE.match(line):
            if buffer_type != "list":
                flush()
                buffer_type = "list"
            buffer.append(stripped)
            continue

        if buffer_type in ("table", "list"):
            flush()
        buffer_type = "paragraph"
        buffer.append(line)

    if in_code and code_lines:
        paragraph_no += 1
        add("code", "\n".join(code_lines), paragraph_no)
    flush()
    return blocks, next_id, paragraph_no


def _parse_transcript(text: str) -> list[Block]:
    """Parse SRT / VTT / bracketed transcript lines into timestamped blocks."""
    blocks: list[Block] = []
    next_id = 0
    current_time = ""
    current_lines: list[str] = []

    def flush() -> None:
        nonlocal next_id, current_lines
        body = "\n".join(x for x in current_lines if x.strip()).strip()
        if body:
            blocks.append(
                Block(
                    block_id=next_id,
                    type="transcript",
                    text=body,
                    anchor=current_time or f"段{next_id + 1}",
                    section_path="转写稿",
                    page=None,
                ),
            )
            next_id += 1
        current_lines = []

    srt_blocks = (
        re.split(r"\n\s*\n", text.strip()) if "-->" in text else []
    )
    for chunk in srt_blocks:
        lines = [ln for ln in chunk.splitlines() if ln.strip()]
        time_line = ""
        body_lines: list[str] = []
        for ln in lines:
            m = re.match(
                r"^\s*(?:(\d{1,2}:\d{2}(?::\d{2})?)[,.](?:\d+)?\s*-->\s*\d|"
                r"\[(\d{1,2}:\d{2}(?::\d{2})?)\])",
                ln,
            )
            if m and not time_line:
                time_line = m.group(1) or m.group(2)
                continue
            if re.fullmatch(r"\d+", ln.strip()) and not body_lines:
                continue
            if ln.strip().upper() == "WEBVTT":
                continue
            body_lines.append(ln.strip())
        if body_lines:
            blocks.append(
                Block(
                    block_id=next_id,
                    type="transcript",
                    text=" ".join(body_lines).strip(),
                    anchor=time_line or f"段{next_id + 1}",
                    section_path="转写稿",
                    page=None,
                ),
            )
            next_id += 1
    if blocks:
        return blocks

    # Fallback: bracketed transcript such as ``[00:12:30] 发言人: 内容``.
    for idx, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            flush()
            continue
        m = _BRACKET_TIME_RE.match(stripped)
        if m:
            flush()
            current_time = m.group(1)
            if m.group(2).strip():
                current_lines.append(m.group(2).strip())
        else:
            current_lines.append(stripped)
    flush()
    return blocks


def _is_transcript_text(text: str) -> bool:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    hits = 0
    for ln in lines[:80]:
        if _TIMESTAMP_RE.match(ln) or _BRACKET_TIME_RE.match(ln):
            hits += 1
    return hits >= max(2, len(lines[:80]) // 12)


def _parse_plain_text(
    text: str,
    *,
    allow_markdown_headings: bool,
) -> list[Block]:
    if _is_transcript_text(text):
        return _parse_transcript(text)
    blocks, _, _ = _blocks_from_lines(
        text.splitlines(),
        allow_markdown_headings=allow_markdown_headings,
    )
    return blocks


class _HTMLBlockParser(HTMLParser):
    BLOCK_TAGS = {
        "h1": 1,
        "h2": 2,
        "h3": 3,
        "h4": 4,
        "h5": 5,
        "h6": 6,
        "p": None,
        "li": None,
        "blockquote": None,
        "pre": None,
        "tr": "table",
        "div": None,
        "br": None,
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[tuple[str, str]] = []  # (type, text)
        self._stack: list[tuple[str, list[str]]] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "noscript"):
            self._skip_depth += 1
            return
        if tag == "br":
            if self._stack:
                self._stack[-1][1].append("\n")
            return
        if tag == "td" or tag == "th":
            if self._stack:
                self._stack[-1][1].append(" | ")
            return
        if tag in self.BLOCK_TAGS:
            kind = self.BLOCK_TAGS[tag]
            if kind and isinstance(kind, int):
                self._flush()
                self._stack.append((f"h{kind}", []))
            elif kind == "table":
                self._flush()
                self._stack.append(("tr", []))
            elif tag == "li":
                self._flush()
                self._stack.append(("li", []))
            else:
                self._flush()
                self._stack.append(("p", []))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "noscript"):
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if tag in self.BLOCK_TAGS and self._stack:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._skip_depth or not self._stack:
            return
        self._stack[-1][1].append(data)

    def _flush(self) -> None:
        if not self._stack:
            return
        kind, parts = self._stack.pop()
        text = html_lib.unescape("".join(parts))
        text = re.sub(r"[ \t]+", " ", text)
        text = re.sub(r"\n\s*\n+", "\n", text).strip(" \n|")
        if not text:
            return
        if kind == "tr":
            if "|" in text or text.count(" ") >= 1:
                self.items.append(("table", f"| {text} |"))
            else:
                self.items.append(("paragraph", text))
        elif kind == "li":
            self.items.append(("list", f"- {text}"))
        elif kind.startswith("h"):
            level = int(kind[1:])
            self.items.append(("heading", f"{'#' * level} {text}"))
        else:
            self.items.append(("paragraph", text))

    def close(self) -> None:
        super().close()
        while self._stack:
            self._flush()


def _parse_html(text: str) -> list[Block]:
    parser = _HTMLBlockParser()
    parser.feed(text)
    parser.close()
    items = parser.items or [("paragraph", re.sub(r"<[^>]+>", " ", text))]
    lines: list[str] = []
    for kind, value in items:
        if kind == "table":
            lines.append(value)
        elif kind == "paragraph":
            if lines and lines[-1] != "" and not lines[-1].startswith("|"):
                # Keep separate paragraphs separated by a blank line.
                lines.append("")
            lines.append(re.sub(r"<[^>]+>", "", value))
        else:
            lines.append(value)
    blocks, _, _ = _blocks_from_lines(lines, allow_markdown_headings=True)
    return blocks


def _parse_pdf(data: bytes) -> tuple[int, list[Block], bool, list[str]]:
    from pypdf import PdfReader

    notes: list[str] = []
    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as exc:
        raise ValueError(f"PDF 无法解析: {exc}") from exc
    if reader.is_encrypted:
        try:
            if reader.decrypt("") == 0:
                raise ValueError("PDF 已加密，无法读取")
        except Exception as exc:
            raise ValueError("PDF 已加密，无法读取") from exc

    pages = len(reader.pages)
    blocks: list[Block] = []
    next_id = 0
    empty_pages = 0
    for page_index, page in enumerate(reader.pages, start=1):
        try:
            page_text = page.extract_text() or ""
        except Exception:
            page_text = ""
        if not page_text.strip():
            empty_pages += 1
            continue
        page_blocks, next_id, _ = _blocks_from_lines(
            page_text.splitlines(),
            page=page_index,
            start_id=next_id,
            allow_markdown_headings=False,
        )
        for block in page_blocks:
            block.ocr = False
        blocks.extend(page_blocks)

    ocr_suspected = bool(pages and empty_pages / pages >= 0.5)
    if ocr_suspected:
        notes.append(
            f"PDF 有 {empty_pages}/{pages} 页未提取到文本，可能是扫描件（OCR 结果可能有误）",
        )
        for block in blocks:
            block.ocr = True
    elif empty_pages:
        notes.append(f"PDF 有 {empty_pages}/{pages} 页未提取到文本")
    return pages, blocks, ocr_suspected, notes


_W_P = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _parse_docx(data: bytes) -> tuple[int, list[Block]]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError("Word 文档无法解析（不是有效的 .docx）") from exc

    with archive:
        try:
            xml_bytes = archive.read("word/document.xml")
        except KeyError as exc:
            raise ValueError("Word 文档缺少 document.xml") from exc

    root = ElementTree.fromstring(xml_bytes)
    body = root.find(f"{_W_P}body")
    if body is None:
        raise ValueError("Word 文档正文为空")

    lines: list[str] = []

    def paragraph_text(p: ElementTree.Element) -> str:
        parts = []
        for node in p.iter():
            if node.tag == f"{_W_P}t" and node.text:
                parts.append(node.text)
            elif node.tag == f"{_W_P}tab":
                parts.append("\t")
            elif node.tag == f"{_W_P}br":
                parts.append("\n")
        return "".join(parts).strip()

    for child in list(body):
        if child.tag == f"{_W_P}p":
            text = paragraph_text(child)
            if not text:
                lines.append("")
                continue
            style = ""
            p_pr = child.find(f"{_W_P}pPr")
            if p_pr is not None:
                style_el = p_pr.find(f"{_W_P}pStyle")
                if style_el is not None:
                    style = style_el.get(f"{_W_P}val", "") or ""
            style_l = style.lower()
            if style_l.startswith("heading") or style_l.startswith("标题"):
                digits = re.findall(r"\d+", style)
                level = int(digits[0]) if digits else 1
                level = max(1, min(6, level))
                lines.append(f"{'#' * level} {text}")
            else:
                lines.append(text)
        elif child.tag == f"{_W_P}tbl":
            for row in child.findall(f"{_W_P}tr"):
                cells = []
                for cell in row.findall(f"{_W_P}tc"):
                    cell_text = " ".join(
                        paragraph_text(p)
                        for p in cell.findall(f"{_W_P}p")
                        if paragraph_text(p)
                    )
                    cells.append(cell_text.replace("|", "/"))
                if any(cells):
                    lines.append("| " + " | ".join(cells) + " |")
            lines.append("")

    blocks, _, _ = _blocks_from_lines(lines, allow_markdown_headings=True)
    pages = max(1, sum(1 for b in blocks) // 25 + (1 if blocks else 0))
    return pages, blocks


def parse_document(filename: str, data: bytes) -> ParsedDocument:
    """Parse raw attachment bytes into a normalized :class:`ParsedDocument`."""
    import os

    safe_name = os.path.basename(filename or "未命名")
    ext = os.path.splitext(safe_name)[1].lower()
    if ext not in SUPPORTED_EXTENSIONS:
        supported = ", ".join(sorted(SUPPORTED_EXTENSIONS))
        raise ValueError(
            f"不支持的文件类型 '{ext or '无扩展名'}'（{safe_name}）。支持: {supported}",
        )
    if not data:
        raise ValueError(f"文件内容为空: {safe_name}")

    kind = KIND_BY_EXT.get(ext, "文件")
    notes: list[str] = []
    ocr_suspected = False
    pages = 0

    if ext == ".pdf":
        pages, blocks, ocr_suspected, notes = _parse_pdf(data)
    elif ext in (".srt", ".vtt"):
        text = _decode_text(data)
        pages = 1
        blocks = _parse_transcript(text)
    elif ext in (".txt", ".csv", ".json"):
        text = _decode_text(data)
        pages = 1
        blocks = _parse_plain_text(text, allow_markdown_headings=False)
    elif ext in (".md", ".markdown"):
        text = _decode_text(data)
        pages = 1
        blocks = _parse_plain_text(text, allow_markdown_headings=True)
    elif ext in (".html", ".htm"):
        text = _decode_text(data)
        pages = 1
        blocks = _parse_html(text)
    elif ext == ".docx":
        pages, blocks = _parse_docx(data)
    else:  # pragma: no cover - guarded by SUPPORTED_EXTENSIONS
        raise ValueError(f"不支持的文件类型: {ext}")

    if not blocks or not any(block.text.strip() for block in blocks):
        raise ValueError(
            f"无法从 {safe_name} 提取文本（文件可能为空、为纯图片或已加密）",
        )

    # Re-number ids densely after any skipped pages.
    for idx, block in enumerate(blocks):
        block.block_id = idx

    doc = ParsedDocument(
        filename=safe_name,
        kind=kind,
        ext=ext,
        pages=pages or 1,
        blocks=blocks,
        ocr_suspected=ocr_suspected,
        notes=notes,
    )
    if estimate_tokens(doc.text) > 12000:
        notes.append(
            f"长文档：约 {estimate_tokens(doc.text)} 估计 token，建议先取大纲再分块处理",
        )
    return doc
