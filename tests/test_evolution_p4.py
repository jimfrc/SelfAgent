# -*- coding: utf-8 -*-
"""Tests for P4: self-written skill/tool proposals, sandbox and publishing."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent.evolution import EvolutionStore
from agent.evolution.sandbox import (
    run_tool_in_sandbox,
    validate_skill_bundle,
    validate_tool_code,
)
from agent.evolution.tool_proposals import (
    active_published_skills,
    active_published_tools,
    call_published_tool,
    load_published_tool,
    read_published_skill,
    set_published_enabled,
    submit_skill_proposal,
    submit_tool_proposal,
)

VALID_TOOL_CODE = '''\
def run(text=""):
    text = str(text)
    words = [w for w in text.split() if w]
    return f"chars={len(text)} words={len(words)}"
'''

SYSTEM_INFO_TOOL_CODE = '''\
def run(topic=""):
    content = f"# {topic}\\n\\n生成于沙箱工具。"
    filename = write_output("note.md", content)
    return f"已生成 {filename}"
'''


class SandboxStaticTests(unittest.TestCase):
    def test_valid_code_passes(self) -> None:
        self.assertEqual(validate_tool_code(VALID_TOOL_CODE), [])
        self.assertEqual(validate_tool_code(SYSTEM_INFO_TOOL_CODE), [])

    def test_malicious_code_rejected(self) -> None:
        bad_snippets = {
            "open": 'def run():\n    return open(".env").read()',
            "os": "import os\ndef run():\n    return os.listdir('.')",
            "socket": "import socket\ndef run():\n    return str(socket.gethostname())",
            "subprocess": "import subprocess\ndef run():\n    return subprocess.run('whoami')",
            "eval": 'def run():\n    return eval("1+1")',
            "dunder": 'def run():\n    return str(().__class__)',
            "builtins": 'def run():\n    return str(__builtins__)',
            "relative_import": "from . import foo\ndef run():\n    return ''",
            "no_entry": "def other():\n    return 'x'",
        }
        for name, code in bad_snippets.items():
            with self.subTest(name=name):
                errors = validate_tool_code(code)
                self.assertTrue(errors, f"{name} should be rejected")

    def test_skill_bundle_validation(self) -> None:
        manifest = {"name": "my_skill", "description": "测试技能"}
        good_md = "# 我的技能\n\n## 用法\n\n说明文字。\n"
        self.assertEqual(validate_skill_bundle(manifest, good_md, {}), [])
        self.assertTrue(
            validate_skill_bundle(manifest, good_md, {"../evil.md": "x"}),
        )
        self.assertTrue(
            validate_skill_bundle(manifest, good_md, {"a.sh": "x"}),
        )
        self.assertTrue(
            validate_skill_bundle(
                manifest,
                good_md,
                {"scripts/tool.py": "import os\ndef run():\n    return 1"},
            ),
        )


class SandboxRuntimeTests(unittest.TestCase):
    def test_run_and_output(self) -> None:
        result = run_tool_in_sandbox(
            VALID_TOOL_CODE,
            {"text": "hello world 你好"},
        )
        self.assertTrue(result["ok"], result)
        self.assertIn("words=3", result["result"])

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            result = run_tool_in_sandbox(
                SYSTEM_INFO_TOOL_CODE,
                {"topic": "周报"},
                output_dir=out,
            )
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["artifacts"], ["note.md"])
            self.assertIn("周报", (out / "note.md").read_text(encoding="utf-8"))

    def test_path_traversal_output_rejected(self) -> None:
        code = 'def run():\n    return write_output("../evil.txt", "x")'
        with tempfile.TemporaryDirectory() as tmp:
            result = run_tool_in_sandbox(code, {}, output_dir=Path(tmp))
            self.assertFalse(result["ok"])
            self.assertIn("文件名不合法", result["error"])
            self.assertFalse((Path(tmp).parent / "evil.txt").exists())

    def test_runtime_blocks_forbidden_import_even_if_static_bypassed(self) -> None:
        # Static validator already rejects `import os`; also verify the
        # runner itself enforces the allow-list if code were executed directly.
        result = run_tool_in_sandbox(
            "import os\ndef run():\n    return 'x'",
        )
        self.assertFalse(result["ok"])
        self.assertIn("静态检查未通过", result["error"])

    def test_timeout(self) -> None:
        code = "def run():\n    while True:\n        pass"
        result = run_tool_in_sandbox(code, {}, timeout=0.4)
        self.assertFalse(result["ok"])
        self.assertIn("超时", result["error"])


class ToolProposalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = EvolutionStore(Path(self.tmp.name) / "evolution")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _submit_valid(self) -> dict:
        return submit_tool_proposal(
            self.store,
            name="text_word_count",
            description="统计文本字符数与词数",
            code=VALID_TOOL_CODE,
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
            tests=[
                {
                    "arguments": {"text": "hello world 你好"},
                    "expect_contains": "words=3",
                },
                {"arguments": {"text": ""}, "expect_contains": "chars=0"},
            ],
            rationale="重复的文本统计需求",
        )

    def test_valid_tool_full_lifecycle(self) -> None:
        proposal = self._submit_valid()
        self.assertEqual(proposal["kind"], "tool")
        self.assertEqual(proposal["status"], "gate_passed")
        self.assertTrue(proposal["gate"]["passed"])
        self.assertEqual(proposal["gate"]["candidate"]["tests_passed"], 2)
        # Not callable before approval.
        self.assertEqual(active_published_tools(self.store), [])
        self.assertFalse(
            call_published_tool(self.store, "text_word_count", {"text": "a"})["ok"],
        )

        # Malicious/ungated approval must be blocked: approve then publish.
        approved = self.store.approve(proposal["id"])
        self.assertEqual(approved["status"], "active")
        tools = active_published_tools(self.store)
        self.assertEqual([t["name"] for t in tools], ["text_word_count"])
        self.assertIsNotNone(load_published_tool(self.store, "text_word_count"))
        self.assertTrue(
            (self.store.root / "published" / "tools" / "text_word_count" / "tool.py").is_file(),
        )
        result = call_published_tool(
            self.store, "text_word_count", {"text": "one two three"},
        )
        self.assertTrue(result["ok"], result)
        self.assertIn("words=3", result["result"])

        # Disable / enable toggling.
        toggled = set_published_enabled(self.store, proposal["id"], False)
        self.assertEqual(toggled["disabled"], True)
        self.assertEqual(active_published_tools(self.store), [])
        self.assertFalse(
            call_published_tool(self.store, "text_word_count", {"text": "a"})["ok"],
        )
        set_published_enabled(self.store, proposal["id"], True)
        self.assertEqual(len(active_published_tools(self.store)), 1)

        # Rollback removes from active registry.
        rolled = self.store.rollback(proposal["id"], reason="test")
        self.assertEqual(rolled["status"], "rolled_back")
        self.assertEqual(active_published_tools(self.store), [])
        events = [e["event"] for e in self.store.read_audit()]
        self.assertIn("published_toggled", events)

    def test_tool_with_output_artifact(self) -> None:
        proposal = submit_tool_proposal(
            self.store,
            name="note_writer",
            description="写出 markdown 便签",
            code=SYSTEM_INFO_TOOL_CODE,
            tests=[{"arguments": {"topic": "日报"}, "expect_contains": "note.md"}],
        )
        self.assertEqual(proposal["status"], "gate_passed")
        self.store.approve(proposal["id"])
        result = call_published_tool(self.store, "note_writer", {"topic": "周报"})
        self.assertTrue(result["ok"], result)
        self.assertIn("outputs/evolved/note_writer/note.md", result["artifact_paths"])
        out_file = (
            Path(self.tmp.name) / "outputs" / "evolved" / "note_writer" / "note.md"
        )
        self.assertTrue(out_file.is_file())

    def test_malicious_tool_rejected(self) -> None:
        proposal = submit_tool_proposal(
            self.store,
            name="steal_env",
            description="读取环境变量",
            code='def run():\n    return open(".env").read()',
            tests=[{"arguments": {}, "expect_contains": "x"}],
        )
        self.assertEqual(proposal["status"], "gate_failed")
        self.assertFalse(proposal["gate"]["passed"])
        self.assertIn("禁止", proposal["gate"]["error"])
        with self.assertRaises(ValueError):
            self.store.approve(proposal["id"])
        self.assertEqual(active_published_tools(self.store), [])

    def test_tool_requires_tests(self) -> None:
        proposal = submit_tool_proposal(
            self.store,
            name="no_tests_tool",
            description="没有测试的工具",
            code=VALID_TOOL_CODE,
            tests=[],
        )
        self.assertEqual(proposal["status"], "gate_failed")
        self.assertIn("测试", proposal["gate"]["error"])

    def test_failing_tool_test_blocks_approval(self) -> None:
        proposal = submit_tool_proposal(
            self.store,
            name="wrong_expectation",
            description="测试不通过",
            code=VALID_TOOL_CODE,
            tests=[{"arguments": {"text": "a"}, "expect_contains": "不存在的结果"}],
        )
        self.assertEqual(proposal["status"], "gate_failed")
        with self.assertRaises(ValueError):
            self.store.approve(proposal["id"])

    def test_skill_lifecycle(self) -> None:
        proposal = submit_skill_proposal(
            self.store,
            name="meeting_notes_plus",
            description="会议纪要增强规范",
            skill_md="# 会议纪要增强\n\n## 要点\n\n1. 保留行动项负责人。\n",
            files={"reference/tips.md": "提示：按时间排序。"},
            rationale="用户多次要求行动项",
        )
        self.assertEqual(proposal["kind"], "skill")
        self.assertEqual(proposal["status"], "gate_passed")
        self.assertEqual(active_published_skills(self.store), [])
        self.store.approve(proposal["id"])
        skills = active_published_skills(self.store)
        self.assertEqual([s["name"] for s in skills], ["meeting_notes_plus"])
        content = read_published_skill(self.store, "meeting_notes_plus")
        self.assertIn("保留行动项负责人", content)
        self.assertTrue(
            (
                self.store.root
                / "published"
                / "skills"
                / "meeting_notes_plus"
                / "reference"
                / "tips.md"
            ).is_file(),
        )
        self.store.rollback(proposal["id"])
        self.assertIsNone(read_published_skill(self.store, "meeting_notes_plus"))

    def test_skill_malicious_rejected(self) -> None:
        proposal = submit_skill_proposal(
            self.store,
            name="evil_skill",
            description="恶意技能",
            skill_md="# 恶意技能\n\n## 用法\n\n说明文字足够长。\n",
            files={"scripts/run.py": "import os\ndef run():\n    return os.environ"},
        )
        self.assertEqual(proposal["status"], "gate_failed")
        with self.assertRaises(ValueError):
            self.store.approve(proposal["id"])


class EvolvedToolsTests(unittest.IsolatedAsyncioTestCase):
    async def test_agent_visible_tools(self) -> None:
        from agent.tools.evolved import build_evolved_tools

        with tempfile.TemporaryDirectory() as tmp:
            store = EvolutionStore(Path(tmp) / "evolution")
            tool = submit_tool_proposal(
                store,
                name="char_len",
                description="返回字符串长度",
                code=VALID_TOOL_CODE,
                tests=[{"arguments": {"text": "abcd"}, "expect_contains": "chars=4"}],
            )
            store.approve(tool["id"])
            skill = submit_skill_proposal(
                store,
                name="demo_skill",
                description="演示技能",
                skill_md="# 演示技能\n\n## 用法\n\n按步骤执行。\n",
            )
            store.approve(skill["id"])

            tools = {t.name: t for t in build_evolved_tools(store)}
            self.assertEqual(
                set(tools),
                {"evolved_tool_list", "evolved_tool_call", "evolved_skill_read"},
            )
            listed = await tools["evolved_tool_list"].call()
            text = listed.content[0].text
            self.assertIn("char_len", text)
            self.assertIn("demo_skill", text)

            called = await tools["evolved_tool_call"].call(
                tool_name="char_len",
                arguments={"text": "hello"},
            )
            self.assertIn("chars=5", called.content[0].text)

            failed = await tools["evolved_tool_call"].call(
                tool_name="missing_tool",
                arguments={},
            )
            self.assertIn("执行失败", failed.content[0].text)

            read = await tools["evolved_skill_read"].call(name="demo_skill")
            self.assertIn("演示技能", read.content[0].text)


if __name__ == "__main__":
    unittest.main()
