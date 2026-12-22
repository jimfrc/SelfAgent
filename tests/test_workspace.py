# -*- coding: utf-8 -*-
"""Tests for attachment parsing, normalization, chunking and tools."""
from __future__ import annotations

import asyncio
import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from agent.dictionary import Dictionary
from agent.config import DEFAULT_DICTIONARY_DIR
from agent.tools.attachment import build_attachment_tools
from agent.skills.knowledge.scripts.workspace.parsers import parse_document
from agent.skills.knowledge.scripts.workspace.store import (
    WorkspaceStore,
    build_chunks,
    build_outline,
    find_blocks,
)
from tests.fakes import FakeChatModel

SAMPLE_MD = """# 项目周会纪要

会议时间：2026-12-18，参会人：张三、李四、王五。

## 一、项目进度

- 张三汇报：后端接口完成 80%，预计下周联调。
- 李四汇报：前端页面完成 60%。

## 二、决议事项

1. 12 月 25 日前完成联调。
2. 预算追加 15 万元用于压测。

| 事项 | 负责人 | 截止时间 |
| --- | --- | --- |
| 联调 | 张三 | 12 月 25 日 |
| 压测方案 | 李四 | 12 月 22 日 |
"""

SAMPLE_TRANSCRIPT = """[00:00:05] 主持人: 大家好，今天讨论预算问题。
[00:12:30] 张三: 我建议追加十五万元用于压测。
[00:18:10] 李四: 同意，但需要下周确认。
"""


def _make_docx(paragraphs: list[tuple[str, str]]) -> bytes:
    """Build a minimal .docx (zip with word/document.xml)."""
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = []
    for style, text in paragraphs:
        ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
        body.append(f"<w:p>{ppr}<w:r><w:t>{text}</w:t></w:r></w:p>")
    xml = (
        f'<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:document xmlns:w="{w}"><w:body>{"".join(body)}</w:body></w:document>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml)
    return buf.getvalue()


class ParserTests(unittest.TestCase):
    def test_markdown_structure(self) -> None:
        doc = parse_document("minutes.md", SAMPLE_MD.encode("utf-8"))
        self.assertEqual(doc.kind, "Markdown")
        types = [b.type for b in doc.blocks]
        self.assertIn("heading", types)
        self.assertIn("list", types)
        self.assertIn("table", types)
        headings = [b for b in doc.blocks if b.type == "heading"]
        self.assertEqual(headings[0].text, "# 项目周会纪要")
        table = [b for b in doc.blocks if b.type == "table"][0]
        self.assertIn("负责人", table.text)
        self.assertNotIn("---", table.text)
        # Section path follows headings.
        list_blocks = [b for b in doc.blocks if b.type == "list"]
        self.assertIn("一、项目进度", list_blocks[0].section_path)
        self.assertTrue(list_blocks[0].anchor.startswith("§"))

    def test_transcript_timestamps(self) -> None:
        doc = parse_document("call.txt", SAMPLE_TRANSCRIPT.encode("utf-8"))
        self.assertEqual([b.type for b in doc.blocks], ["transcript"] * 3)
        self.assertEqual(doc.blocks[1].anchor, "00:12:30")
        self.assertIn("十五万元", doc.blocks[1].text)

    def test_srt(self) -> None:
        srt = "1\n00:00:01,000 --> 00:00:04,000\n你好\n\n2\n00:00:05,000 --> 00:00:08,000\n开始吧\n"
        doc = parse_document("meeting.srt", srt.encode("utf-8"))
        self.assertEqual(len(doc.blocks), 2)
        self.assertEqual(doc.blocks[0].anchor, "00:00:01")
        self.assertEqual(doc.blocks[1].text, "开始吧")

    def test_html(self) -> None:
        html = "<html><body><h1>标题</h1><p>第一段</p><ul><li>要点一</li></ul><script>x()</script></body></html>"
        doc = parse_document("page.html", html.encode("utf-8"))
        text = doc.text
        self.assertIn("标题", text)
        self.assertIn("第一段", text)
        self.assertIn("要点一", text)
        self.assertNotIn("x()", text)

    def test_docx(self) -> None:
        data = _make_docx(
            [
                ("Heading1", "年度总结"),
                ("", "今年营业收入同比增长百分之二十。"),
                ("Heading2", "风险"),
                ("", "原材料价格波动。"),
            ],
        )
        doc = parse_document("summary.docx", data)
        headings = [b for b in doc.blocks if b.type == "heading"]
        self.assertEqual(len(headings), 2)
        self.assertIn("年度总结", headings[0].text)
        self.assertIn("风险", doc.blocks[-1].section_path)

    def test_unsupported_and_empty(self) -> None:
        with self.assertRaises(ValueError):
            parse_document("archive.zip", b"PK..")
        with self.assertRaises(ValueError):
            parse_document("empty.txt", b"   \n\n ")

    def test_bad_pdf(self) -> None:
        with self.assertRaises(ValueError):
            parse_document("broken.pdf", b"not a pdf")


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self.tmp.name))
        self.doc = self.store.add_document(
            "minutes.md",
            SAMPLE_MD.encode("utf-8"),
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_add_get_list_delete(self) -> None:
        self.assertTrue(self.doc["doc_id"].startswith("d_"))
        self.assertEqual(self.doc["block_count"], len(self.doc["blocks"]))
        self.assertFalse(self.doc["long"])
        self.assertEqual(self.store.get(self.doc["doc_id"])["filename"], "minutes.md")
        self.assertEqual(len(self.store.list_documents()), 1)
        # Same content + name returns the same doc.
        again = self.store.add_document("minutes.md", SAMPLE_MD.encode("utf-8"))
        self.assertEqual(again["doc_id"], self.doc["doc_id"])
        # Reload from disk with a fresh store instance.
        fresh = WorkspaceStore(Path(self.tmp.name))
        self.assertIsNotNone(fresh.get(self.doc["doc_id"]))
        self.assertTrue(self.store.delete(self.doc["doc_id"]))
        self.assertIsNone(self.store.get(self.doc["doc_id"]))

    def test_outline(self) -> None:
        outline = self.doc["outline"]
        self.assertGreaterEqual(len(outline), 2)
        self.assertEqual(outline[0]["block_start"], 0)
        titles = " ".join(s["title"] for s in outline)
        self.assertIn("项目周会纪要", titles)
        self.assertIn("决议事项", titles)

    def test_find_blocks(self) -> None:
        hits = find_blocks(self.doc, "压测 预算")
        self.assertTrue(hits)
        self.assertTrue(any("十五万元" in h["snippet"] or "压测" in h["snippet"] for h in hits))
        self.assertEqual(find_blocks(self.doc, ""), [])

    def test_chunking_long_doc(self) -> None:
        parts = []
        for chapter in range(1, 5):
            parts.append(f"# 第{chapter}章 主题{chapter}\n")
            for para in range(1, 30):
                parts.append(
                    f"这是第{chapter}章第{para}段的内容，讨论了项目风险、预算与进度安排，包含一些具体的数字与结论。"
                    * 3,
                )
                parts.append("")
        long_doc = self.store.add_document("long.md", "\n".join(parts).encode("utf-8"))
        self.assertTrue(long_doc["long"])
        chunks = build_chunks(long_doc, chunk_tokens_min=200, chunk_tokens_max=400)
        self.assertGreater(len(chunks), 4)
        for chunk in chunks:
            self.assertTrue(chunk["chunk_id"].startswith("c_"))
            self.assertTrue(chunk["section_path"])
            self.assertIn("block_range", chunk["anchor"])
            self.assertLess(chunk["anchor"]["block_range"][0], chunk["anchor"]["block_range"][1] + 1)
            self.assertTrue(chunk["text"].strip())
        # Section paths should be preserved across chunks.
        self.assertTrue(any("第1章" in c["section_path"] for c in chunks))
        # No chunk grossly exceeds the max (allow overlap + single block).
        self.assertTrue(all(c["est_tokens"] <= 400 * 1.6 for c in chunks))

    def test_table_not_split_in_chunks(self) -> None:
        doc = self.store.add_document("minutes2.md", SAMPLE_MD.encode("utf-8"))
        chunks = build_chunks(doc, chunk_tokens_max=200)
        table_blocks = [b for b in doc["blocks"] if b["type"] == "table"]
        self.assertTrue(table_blocks)
        holding = [c for c in chunks if table_blocks[0]["block_id"] in c["blocks"]]
        self.assertEqual(len(holding), 1)
        self.assertIn(table_blocks[0]["text"], holding[0]["text"])
        # Even when a table is oversized it is split by rows with the header
        # repeated, never cut in the middle of a row.
        oversized = build_chunks(doc, chunk_tokens_max=20)
        for chunk in oversized:
            if table_blocks[0]["block_id"] in chunk["blocks"]:
                table_lines = [
                    line
                    for line in chunk["text"].splitlines()
                    if line.startswith("|")
                ]
                if table_lines:
                    self.assertEqual(table_lines[0], table_blocks[0]["text"].splitlines()[0])


class AttachmentToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self.tmp.name))
        self.dictionary = Dictionary(DEFAULT_DICTIONARY_DIR)
        self.card_model = FakeChatModel(
            "fake-fast",
            structured=[
                {
                    "gist": "讨论预算与进度",
                    "claims": [
                        {"text": "追加预算", "quote": "预算追加 15 万元用于压测。", "anchor": "段1"},
                    ],
                    "data": [
                        {"metric": "预算追加", "value": "15", "unit": "万元", "period": "2026-12", "context": "压测", "anchor": "段1"},
                    ],
                    "entities": ["张三", "李四"],
                    "open_questions": [],
                }
            ]
            * 10,
        )
        self.tools = {
            t.name: t
            for t in build_attachment_tools(
                self.store,
                dictionary=self.dictionary,
                card_model=self.card_model,
            )
        }
        self.doc = self.store.add_document("minutes.md", SAMPLE_MD.encode("utf-8"))

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _call(self, name: str, **kwargs) -> str:
        async def run():
            res = await self.tools[name](**kwargs)
            return res.content[0].text

        return asyncio.run(run())

    def test_outline_list_and_single(self) -> None:
        listing = self._call("attachment_outline")
        self.assertIn(self.doc["doc_id"], listing)
        self.assertIn("minutes.md", listing)
        outline = self._call("attachment_outline", doc_id=self.doc["doc_id"])
        self.assertIn("大纲", outline)
        self.assertIn("单遍通读", outline)
        with self.assertRaises(ValueError):
            self._call("attachment_outline", doc_id="d_missing")

    def test_read_range_and_anchor(self) -> None:
        text = self._call("attachment_read", doc_id=self.doc["doc_id"], start_block=0, end_block=2)
        self.assertIn("[b0", text)
        self.assertIn("项目周会纪要", text)
        self.assertIn("已读取 blocks 0-2", text)

        text = self._call(
            "attachment_read",
            doc_id=self.doc["doc_id"],
            start_anchor="§二",
        )
        # start_anchor points to the "二、决议事项" heading block.
        self.assertIn("决议事项", text)
        self.assertIn("预算追加", text)
        self.assertNotIn("后端接口", text)

        # Content cap: very small max_chars truncates after the first block.
        text = self._call(
            "attachment_read",
            doc_id=self.doc["doc_id"],
            start_block=0,
            end_block=-1,
            max_chars=60,
        )
        self.assertIn("继续读取", text)

    def test_read_timestamp_anchor(self) -> None:
        doc = self.store.add_document("call.txt", SAMPLE_TRANSCRIPT.encode("utf-8"))
        text = self._call(
            "attachment_read",
            doc_id=doc["doc_id"],
            start_anchor="00:12:30",
            end_anchor="00:12:30",
        )
        self.assertIn("十五万元", text)
        self.assertNotIn("预算问题", text)

    def test_find(self) -> None:
        text = self._call("attachment_find", doc_id=self.doc["doc_id"], query="压测方案 负责人")
        self.assertIn("检索", text)
        self.assertIn("[b", text)
        text = self._call("attachment_find", doc_id=self.doc["doc_id"], query="完全不存在的词汇xyz")
        self.assertIn("未在", text)

    def test_build_cards_and_cache(self) -> None:
        text = self._call(
            "attachment_build_cards",
            doc_id=self.doc["doc_id"],
            scenario="meeting_minutes",
        )
        self.assertIn("证据卡", text)
        self.assertIn("讨论预算与进度", text)
        self.assertGreaterEqual(len(self.card_model.structured_calls), 1)
        # Second call uses cache (no extra model calls).
        calls_before = len(self.card_model.structured_calls)
        text2 = self._call(
            "attachment_build_cards",
            doc_id=self.doc["doc_id"],
            scenario="meeting_minutes",
        )
        self.assertIn("来自缓存", text2)
        self.assertEqual(len(self.card_model.structured_calls), calls_before)

    def test_build_cards_without_model(self) -> None:
        tools = {
            t.name: t
            for t in build_attachment_tools(self.store, dictionary=self.dictionary, card_model=None)
        }

        async def run():
            return await tools["attachment_build_cards"](
                doc_id=self.doc["doc_id"],
                scenario="generic",
            )

        with self.assertRaises(ValueError):
            asyncio.run(run())


class ReferenceToolTests(unittest.TestCase):
    def test_reference_read(self) -> None:
        from agent.tools.reference import build_reference_tools
        from agent.config import DEFAULT_SKILLS_DIR

        tools = {
            t.name: t
            for t in build_reference_tools(DEFAULT_SKILLS_DIR, DEFAULT_DICTIONARY_DIR)
        }

        async def read(path: str) -> str:
            res = await tools["reference_read"](path=path)
            return res.content[0].text

        text = asyncio.run(read("reference/index.md"))
        self.assertIn("场景索引", text)
        text = asyncio.run(read("dictionary/glossary.yml"))
        self.assertIn("gross-margin", text)
        for bad in ("../docs/architecture.md", "/etc/passwd", "C:/Windows/win.ini"):
            with self.assertRaises(ValueError):
                asyncio.run(read(bad))
        with self.assertRaises(ValueError):
            asyncio.run(read("reference/does_not_exist.md"))


if __name__ == "__main__":
    unittest.main()
