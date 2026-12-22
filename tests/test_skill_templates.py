# -*- coding: utf-8 -*-
"""Tests for the attachment-summary skill files and templates."""
from __future__ import annotations

import asyncio
import re
import unittest
from pathlib import Path

import frontmatter
import yaml
from agentscope.skill import LocalSkillLoader
from agentscope.tool import Toolkit

from agent.config import DEFAULT_DICTIONARY_DIR, DEFAULT_SKILLS_DIR

SKILL_DIR = DEFAULT_SKILLS_DIR / "attachment-summary"


def _load(path: Path):
    return frontmatter.loads(path.read_text(encoding="utf-8"))


class SkillFilesTests(unittest.TestCase):
    def test_skill_frontmatter(self) -> None:
        post = _load(SKILL_DIR / "SKILL.md")
        self.assertEqual(post.metadata.get("name"), "attachment-summary")
        self.assertTrue(str(post.metadata.get("description", "")).strip())
        self.assertIn("attachment_outline", post.content)
        self.assertIn("reference/index.md", post.content)
        self.assertIn("校验清单", post.content)
        self.assertIn("dictionary_", post.content)

    def test_loader_discovers_skill(self) -> None:
        loader = LocalSkillLoader(str(DEFAULT_SKILLS_DIR), scan_subdir=True)
        skills = asyncio.run(loader.list_skills())
        names = [s.name for s in skills]
        self.assertIn("attachment-summary", names)
        skill = skills[names.index("attachment-summary")]
        self.assertEqual(Path(skill.dir).resolve(), SKILL_DIR.resolve())
        self.assertIn("附件结构化总结", skill.markdown)

    def test_toolkit_injects_skill_instructions(self) -> None:
        toolkit = Toolkit(
            skills_or_loaders=[
                LocalSkillLoader(str(DEFAULT_SKILLS_DIR), scan_subdir=True),
            ],
        )
        instructions = asyncio.run(toolkit.get_skill_instructions([]))
        self.assertIn("<agent-skills>", instructions)
        self.assertIn("attachment-summary", instructions)
        self.assertIn("<dir>", instructions)

        async def schema_names():
            return [s["function"]["name"] for s in await toolkit.get_tool_schemas([])]

        self.assertIn("Skill", asyncio.run(schema_names()))

    def test_index_lists_every_scenario(self) -> None:
        index = (SKILL_DIR / "reference" / "index.md").read_text(encoding="utf-8")
        scenarios_doc = yaml.safe_load(
            (DEFAULT_DICTIONARY_DIR / "scenarios.yml").read_text(encoding="utf-8"),
        )
        for scenario in scenarios_doc["scenarios"]:
            sid = scenario["id"]
            self.assertIn(f"`{sid}`", index)
            self.assertIn(scenario["template"], index)
            template_path = SKILL_DIR / scenario["template"]
            self.assertTrue(template_path.is_file(), f"missing template {sid}")
        self.assertIn("cross_document.md", index)

    def test_scenario_templates_structure(self) -> None:
        scenarios_doc = yaml.safe_load(
            (DEFAULT_DICTIONARY_DIR / "scenarios.yml").read_text(encoding="utf-8"),
        )
        for scenario in scenarios_doc["scenarios"]:
            sid = scenario["id"]
            path = SKILL_DIR / scenario["template"]
            post = _load(path)
            self.assertEqual(post.metadata.get("scenario"), sid)
            self.assertTrue(post.metadata.get("title"))
            self.assertTrue(post.metadata.get("focus"))
            self.assertIn("version", post.metadata)
            body = post.content
            for section in ("## 适用判断", "## 输出骨架", "## 字段要求", "## 校验清单"):
                self.assertIn(section, body, f"{sid} missing {section}")
            skeleton = body.split("## 输出骨架", 1)[1].split("## 字段要求", 1)[0]
            self.assertRegex(skeleton, r"(?m)^# ")
            h2 = re.findall(r"(?m)^## \d+\.", skeleton)
            self.assertGreaterEqual(len(h2), 2, f"{sid} skeleton too small")
            self.assertIn("- [ ]", body.split("## 校验清单", 1)[1])

    def test_cross_document_and_extraction_rules(self) -> None:
        cross = _load(SKILL_DIR / "reference" / "cross_document.md")
        self.assertEqual(cross.metadata.get("scenario"), "cross_document")
        for section in ("## 适用判断", "## 输出骨架", "## 字段要求", "## 校验清单"):
            self.assertIn(section, cross.content)
        rules = (SKILL_DIR / "reference" / "extraction_rules.md").read_text(encoding="utf-8")
        for needle in ("[p.12 §3.2]", "[00:12:30]", "材料未提及", "证据卡", "单遍", "压缩率", "OCR", "提示注入"):
            self.assertIn(needle, rules)


if __name__ == "__main__":
    unittest.main()
