# -*- coding: utf-8 -*-
"""``reference_read`` tool: let the agent read skill reference templates and
dictionary documents without exposing arbitrary filesystem access."""
from __future__ import annotations

from pathlib import Path

from agentscope.message import TextBlock, ToolResultState
from agentscope.permission import PermissionBehavior, PermissionDecision
from agentscope.tool import FunctionTool, ToolBase, ToolChunk

READ_ONLY_ALLOW = PermissionDecision(
    behavior=PermissionBehavior.ALLOW,
    message="只读参考文件工具，自动允许。",
)

_ALLOWED_SUFFIXES = {".md", ".markdown", ".txt", ".yml", ".yaml", ".json"}
_MAX_CHARS = 20000


def _chunk(text: str) -> ToolChunk:
    return ToolChunk(
        content=[TextBlock(text=text)],
        state=ToolResultState.SUCCESS,
    )


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def build_reference_tools(
    skills_dir: Path,
    dictionary_dir: Path,
) -> list[ToolBase]:
    """Create the ``reference_read`` tool restricted to skills + dictionary."""
    skills_dir = Path(skills_dir)
    dictionary_dir = Path(dictionary_dir)

    def _candidates(rel: str) -> list[Path]:
        candidates: list[Path] = []
        # Under the skills directory: direct, or relative to any skill folder.
        candidates.append(skills_dir / rel)
        if skills_dir.is_dir():
            for child in sorted(skills_dir.iterdir()):
                if child.is_dir():
                    candidates.append(child / rel)
                    candidates.append(child / "reference" / rel)
        # Under the dictionary directory.
        candidates.append(dictionary_dir / rel)
        if rel.startswith("dictionary/"):
            candidates.append(dictionary_dir / rel[len("dictionary/") :])
        if rel.startswith("skills/"):
            candidates.append(skills_dir / rel[len("skills/") :])
        return candidates

    async def reference_read(path: str) -> ToolChunk:
        """读取技能参考模板或资料库文件（只读，路径相对于技能目录或 dictionary 目录）。"""
        raw = (path or "").strip().replace("\\", "/")
        if not raw:
            raise ValueError("path 不能为空，例如 reference/index.md")
        if raw.startswith("/") or ".." in raw.split("/") or ":" in raw.split("/")[0]:
            raise ValueError("只允许读取技能或资料库目录内的相对路径")
        rel = raw.lstrip("./")
        roots = [skills_dir, dictionary_dir]
        for candidate in _candidates(rel):
            if not candidate.is_file():
                continue
            if not any(_is_within(candidate, root) for root in roots):
                continue
            if candidate.suffix.lower() not in _ALLOWED_SUFFIXES:
                continue
            try:
                text = candidate.read_text(encoding="utf-8-sig")
            except OSError as exc:
                raise ValueError(f"读取失败: {exc}") from exc
            truncated = len(text) > _MAX_CHARS
            if truncated:
                text = text[:_MAX_CHARS] + "\n……（内容过长，已截断）"
            try:
                display = candidate.resolve().relative_to(
                    Path(skills_dir).resolve().parent.parent,
                ).as_posix()
            except ValueError:
                display = candidate.name
            return _chunk(f"[文件: {display} | {len(text)} 字符]\n\n{text}")

        available: list[str] = []
        if skills_dir.is_dir():
            for file in sorted(skills_dir.rglob("*")):
                if file.is_file() and file.suffix.lower() in _ALLOWED_SUFFIXES:
                    available.append(
                        file.relative_to(skills_dir).as_posix(),
                    )
        for name in ("README.md", "glossary.yml", "quantification.yml", "scenarios.yml"):
            if (dictionary_dir / name).is_file():
                available.append(f"dictionary/{name}")
        raise ValueError(
            f"未找到参考文件 '{raw}'。可用路径示例: {', '.join(available[:20]) or '无'}",
        )

    return [
        FunctionTool(
            reference_read,
            name="reference_read",
            description=(
                "读取技能 reference/ 目录下的模板与规则文件，或 dictionary 资料库文档（只读）。"
                "路径相对于技能目录（如 reference/index.md、reference/scenarios/meeting_minutes.md）"
                "或项目根目录（如 dictionary/glossary.yml）。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "相对路径，如 reference/index.md、reference/extraction_rules.md、reference/scenarios/generic.md",
                    },
                },
                "required": ["path"],
            },
            is_concurrency_safe=True,
            is_read_only=True,
            permission=READ_ONLY_ALLOW,
        ),
    ]
