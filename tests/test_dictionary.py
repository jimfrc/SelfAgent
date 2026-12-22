# -*- coding: utf-8 -*-
"""Tests for the dictionary (资料库): lookup, entry, compute, quantify tools."""
from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from agent.dictionary import (
    Dictionary,
    estimate_tokens,
    safe_eval_formula,
)
from agent.tools.dictionary import build_dictionary_tools
from agent.skills.knowledge.scripts.workspace.store import WorkspaceStore
from agent.config import DEFAULT_DICTIONARY_DIR


def _call_tool(tool, **kwargs):
    async def run():
        res = await tool(**kwargs)
        return res

    return asyncio.run(run())


class DictionaryLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.d = Dictionary(DEFAULT_DICTIONARY_DIR)

    def test_files_loaded(self) -> None:
        self.assertGreaterEqual(len(self.d.glossary), 30)
        self.assertEqual(
            {s["id"] for s in self.d.scenarios},
            {
                "meeting_minutes",
                "research_digest",
                "contract_review",
                "financial_report",
                "learning_notes",
                "longform_gist",
                "generic",
            },
        )
        self.assertIn("yoy_growth", self.d.metrics)
        self.assertIn("gross_margin", self.d.metrics)
        self.assertTrue(self.d.lexicon("omission_triggers"))
        self.assertEqual(self.d.threshold("single_pass_tokens", 0), 12000)

    def test_metric_formulas(self) -> None:
        r = self.d.compute("gross_margin", {"revenue": 1000, "cost": 600})
        self.assertAlmostEqual(r["value"], 40.0)
        self.assertEqual(r["unit"], "%")
        r = self.d.compute("同比", {"current": 120, "previous": 100})
        self.assertEqual(r["metric"], "yoy_growth")
        self.assertAlmostEqual(r["value"], 20.0)
        r = self.d.compute("debt_ratio", {"total_liabilities": 300, "total_assets": 1000})
        self.assertAlmostEqual(r["value"], 30.0)
        r = self.d.compute("CAGR", {"begin": 100, "end": 144, "years": 2})
        self.assertAlmostEqual(r["value"], 20.0, places=3)
        r = self.d.compute("cagr", {"begin": 100, "end": 121, "years": 2})
        self.assertAlmostEqual(r["value"], 10.0, places=3)

    def test_compute_errors(self) -> None:
        with self.assertRaises(ValueError):
            self.d.compute("not_a_metric", {"x": 1})
        with self.assertRaises(ValueError):
            self.d.compute("gross_margin", {"revenue": 100})
        with self.assertRaises(ValueError):
            self.d.compute("gross_margin", {"revenue": "abc", "cost": 1})
        with self.assertRaises(ValueError):
            self.d.compute("gross_margin", {"revenue": 0, "cost": 1})
        with self.assertRaises(ValueError):
            self.d.compute("yoy_growth", {"current": 1, "previous": 0})

    def test_safe_eval_rejects_code(self) -> None:
        with self.assertRaises(ValueError):
            safe_eval_formula("__import__('os').system('echo hi')", {})
        with self.assertRaises(ValueError):
            safe_eval_formula("a ** b", {"a": 2, "b": 1000})
        with self.assertRaises(ValueError):
            safe_eval_formula("(1).__class__", {})
        self.assertAlmostEqual(safe_eval_formula("(a + b) * 2 / 4", {"a": 1, "b": 3}), 2.0)

    def test_lookup_and_entry(self) -> None:
        hits = self.d.lookup("毛利率")
        self.assertTrue(hits)
        self.assertTrue(any(h["id"] in ("gross-margin", "gross_margin") for h in hits))
        cat_hits = self.d.lookup("违约金", category="contract")
        self.assertTrue(cat_hits)
        self.assertTrue(all(h["type"] == "term" for h in cat_hits))
        scenario_hits = self.d.lookup("会议纪要", category="scenario")
        self.assertEqual(scenario_hits[0]["id"], "meeting_minutes")
        entry = self.d.entry("gross-margin")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["metric"], "gross_margin")
        self.assertIn("formula", self.d.entry("metric:gross_margin"))

    def test_scenario_matching(self) -> None:
        ranked = self.d.match_scenarios("请帮我总结这份会议纪要，列出行动项")
        self.assertEqual(ranked[0]["id"], "meeting_minutes")
        ranked = self.d.match_scenarios("这份合同条款风险审阅")
        self.assertEqual(ranked[0]["id"], "contract_review")

    def test_quantify_text(self) -> None:
        short = "这是一段短文本。" * 10
        q = self.d.quantify_text(short)
        self.assertEqual(q["recommended_path"], "single_pass")
        self.assertEqual(q["estimated_chunks"], 0)
        self.assertGreater(q["est_tokens"], 0)

        long_text = "这是一个很长的合同条款内容，甲方应当按时支付款项。" * 3000
        q2 = self.d.quantify_text(long_text)
        self.assertEqual(q2["recommended_path"], "chunked_evidence_cards")
        self.assertGreater(q2["estimated_chunks"], 1)
        self.assertEqual(q2["suggested_scenarios"][0]["id"], "contract_review")
        self.assertGreater(q2["target_output_chars"][1], q2["target_output_chars"][0])
        self.assertGreater(estimate_tokens(long_text), 12000)

    def test_materials_are_searchable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "materials").mkdir()
            (root / "materials" / "brand.md").write_text(
                "# 品牌规范\n\n我们的品牌主色是深海蓝，正式文档中不使用夸张语气。\n",
                encoding="utf-8",
            )
            d = Dictionary(root)
            hits = d.lookup("品牌主色", category="material")
            self.assertEqual(hits[0]["filename"], "brand.md")
            self.assertEqual(hits[0]["line"], 3)
            self.assertIn("深海蓝", d.material_text("brand.md"))
            # Path traversal is rejected.
            self.assertIsNone(d.material_text("../README.md"))

    def test_materials_index_incremental_and_nested(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "dictionary"
            materials = root / "materials"
            (materials / "nested").mkdir(parents=True)
            brand = materials / "brand.md"
            brand.write_text(
                "# 品牌规范\n\n我们的品牌主色是深海蓝。\n",
                encoding="utf-8",
            )
            extra = materials / "nested" / "expense.txt"
            extra.write_text(
                "极光报销需要部门负责人审批后提交财务。\n",
                encoding="utf-8",
            )
            d = Dictionary(root)
            hits = d.lookup("极光报销", category="material")
            self.assertTrue(hits)
            self.assertEqual(hits[0]["filename"], "nested/expense.txt")
            self.assertEqual(hits[0]["line"], 1)
            self.assertIn("部门负责人", d.material_text("nested/expense.txt"))

            # Update only the changed file; the index refreshes in place.
            brand.write_text(
                "# 品牌规范\n\n更新后的主色为星云紫星河。\n",
                encoding="utf-8",
            )
            d.material_index.refresh(force=True)
            hits = d.lookup("星云紫星河", category="material")
            self.assertEqual(hits[0]["filename"], "brand.md")
            self.assertFalse(d.lookup("深海蓝", category="material"))

            # Removed files disappear from the index.
            extra.unlink()
            d.material_index.refresh(force=True)
            self.assertFalse(d.lookup("极光报销", category="material"))
            self.assertEqual(d.material_index.file_count, 1)


class DictionaryToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.d = Dictionary(DEFAULT_DICTIONARY_DIR)
        self.tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self.tmp.name))
        self.tools = {
            t.name: t for t in build_dictionary_tools(self.d, store=self.store)
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _text(self, tool_name: str, **kwargs) -> str:
        async def run():
            chunk = await self.tools[tool_name](**kwargs)
            return chunk.content[0].text

        return asyncio.run(run())

    def test_lookup_entry_compute(self) -> None:
        text = self._text("dictionary_lookup", query="毛利率")
        self.assertIn("gross-margin", text)
        text = self._text("dictionary_entry", entry_id="gross-margin")
        self.assertIn("毛利率", text)
        self.assertIn("dictionary_compute", text)
        text = self._text(
            "dictionary_compute",
            metric="gross_margin",
            inputs={"revenue": 2000, "cost": 1200},
        )
        self.assertIn("40.0%", text)
        with self.assertRaises(ValueError):
            self._text("dictionary_compute", metric="gross_margin", inputs={"revenue": 1})

    def test_quantify_text_and_document(self) -> None:
        text = self._text("dictionary_quantify", text="毛利率与净利率是多少？" * 20)
        self.assertIn("量化分析", text)
        self.assertIn("单遍", text)

        info = self.store.add_document(
            "report.md",
            ("# 合同\n\n第一条 甲方应当按时支付款项，违约金为合同总额的百分之十。\n" * 5).encode("utf-8"),
        )
        text = self._text("dictionary_quantify", doc_id=info["doc_id"])
        self.assertIn("report.md", text)
        self.assertIn("目标输出长度", text)
        with self.assertRaises(ValueError):
            self._text("dictionary_quantify")

    def test_all_tools_are_allowed(self) -> None:
        from agentscope.permission import PermissionBehavior

        async def check():
            for tool in self.tools.values():
                decision = await tool.check_permissions()
                self.assertEqual(decision.behavior, PermissionBehavior.ALLOW)

        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
