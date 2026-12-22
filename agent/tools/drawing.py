# -*- coding: utf-8 -*-
"""Drawing tool script (shared tools folder; lazily loaded by ``skill_call``).

The SVG renderer/validator stays in ``agent/skills/drawing/scripts/charts.py``;
this module defines the FunctionTool wrappers referenced by
``agent/subagent/drawing.py`` via ``tool_scripts``.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolBase, ToolChunk

from agent.skills.drawing.scripts.charts import (
    CHART_TYPES,
    PALETTES,
    render_chart_svg,
    validate_svg,
)

if TYPE_CHECKING:
    from agent.subagent.base import SubAgentContext

ALLOW = PermissionDecision(
    behavior=PermissionBehavior.ALLOW,
    message="绘图产物写入本地产物目录，自动允许。",
)


def _chunk(text: str) -> ToolChunk:
    return ToolChunk(
        content=[TextBlock(text=text)],
        state=ToolResultState.SUCCESS,
    )


def build_drawing_tools(
    runtime: Any,
    bundle: Any,
    context: SubAgentContext,
) -> list[ToolBase]:
    """Build the drawing tools bound to the per-run artifact context."""

    async def drawing_chart(
        chart_type: str,
        title: str,
        data: list[dict[str, Any]],
        subtitle: str = "",
        x_label: str = "",
        y_label: str = "",
        filename: str = "",
        palette: str = "default",
        width: int = 960,
        height: int = 600,
    ) -> ToolChunk:
        """根据数据生成 SVG 统计图表并保存为文件。"""
        svg = render_chart_svg(
            chart_type,
            title,
            data,
            subtitle=subtitle,
            x_label=x_label,
            y_label=y_label,
            width=width,
            height=height,
            palette=palette,
        )
        artifact = context.save_artifact(
            kind="svg",
            content=svg,
            suffix=".svg",
            filename=filename,
            default_stem="chart",
            description=f"{chart_type} 图表：{title}",
            subdir="drawing",
        )
        return _chunk(
            f"已生成 SVG 图表。\n- 文件: {artifact.filename}\n"
            f"- 路径: {artifact.relative_path or artifact.path}\n"
            f"- 类型: {chart_type} | 数据点: {len(data)}",
        )

    async def drawing_create_svg(
        svg: str,
        filename: str = "",
        title: str = "",
        description: str = "",
    ) -> ToolChunk:
        """保存模型绘制的完整 SVG（流程图、示意图、插画等）。"""
        normalized = validate_svg(svg)
        artifact = context.save_artifact(
            kind="svg",
            content=normalized,
            suffix=".svg",
            filename=filename,
            default_stem="drawing",
            description=description or title or "SVG 图形",
            subdir="drawing",
        )
        return _chunk(
            f"已保存 SVG 图形。\n- 文件: {artifact.filename}\n"
            f"- 路径: {artifact.relative_path or artifact.path}\n"
            f"- 大小: {artifact.bytes} 字节",
        )

    return [
        FunctionTool(
            drawing_chart,
            name="drawing_chart",
            description=(
                "根据结构化数据生成准确的 SVG 统计图表并保存到产物目录。"
                "支持 bar（柱状图）、line（折线图）、pie（饼图）、donut（环形图）。"
                "data 为 [{\"label\": \"标签\", \"value\": 数值}, ...]。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "chart_type": {
                        "type": "string",
                        "enum": list(CHART_TYPES),
                        "description": "图表类型：bar / line / pie / donut",
                    },
                    "title": {"type": "string", "description": "图表标题"},
                    "data": {
                        "type": "array",
                        "description": "数据点数组，每项包含 label 与 value",
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string", "description": "分类/项目名称"},
                                "value": {"type": "number", "description": "数值"},
                            },
                            "required": ["label", "value"],
                        },
                    },
                    "subtitle": {"type": "string", "description": "副标题（可选）"},
                    "x_label": {"type": "string", "description": "X 轴标题（可选）"},
                    "y_label": {"type": "string", "description": "Y 轴标题（可选）"},
                    "filename": {
                        "type": "string",
                        "description": "输出文件名（不含路径，可省略 .svg）",
                    },
                    "palette": {
                        "type": "string",
                        "enum": list(PALETTES),
                        "description": "配色方案，默认 default",
                    },
                    "width": {"type": "integer", "description": "画布宽度（像素，默认 960）"},
                    "height": {"type": "integer", "description": "画布高度（像素，默认 600）"},
                },
                "required": ["chart_type", "title", "data"],
            },
            is_concurrency_safe=False,
            is_read_only=False,
            permission=ALLOW,
        ),
        FunctionTool(
            drawing_create_svg,
            name="drawing_create_svg",
            description=(
                "校验并保存完整的 SVG 代码为 .svg 文件，适用于流程图、架构图、示意图、插画等。"
                "禁止包含 script、事件属性或外部资源引用。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "svg": {
                        "type": "string",
                        "description": "完整的 SVG 源码，根元素为 <svg xmlns=...>",
                    },
                    "filename": {
                        "type": "string",
                        "description": "输出文件名（不含路径，可省略 .svg）",
                    },
                    "title": {"type": "string", "description": "图形标题（可选）"},
                    "description": {"type": "string", "description": "产物说明（可选）"},
                },
                "required": ["svg"],
            },
            is_concurrency_safe=False,
            is_read_only=False,
            permission=ALLOW,
        ),
    ]
