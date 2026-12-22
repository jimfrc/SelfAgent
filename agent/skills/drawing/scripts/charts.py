# -*- coding: utf-8 -*-
"""Dependency-free SVG chart renderer for the drawing sub-agent.

Supports ``bar``, ``line``, ``pie`` and ``donut`` charts.  The generated SVG
is self-contained (no scripts, no external resources) and uses CJK-friendly
font fallbacks so Chinese labels render in browsers.
"""
from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from typing import Any
from xml.sax.saxutils import escape as _xml_escape

FONT_STACK = (
    "'Microsoft YaHei', 'PingFang SC', 'Noto Sans CJK SC', "
    "'Source Han Sans SC', Arial, sans-serif"
)

CHART_TYPES = ("bar", "line", "pie", "donut")

PALETTES: dict[str, list[str]] = {
    "default": [
        "#2563EB",
        "#F59E0B",
        "#10B981",
        "#EF4444",
        "#8B5CF6",
        "#EC4899",
        "#14B8A6",
        "#F97316",
    ],
    "vivid": [
        "#4F46E5",
        "#06B6D4",
        "#22C55E",
        "#FACC15",
        "#F43F5E",
        "#A855F7",
        "#FB923C",
        "#0EA5E9",
    ],
    "pastel": [
        "#93C5FD",
        "#FCD34D",
        "#86EFAC",
        "#FCA5A5",
        "#C4B5FD",
        "#F9A8D4",
        "#5EEAD4",
        "#FDBA74",
    ],
    "mono": [
        "#1F2937",
        "#4B5563",
        "#6B7280",
        "#9CA3AF",
        "#374151",
        "#111827",
        "#D1D5DB",
        "#E5E7EB",
    ],
}

_FORBIDDEN_SVG_TAGS = {
    "script",
    "foreignobject",
    "iframe",
    "object",
    "embed",
    "image",
    "audio",
    "video",
    "use",
}


def _esc(value: Any) -> str:
    return _xml_escape(str(value), {'"': "&quot;", "'": "&apos;"})


def _truncate(text: str, limit: int) -> str:
    text = str(text)
    return text if len(text) <= limit else text[: max(1, limit - 1)] + "…"


def _fmt_num(value: float) -> str:
    if abs(value - round(value)) < 1e-9:
        return f"{int(round(value)):,}"
    if abs(value) >= 100:
        return f"{value:,.1f}"
    return f"{value:.2f}".rstrip("0").rstrip(".")


def parse_chart_data(data: Any) -> list[tuple[str, float]]:
    """Validate chart data as ``[{"label": str, "value": number}, ...]``."""
    if not isinstance(data, list) or not data:
        raise ValueError("data 必须是非空数组，元素形如 {\"label\": \"一月\", \"value\": 12}。")
    if len(data) > 60:
        raise ValueError("data 数据点过多（最多 60 个），请先聚合。")
    items: list[tuple[str, float]] = []
    for index, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"data 第 {index} 项必须是对象，包含 label 与 value。")
        label = str(item.get("label", "")).strip()
        if not label:
            raise ValueError(f"data 第 {index} 项缺少 label。")
        raw_value = item.get("value")
        if isinstance(raw_value, bool) or raw_value is None:
            raise ValueError(f"data 第 {index} 项的 value 必须是数字。")
        try:
            value = float(raw_value)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"data 第 {index} 项的 value 必须是数字，收到 {raw_value!r}。",
            ) from exc
        if not math.isfinite(value):
            raise ValueError(f"data 第 {index} 项的 value 必须是有限数字。")
        items.append((label, value))
    return items


def _nice_scale(
    vmin: float,
    vmax: float,
    ticks: int = 4,
) -> tuple[float, float, list[float]]:
    if abs(vmax - vmin) < 1e-12:
        if abs(vmax) < 1e-12:
            vmax = vmin + 1.0
        else:
            vmin, vmax = vmin - abs(vmax) * 0.1, vmax + abs(vmax) * 0.1
    span = vmax - vmin
    raw_step = span / max(1, ticks)
    magnitude = 10 ** math.floor(math.log10(raw_step)) if raw_step > 0 else 1.0
    norm = raw_step / magnitude
    if norm <= 1:
        step = 1 * magnitude
    elif norm <= 2:
        step = 2 * magnitude
    elif norm <= 5:
        step = 5 * magnitude
    else:
        step = 10 * magnitude
    lo = math.floor(vmin / step) * step
    hi = math.ceil(vmax / step) * step
    if hi <= lo:
        hi = lo + step
    count = int(round((hi - lo) / step))
    values = [lo + i * step for i in range(count + 1)]
    return lo, hi, values


def _polar(cx: float, cy: float, r: float, deg: float) -> tuple[float, float]:
    rad = math.radians(deg)
    return cx + r * math.cos(rad), cy + r * math.sin(rad)


def _slice_path(cx: float, cy: float, r: float, start: float, end: float) -> str:
    if end - start >= 359.999:
        return (
            f"M {cx + r:.2f} {cy:.2f} "
            f"A {r:.2f} {r:.2f} 0 1 1 {cx - r:.2f} {cy:.2f} "
            f"A {r:.2f} {r:.2f} 0 1 1 {cx + r:.2f} {cy:.2f} Z"
        )
    x1, y1 = _polar(cx, cy, r, start)
    x2, y2 = _polar(cx, cy, r, end)
    large = 1 if (end - start) > 180 else 0
    return (
        f"M {cx:.2f} {cy:.2f} L {x1:.2f} {y1:.2f} "
        f"A {r:.2f} {r:.2f} 0 {large} 1 {x2:.2f} {y2:.2f} Z"
    )


def _render_axes_chart(
    chart_type: str,
    items: list[tuple[str, float]],
    *,
    width: int,
    height: int,
    colors: list[str],
    title_y: int,
    subtitle: str,
    x_label: str,
    y_label: str,
) -> list[str]:
    parts: list[str] = []
    labels = [label for label, _ in items]
    values = [value for _, value in items]

    pad_left = 88
    pad_right = 40
    pad_top = title_y + (34 if subtitle else 16) + 18
    pad_bottom = 78
    plot_w = width - pad_left - pad_right
    plot_h = height - pad_top - pad_bottom
    if x_label:
        pad_bottom += 4
    if plot_h < 120:
        plot_h = 120
    plot_left = pad_left
    plot_top = pad_top
    plot_bottom = plot_top + plot_h

    if chart_type == "bar":
        low, high, tick_values = _nice_scale(min(0.0, min(values)), max(0.0, max(values)))
    else:
        data_min, data_max = min(values), max(values)
        pad = (data_max - data_min) * 0.12 if data_max != data_min else max(abs(data_max) * 0.1, 1.0)
        low, high, tick_values = _nice_scale(data_min - pad, data_max + pad)

    def y_of(value: float) -> float:
        return plot_top + (high - value) / (high - low) * plot_h

    # Grid lines + y axis ticks
    for tick in tick_values:
        y = y_of(tick)
        parts.append(
            f'<line x1="{plot_left}" y1="{y:.2f}" x2="{plot_left + plot_w}" '
            f'y2="{y:.2f}" stroke="#E5E7EB" stroke-width="1"/>',
        )
        parts.append(
            f'<text x="{plot_left - 12}" y="{y + 4:.2f}" text-anchor="end" '
            f'font-family="{FONT_STACK}" font-size="12" fill="#6B7280">'
            f"{_esc(_fmt_num(tick))}</text>",
        )
    # Axes
    parts.append(
        f'<line x1="{plot_left}" y1="{plot_top}" x2="{plot_left}" '
        f'y2="{plot_bottom}" stroke="#9CA3AF" stroke-width="1.5"/>',
    )
    parts.append(
        f'<line x1="{plot_left}" y1="{plot_bottom}" x2="{plot_left + plot_w}" '
        f'y2="{plot_bottom}" stroke="#9CA3AF" stroke-width="1.5"/>',
    )

    n = len(items)
    if chart_type == "bar":
        baseline = y_of(0.0)
        slot = plot_w / max(1, n)
        bar_w = max(8.0, min(72.0, slot * 0.62))
        for i, (label, value) in enumerate(items):
            center = plot_left + slot * (i + 0.5)
            x = center - bar_w / 2
            y_val = y_of(value)
            top = min(y_val, baseline)
            bar_h = max(1.0, abs(baseline - y_val))
            color = colors[i % len(colors)]
            parts.append(
                f'<rect x="{x:.2f}" y="{top:.2f}" width="{bar_w:.2f}" '
                f'height="{bar_h:.2f}" rx="4" fill="{color}"/>',
            )
            label_y = top - 8 if value >= 0 else top + bar_h + 16
            parts.append(
                f'<text x="{center:.2f}" y="{label_y:.2f}" text-anchor="middle" '
                f'font-family="{FONT_STACK}" font-size="12" font-weight="600" '
                f'fill="#1F2937">{_esc(_fmt_num(value))}</text>',
            )
            parts.append(
                f'<text x="{center:.2f}" y="{plot_bottom + 22}" text-anchor="middle" '
                f'font-family="{FONT_STACK}" font-size="12" fill="#374151">'
                f"{_esc(_truncate(label, 10))}</text>",
            )
    else:  # line
        if n == 1:
            xs = [plot_left + plot_w / 2]
        else:
            xs = [plot_left + plot_w * i / (n - 1) for i in range(n)]
        ys = [y_of(v) for v in values]
        color = colors[0]
        points = " ".join(f"{x:.2f},{y:.2f}" for x, y in zip(xs, ys))
        parts.append(
            f'<polyline points="{points}" fill="none" stroke="{color}" '
            f'stroke-width="3" stroke-linejoin="round" stroke-linecap="round"/>',
        )
        for i, ((label, value), x, y) in enumerate(zip(items, xs, ys)):
            parts.append(
                f'<circle cx="{x:.2f}" cy="{y:.2f}" r="5" fill="#FFFFFF" '
                f'stroke="{color}" stroke-width="3"/>',
            )
            parts.append(
                f'<text x="{x:.2f}" y="{y - 12:.2f}" text-anchor="middle" '
                f'font-family="{FONT_STACK}" font-size="12" font-weight="600" '
                f'fill="#1F2937">{_esc(_fmt_num(value))}</text>',
            )
            parts.append(
                f'<text x="{x:.2f}" y="{plot_bottom + 22}" text-anchor="middle" '
                f'font-family="{FONT_STACK}" font-size="12" fill="#374151">'
                f"{_esc(_truncate(label, 10))}</text>",
            )
    if y_label:
        parts.append(
            f'<text x="20" y="{plot_top + plot_h / 2:.2f}" text-anchor="middle" '
            f'font-family="{FONT_STACK}" font-size="12" fill="#6B7280" '
            f'transform="rotate(-90 20 {plot_top + plot_h / 2:.2f})">'
            f"{_esc(y_label)}</text>",
        )
    if x_label:
        parts.append(
            f'<text x="{plot_left + plot_w / 2:.2f}" y="{height - 18}" '
            f'text-anchor="middle" font-family="{FONT_STACK}" font-size="12" '
            f'fill="#6B7280">{_esc(x_label)}</text>',
        )
    return parts


def _render_pie_chart(
    items: list[tuple[str, float]],
    *,
    donut: bool,
    width: int,
    height: int,
    colors: list[str],
    title_y: int,
    subtitle: str,
) -> list[str]:
    parts: list[str] = []
    for label, value in items:
        if value < 0:
            raise ValueError(f"饼图/环形图不支持负数（{label}: {value}）。")
    total = sum(value for _, value in items)
    if total <= 0:
        raise ValueError("饼图/环形图的数据总和必须大于 0。")
    top = title_y + (34 if subtitle else 16) + 8
    area_h = height - top - 24
    cx = width * 0.34
    cy = top + area_h / 2
    radius = max(60.0, min(width * 0.24, area_h * 0.42))
    start = -90.0
    for index, (label, value) in enumerate(items):
        if value == 0:
            continue
        sweep = 360.0 * value / total
        end = start + sweep
        color = colors[index % len(colors)]
        if sweep >= 359.999:
            parts.append(f'<circle cx="{cx:.2f}" cy="{cy:.2f}" r="{radius:.2f}" fill="{color}"/>')
        else:
            parts.append(
                f'<path d="{_slice_path(cx, cy, radius, start, end)}" fill="{color}" '
                f'stroke="#FFFFFF" stroke-width="1.5"/>',
            )
        pct = value / total * 100
        if pct >= 5:
            mid = start + sweep / 2
            tx, ty = _polar(cx, cy, radius * 0.62, mid)
            parts.append(
                f'<text x="{tx:.2f}" y="{ty + 4:.2f}" text-anchor="middle" '
                f'font-family="{FONT_STACK}" font-size="12" font-weight="600" '
                f'fill="#FFFFFF">{pct:.0f}%</text>',
            )
        start = end
    if donut:
        hole = radius * 0.56
        parts.append(
            f'<circle cx="{cx:.2f}" cy="{cy:.2f}" r="{hole:.2f}" fill="#FFFFFF"/>',
        )
        parts.append(
            f'<text x="{cx:.2f}" y="{cy - 2:.2f}" text-anchor="middle" '
            f'font-family="{FONT_STACK}" font-size="14" fill="#6B7280">总计</text>',
        )
        parts.append(
            f'<text x="{cx:.2f}" y="{cy + 20:.2f}" text-anchor="middle" '
            f'font-family="{FONT_STACK}" font-size="18" font-weight="700" '
            f'fill="#1F2937">{_esc(_fmt_num(total))}</text>',
        )

    # Legend
    legend_x = cx + radius + 42
    available_w = max(120.0, width - legend_x - 24)
    row_h = max(16.0, min(30.0, area_h / max(1, len(items))))
    font_size = 13 if row_h >= 24 else 11
    start_y = cy - row_h * len(items) / 2 + row_h / 2
    for index, (label, value) in enumerate(items):
        y = start_y + index * row_h
        color = colors[index % len(colors)]
        parts.append(
            f'<rect x="{legend_x:.2f}" y="{y - 6:.2f}" width="12" height="12" '
            f'rx="2" fill="{color}"/>',
        )
        pct = value / total * 100
        max_chars = max(4, int((available_w - 110) / (font_size * 0.62)))
        text = f"{_truncate(label, max_chars)}  {_fmt_num(value)}（{pct:.1f}%）"
        parts.append(
            f'<text x="{legend_x + 20:.2f}" y="{y + 4:.2f}" '
            f'font-family="{FONT_STACK}" font-size="{font_size}" fill="#374151">'
            f"{_esc(text)}</text>",
        )
    return parts


def render_chart_svg(
    chart_type: str,
    title: str,
    data: Any,
    *,
    subtitle: str = "",
    x_label: str = "",
    y_label: str = "",
    width: int = 960,
    height: int = 600,
    palette: str = "default",
) -> str:
    """Render a chart to a standalone SVG string."""
    kind = (chart_type or "").strip().lower()
    if kind not in CHART_TYPES:
        raise ValueError(f"不支持的 chart_type '{chart_type}'，可选: {', '.join(CHART_TYPES)}")
    try:
        width = int(width)
        height = int(height)
    except (TypeError, ValueError) as exc:
        raise ValueError("width / height 必须是整数。") from exc
    width = max(480, min(2000, width))
    height = max(360, min(1600, height))
    items = parse_chart_data(data)
    colors = PALETTES.get((palette or "default").strip().lower()) or PALETTES["default"]
    title = str(title or "").strip()
    subtitle = str(subtitle or "").strip()

    parts: list[str] = [
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#FFFFFF" rx="12"/>',
    ]
    title_y = 40
    if title:
        parts.append(
            f'<text x="{width / 2:.2f}" y="{title_y}" text-anchor="middle" '
            f'font-family="{FONT_STACK}" font-size="24" font-weight="700" '
            f'fill="#111827">{_esc(title)}</text>',
        )
    if subtitle:
        parts.append(
            f'<text x="{width / 2:.2f}" y="{title_y + 24}" text-anchor="middle" '
            f'font-family="{FONT_STACK}" font-size="13" fill="#6B7280">'
            f"{_esc(subtitle)}</text>",
        )

    if kind in ("pie", "donut"):
        parts.extend(
            _render_pie_chart(
                items,
                donut=kind == "donut",
                width=width,
                height=height,
                colors=colors,
                title_y=title_y,
                subtitle=subtitle,
            ),
        )
    else:
        parts.extend(
            _render_axes_chart(
                kind,
                items,
                width=width,
                height=height,
                colors=colors,
                title_y=title_y,
                subtitle=subtitle,
                x_label=str(x_label or "").strip(),
                y_label=str(y_label or "").strip(),
            ),
        )

    body = "\n  ".join(parts)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">\n'
        f"  {body}\n"
        f"</svg>\n"
    )


def validate_svg(svg: str) -> str:
    """Validate and lightly normalize a model-authored SVG string.

    Rejects scripts, event handlers, embedded HTML, external references and
    entity declarations so the saved file is safe to open in a browser.
    Returns the SVG text (with ``xmlns`` added if missing).
    """
    if not isinstance(svg, str):
        raise ValueError("svg 必须是字符串。")
    text = svg.strip()
    if not text:
        raise ValueError("svg 内容不能为空。")
    if len(text) > 400_000:
        raise ValueError("SVG 过大（超过 400000 字符），请简化图形。")
    lower = text.lower()
    if "<!doctype" in lower or "<!entity" in lower:
        raise ValueError("SVG 不允许包含 DOCTYPE / ENTITY 声明。")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError(f"SVG 不是合法的 XML：{exc}") from exc

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1].lower()

    if local(root.tag) != "svg":
        raise ValueError("SVG 根元素必须为 <svg>。")
    elements = list(root.iter())
    if len(elements) > 20000:
        raise ValueError("SVG 元素过多，请简化图形。")
    for element in elements:
        tag = local(element.tag)
        if tag in _FORBIDDEN_SVG_TAGS:
            raise ValueError(f"SVG 不允许包含 <{tag}> 元素。")
        for attr_name, attr_value in element.attrib.items():
            attr_local = attr_name.rsplit("}", 1)[-1].lower()
            value_lower = str(attr_value).strip().lower()
            if attr_local.startswith("on"):
                raise ValueError(f"SVG 不允许事件属性 {attr_name}。")
            if "javascript:" in value_lower:
                raise ValueError("SVG 不允许 javascript: 链接。")
            if attr_local in ("href", "src") and not (
                value_lower.startswith("#") or value_lower.startswith("data:")
            ):
                raise ValueError("SVG 不允许引用外部资源。")
    if "http://www.w3.org/2000/svg" not in text[:2000]:
        # Ensure standalone rendering when the model omitted the namespace.
        text = text.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
    return text
