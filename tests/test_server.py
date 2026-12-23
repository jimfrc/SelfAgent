# -*- coding: utf-8 -*-
"""Offline tests for the WebUI backend (Starlette app) using fake models."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import httpx

from agent.agent_factory import ModelsBundle, Runtime
from agent.config import DEFAULT_DICTIONARY_DIR, DEFAULT_SKILLS_DIR, Settings
from agent.session import SessionManager
from fronthand.server import create_app
from tests.fakes import FakeChatModel


def _parse_sse(text: str) -> list[dict]:
    events = []
    for frame in text.split("\n\n"):
        for line in frame.splitlines():
            if line.startswith("data:"):
                events.append(json.loads(line[5:].strip()))
    return events


class ServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        settings = Settings(
            data_dir=Path(self.tmp.name),
            dictionary_dir=DEFAULT_DICTIONARY_DIR,
            skills_dir=DEFAULT_SKILLS_DIR,
        )
        self.runtime = Runtime(settings)
        self.classifier = FakeChatModel(
            "fake-classifier",
            structured=[
                {"mode": "simple", "need_search": True, "confidence": 0.9, "reason": "实时"},
                {"mode": "simple", "need_search": False, "confidence": 0.9, "reason": "普通"},
            ],
        )
        self.prefetch_model = FakeChatModel(
            "fake-prefetch",
            replies=[
                json.dumps(
                    {"has_fresh_info": True, "summary": "现价 7.12", "query_used": "汇率", "facts": []},
                    ensure_ascii=False,
                ),
            ],
        )
        self.fast = FakeChatModel(
            "fake-fast",
            replies=[
                "现在汇率约为 7.12。[p.1]",
                "你好，我是知识助手。",
            ],
        )
        self.standard = FakeChatModel("fake-standard", replies=["standard reply"])
        self.strong = FakeChatModel("fake-strong")
        self.runtime.models = ModelsBundle(
            fast=self.fast,
            standard=self.standard,
            strong=self.strong,
            classifier=self.classifier,
            prefetch=self.prefetch_model,
        )
        self.app = create_app(self.runtime, SessionManager(self.runtime))
        self._lifespan = self.app.router.lifespan_context(self.app)
        await self._lifespan.__aenter__()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://testserver",
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        await self._lifespan.__aexit__(None, None, None)
        self.tmp.cleanup()

    async def test_static_and_health(self) -> None:
        resp = await self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("知识助手", resp.text)
        resp = await self.client.get("/static/app.js")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("sendMessage", resp.text)
        resp = await self.client.get("/static/style.css")
        self.assertEqual(resp.status_code, 200)
        health = (await self.client.get("/api/health")).json()
        self.assertTrue(health["configured"])
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["models"]["fast"], "fake-fast")
        self.assertEqual(len(health["dictionary"]["scenarios"]), 7)
        self.assertGreater(health["dictionary"]["terms"], 30)

    async def test_session_lifecycle_upload_and_chat(self) -> None:
        created = await self.client.post("/api/sessions")
        self.assertEqual(created.status_code, 201)
        sid = created.json()["session"]["id"]

        listing = (await self.client.get("/api/sessions")).json()
        self.assertTrue(any(s["id"] == sid for s in listing["sessions"]))

        upload = await self.client.post(
            f"/api/sessions/{sid}/upload",
            files={
                "files": (
                    "minutes.md",
                    "# 项目周会纪要\n\n## 一、项目进度\n\n后端接口完成 80%。\n".encode("utf-8"),
                    "text/markdown",
                ),
            },
        )
        self.assertEqual(upload.status_code, 200)
        payload = upload.json()
        self.assertEqual(payload["errors"], [])
        self.assertEqual(len(payload["attachments"]), 1)
        doc_id = payload["attachments"][0]["doc_id"]

        bad_upload = await self.client.post(
            f"/api/sessions/{sid}/upload",
            files={"files": ("evil.exe", b"MZ...", "application/octet-stream")},
        )
        self.assertEqual(bad_upload.status_code, 200)
        self.assertEqual(len(bad_upload.json()["errors"]), 1)
        self.assertEqual(bad_upload.json()["attachments"], [])

        resp = await self.client.post(
            f"/api/sessions/{sid}/chat",
            json={"text": "现在汇率多少？", "attachments": [doc_id]},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/event-stream", resp.headers["content-type"])
        events = _parse_sse(resp.text)
        types = [e["type"] for e in events]
        self.assertIn("start", types)
        self.assertIn("text_delta", types)
        self.assertIn("end", types)
        self.assertEqual(types[-1], "done")
        start = [e for e in events if e["type"] == "start"][0]
        self.assertEqual(start["route"]["mode"], "simple")
        self.assertTrue(start["route"]["need_search"])
        self.assertEqual(start["prefetch"]["status"], "ok")
        answer = "".join(e.get("delta", "") for e in events if e["type"] == "text_delta")
        self.assertIn("7.12", answer)
        # Prefetch was triggered once through DashScope-compatible extra_body.
        self.assertEqual(self.prefetch_model.calls[0]["kwargs"].get("extra_body"), {"enable_search": True})

        detail = (await self.client.get(f"/api/sessions/{sid}")).json()["session"]
        self.assertEqual(len(detail["transcript"]), 2)
        self.assertEqual(detail["transcript"][0]["role"], "user")
        self.assertEqual(detail["transcript"][0]["attachments"][0]["doc_id"], doc_id)
        assistant = detail["transcript"][1]
        self.assertEqual(assistant["route"]["mode"], "simple")
        self.assertEqual(assistant["finished_reason"], "completed")
        self.assertTrue(any(i["kind"] == "text" and "7.12" in i["text"] for i in assistant["items"]))
        self.assertEqual(detail["title"], "现在汇率多少？")

        # Second turn: no prefetch, normal simple answer.
        resp2 = await self.client.post(f"/api/sessions/{sid}/chat", json={"text": "你好", "attachments": []})
        events2 = _parse_sse(resp2.text)
        start2 = [e for e in events2 if e["type"] == "start"][0]
        self.assertEqual(start2["prefetch"]["status"], "disabled")
        self.assertEqual(len(self.prefetch_model.calls), 1)
        detail2 = (await self.client.get(f"/api/sessions/{sid}")).json()["session"]
        self.assertEqual(len(detail2["transcript"]), 4)

        deleted = await self.client.delete(f"/api/sessions/{sid}")
        self.assertEqual(deleted.status_code, 200)
        missing = await self.client.get(f"/api/sessions/{sid}")
        self.assertEqual(missing.status_code, 404)

    async def test_memory_endpoints(self) -> None:
        mem = self.runtime.memory.add_memory(
            content="用户偏好标准会议纪要模板",
            type="preference",
            confidence=0.9,
            source="user_stated",
        )
        listed = (await self.client.get("/api/memory?status=all")).json()
        self.assertTrue(any(m["id"] == mem["id"] for m in listed["memories"]))
        self.assertGreaterEqual(listed["stats"].get("active", 0), 1)

        cand = self.runtime.memory.add_memory(
            content="用户可能希望输出 SVG",
            type="preference",
            confidence=0.6,
            source="agent_inferred",
        )
        confirmed = await self.client.post(f"/api/memory/{cand['id']}/confirm")
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["memory"]["status"], "active")

        deleted = await self.client.delete(f"/api/memory/{mem['id']}")
        self.assertEqual(deleted.status_code, 200)
        missing = await self.client.delete(f"/api/memory/{mem['id']}")
        self.assertEqual(missing.status_code, 404)

    async def test_proactive_flow_and_confirmation(self) -> None:
        created = await self.client.post("/api/sessions")
        sid = created.json()["session"]["id"]

        # Reminder due in the past is dispatched when the outbox is polled.
        reminder = self.runtime.task_store.create_task(
            title="提醒写周报",
            goal="整理本周进展",
            session_id=sid,
            next_action_at="2026-01-01T00:00:00+00:00",
        )
        outbox = (
            await self.client.get(f"/api/proactive?session_id={sid}&unread=1")
        ).json()
        self.assertEqual(len(outbox["messages"]), 1)
        msg = outbox["messages"][0]
        self.assertEqual(msg["task_id"], reminder["id"])
        self.assertEqual(msg["kind"], "reminder")
        self.assertEqual(
            self.runtime.task_store.get_task(reminder["id"])["status"],
            "waiting_user",
        )

        read = await self.client.post(f"/api/proactive/{msg['id']}/read")
        self.assertEqual(read.status_code, 200)
        outbox = (
            await self.client.get(f"/api/proactive?session_id={sid}&unread=1")
        ).json()
        self.assertEqual(outbox["messages"], [])

        # Confirmation task: only becomes active after explicit user ack.
        confirm_task = self.runtime.task_store.create_task(
            title="生成 PPT",
            goal="根据财报生成 PPT",
            session_id=sid,
            next_action_at="2026-01-01T00:00:00+00:00",
            next_action_kind="confirm",
        )
        outbox = (
            await self.client.get(f"/api/proactive?session_id={sid}&unread=1")
        ).json()
        confirm_msg = outbox["messages"][0]
        self.assertEqual(confirm_msg["kind"], "confirm")
        self.assertEqual(
            self.runtime.task_store.get_task(confirm_task["id"])["status"],
            "waiting_confirm",
        )
        ack = await self.client.post(
            f"/api/proactive/{confirm_msg['id']}/ack",
            json={"decision": "confirm"},
        )
        self.assertEqual(ack.status_code, 200)
        self.assertEqual(ack.json()["task"]["status"], "active")

        tasks = (await self.client.get(f"/api/tasks?session_id={sid}")).json()
        self.assertEqual(len(tasks["tasks"]), 2)

    async def test_proactive_mute_endpoint(self) -> None:
        resp = await self.client.post(
            "/api/proactive/mute",
            json={"kind": "global"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(self.runtime.task_store.is_muted())

    async def test_evolution_endpoints(self) -> None:
        proposal = self.runtime.evolution.submit_proposal(
            kind="rule",
            title="先结论",
            content="回答先给一句话结论。",
        )
        self.runtime.evolution.record_gate(
            proposal["id"],
            baseline={"pass_rate": 1.0, "errors": 0},
            candidate={"pass_rate": 1.0, "errors": 0},
            passed=True,
            checks={"pass_rate_not_lower": True},
        )
        listed = (await self.client.get("/api/evolution/proposals")).json()
        self.assertTrue(any(p["id"] == proposal["id"] for p in listed["proposals"]))
        self.assertEqual(listed["active"], [])

        approved = await self.client.post(
            f"/api/evolution/proposals/{proposal['id']}/approve",
            json={"canary_percent": 100},
        )
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(approved.json()["proposal"]["status"], "active")
        listed = (await self.client.get("/api/evolution/proposals")).json()
        self.assertEqual(len(listed["active"]), 1)

        rolled = await self.client.post(
            f"/api/evolution/proposals/{proposal['id']}/rollback",
            json={"reason": "test"},
        )
        self.assertEqual(rolled.status_code, 200)
        self.assertEqual(rolled.json()["proposal"]["status"], "rolled_back")

        proposal2 = self.runtime.evolution.submit_proposal(
            kind="prompt", title="无需", content="无关补丁",
        )
        rejected = await self.client.post(
            f"/api/evolution/proposals/{proposal2['id']}/reject",
            json={"reason": "no"},
        )
        self.assertEqual(rejected.status_code, 200)
        self.assertEqual(rejected.json()["proposal"]["status"], "rejected")

        bad = await self.client.post(
            "/api/evolution/proposals/p_9999/approve",
            json={},
        )
        self.assertEqual(bad.status_code, 400)

        run = await self.client.post("/api/evolution/run?sync=1")
        self.assertEqual(run.status_code, 200)
        self.assertIn("result", run.json())

    async def test_evolution_tool_and_skill_proposals(self) -> None:
        code = (
            "def run(text=\"\"):\n"
            "    return f\"len={len(str(text))}\"\n"
        )
        resp = await self.client.post(
            "/api/evolution/proposals/tool",
            json={
                "name": "char_len",
                "description": "返回字符串长度",
                "code": code,
                "parameters": {
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
                "tests": [{"arguments": {"text": "abcd"}, "expect_contains": "len=4"}],
            },
        )
        self.assertEqual(resp.status_code, 201)
        proposal = resp.json()["proposal"]
        self.assertEqual(proposal["kind"], "tool")
        self.assertEqual(proposal["status"], "gate_passed")

        approved = await self.client.post(
            f"/api/evolution/proposals/{proposal['id']}/approve",
            json={},
        )
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(approved.json()["proposal"]["status"], "active")
        registry = self.runtime.evolution._load_registry()
        self.assertEqual(
            [t["name"] for t in registry["published_tools"] if t["status"] == "active"],
            ["char_len"],
        )

        toggled = await self.client.post(
            f"/api/evolution/proposals/{proposal['id']}/toggle",
            json={"enabled": False},
        )
        self.assertEqual(toggled.status_code, 200)
        self.assertTrue(toggled.json()["proposal"]["disabled"])
        registry = self.runtime.evolution._load_registry()
        self.assertEqual(
            [t["name"] for t in registry["published_tools"] if t["status"] == "active"],
            [],
        )

        rolled = await self.client.post(
            f"/api/evolution/proposals/{proposal['id']}/rollback",
            json={},
        )
        self.assertEqual(rolled.status_code, 200)
        self.assertEqual(rolled.json()["proposal"]["status"], "rolled_back")

        # Malicious tool is gated and cannot be approved.
        bad = await self.client.post(
            "/api/evolution/proposals/tool",
            json={
                "name": "evil_read",
                "description": "读取 .env",
                "code": "def run():\n    return open('.env').read()\n",
                "tests": [{"arguments": {}, "expect_contains": "x"}],
            },
        )
        self.assertEqual(bad.status_code, 201)
        bad_prop = bad.json()["proposal"]
        self.assertEqual(bad_prop["status"], "gate_failed")
        denied = await self.client.post(
            f"/api/evolution/proposals/{bad_prop['id']}/approve",
            json={},
        )
        self.assertEqual(denied.status_code, 400)

        skill = await self.client.post(
            "/api/evolution/proposals/skill",
            json={
                "name": "weekly_report_skill",
                "description": "周报写作规范",
                "skill_md": "# 周报技能\n\n## 结构\n\n1. 本周进展\n2. 下周计划\n",
            },
        )
        self.assertEqual(skill.status_code, 201)
        self.assertEqual(skill.json()["proposal"]["status"], "gate_passed")

    async def test_evolution_subagent_and_dashboard(self) -> None:
        resp = await self.client.post(
            "/api/evolution/proposals/subagent",
            json={
                "name": "contract_reviewer",
                "title": "合同审阅助手",
                "description": "合同条款审阅与风险提示",
                "system_prompt": "你是合同审阅子 Agent，请按 knowledge 技能审阅合同条款。",
                "skills": ["knowledge"],
                "capabilities": ["合同审阅"],
                "model_tier": "fast",
                "max_iters": 5,
                "max_runtime_seconds": 30,
                "max_calls_per_session": 2,
            },
        )
        self.assertEqual(resp.status_code, 201)
        proposal = resp.json()["proposal"]
        self.assertEqual(proposal["kind"], "subagent")
        self.assertEqual(proposal["status"], "gate_passed")
        self.assertNotIn("contract_reviewer", self.runtime.subagents.names())

        approved = await self.client.post(
            f"/api/evolution/proposals/{proposal['id']}/approve",
            json={},
        )
        self.assertEqual(approved.status_code, 200)
        self.assertIn("contract_reviewer", self.runtime.subagents.names())
        infos = {
            info["name"]: info
            for info in self.runtime.subagents.list_info()
        }
        self.assertEqual(infos["contract_reviewer"].get("origin"), "evolved")

        dashboard = (await self.client.get("/api/evolution/dashboard")).json()
        self.assertGreaterEqual(dashboard["proposals"]["total"], 1)
        self.assertEqual(dashboard["active"]["subagents"], 1)

        toggled = await self.client.post(
            f"/api/evolution/proposals/{proposal['id']}/toggle",
            json={"enabled": False},
        )
        self.assertEqual(toggled.status_code, 200)
        self.assertNotIn("contract_reviewer", self.runtime.subagents.names())

        rolled = await self.client.post(
            f"/api/evolution/proposals/{proposal['id']}/rollback",
            json={},
        )
        self.assertEqual(rolled.status_code, 200)
        self.assertEqual(rolled.json()["proposal"]["status"], "rolled_back")
        self.assertNotIn("contract_reviewer", self.runtime.subagents.names())

        bad = await self.client.post(
            "/api/evolution/proposals/subagent",
            json={
                "name": "knowledge",
                "description": "冲突名称",
                "system_prompt": "这是一个会与内置子 Agent 冲突的配置。",
                "skills": ["knowledge"],
            },
        )
        self.assertEqual(bad.status_code, 201)
        self.assertEqual(bad.json()["proposal"]["status"], "gate_failed")

    async def test_chat_validation_errors(self) -> None:
        sid = (await self.client.post("/api/sessions")).json()["session"]["id"]
        resp = await self.client.post(f"/api/sessions/{sid}/chat", json={"text": "  ", "attachments": []})
        self.assertEqual(resp.status_code, 400)
        resp = await self.client.post("/api/sessions/s_missing/chat", json={"text": "hi"})
        self.assertEqual(resp.status_code, 404)
        resp = await self.client.post(f"/api/sessions/{sid}/chat", json={"text": "总结", "attachments": ["d_nope"]})
        events = _parse_sse(resp.text)
        self.assertEqual(events[0]["type"], "error")
        self.assertIn("找不到附件", events[0]["message"])
        self.assertEqual(events[-1]["type"], "done")

    async def test_not_configured_health_and_chat(self) -> None:
        self.runtime.models = None
        self.runtime._model_error = "未配置模型密钥：请在项目根目录 .env 文件中设置 DEEPSEEK_API_KEY=你的密钥"
        health = (await self.client.get("/api/health")).json()
        self.assertFalse(health["configured"])
        self.assertIn("DEEPSEEK_API_KEY", health["model_error"])
        sid = (await self.client.post("/api/sessions")).json()["session"]["id"]
        resp = await self.client.post(f"/api/sessions/{sid}/chat", json={"text": "你好"})
        events = _parse_sse(resp.text)
        self.assertEqual(events[0]["type"], "error")
        self.assertIn("DEEPSEEK_API_KEY", events[0]["message"])


if __name__ == "__main__":
    unittest.main()
