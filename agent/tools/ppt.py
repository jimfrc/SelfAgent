# -*- coding: utf-8 -*-
"""PPT tool script (shared tools folder; lazily loaded by ``skill_call``).

The PPTX writer stays in ``agent/skills/ppt/scripts/pptx_writer.py``; this
module defines the FunctionTool wrapper referenced by
``agent/subagent/ppt.py`` via ``tool_scripts``.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolBase, ToolChunk

from agent.skills.ppt.scripts.pptx_writer import LAYOUTS, THEMES, build_pptx

if TYPE_CHECKING:
    from agent.subagent.base import SubAgentContext

ALLOW = PermissionDecision(
    behavior=PermissionBehavior.ALLOW,
    message="PPT 产物写入本地产物目录，自动允许。",
)


def _chunk(text: str) -> ToolChunk:
    return ToolChunk(
        content=[TextBlock(text=text)],
        state=ToolResultState.SUCCESS,
    )


def build_ppt_tools(
    runtime: Any,
    bundle: Any,
    context: SubAgentContext,
) -> list[ToolBase]:
    """Build the PPT tools bound to the per-run artifact context."""

    async def ppt_create(
        title: str,
        slides: list[dict[str, Any]],
        subtitle: str = "",
        author: str = "",
        filename: str = "",
        theme: str = "ocean",
    ) -> ToolChunk:
        """根据结构化大纲生成 .pptx 演示文稿并保存到产物目录。"""
        deck = {
            "title": title,
            "subtitle": subtitle,
            "author": author,
            "theme": theme,
            "slides": slides,
        }
        data, meta = build_pptx(deck)
        artifact = context.save_artifact(
            kind="pptx",
            content=data,
            suffix=".pptx",
            filename=filename or title,
            default_stem="presentation",
            description=(
                f"PPT《{meta['title']}》：{meta['slides']} 页 / "
                f"主题 {meta['theme_label']}"
            ),
            subdir="ppt",
        )
        titles = "；".join(meta["slide_titles"][:12])
        more = f" 等共 {meta['slides']} 页" if meta["slides"] > 12 else ""
        return _chunk(
            f"已生成 PPTX 演示文稿。\n"
            f"- 文件: {artifact.filename}\n"
            f"- 路径: {artifact.relative_path or artifact.path}\n"
            f"- 页数: {meta['slides']}（含备注 {meta['notes']} 页）\n"
            f"- 主题: {meta['theme_label']}（{meta['theme']}）\n"
            f"- 大纲: {titles}{more}",
        )

    slide_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "layout": {
                "type": "string",
                "enum": list(LAYOUTS),
                "description": "页面版式：title/bullets/section/two_column/quote/closing",
            },
            "title": {"type": "string", "description": "页面标题"},
            "subtitle": {"type": "string", "description": "副标题（title/closing 页）"},
            "bullets": {
                "type": "array",
                "description": "要点列表，可传字符串或 {text, level}（level 0-2）",
                "items": {},
            },
            "left_title": {"type": "string", "description": "双栏页左栏标题"},
            "left": {
                "type": "array",
                "description": "双栏页左栏要点（字符串或 {text, level}）",
                "items": {},
            },
            "right_title": {"type": "string", "description": "双栏页右栏标题"},
            "right": {
                "type": "array",
                "description": "双栏页右栏要点（字符串或 {text, level}）",
                "items": {},
            },
            "quote": {"type": "string", "description": "引语页正文"},
            "attribution": {"type": "string", "description": "引语出处"},
            "notes": {"type": "string", "description": "演讲者备注（讲稿提示）"},
        },
        "required": ["layout", "title"],
    }

    return [
        FunctionTool(
            ppt_create,
            name="ppt_create",
            description=(
                "根据结构化大纲生成 16:9 .pptx 演示文稿并保存。支持 6 种版式："
                "title 封面、bullets 正文、section 章节、two_column 双栏、quote 引语、closing 结束页；"
                "每页可带 notes 演讲者备注。请一次传入完整 slides 数组。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "演示文稿标题"},
                    "subtitle": {"type": "string", "description": "封面副标题（可选）"},
                    "author": {"type": "string", "description": "作者/汇报人（可选）"},
                    "filename": {
                        "type": "string",
                        "description": "输出文件名（不含路径，可省略 .pptx）",
                    },
                    "theme": {
                        "type": "string",
                        "enum": list(THEMES),
                        "description": "主题配色：ocean/forest/sunset/dark/mono/red",
                    },
                    "slides": {
                        "type": "array",
                        "description": "幻灯片数组，每项是一个页面对象",
                        "items": slide_schema,
                    },
                },
                "required": ["title", "slides"],
            },
            is_concurrency_safe=False,
            is_read_only=False,
            permission=ALLOW,
        ),
    ]
