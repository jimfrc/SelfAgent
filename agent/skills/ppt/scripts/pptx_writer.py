# -*- coding: utf-8 -*-
"""Dependency-free PPTX (PresentationML) writer for the PPT sub-agent.

Builds a valid 16:9 ``.pptx`` package using only the standard library
(``zipfile`` + hand-written OOXML parts).  No third-party library such as
``python-pptx`` is required.

Supported slide layouts:
    title       封面（标题 + 副标题）
    bullets     项目符号正文页
    section     章节过渡页
    two_column  双栏对比页
    quote       引语页
    closing     结束页
"""
from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

SLIDE_W = 12192000  # 13.333 in
SLIDE_H = 6858000   # 7.5 in
MARGIN = 731520     # 0.8 in
CONTENT_W = SLIDE_W - 2 * MARGIN

LAYOUTS = ("title", "bullets", "section", "two_column", "quote", "closing")

NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
NS_P = "http://schemas.openxmlformats.org/presentationml/2006/main"
NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"

REL_SLIDE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"
REL_LAYOUT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout"
REL_MASTER = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideMaster"
REL_THEME = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme"
REL_NOTES_MASTER = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesMaster"
REL_NOTES_SLIDE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide"


@dataclass(frozen=True)
class Theme:
    key: str
    label: str
    bg: str
    title: str
    body: str
    muted: str
    accent: str
    accent2: str
    subtle: str
    on_accent: str = "FFFFFF"


THEMES: dict[str, Theme] = {
    "ocean": Theme(
        key="ocean",
        label="海洋蓝",
        bg="F5F8FC",
        title="123B6D",
        body="1F2A37",
        muted="5B6B82",
        accent="2F6FED",
        accent2="F59E0B",
        subtle="DCE8F8",
    ),
    "forest": Theme(
        key="forest",
        label="森林绿",
        bg="F4F8F2",
        title="1E4D2B",
        body="1F2A37",
        muted="5A6B60",
        accent="3B8C4F",
        accent2="C98A2B",
        subtle="DDEEDD",
    ),
    "sunset": Theme(
        key="sunset",
        label="暖阳橙",
        bg="FFF7F2",
        title="7A2E1D",
        body="2B2020",
        muted="7A6258",
        accent="E0633B",
        accent2="D99A2B",
        subtle="FBE2D5",
    ),
    "dark": Theme(
        key="dark",
        label="深色",
        bg="111827",
        title="F9FAFB",
        body="E5E7EB",
        muted="9CA3AF",
        accent="60A5FA",
        accent2="FBBF24",
        subtle="1F2937",
        on_accent="0F172A",
    ),
    "mono": Theme(
        key="mono",
        label="极简黑白",
        bg="FFFFFF",
        title="111111",
        body="333333",
        muted="6B7280",
        accent="404040",
        accent2="9CA3AF",
        subtle="F0F0F0",
    ),
    "red": Theme(
        key="red",
        label="中国红",
        bg="FFF9F8",
        title="7F1D1D",
        body="2B1B1B",
        muted="7A5F5F",
        accent="C62828",
        accent2="B8860B",
        subtle="FBE4E4",
    ),
}

TITLE_SLIDE_LAYOUT = "title"
DEFAULT_THEME = "ocean"


def _esc(value: Any) -> str:
    return _xml_escape(str(value), {'"': "&quot;", "'": "&apos;"})


def _xml_decl() -> str:
    return '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'


# ----------------------------------------------------------------------
# Deck normalization / validation
# ----------------------------------------------------------------------
def _norm_text(value: Any, *, limit: int = 500) -> str:
    if value is None:
        return ""
    text = re.sub(r"\r\n?", "\n", str(value)).strip()
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _norm_bullets(raw: Any, field_name: str) -> list[tuple[str, int]]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        raise ValueError(f"{field_name} 必须是字符串数组或 {{text, level}} 对象数组。")
    result: list[tuple[str, int]] = []
    for item in raw:
        if isinstance(item, str):
            text, level = item, 0
        elif isinstance(item, dict):
            text = item.get("text", "")
            try:
                level = int(item.get("level", 0) or 0)
            except (TypeError, ValueError):
                level = 0
        else:
            raise ValueError(f"{field_name} 的元素必须是字符串或对象。")
        text = _norm_text(text, limit=500)
        if not text:
            continue
        result.append((text, max(0, min(2, level))))
    if len(result) > 16:
        raise ValueError(f"{field_name} 条目过多（单页最多 16 条），请拆分到多页。")
    return result


def normalize_deck(deck: Any) -> dict[str, Any]:
    """Validate and normalize a deck description dict."""
    if not isinstance(deck, dict):
        raise ValueError("幻灯片大纲必须是对象，包含 title / slides 等字段。")
    title = _norm_text(deck.get("title"), limit=200) or "未命名演示"
    subtitle = _norm_text(deck.get("subtitle"), limit=300)
    author = _norm_text(deck.get("author"), limit=100)
    theme_key = str(deck.get("theme") or DEFAULT_THEME).strip().lower()
    if theme_key not in THEMES:
        raise ValueError(
            f"未知主题 theme='{theme_key}'，可选: {', '.join(THEMES)}",
        )
    raw_slides = deck.get("slides")
    if raw_slides is None:
        raw_slides = []
    if not isinstance(raw_slides, list):
        raise ValueError("slides 必须是数组。")
    if len(raw_slides) > 60:
        raise ValueError("幻灯片页数过多（最多 60 页），请精简内容。")

    slides: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_slides, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"slides 第 {index} 页必须是对象。")
        layout = str(raw.get("layout") or "bullets").strip().lower()
        if layout not in LAYOUTS:
            raise ValueError(
                f"slides 第 {index} 页 layout='{layout}' 不支持，可选: {', '.join(LAYOUTS)}",
            )
        slide: dict[str, Any] = {
            "layout": layout,
            "title": _norm_text(raw.get("title"), limit=200),
            "subtitle": _norm_text(raw.get("subtitle"), limit=400),
            "bullets": _norm_bullets(raw.get("bullets"), f"slides 第 {index} 页 bullets"),
            "left_title": _norm_text(raw.get("left_title"), limit=100),
            "right_title": _norm_text(raw.get("right_title"), limit=100),
            "left": _norm_bullets(raw.get("left"), f"slides 第 {index} 页 left"),
            "right": _norm_bullets(raw.get("right"), f"slides 第 {index} 页 right"),
            "quote": _norm_text(
                raw.get("quote", raw.get("text")),
                limit=800,
            ),
            "attribution": _norm_text(
                raw.get("attribution", raw.get("subtitle")),
                limit=200,
            ),
            "notes": _norm_text(raw.get("notes"), limit=2000),
        }
        slides.append(slide)

    if not slides:
        slides.append(
            {
                "layout": "title",
                "title": title,
                "subtitle": subtitle,
                "bullets": [],
                "left_title": "",
                "right_title": "",
                "left": [],
                "right": [],
                "quote": "",
                "attribution": "",
                "notes": "",
            },
        )
    return {
        "title": title,
        "subtitle": subtitle,
        "author": author,
        "theme": theme_key,
        "slides": slides,
    }


# ----------------------------------------------------------------------
# DrawingML helpers
# ----------------------------------------------------------------------
class _ShapeList:
    def __init__(self) -> None:
        self._next_id = 2
        self.xml: list[str] = []

    def _id(self) -> int:
        value = self._next_id
        self._next_id += 1
        return value

    def rect(
        self,
        x: int,
        y: int,
        cx: int,
        cy: int,
        fill: str,
        *,
        rounded: bool = False,
    ) -> None:
        shape_id = self._id()
        prst = "roundRect" if rounded else "rect"
        self.xml.append(
            f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="Shape {shape_id}"/>'
            f"<p:cNvSpPr/><p:nvPr/></p:nvSpPr>"
            f'<p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
            f'<a:prstGeom prst="{prst}"><a:avLst/></a:prstGeom>'
            f'<a:solidFill><a:srgbClr val="{fill}"/></a:solidFill>'
            f"<a:ln><a:noFill/></a:ln></p:spPr>"
            f'<p:txBody><a:bodyPr rtlCol="0" anchor="ctr"/><a:lstStyle/>'
            f'<a:p><a:endParaRPr lang="zh-CN"/></a:p></p:txBody></p:sp>',
        )

    def textbox(
        self,
        x: int,
        y: int,
        cx: int,
        cy: int,
        paragraphs: list[str],
        *,
        anchor: str = "t",
        name: str = "TextBox",
    ) -> None:
        shape_id = self._id()
        body = "".join(paragraphs) or '<a:p><a:endParaRPr lang="zh-CN"/></a:p>'
        self.xml.append(
            f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="{name} {shape_id}"/>'
            f'<p:cNvSpPr txBox="1"/><p:nvPr/></p:nvSpPr>'
            f'<p:spPr><a:xfrm><a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
            f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom>'
            f"<a:noFill/><a:ln><a:noFill/></a:ln></p:spPr>"
            f'<p:txBody><a:bodyPr wrap="square" lIns="0" tIns="0" rIns="0" bIns="0" '
            f'anchor="{anchor}"><a:noAutofit/></a:bodyPr><a:lstStyle/>{body}</p:txBody></p:sp>',
        )


def _paragraph(
    text: str,
    *,
    size: int,
    color: str,
    bold: bool = False,
    italic: bool = False,
    align: str = "l",
    bullet: bool = False,
    level: int = 0,
    space_before: int = 0,
    space_after: int = 0,
    line_pct: int = 100,
) -> str:
    if bullet:
        marl = 285750 * (level + 1)
        indent = -285750
        char = ("•", "–", "·")[level]
        bullet_xml = f'<a:buFont typeface="Arial"/><a:buChar char="{char}"/>'
    else:
        marl = 0
        indent = 0
        bullet_xml = "<a:buNone/>"
    ppr = f'<a:pPr marL="{marl}" indent="{indent}" algn="{align}">'
    if line_pct != 100:
        ppr += f'<a:lnSpc><a:spcPct val="{int(line_pct * 1000)}"/></a:lnSpc>'
    if space_before:
        ppr += f'<a:spcBef><a:spcPts val="{int(space_before)}"/></a:spcBef>'
    if space_after:
        ppr += f'<a:spcAft><a:spcPts val="{int(space_after)}"/></a:spcAft>'
    ppr += bullet_xml + "</a:pPr>"
    rpr = (
        f'<a:rPr lang="zh-CN" altLang="en-US" sz="{int(size)}" '
        f'b="{1 if bold else 0}" i="{1 if italic else 0}" dirty="0">'
        f'<a:solidFill><a:srgbClr val="{color}"/></a:solidFill>'
        f'<a:latin typeface="Microsoft YaHei"/><a:ea typeface="Microsoft YaHei"/>'
        f'<a:cs typeface="Microsoft YaHei"/></a:rPr>'
    )
    run_parts: list[str] = []
    lines = text.split("\n")
    for line_index, line in enumerate(lines):
        if line_index:
            run_parts.append(f"<a:br>{rpr}</a:br>")
        run_parts.append(f"<a:r>{rpr}<a:t>{_esc(line)}</a:t></a:r>")
    return f"<a:p>{ppr}{''.join(run_parts)}</a:p>"


def _title_font_size(text: str, base: int = 4400) -> int:
    length = len(text)
    if length <= 14:
        return base
    if length <= 24:
        return int(base * 0.85)
    if length <= 36:
        return int(base * 0.72)
    return int(base * 0.6)


def _slide_xml(
    slide: dict[str, Any],
    *,
    theme: Theme,
    index: int,
    total: int,
    deck_title: str,
    author: str,
) -> str:
    shapes = _ShapeList()
    layout = slide["layout"]

    if layout == "title":
        shapes.rect(0, 0, 182880, SLIDE_H, theme.accent)
        shapes.rect(0, 0, 182880, 1828800, theme.accent2)
        shapes.rect(MARGIN, 1828800, 1097280, 45720, theme.accent)
        title = slide["title"] or deck_title
        shapes.textbox(
            MARGIN,
            2057400,
            CONTENT_W - 457200,
            1645920,
            [
                _paragraph(
                    title,
                    size=_title_font_size(title),
                    color=theme.title,
                    bold=True,
                    line_pct=115,
                ),
            ],
        )
        if slide["subtitle"]:
            shapes.textbox(
                MARGIN,
                3840480,
                CONTENT_W - 731520,
                1143000,
                [
                    _paragraph(
                        slide["subtitle"],
                        size=2200,
                        color=theme.muted,
                        line_pct=125,
                    ),
                ],
            )
        footer = author or slide.get("attribution", "")
        if footer:
            shapes.textbox(
                MARGIN,
                6126480,
                CONTENT_W,
                319680,
                [_paragraph(footer, size=1200, color=theme.muted)],
            )

    elif layout == "section":
        shapes.rect(0, 0, 3657600, SLIDE_H, theme.accent)
        shapes.rect(0, SLIDE_H - 274320, 3657600, 274320, theme.accent2)
        shapes.textbox(
            457200,
            2382528,
            2743200,
            1920240,
            [
                _paragraph(
                    f"{index:02d}",
                    size=6600,
                    color=theme.on_accent,
                    bold=True,
                    align="ctr",
                ),
            ],
            anchor="ctr",
        )
        title = slide["title"] or "章节标题"
        shapes.textbox(
            4389120,
            2286000,
            SLIDE_W - 4389120 - MARGIN,
            1554480,
            [
                _paragraph(
                    title,
                    size=_title_font_size(title, base=3600),
                    color=theme.title,
                    bold=True,
                    line_pct=115,
                ),
            ],
            anchor="ctr",
        )
        shapes.rect(4389120, 3931920, 731520, 38100, theme.accent)
        if slide["subtitle"]:
            shapes.textbox(
                4389120,
                4114800,
                SLIDE_W - 4389120 - MARGIN,
                1097280,
                [
                    _paragraph(
                        slide["subtitle"],
                        size=1800,
                        color=theme.muted,
                        line_pct=120,
                    ),
                ],
            )

    elif layout == "two_column":
        _title_header(shapes, slide["title"], theme)
        col_gap = 365760
        col_w = (CONTENT_W - col_gap) // 2
        for side, col_x in (("left", MARGIN), ("right", MARGIN + col_w + col_gap)):
            shapes.rect(
                col_x - 91440,
                1508760,
                col_w + 182880,
                4663440,
                theme.subtle,
                rounded=True,
            )
            paragraphs: list[str] = []
            header = slide[f"{side}_title"]
            if header:
                paragraphs.append(
                    _paragraph(
                        header,
                        size=1800,
                        color=theme.accent,
                        bold=True,
                        space_after=600,
                    ),
                )
            items = slide[side]
            if not items and side == "left" and slide["bullets"]:
                items = slide["bullets"]
            if not items:
                paragraphs.append(
                    _paragraph("（无内容）", size=1500, color=theme.muted),
                )
            for text, level in items:
                paragraphs.append(
                    _paragraph(
                        text,
                        size=(1600, 1400, 1300)[level],
                        color=theme.body if level == 0 else theme.muted,
                        bullet=True,
                        level=level,
                        space_before=500,
                        line_pct=115,
                    ),
                )
            shapes.textbox(
                col_x + 45720,
                1554480,
                col_w - 91440,
                4572000,
                paragraphs,
            )

    elif layout == "quote":
        shapes.rect(MARGIN, 1371600, 45720, 4114800, theme.accent)
        shapes.textbox(
            MARGIN - 45720,
            822960,
            1371600,
            1280160,
            [
                _paragraph(
                    "“",
                    size=9600,
                    color=theme.accent,
                    bold=True,
                ),
            ],
        )
        quote = slide["quote"]
        if not quote and slide["bullets"]:
            quote = "\n".join(text for text, _ in slide["bullets"])
        if not quote and slide["title"]:
            quote = slide["title"]
        shapes.textbox(
            MARGIN + 731520,
            2057400,
            CONTENT_W - 731520,
            2286000,
            [
                _paragraph(
                    quote or "（引语内容）",
                    size=2800,
                    color=theme.title,
                    italic=True,
                    line_pct=130,
                ),
            ],
        )
        if slide["attribution"]:
            shapes.textbox(
                MARGIN + 731520,
                4480560,
                CONTENT_W - 731520,
                457200,
                [
                    _paragraph(
                        f"—— {slide['attribution']}",
                        size=1600,
                        color=theme.muted,
                    ),
                ],
            )

    elif layout == "closing":
        title = slide["title"] or "谢谢"
        shapes.textbox(
            MARGIN,
            2103120,
            CONTENT_W,
            1463040,
            [
                _paragraph(
                    title,
                    size=_title_font_size(title),
                    color=theme.title,
                    bold=True,
                    align="ctr",
                ),
            ],
            anchor="ctr",
        )
        shapes.rect((SLIDE_W - 1097280) // 2, 3756672, 1097280, 45720, theme.accent)
        if slide["subtitle"]:
            shapes.textbox(
                MARGIN,
                4023360,
                CONTENT_W,
                914400,
                [
                    _paragraph(
                        slide["subtitle"],
                        size=2200,
                        color=theme.muted,
                        align="ctr",
                        line_pct=120,
                    ),
                ],
            )

    else:  # bullets
        _title_header(shapes, slide["title"], theme)
        paragraphs: list[str] = []
        for text, level in slide["bullets"]:
            paragraphs.append(
                _paragraph(
                    text,
                    size=(2000, 1700, 1500)[level],
                    color=theme.body if level == 0 else theme.muted,
                    bullet=True,
                    level=level,
                    space_before=900 if level == 0 else 450,
                    line_pct=120,
                ),
            )
        if not paragraphs and slide["subtitle"]:
            paragraphs.append(
                _paragraph(
                    slide["subtitle"],
                    size=2000,
                    color=theme.body,
                    line_pct=125,
                ),
            )
        if not paragraphs:
            paragraphs.append(
                _paragraph("（本页无正文）", size=1600, color=theme.muted),
            )
        shapes.textbox(
            MARGIN,
            1600200,
            CONTENT_W,
            4480560,
            paragraphs,
        )

    # Footer: deck title (left) + page number (right)
    shapes.textbox(
        MARGIN,
        6446520,
        CONTENT_W - 1280160,
        274320,
        [_paragraph(deck_title, size=1000, color=theme.muted)],
    )
    shapes.textbox(
        SLIDE_W - MARGIN - 914400,
        6446520,
        914400,
        274320,
        [
            _paragraph(
                f"{index} / {total}",
                size=1000,
                color=theme.muted,
                align="r",
            ),
        ],
    )

    sp_tree = (
        f'<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        f'<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
        f'<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
        + "".join(shapes.xml)
    )
    return (
        _xml_decl()
        + f'<p:sld xmlns:a="{NS_A}" xmlns:r="{NS_R}" xmlns:p="{NS_P}">'
        f"<p:cSld><p:bg><p:bgPr><a:solidFill><a:srgbClr val=\"{theme.bg}\"/></a:solidFill>"
        f"<a:effectLst/></p:bgPr></p:bg>"
        f"<p:spTree>{sp_tree}</p:spTree></p:cSld>"
        f"<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr></p:sld>"
    )


def _title_header(shapes: _ShapeList, title: str, theme: Theme) -> None:
    shapes.rect(MARGIN, 457200, 54864, 822960, theme.accent)
    shapes.textbox(
        MARGIN + 228600,
        457200,
        CONTENT_W - 228600,
        822960,
        [
            _paragraph(
                title or "标题",
                size=_title_font_size(title or "标题", base=3000),
                color=theme.title,
                bold=True,
                line_pct=110,
            ),
        ],
        anchor="ctr",
    )
    shapes.rect(MARGIN, 1371600, 1097280, 38100, theme.accent)


# ----------------------------------------------------------------------
# Package parts
# ----------------------------------------------------------------------
def _group_header() -> str:
    return (
        f'<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr>'
        f'<p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
        f'<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>'
    )


THEME_XML = (
    _xml_decl()
    + f'<a:theme xmlns:a="{NS_A}" name="SelfAgent Office Theme">'
    "<a:themeElements>"
    '<a:clrScheme name="Office">'
    '<a:dk1><a:sysClr val="windowText" lastClr="000000"/></a:dk1>'
    '<a:lt1><a:sysClr val="window" lastClr="FFFFFF"/></a:lt1>'
    '<a:dk2><a:srgbClr val="44546A"/></a:dk2>'
    '<a:lt2><a:srgbClr val="E7E6E6"/></a:lt2>'
    '<a:accent1><a:srgbClr val="4472C4"/></a:accent1>'
    '<a:accent2><a:srgbClr val="ED7D31"/></a:accent2>'
    '<a:accent3><a:srgbClr val="A5A5A5"/></a:accent3>'
    '<a:accent4><a:srgbClr val="FFC000"/></a:accent4>'
    '<a:accent5><a:srgbClr val="5B9BD5"/></a:accent5>'
    '<a:accent6><a:srgbClr val="70AD47"/></a:accent6>'
    '<a:hlink><a:srgbClr val="0563C1"/></a:hlink>'
    '<a:folHlink><a:srgbClr val="954F72"/></a:folHlink>'
    "</a:clrScheme>"
    '<a:fontScheme name="Office">'
    '<a:majorFont><a:latin typeface="Calibri Light"/><a:ea typeface=""/>'
    '<a:cs typeface=""/><a:font script="Hans" typeface="等线 Light"/></a:majorFont>'
    '<a:minorFont><a:latin typeface="Calibri"/><a:ea typeface=""/>'
    '<a:cs typeface=""/><a:font script="Hans" typeface="等线"/></a:minorFont>'
    "</a:fontScheme>"
    '<a:fmtScheme name="Office">'
    "<a:fillStyleLst>"
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    "</a:fillStyleLst>"
    "<a:lnStyleLst>"
    '<a:ln w="6350" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:prstDash val="solid"/><a:miter lim="800000"/></a:ln>'
    '<a:ln w="12700" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:prstDash val="solid"/><a:miter lim="800000"/></a:ln>'
    '<a:ln w="19050" cap="flat" cmpd="sng" algn="ctr"><a:solidFill><a:schemeClr val="phClr"/></a:solidFill><a:prstDash val="solid"/><a:miter lim="800000"/></a:ln>'
    "</a:lnStyleLst>"
    "<a:effectStyleLst>"
    "<a:effectStyle><a:effectLst/></a:effectStyle>"
    "<a:effectStyle><a:effectLst/></a:effectStyle>"
    "<a:effectStyle><a:effectLst/></a:effectStyle>"
    "</a:effectStyleLst>"
    "<a:bgFillStyleLst>"
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
    "</a:bgFillStyleLst>"
    "</a:fmtScheme>"
    "</a:themeElements>"
    "<a:objectDefaults/><a:extraClrSchemeLst/>"
    "</a:theme>"
)

SLIDE_MASTER_XML = (
    _xml_decl()
    + f'<p:sldMaster xmlns:a="{NS_A}" xmlns:r="{NS_R}" xmlns:p="{NS_P}">'
    "<p:cSld>"
    '<p:bg><p:bgRef idx="1001"><a:schemeClr val="bg1"/></p:bgRef></p:bg>'
    f"<p:spTree>{_group_header()}</p:spTree>"
    "</p:cSld>"
    '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" '
    'accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" '
    'accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
    '<p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>'
    "<p:txStyles>"
    '<p:titleStyle><a:lvl1pPr><a:defRPr sz="3600"/></a:lvl1pPr></p:titleStyle>'
    '<p:bodyStyle><a:lvl1pPr><a:defRPr sz="2000"/></a:lvl1pPr></p:bodyStyle>'
    '<p:otherStyle><a:defPPr><a:defRPr lang="zh-CN"/></a:defPPr></p:otherStyle>'
    "</p:txStyles>"
    "</p:sldMaster>"
)

SLIDE_LAYOUT_XML = (
    _xml_decl()
    + f'<p:sldLayout xmlns:a="{NS_A}" xmlns:r="{NS_R}" xmlns:p="{NS_P}" '
    'type="blank" preserve="1">'
    f'<p:cSld name="Blank"><p:spTree>{_group_header()}</p:spTree></p:cSld>'
    "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>"
    "</p:sldLayout>"
)

NOTES_MASTER_XML = (
    _xml_decl()
    + f'<p:notesMaster xmlns:a="{NS_A}" xmlns:r="{NS_R}" xmlns:p="{NS_P}">'
    "<p:cSld>"
    '<p:bg><p:bgRef idx="1001"><a:schemeClr val="bg1"/></p:bgRef></p:bg>'
    f"<p:spTree>{_group_header()}"
    '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Slide Image Placeholder 1"/>'
    '<p:cNvSpPr><a:spLocks noGrp="1" noRot="1" noChangeAspect="1"/></p:cNvSpPr>'
    '<p:nvPr><p:ph type="sldImg" idx="2"/></p:nvPr></p:nvSpPr>'
    '<p:spPr><a:xfrm><a:off x="685800" y="1143000"/><a:ext cx="5486400" cy="3086100"/></a:xfrm>'
    '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:sp>'
    '<p:sp><p:nvSpPr><p:cNvPr id="3" name="Notes Placeholder 2"/>'
    '<p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr>'
    '<p:nvPr><p:ph type="body" idx="3"/></p:nvPr></p:nvSpPr>'
    '<p:spPr><a:xfrm><a:off x="685800" y="4400550"/><a:ext cx="5486400" cy="3600450"/></a:xfrm>'
    '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr>'
    '<p:txBody><a:bodyPr vert="horz" lIns="91440" tIns="45720" rIns="91440" bIns="45720" rtlCol="0"/>'
    '<a:lstStyle/><a:p><a:pPr lvl="0"/><a:r><a:rPr lang="zh-CN"/><a:t>点击编辑备注文本样式</a:t></a:r></a:p>'
    "</p:txBody></p:sp>"
    "</p:spTree></p:cSld>"
    '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" '
    'accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" '
    'accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
    "<p:notesStyle>"
    '<a:lvl1pPr marL="0" algn="l" defTabSz="914400" rtl="0" eaLnBrk="1" latinLnBrk="0" hangingPunct="1">'
    '<a:defRPr sz="1200" kern="1200"><a:solidFill><a:schemeClr val="tx1"/></a:solidFill>'
    '<a:latin typeface="+mn-lt"/><a:ea typeface="+mn-ea"/><a:cs typeface="+mn-cs"/></a:defRPr>'
    "</a:lvl1pPr>"
    "</p:notesStyle>"
    "</p:notesMaster>"
)


def _notes_slide_xml(notes: str) -> str:
    paragraph = _paragraph(notes, size=1200, color="000000", line_pct=120)
    return (
        _xml_decl()
        + f'<p:notes xmlns:a="{NS_A}" xmlns:r="{NS_R}" xmlns:p="{NS_P}">'
        "<p:cSld>"
        f"<p:spTree>{_group_header()}"
        '<p:sp><p:nvSpPr><p:cNvPr id="2" name="Slide Image Placeholder 1"/>'
        '<p:cNvSpPr><a:spLocks noGrp="1" noRot="1" noChangeAspect="1"/></p:cNvSpPr>'
        '<p:nvPr><p:ph type="sldImg"/></p:nvPr></p:nvSpPr>'
        '<p:spPr><a:xfrm><a:off x="685800" y="1143000"/><a:ext cx="5486400" cy="3086100"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:sp>'
        '<p:sp><p:nvSpPr><p:cNvPr id="3" name="Notes Placeholder 2"/>'
        '<p:cNvSpPr><a:spLocks noGrp="1"/></p:cNvSpPr>'
        '<p:nvPr><p:ph type="body" idx="1"/></p:nvPr></p:nvSpPr>'
        '<p:spPr><a:xfrm><a:off x="685800" y="4400550"/><a:ext cx="5486400" cy="3600450"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr>'
        '<p:txBody><a:bodyPr vert="horz" lIns="91440" tIns="45720" rIns="91440" bIns="45720" rtlCol="0"/>'
        f"<a:lstStyle/>{paragraph}</p:txBody></p:sp>"
        "</p:spTree></p:cSld>"
        '<p:clrMap bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" accent1="accent1" '
        'accent2="accent2" accent3="accent3" accent4="accent4" accent5="accent5" '
        'accent6="accent6" hlink="hlink" folHlink="folHlink"/>'
        "</p:notes>"
    )


def _rels_xml(entries: list[tuple[str, str, str]]) -> str:
    body = "".join(
        f'<Relationship Id="{rel_id}" Type="{rel_type}" Target="{target}"/>'
        for rel_id, rel_type, target in entries
    )
    return (
        _xml_decl()
        + f'<Relationships xmlns="{NS_REL}">{body}</Relationships>'
    )


def _content_types_xml(slide_count: int, notes_count: int) -> str:
    overrides = [
        '<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>',
        '<Override PartName="/ppt/slideMasters/slideMaster1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideMaster+xml"/>',
        '<Override PartName="/ppt/slideLayouts/slideLayout1.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slideLayout+xml"/>',
        '<Override PartName="/ppt/theme/theme1.xml" ContentType="application/vnd.openxmlformats-officedocument.theme+xml"/>',
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>',
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>',
    ]
    for index in range(1, slide_count + 1):
        overrides.append(
            f'<Override PartName="/ppt/slides/slide{index}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>',
        )
    if notes_count:
        overrides.append(
            '<Override PartName="/ppt/notesMasters/notesMaster1.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.presentationml.notesMaster+xml"/>',
        )
        for index in range(1, notes_count + 1):
            overrides.append(
                f'<Override PartName="/ppt/notesSlides/notesSlide{index}.xml" '
                'ContentType="application/vnd.openxmlformats-officedocument.presentationml.notesSlide+xml"/>',
            )
    return (
        _xml_decl()
        + f'<Types xmlns="{CT_NS}">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(overrides)
        + "</Types>"
    )


def _presentation_xml(slide_count: int, has_notes: bool) -> str:
    notes_master = ""
    if has_notes:
        notes_master = '<p:notesMasterIdLst><p:notesMasterId r:id="rId1000"/></p:notesMasterIdLst>'
    slide_ids = "".join(
        f'<p:sldId id="{255 + index}" r:id="rId{index + 1}"/>'
        for index in range(1, slide_count + 1)
    )
    return (
        _xml_decl()
        + f'<p:presentation xmlns:a="{NS_A}" xmlns:r="{NS_R}" xmlns:p="{NS_P}" saveSubsetFonts="1">'
        '<p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
        f"{notes_master}"
        f"<p:sldIdLst>{slide_ids}</p:sldIdLst>"
        f'<p:sldSz cx="{SLIDE_W}" cy="{SLIDE_H}" type="screen16x9"/>'
        '<p:notesSz cx="6858000" cy="9144000"/>'
        '<p:defaultTextStyle><a:defPPr><a:defRPr lang="zh-CN"/></a:defPPr></p:defaultTextStyle>'
        "</p:presentation>"
    )


def _presentation_rels_xml(slide_count: int, has_notes: bool) -> str:
    entries: list[tuple[str, str, str]] = [
        ("rId1", REL_MASTER, "slideMasters/slideMaster1.xml"),
    ]
    for index in range(1, slide_count + 1):
        entries.append(
            (f"rId{index + 1}", REL_SLIDE, f"slides/slide{index}.xml"),
        )
    if has_notes:
        entries.append(
            ("rId1000", REL_NOTES_MASTER, "notesMasters/notesMaster1.xml"),
        )
    return _rels_xml(entries)


def build_pptx(deck: Any) -> tuple[bytes, dict[str, Any]]:
    """Build a ``.pptx`` file in memory. Returns ``(bytes, meta)``."""
    normalized = normalize_deck(deck)
    theme = THEMES[normalized["theme"]]
    slides = normalized["slides"]
    total = len(slides)

    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00",
        "Z",
    )
    title_esc = _esc(normalized["title"])
    author_esc = _esc(normalized["author"] or "SelfAgent")
    core_xml = (
        _xml_decl()
        + '<cp:coreProperties '
        'xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:dcmitype="http://purl.org/dc/dcmitype/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"<dc:title>{title_esc}</dc:title>"
        f"<dc:creator>{author_esc}</dc:creator>"
        f"<cp:lastModifiedBy>{author_esc}</cp:lastModifiedBy>"
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{now}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{now}</dcterms:modified>'
        "</cp:coreProperties>"
    )

    notes_entries = [
        (idx, slide["notes"])
        for idx, slide in enumerate(slides, start=1)
        if slide["notes"]
    ]
    notes_count = len(notes_entries)
    notes_by_slide = {
        slide_idx: note_idx
        for note_idx, (slide_idx, _) in enumerate(notes_entries, start=1)
    }

    app_xml = (
        _xml_decl()
        + '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" '
        'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
        "<Application>SelfAgent PPT SubAgent</Application>"
        "<PresentationFormat>On-screen Show (16:9)</PresentationFormat>"
        f"<Slides>{total}</Slides>"
        f"<Notes>{notes_count}</Notes>"
        "<Company></Company><AppVersion>1.0</AppVersion></Properties>"
    )

    package: list[tuple[str, str | bytes]] = [
        (
            "[Content_Types].xml",
            _content_types_xml(total, notes_count),
        ),
        (
            "_rels/.rels",
            _rels_xml(
                [
                    (
                        "rId1",
                        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument",
                        "ppt/presentation.xml",
                    ),
                    (
                        "rId2",
                        "http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties",
                        "docProps/core.xml",
                    ),
                    (
                        "rId3",
                        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties",
                        "docProps/app.xml",
                    ),
                ],
            ),
        ),
        ("docProps/core.xml", core_xml),
        ("docProps/app.xml", app_xml),
        ("ppt/presentation.xml", _presentation_xml(total, notes_count > 0)),
        (
            "ppt/_rels/presentation.xml.rels",
            _presentation_rels_xml(total, notes_count > 0),
        ),
        ("ppt/theme/theme1.xml", THEME_XML),
        ("ppt/slideMasters/slideMaster1.xml", SLIDE_MASTER_XML),
        (
            "ppt/slideMasters/_rels/slideMaster1.xml.rels",
            _rels_xml(
                [
                    ("rId1", REL_LAYOUT, "../slideLayouts/slideLayout1.xml"),
                    ("rId2", REL_THEME, "../theme/theme1.xml"),
                ],
            ),
        ),
        ("ppt/slideLayouts/slideLayout1.xml", SLIDE_LAYOUT_XML),
        (
            "ppt/slideLayouts/_rels/slideLayout1.xml.rels",
            _rels_xml([("rId1", REL_MASTER, "../slideMasters/slideMaster1.xml")]),
        ),
    ]
    if notes_count:
        package.extend(
            [
                ("ppt/notesMasters/notesMaster1.xml", NOTES_MASTER_XML),
                (
                    "ppt/notesMasters/_rels/notesMaster1.xml.rels",
                    _rels_xml([("rId1", REL_THEME, "../theme/theme1.xml")]),
                ),
            ],
        )

    for index, slide in enumerate(slides, start=1):
        slide_xml = _slide_xml(
            slide,
            theme=theme,
            index=index,
            total=total,
            deck_title=normalized["title"],
            author=normalized["author"],
        )
        package.append((f"ppt/slides/slide{index}.xml", slide_xml))
        rel_entries: list[tuple[str, str, str]] = [
            ("rId1", REL_LAYOUT, "../slideLayouts/slideLayout1.xml"),
        ]
        note_idx = notes_by_slide.get(index)
        if note_idx is not None:
            rel_entries.append(
                (
                    "rId2",
                    REL_NOTES_SLIDE,
                    f"../notesSlides/notesSlide{note_idx}.xml",
                ),
            )
        package.append(
            (f"ppt/slides/_rels/slide{index}.xml.rels", _rels_xml(rel_entries)),
        )

    for note_idx, (slide_idx, notes_text) in enumerate(notes_entries, start=1):
        package.append(
            (
                f"ppt/notesSlides/notesSlide{note_idx}.xml",
                _notes_slide_xml(notes_text),
            ),
        )
        package.append(
            (
                f"ppt/notesSlides/_rels/notesSlide{note_idx}.xml.rels",
                _rels_xml(
                    [
                        (
                            "rId1",
                            REL_SLIDE,
                            f"../slides/slide{slide_idx}.xml",
                        ),
                        ("rId2", REL_NOTES_MASTER, "../notesMasters/notesMaster1.xml"),
                    ],
                ),
            ),
        )

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, content in package:
            archive.writestr(
                path,
                content.encode("utf-8") if isinstance(content, str) else content,
            )
    meta = {
        "slides": total,
        "notes": notes_count,
        "theme": theme.key,
        "theme_label": theme.label,
        "title": normalized["title"],
        "slide_titles": [
            slide["title"] or slide["layout"] for slide in slides
        ],
    }
    return buffer.getvalue(), meta


def write_pptx(deck: Any, path: Any) -> dict[str, Any]:
    """Write a deck to *path* and return metadata."""
    data, meta = build_pptx(deck)
    from pathlib import Path

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    meta["bytes"] = len(data)
    meta["path"] = str(target.resolve())
    return meta
