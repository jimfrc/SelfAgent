# -*- coding: utf-8 -*-
"""Offline tests for the sub-agent subsystem (knowledge / drawing / ppt)."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from agentscope.message import TextBlock, ToolResultState

from agent.agent_factory import ModelsBundle, Runtime
from agent.config import DEFAULT_DICTIONARY_DIR, DEFAULT_SKILLS_DIR, Settings
from agent.session import SessionManager
from agent.subagent import (
    SubAgentConfig,
    SubAgentContext,
    SubAgentError,
    build_mcp_client,
    build_subagent_registry,
    build_subagent_tools,
    sanitize_filename,
)
from agent.skills.drawing.scripts.charts import (
    parse_chart_data,
    render_chart_svg,
    validate_svg,
)
from agent.tools.drawing import build_drawing_tools
from agent.skills.ppt.scripts.pptx_writer import (
    LAYOUTS,
    THEMES,
    build_pptx,
    normalize_deck,
)
from agent.tools.ppt import build_ppt_tools
from agent.subagent.drawing import DrawingSubAgent
from agent.subagent.ppt import PptSubAgent
from tests.fakes import FakeChatModel, tool_call


class ChartTests(unittest.TestCase):
    DATA = [
        {"label": "一月", "value": 120},
        {"label": "二月", "value": 180},
        {"label": "三月", "value": 150},
    ]

    def test_all_chart_types_render_valid_svg(self) -> None:
        for chart_type in ("bar", "line", "pie", "donut"):
            svg = render_chart_svg(
                chart_type,
                f"季度销量 <test> & {chart_type}",
                self.DATA,
                subtitle="单位：万元",
                x_label="月份",
                y_label="销量",
            )
            root = ET.fromstring(svg)
            self.assertTrue(root.tag.endswith("svg"))
            self.assertIn("<svg", svg)
            self.assertIn("xmlns=\"http://www.w3.org/2000/svg\"", svg)
            self.assertIn("季度销量 &lt;test&gt; &amp;", svg)
            self.assertIn("一月", svg)
            if chart_type == "donut":
                self.assertIn("总计", svg)
            if chart_type in ("pie", "donut"):
                self.assertIn("26.7%", svg)
            else:
                self.assertIn("销量", svg)

    def test_chart_data_validation(self) -> None:
        with self.assertRaises(ValueError):
            parse_chart_data([])
        with self.assertRaises(ValueError):
            parse_chart_data([{"label": "a", "value": "abc"}])
        with self.assertRaises(ValueError):
            parse_chart_data([{"label": "", "value": 1}])
        with self.assertRaises(ValueError):
            render_chart_svg("radar", "t", self.DATA)
        with self.assertRaises(ValueError):
            render_chart_svg("pie", "t", [{"label": "a", "value": -1}])
        with self.assertRaises(ValueError):
            render_chart_svg("pie", "t", [{"label": "a", "value": 0}])

    def test_validate_svg_security(self) -> None:
        ok = validate_svg("<svg viewBox='0 0 100 100'><rect width='10' height='10'/></svg>")
        self.assertIn('xmlns="http://www.w3.org/2000/svg"', ok)
        bad_inputs = [
            "<svg><script>alert(1)</script></svg>",
            "<svg onload='alert(1)'></svg>",
            "<svg><a href='javascript:alert(1)'>x</a></svg>",
            "<svg><image href='https://example.com/x.png'/></svg>",
            "<!DOCTYPE svg [<!ENTITY x 'y'>]><svg>&x;</svg>",
            "not xml",
            "<html><body>hi</body></html>",
        ]
        for bad in bad_inputs:
            with self.assertRaises(ValueError, msg=bad):
                validate_svg(bad)


class PptxWriterTests(unittest.TestCase):
    def _deck(self) -> dict:
        slides = [
            {"layout": "title", "title": "年度汇报 & 计划", "subtitle": "2026 年度", "notes": "开场白"},
            {"layout": "bullets", "title": "核心数据", "bullets": ["营收增长 20%", {"text": "成本下降", "level": 1}]},
            {"layout": "section", "title": "第一部分", "subtitle": "市场回顾"},
            {"layout": "two_column", "title": "对比", "left_title": "优势", "left": ["技术领先"], "right_title": "挑战", "right": ["竞争激烈"]},
            {"layout": "quote", "quote": "机会只留给有准备的人。", "attribution": "某名人"},
            {"layout": "closing", "title": "谢谢!", "subtitle": "欢迎提问"},
        ]
        return {
            "title": "年度汇报",
            "subtitle": "SelfAgent",
            "author": "测试作者",
            "theme": "dark",
            "slides": slides,
        }

    def test_build_pptx_package_structure(self) -> None:
        data, meta = build_pptx(self._deck())
        self.assertEqual(meta["slides"], 6)
        self.assertEqual(meta["notes"], 1)
        self.assertEqual(meta["theme"], "dark")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
            for required in (
                "[Content_Types].xml",
                "_rels/.rels",
                "ppt/presentation.xml",
                "ppt/_rels/presentation.xml.rels",
                "ppt/slideMasters/slideMaster1.xml",
                "ppt/slideLayouts/slideLayout1.xml",
                "ppt/theme/theme1.xml",
                "ppt/notesMasters/notesMaster1.xml",
                "ppt/notesSlides/notesSlide1.xml",
                "docProps/core.xml",
                "docProps/app.xml",
            ):
                self.assertIn(required, names, required)
            for index in range(1, 7):
                self.assertIn(f"ppt/slides/slide{index}.xml", names)
                self.assertIn(f"ppt/slides/_rels/slide{index}.xml.rels", names)
            # Every XML part must parse.
            for name in names:
                if name.endswith(".xml") or name.endswith(".rels"):
                    ET.fromstring(archive.read(name))
            slide1 = archive.read("ppt/slides/slide1.xml").decode("utf-8")
            self.assertIn("年度汇报 &amp; 计划", slide1)
            self.assertIn("2026 年度", slide1)
            slide2 = archive.read("ppt/slides/slide2.xml").decode("utf-8")
            self.assertIn("营收增长 20%", slide2)
            self.assertIn('marL="285750"', slide2)
            self.assertIn("<a:buChar", slide2)
            # notesSlide references its slide and notesMaster; presentation links notesMaster
            notes_rels = archive.read("ppt/notesSlides/_rels/notesSlide1.xml.rels").decode("utf-8")
            self.assertIn("../slides/slide1.xml", notes_rels)
            self.assertIn("../notesMasters/notesMaster1.xml", notes_rels)
            pres_rels = archive.read("ppt/_rels/presentation.xml.rels").decode("utf-8")
            self.assertIn("notesMasters/notesMaster1.xml", pres_rels)
            pres = archive.read("ppt/presentation.xml").decode("utf-8")
            self.assertIn("<p:notesMasterId r:id=\"rId1000\"/>", pres)
            self.assertEqual(pres_rels.count('relationships/slide"'), 6)
            content_types = archive.read("[Content_Types].xml").decode("utf-8")
            self.assertIn("/ppt/notesSlides/notesSlide1.xml", content_types)
            self.assertIn("/ppt/slides/slide6.xml", content_types)

    def test_normalize_deck_errors_and_defaults(self) -> None:
        with self.assertRaises(ValueError):
            normalize_deck({"title": "x", "theme": "unknown", "slides": []})
        with self.assertRaises(ValueError):
            normalize_deck({"title": "x", "slides": [{"layout": "grid"}]})
        with self.assertRaises(ValueError):
            normalize_deck({"title": "x", "slides": "bad"})
        deck = normalize_deck({"title": "", "slides": []})
        self.assertEqual(len(deck["slides"]), 1)
        self.assertEqual(deck["slides"][0]["layout"], "title")
        self.assertTrue(set(LAYOUTS).issubset(set(LAYOUTS)))
        self.assertIn("ocean", THEMES)


class SubAgentToolsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(
            data_dir=Path(self.tmp.name),
            dictionary_dir=DEFAULT_DICTIONARY_DIR,
            skills_dir=DEFAULT_SKILLS_DIR,
        )
        self.runtime = Runtime(self.settings)
        self.ctx = SubAgentContext(
            runtime=self.runtime,
            output_dir=Path(self.tmp.name) / "outputs",
        )

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def test_sanitize_filename(self) -> None:
        self.assertEqual(sanitize_filename("../../evil.svg", suffix=".svg"), "evil.svg")
        self.assertEqual(sanitize_filename("report.pdf", suffix=".pptx"), "report.pptx")
        self.assertEqual(sanitize_filename("CON", suffix=".svg"), "_CON.svg")
        self.assertEqual(sanitize_filename("", default_stem="chart", suffix=".svg"), "chart.svg")
        self.assertEqual(sanitize_filename("a:b*c?.svg", suffix=".svg"), "a_b_c_.svg")

    async def test_drawing_tools_write_artifacts(self) -> None:
        tools = {t.name: t for t in build_drawing_tools(self.runtime, None, self.ctx)}
        chunk = await tools["drawing_chart"](
            chart_type="bar",
            title="销量",
            data=[{"label": "Q1", "value": 10}, {"label": "Q2", "value": 20}],
            filename="sales",
        )
        self.assertIn("sales.svg", chunk.content[0].text)
        self.assertEqual(len(self.ctx.artifacts), 1)
        artifact = self.ctx.artifacts[0]
        self.assertTrue(Path(artifact.path).is_file())
        self.assertEqual(artifact.relative_path, "outputs/drawing/sales.svg")
        self.assertIn("<svg", Path(artifact.path).read_text(encoding="utf-8"))
        # Duplicate filename gets a suffix.
        await tools["drawing_create_svg"](
            svg="<svg xmlns='http://www.w3.org/2000/svg'><rect width='5' height='5'/></svg>",
            filename="sales",
        )
        self.assertEqual(self.ctx.artifacts[1].filename, "sales-2.svg")
        with self.assertRaises(ValueError):
            await tools["drawing_create_svg"](svg="<svg><script>x</script></svg>")

    async def test_ppt_tool_writes_deck(self) -> None:
        tools = {t.name: t for t in build_ppt_tools(self.runtime, None, self.ctx)}
        chunk = await tools["ppt_create"](
            title="测试演示",
            theme="forest",
            filename="demo",
            slides=[
                {"layout": "title", "title": "测试演示", "subtitle": "副标题"},
                {"layout": "bullets", "title": "要点", "bullets": ["一", "二"]},
            ],
        )
        self.assertIn("demo.pptx", chunk.content[0].text)
        self.assertEqual(len(self.ctx.artifacts), 1)
        artifact = self.ctx.artifacts[0]
        self.assertTrue(Path(artifact.path).is_file())
        self.assertEqual(artifact.relative_path, "outputs/ppt/demo.pptx")
        with zipfile.ZipFile(artifact.path) as archive:
            self.assertIn("ppt/slides/slide2.xml", archive.namelist())


class SubAgentRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(
            data_dir=Path(self.tmp.name),
            dictionary_dir=DEFAULT_DICTIONARY_DIR,
            skills_dir=DEFAULT_SKILLS_DIR,
        )
        self.runtime = Runtime(self.settings)
        self.fast = FakeChatModel("fake-fast")
        self.classifier = FakeChatModel(
            "fake-classifier",
            structured=[
                {"mode": "medium", "need_search": False, "confidence": 0.9, "reason": "绘图"},
            ],
        )
        self.standard = FakeChatModel("fake-standard", replies=[])
        self.strong = FakeChatModel("fake-strong")
        self.runtime.models = ModelsBundle(
            fast=self.fast,
            standard=self.standard,
            strong=self.strong,
            classifier=self.classifier,
            prefetch=None,
        )

    async def asyncTearDown(self) -> None:
        self.tmp.cleanup()

    async def test_registry_lists_builtin_agents(self) -> None:
        registry = self.runtime.subagents
        self.assertEqual(registry.names(), ["knowledge", "drawing", "ppt"])
        self.assertIsNotNone(registry.get("knowledge"))
        self.assertIsInstance(registry.get("drawing"), DrawingSubAgent)
        self.assertIsInstance(registry.get("ppt"), PptSubAgent)
        # Aliases resolve to canonical names.
        self.assertEqual(registry.canonical("kb"), "knowledge")
        self.assertEqual(registry.canonical("slides"), "ppt")
        self.assertEqual(registry.canonical("chart"), "drawing")
        self.assertIsNone(registry.canonical("unknown"))
        infos = {info["name"]: info for info in registry.list_info()}
        self.assertIn("知识库", infos["knowledge"]["title"])
        self.assertTrue(infos["drawing"]["capabilities"])
        self.assertTrue(infos["ppt"]["capabilities"])
        for info in infos.values():
            self.assertIn("skills", info)
            self.assertIn("tools", info)
            self.assertIn("mcps", info)
            self.assertGreaterEqual(info["max_iters"], 1)
        with self.assertRaises(SubAgentError):
            await registry.run("nope", "x", runtime=self.runtime)
        with self.assertRaises(SubAgentError):
            await registry.run("drawing", "x", runtime=self.runtime, depth=99)

    async def test_main_agent_delegates_and_subagents_are_configured(self) -> None:
        agent = self.runtime.build_agent()
        names = {
            schema["function"]["name"]
            for schema in await agent.toolkit.get_tool_schemas([])
        }
        self.assertIn("subagent_list", names)
        self.assertIn("subagent_run", names)
        self.assertNotIn("attachment_outline", names)
        prompt = agent._system_prompt
        self.assertIn("subagent_run", prompt)
        self.assertIn("knowledge", prompt)
        self.assertIn("drawing", prompt)
        self.assertIn("ppt", prompt)

        registry = self.runtime.subagents
        knowledge = registry.get("knowledge")
        info = knowledge.info()
        self.assertEqual(info["skills"], ["knowledge", "attachment-summary"])
        self.assertEqual(info["mcps"], [])
        self.assertGreaterEqual(info["max_iters"], 1)
        for tool in (
            "Skill",
            "skill_call",
            "attachment_outline",
            "attachment_read",
            "attachment_find",
            "attachment_build_cards",
            "dictionary_lookup",
            "dictionary_entry",
            "dictionary_compute",
            "dictionary_quantify",
            "reference_read",
        ):
            self.assertIn(tool, info["tools"])

        # Base context only carries the small Skill + skill_call dispatcher;
        # business tool schemas are lazily loaded from skill scripts.
        ctx = SubAgentContext(
            runtime=self.runtime,
            output_dir=Path(self.tmp.name) / "outputs",
        )
        toolkit = knowledge.build_toolkit(self.runtime, self.runtime.models, ctx)
        knowledge_names = {
            schema["function"]["name"]
            for schema in await toolkit.get_tool_schemas([])
        }
        self.assertEqual(knowledge_names, {"Skill", "skill_call"})
        self.assertNotIn("subagent_run", knowledge_names)
        instructions = await toolkit.get_skill_instructions([])
        self.assertIn("knowledge", instructions)
        self.assertIn("attachment-summary", instructions)
        self.assertIn("skill_call", knowledge.build_system_prompt())
        self.assertIn("attachment-summary", knowledge.build_system_prompt())

        drawing = registry.get("drawing").info()
        self.assertEqual(drawing["skills"], ["drawing"])
        self.assertEqual(
            drawing["tools"],
            ["Skill", "skill_call", "drawing_chart", "drawing_create_svg"],
        )
        self.assertEqual(drawing["mcps"], [])
        self.assertEqual(drawing["max_iters"], 10)
        self.assertIn("skill_call", registry.get("drawing").build_system_prompt())
        ppt = registry.get("ppt").info()
        self.assertEqual(ppt["skills"], ["ppt"])
        self.assertEqual(ppt["tools"], ["Skill", "skill_call", "ppt_create"])
        self.assertEqual(ppt["max_iters"], 10)
        self.assertIn("skill_call", registry.get("ppt").build_system_prompt())

        # ReAct iterations are wired from SubAgentConfig.max_iters.
        self.assertEqual(registry.get("drawing").config.max_iters, 10)
        self.assertEqual(knowledge.config.max_iters, 12)

    async def test_drawing_subagent_run_creates_svg(self) -> None:
        self.standard._replies = [
            [
                TextBlock(text="我来绘制柱状图。"),
                tool_call(
                    "call_chart",
                    "skill_call",
                    {
                        "skill": "drawing",
                        "tool": "drawing_chart",
                        "arguments": {
                            "chart_type": "bar",
                            "title": "月度销量",
                            "data": [
                                {"label": "1月", "value": 12},
                                {"label": "2月", "value": 18},
                            ],
                            "filename": "monthly_sales",
                        },
                    },
                ),
            ],
            "已生成月度销量柱状图：monthly_sales.svg。",
        ]
        result = await self.runtime.subagents.run(
            "drawing",
            "画一张 1-2 月销量柱状图",
            runtime=self.runtime,
            session_id="s_test",
        )
        self.assertEqual(result.agent, "drawing")
        self.assertEqual(len(result.artifacts), 1)
        artifact = result.artifacts[0]
        self.assertEqual(artifact.kind, "svg")
        self.assertEqual(artifact.filename, "monthly_sales.svg")
        self.assertTrue(Path(artifact.path).is_file())
        self.assertIn("monthly_sales.svg", result.text)

    async def test_ppt_subagent_run_creates_pptx(self) -> None:
        self.standard._replies = [
            [
                TextBlock(text="我来生成演示文稿。"),
                tool_call(
                    "call_ppt",
                    "skill_call",
                    {
                        "skill": "ppt",
                        "tool": "ppt_create",
                        "arguments": {
                            "title": "季度汇报",
                            "theme": "ocean",
                            "filename": "q3_report",
                            "slides": [
                                {"layout": "title", "title": "季度汇报", "subtitle": "Q3"},
                                {"layout": "bullets", "title": "关键进展", "bullets": ["完成 A", "推进 B"]},
                            ],
                        },
                    },
                ),
            ],
            "已生成季度汇报 PPT。",
        ]
        result = await self.runtime.subagents.run(
            "ppt",
            "做一份季度汇报 PPT",
            runtime=self.runtime,
        )
        self.assertEqual(result.agent, "ppt")
        self.assertEqual(len(result.artifacts), 1)
        artifact = result.artifacts[0]
        self.assertEqual(artifact.kind, "pptx")
        self.assertEqual(artifact.filename, "q3_report.pptx")
        with zipfile.ZipFile(artifact.path) as archive:
            self.assertIn("ppt/slides/slide2.xml", archive.namelist())

    async def test_main_agent_delegates_to_drawing(self) -> None:
        # 1) main agent calls subagent_run(drawing)
        # 2) drawing agent calls drawing_chart
        # 3) drawing agent returns summary
        # 4) main agent returns final answer
        self.standard._replies = [
            [
                TextBlock(text="这需要绘图 Agent 处理。"),
                tool_call(
                    "call_delegate",
                    "subagent_run",
                    {
                        "agent": "drawing",
                        "task": "画柱状图：1月 10，2月 20，标题复购分析，文件名 repurchase",
                    },
                ),
            ],
            [
                tool_call(
                    "call_chart",
                    "skill_call",
                    {
                        "skill": "drawing",
                        "tool": "drawing_chart",
                        "arguments": {
                            "chart_type": "bar",
                            "title": "复购分析",
                            "data": [
                                {"label": "1月", "value": 10},
                                {"label": "2月", "value": 20},
                            ],
                            "filename": "repurchase",
                        },
                    },
                ),
            ],
            "图表已保存为 repurchase.svg。",
            "已完成，文件保存在数据产物目录。",
        ]
        manager = SessionManager(self.runtime)
        session = manager.create_session()
        events = []
        async for event in session.run_turn("帮我画一张复购分析柱状图", []):
            events.append(event)
        answer = "".join(
            e.get("delta", "") for e in events if e["type"] == "text_delta"
        )
        self.assertIn("已完成", answer)
        assistant = session.transcript[1]
        tool_items = [i for i in assistant["items"] if i["kind"] == "tool"]
        self.assertTrue(tool_items)
        self.assertEqual(tool_items[0]["name"], "subagent_run")
        self.assertEqual(tool_items[0]["state"], "success")

        outputs = Path(self.tmp.name) / "outputs" / "drawing" / "repurchase.svg"
        self.assertTrue(outputs.is_file())
        self.assertIn("<svg", outputs.read_text(encoding="utf-8"))
        # The subagent_run tool result seen by the main model includes artifact info.
        self.assertGreaterEqual(len(self.standard.calls), 4)
        tool_results = [
            block
            for message in self.standard.calls[-1]["messages"]
            for block in message.content
            if getattr(block, "type", "") == "tool_result"
        ]
        self.assertTrue(any("repurchase.svg" in str(block.output) for block in tool_results))

    async def test_subagent_tools_exclude_self(self) -> None:
        tools = {
            t.name: t
            for t in build_subagent_tools(
                self.runtime.subagents,
                self.runtime,
                exclude={"knowledge"},
            )
        }
        listing = await tools["subagent_list"]()
        text = listing.content[0].text
        self.assertIn("drawing", text)
        self.assertIn("ppt", text)
        self.assertNotIn("knowledge", text)
        denied = await tools["subagent_run"](agent="knowledge", task="x")
        self.assertEqual(denied.state, ToolResultState.ERROR)
        self.assertIn("不能委派给自身", denied.content[0].text)
        missing = await tools["subagent_run"](agent="unknown", task="x")
        self.assertIn("未知子 Agent", missing.content[0].text)
        empty = await tools["subagent_run"](agent="drawing", task="  ")
        self.assertIn("不能为空", empty.content[0].text)


class SubAgentConfigTests(unittest.TestCase):
    def test_registry_builder_without_models(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Runtime(
                Settings(
                    data_dir=Path(tmp),
                    dictionary_dir=DEFAULT_DICTIONARY_DIR,
                    skills_dir=DEFAULT_SKILLS_DIR,
                ),
            )
            registry = build_subagent_registry(runtime)
            self.assertEqual(registry.names(), ["knowledge", "drawing", "ppt"])
            self.assertIsNone(runtime.models)

    def test_subagent_config_declares_skill_tool_mcp_and_max_iters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Runtime(
                Settings(
                    data_dir=Path(tmp),
                    dictionary_dir=DEFAULT_DICTIONARY_DIR,
                    skills_dir=DEFAULT_SKILLS_DIR,
                ),
            )
            for info in runtime.subagents.list_info():
                self.assertTrue(info["tools"], info["name"])
                self.assertIsInstance(info["mcps"], list)
                self.assertGreaterEqual(info["max_iters"], 1)
                for skill in info["skills"]:
                    skill_md = DEFAULT_SKILLS_DIR / skill / "SKILL.md"
                    self.assertTrue(skill_md.is_file(), skill)
                    text = skill_md.read_text(encoding="utf-8")
                    self.assertIn(f"name: {skill}", text)
                    self.assertIn("description:", text)
            infos = {i["name"]: i for i in runtime.subagents.list_info()}
            self.assertEqual(
                infos["knowledge"]["skills"],
                ["knowledge", "attachment-summary"],
            )
            self.assertEqual(infos["drawing"]["skills"], ["drawing"])
            self.assertEqual(infos["ppt"]["skills"], ["ppt"])
            # Each sub-agent's agent.py explicitly references its tool
            # builder via tool_scripts=(skill, "module:func").
            import importlib

            expected_targets = {
                "knowledge": "agent.tools.knowledge:build_knowledge_tools",
                "drawing": "agent.tools.drawing:build_drawing_tools",
                "ppt": "agent.tools.ppt:build_ppt_tools",
            }
            for name, target in expected_targets.items():
                cfg = runtime.subagents.get(name).config
                self.assertEqual(cfg.tool_scripts, ((name, target),))
                self.assertEqual(
                    infos[name]["tool_scripts"],
                    [{"skill": name, "target": target}],
                )
                module_name, _, func_name = target.partition(":")
                builder = getattr(importlib.import_module(module_name), func_name)
                self.assertTrue(callable(builder))
            for module_file in ("knowledge.py", "drawing.py", "ppt.py"):
                self.assertTrue((Path("agent/tools") / module_file).is_file())
            # Skill scripts now only keep generation/rendering scripts (no tools.py).
            self.assertFalse(
                (DEFAULT_SKILLS_DIR / "drawing" / "scripts" / "tools.py").exists(),
            )
            self.assertFalse(
                (DEFAULT_SKILLS_DIR / "ppt" / "scripts" / "tools.py").exists(),
            )
            self.assertTrue(
                (DEFAULT_SKILLS_DIR / "drawing" / "scripts" / "charts.py").is_file(),
            )
            self.assertTrue(
                (DEFAULT_SKILLS_DIR / "ppt" / "scripts" / "pptx_writer.py").is_file(),
            )
            # Invalid explicit references are rejected at config time.
            with self.assertRaises(ValueError):
                SubAgentConfig(
                    name="bad",
                    title="t",
                    description="d",
                    skills=("drawing",),
                    tool_scripts=(("ppt", "x:y"),),
                )
            with self.assertRaises(ValueError):
                SubAgentConfig(
                    name="bad",
                    title="t",
                    description="d",
                    skills=("drawing",),
                    tool_scripts=(("drawing", "not-a-target"),),
                )
            with self.assertRaises(ValueError):
                SubAgentConfig(name="bad", title="t", description="d", max_iters=0)
            self.assertIsNone(
                build_mcp_client(
                    {"name": "off", "type": "stdio", "command": "nope", "enabled": False},
                ),
            )
            stdio = build_mcp_client(
                {"name": "fs", "type": "stdio", "command": "python", "args": ["-m", "x"]},
            )
            self.assertEqual(stdio.name, "fs")
            self.assertTrue(stdio.is_stateful)
            http = build_mcp_client(
                {"name": "web", "type": "http", "url": "https://example.com/mcp"},
            )
            self.assertEqual(http.name, "web")
            self.assertFalse(http.is_stateful)
            with self.assertRaises(SubAgentError):
                build_mcp_client({"name": "bad", "type": "stdio"})

    def test_health_includes_subagents(self) -> None:
        import asyncio

        import httpx

        from fronthand.server import create_app
        from agent.session import SessionManager

        with tempfile.TemporaryDirectory() as tmp:
            runtime = Runtime(
                Settings(
                    data_dir=Path(tmp),
                    dictionary_dir=DEFAULT_DICTIONARY_DIR,
                    skills_dir=DEFAULT_SKILLS_DIR,
                ),
            )
            app = create_app(runtime, SessionManager(runtime))

            async def fetch():
                async with app.router.lifespan_context(app):
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="http://testserver",
                    ) as client:
                        health = (await client.get("/api/health")).json()
                        listing = (await client.get("/api/subagents")).json()
                        outputs = Path(tmp) / "outputs" / "drawing"
                        outputs.mkdir(parents=True, exist_ok=True)
                        (outputs / "demo.svg").write_text(
                            "<svg xmlns='http://www.w3.org/2000/svg'></svg>",
                            encoding="utf-8",
                        )
                        got = await client.get("/api/outputs/drawing/demo.svg")
                        missing = await client.get("/api/outputs/drawing/nope.svg")
                        return health, listing, got, missing

            health, listing, got, missing = asyncio.run(fetch())
            self.assertEqual(
                [a["name"] for a in health["subagents"]],
                ["knowledge", "drawing", "ppt"],
            )
            self.assertEqual(len(listing["subagents"]), 3)
            self.assertEqual(got.status_code, 200)
            self.assertIn("image/svg+xml", got.headers["content-type"])
            self.assertEqual(missing.status_code, 404)


if __name__ == "__main__":
    unittest.main()
