# -*- coding: utf-8 -*-
"""Provider wiring tests (DeepSeek / DashScope) — no network calls."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent.agent_factory import Runtime, build_models
from agent.config import (
    DEFAULT_DICTIONARY_DIR,
    DEFAULT_SKILLS_DIR,
    Settings,
)
from agent.middleware.prefetch import FreshnessPrefetchMiddleware
from agent.middleware.router import ThinkingRouterMiddleware


class DeepSeekProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(
            provider="deepseek",
            deepseek_api_key="sk-test-deepseek",
            deepseek_base_url="https://api.deepseek.com",
            fast_model="deepseek-flash",
            standard_model="deepseek-flash",
            strong_model="deepseek-v4-pro",
            classifier_model="deepseek-flash",
            prefetch_model="",
            data_dir=Path(self.tmp.name),
            dictionary_dir=DEFAULT_DICTIONARY_DIR,
            skills_dir=DEFAULT_SKILLS_DIR,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_build_models(self) -> None:
        from agentscope.model import DeepSeekChatModel

        bundle = build_models(self.settings)
        for model in (bundle.fast, bundle.standard, bundle.strong, bundle.classifier):
            self.assertIsInstance(model, DeepSeekChatModel)
        self.assertEqual(bundle.fast.model, "deepseek-flash")
        self.assertEqual(bundle.standard.model, "deepseek-flash")
        self.assertEqual(bundle.strong.model, "deepseek-v4-pro")
        self.assertEqual(bundle.classifier.model, "deepseek-flash")
        self.assertIsNone(bundle.prefetch)

        # Credentials / base URL
        self.assertEqual(
            bundle.standard.credential.api_key.get_secret_value(),
            "sk-test-deepseek",
        )
        self.assertEqual(str(bundle.standard.credential.base_url), "https://api.deepseek.com")

        # Tier settings
        self.assertTrue(bundle.fast.stream)
        self.assertFalse(bundle.fast.parameters.thinking_enable)
        self.assertIsNone(bundle.standard.parameters.thinking_enable)
        self.assertTrue(bundle.strong.parameters.thinking_enable)
        self.assertEqual(bundle.strong.parameters.reasoning_effort, "high")

        # Classifier / prefetch isolation settings
        self.assertFalse(bundle.classifier.stream)
        self.assertFalse(bundle.classifier.parameters.thinking_enable)
        self.assertEqual(bundle.classifier.parameters.temperature, 0.0)
        self.assertEqual(bundle.classifier.parameters.max_tokens, 300)
        self.assertEqual(bundle.classifier.max_retries, 0)

    def test_runtime_agent_wiring(self) -> None:
        runtime = Runtime(self.settings)
        self.assertTrue(runtime.configured)
        self.assertIsNone(runtime.model_error)
        self.assertIsNotNone(runtime.models)

        agent = runtime.build_agent()
        self.assertIs(agent.model, runtime.models.standard)
        # Middleware order stays [prefetch(outer), router(inner)].
        self.assertEqual(len(agent._reply_middlewares), 2)
        prefetch, router = agent._reply_middlewares
        self.assertIsInstance(prefetch, FreshnessPrefetchMiddleware)
        self.assertIsInstance(router, ThinkingRouterMiddleware)
        # DeepSeek has no enable_search → prefetcher disabled, rule stays.
        self.assertIsNone(prefetch.prefetcher)
        self.assertEqual(prefetch.router_key, "ThinkingRouterMiddleware")
        self.assertIs(router.models["simple"], runtime.models.fast)
        self.assertIs(router.models["medium"], runtime.models.standard)
        self.assertIs(router.models["complex"], runtime.models.strong)
        # Tool schemas include attachment + dictionary + reference tools.
        import asyncio

        names = {
            schema["function"]["name"]
            for schema in asyncio.run(agent.toolkit.get_tool_schemas([]))
        }
        for expected in (
            "Skill",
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
            self.assertIn(expected, names)

    def test_public_summary_masks_prefetch(self) -> None:
        summary = self.settings.public_summary()
        self.assertEqual(summary["provider"], "deepseek")
        self.assertTrue(summary["configured"])
        self.assertIsNone(summary["models"]["prefetch"])
        self.assertNotIn("sk-test-deepseek", str(summary))

    def test_from_env_selects_deepseek(self) -> None:
        env = {
            "AGENT_PROVIDER": "deepseek",
            "DEEPSEEK_API_KEY": "sk-env-deepseek",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("DASHSCOPE_API_KEY", None)
            os.environ.pop("AGENT_FAST_MODEL", None)
            os.environ.pop("AGENT_STANDARD_MODEL", None)
            os.environ.pop("AGENT_STRONG_MODEL", None)
            os.environ.pop("AGENT_CLASSIFIER_MODEL", None)
            os.environ.pop("AGENT_PREFETCH_MODEL", None)
            settings = Settings.from_env(
                env_file=Path(self.tmp.name) / "no_such.env",
            )
        self.assertEqual(settings.provider, "deepseek")
        self.assertTrue(settings.configured)
        self.assertEqual(settings.api_key, "sk-env-deepseek")
        self.assertEqual(settings.fast_model, "deepseek-flash")
        self.assertEqual(settings.standard_model, "deepseek-flash")
        self.assertEqual(settings.strong_model, "deepseek-v4-pro")
        self.assertEqual(settings.classifier_model, "deepseek-flash")
        self.assertEqual(settings.prefetch_model, "")
        self.assertEqual(settings.router_timeout, 6.0)


class DashScopeProviderTests(unittest.TestCase):
    def test_dashscope_defaults_keep_prefetch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                provider="dashscope",
                dashscope_api_key="sk-test-dashscope",
                data_dir=Path(tmp),
                dictionary_dir=DEFAULT_DICTIONARY_DIR,
                skills_dir=DEFAULT_SKILLS_DIR,
            )
            bundle = build_models(settings)
            self.assertEqual(bundle.fast.model, "qwen-flash")
            self.assertEqual(bundle.standard.model, "qwen-plus")
            self.assertEqual(bundle.strong.model, "qwen3.8-max")
            self.assertIsNotNone(bundle.prefetch)
            self.assertFalse(bundle.prefetch.stream)
            self.assertFalse(bundle.prefetch.parameters.thinking_enable)
            self.assertEqual(bundle.prefetch.model, "qwen-flash")
            runtime = Runtime(settings)
            agent = runtime.build_agent()
            prefetch, router = agent._reply_middlewares
            self.assertIsInstance(prefetch, FreshnessPrefetchMiddleware)
            self.assertIsNotNone(prefetch.prefetcher)


if __name__ == "__main__":
    unittest.main()


class ErrorMappingTests(unittest.TestCase):
    def test_auth_hint_points_to_provider_env(self) -> None:
        from agent.session import _friendly_error

        t, m = _friendly_error(
            "Error code: 401 - Invalid API-key provided. For details, see: https://help.aliyun.com/...",
            "authentication",
            "dashscope",
        )
        self.assertEqual(t, "authentication")
        self.assertIn("模型鉴权失败", m)
        self.assertIn("DASHSCOPE_API_KEY", m)
        self.assertIn("AGENT_PROVIDER=deepseek", m)
        self.assertIn("DEEPSEEK_API_KEY", m)

        t, m = _friendly_error("Error code: 401 - Authentication Fails", "authentication", "deepseek")
        self.assertIn("AGENT_PROVIDER=deepseek", m)
        self.assertIn("DEEPSEEK_API_KEY", m)
        self.assertNotIn("AGENT_PROVIDER=dashscope", m)

    def test_other_common_errors(self) -> None:
        from agent.session import _friendly_error

        _, m = _friendly_error("Error code: 429 - Rate limit reached", "rate_limit", "deepseek")
        self.assertIn("限流", m)
        _, m = _friendly_error("Insufficient Balance", "invalid_request", "deepseek")
        self.assertIn("余额不足", m)
        _, m = _friendly_error("Model Not Exist", "invalid_request", "deepseek")
        self.assertIn("模型名称不可用", m)
        _, m = _friendly_error("Connection error.", "connection", "deepseek")
        self.assertIn("无法连接模型服务", m)
        t, m = _friendly_error("something odd", "internal", "deepseek")
        self.assertEqual((t, m), ("internal", "something odd"))


class AuthFailureFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_401_is_mapped_and_reported_once(self) -> None:
        from agentscope.message import TextBlock  # noqa: F401

        from agent.agent_factory import ModelsBundle, Runtime
        from agent.session import SessionManager
        from tests.fakes import FakeChatModel

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(
                provider="deepseek",
                deepseek_api_key="sk-test",
                prefetch_model="",
                data_dir=Path(tmp),
                dictionary_dir=DEFAULT_DICTIONARY_DIR,
                skills_dir=DEFAULT_SKILLS_DIR,
            )
            runtime = Runtime(settings)
            runtime.models = ModelsBundle(
                fast=FakeChatModel(
                    "deepseek-flash",
                    replies=[RuntimeError("Error code: 401 - Authentication Fails, Your api key is invalid")],
                ),
                standard=FakeChatModel("deepseek-flash"),
                strong=FakeChatModel("deepseek-v4-pro"),
                classifier=FakeChatModel(
                    "deepseek-flash",
                    structured=[{"mode": "simple", "need_search": False, "confidence": 0.9, "reason": "x"}],
                ),
                prefetch=None,
            )
            manager = SessionManager(runtime)
            session = manager.create_session()
            events = []
            async for evt in session.run_turn("你好", []):
                events.append(evt)
            end = [e for e in events if e["type"] == "end"][0]
            self.assertEqual(end["finished_reason"], "error")
            self.assertEqual(end["error"]["type"], "authentication")
            self.assertIn("模型鉴权失败", end["error"]["message"])
            self.assertIn("DEEPSEEK_API_KEY", end["error"]["message"])
            self.assertIn("AGENT_PROVIDER=deepseek", end["error"]["message"])
            # Reported once via the end event (no duplicate raw error event).
            self.assertEqual([e["type"] for e in events].count("error"), 0)
            self.assertEqual(events[-1]["type"], "done")
