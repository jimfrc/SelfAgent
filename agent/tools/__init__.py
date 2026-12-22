# -*- coding: utf-8 -*-
"""Shared / generic tool scripts for skills and sub-agents.

Put reusable tools here when more than one skill (or a future sub-agent) needs
them; skill-specific rendering/generation scripts stay in
``agent/skills/<skill>/scripts/``.  Modules here are imported lazily by
``agent.subagent.skill_runner`` according to each sub-agent's ``tool_scripts``
references, so they never occupy the base prompt.

Current builders:
* ``attachment`` ─ attachment_outline / read / find / build_cards
* ``dictionary`` ─ dictionary_lookup / entry / compute / quantify
* ``reference``  ─ reference_read
* ``knowledge``  ─ assembles the three above into the knowledge-skill toolset
* ``drawing``    ─ drawing_chart / drawing_create_svg FunctionTool wrappers
* ``ppt``        ─ ppt_create FunctionTool wrapper
(``drawing`` / ``ppt`` are intentionally not imported below so their skill
scripts stay lazy until the corresponding sub-agent loads its ``tool_scripts``.)
"""

from .attachment import build_attachment_tools
from .dictionary import build_dictionary_tools
from .knowledge import build_knowledge_tools
from .reference import build_reference_tools

__all__ = [
    "build_attachment_tools",
    "build_dictionary_tools",
    "build_knowledge_tools",
    "build_reference_tools",
]
