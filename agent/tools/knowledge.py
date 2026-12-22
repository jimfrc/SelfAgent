# -*- coding: utf-8 -*-
"""Knowledge-skill tool builder (shared adapters in ``agent/tools``).

Standard builder signature ``(runtime, bundle, context) -> list[ToolBase]``
for the ``skill_runner``.  It assembles the shared attachment / dictionary /
reference tools from the other modules in ``agent/tools/``.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from agentscope.tool import ToolBase

from .attachment import build_attachment_tools
from .dictionary import build_dictionary_tools
from .reference import build_reference_tools

if TYPE_CHECKING:
    from ..subagent.base import SubAgentContext


def build_knowledge_tools(
    runtime: Any,
    bundle: Any,
    context: SubAgentContext,
) -> list[ToolBase]:
    """Build attachment / dictionary / reference tools for the knowledge skill."""
    tools: list[ToolBase] = []
    tools.extend(
        build_attachment_tools(
            runtime.store,
            dictionary=runtime.dictionary,
            card_model=bundle.fast,
        ),
    )
    tools.extend(
        build_dictionary_tools(runtime.dictionary, store=runtime.store),
    )
    tools.extend(
        build_reference_tools(
            runtime.settings.skills_dir,
            runtime.settings.dictionary_dir,
        ),
    )
    return tools
