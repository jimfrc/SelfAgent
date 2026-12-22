# -*- coding: utf-8 -*-
"""Assembly of the knowledge assistant: models, toolkit, middlewares, agent."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agentscope.agent import (
    Agent,
    ContextConfig,
    InjectionConfig,
    ModelConfig,
    ReActConfig,
)
from agentscope.middleware import MiddlewareBase
from agentscope.model import ChatModelBase
from agentscope.skill import LocalSkillLoader
from agentscope.state import AgentState
from agentscope.tool import Toolkit

from .config import (
    AgentNotConfiguredError,
    Settings,
    load_dotenv,
)
from .dictionary import Dictionary
from .history import HistoryBudget
from .middleware.prefetch import FreshnessPrefetchMiddleware
from .middleware.router import ThinkingRouterMiddleware
from .prefetch.search_client import FreshnessPrefetcher
from .prompts import BASE_SYSTEM_PROMPT
from .tools import (
    build_attachment_tools,
    build_dictionary_tools,
    build_reference_tools,
)
from .workspace.store import WorkspaceStore

ROUTER_KEY = "ThinkingRouterMiddleware"


@dataclass
class ModelsBundle:
    fast: ChatModelBase
    standard: ChatModelBase
    strong: ChatModelBase
    classifier: ChatModelBase
    prefetch: ChatModelBase | None = None


# ----------------------------------------------------------------------
# Model construction
# ----------------------------------------------------------------------
def _dashscope_model(
    settings: Settings,
    model_name: str,
    *,
    stream: bool = True,
    thinking_enable: bool | None = None,
    thinking_budget: int | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    max_retries: int = 2,
) -> ChatModelBase:
    from agentscope.credential import DashScopeCredential
    from agentscope.model import DashScopeChatModel

    credential = DashScopeCredential(
        api_key=settings.dashscope_api_key,
        base_url=settings.dashscope_base_url,
    )
    parameters = DashScopeChatModel.Parameters(
        thinking_enable=thinking_enable,
        thinking_budget=thinking_budget,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    return DashScopeChatModel(
        credential=credential,
        model=model_name,
        parameters=parameters,
        stream=stream,
        max_retries=max_retries,
        context_size=131072,
    )


def _deepseek_model(
    settings: Settings,
    model_name: str,
    *,
    stream: bool = True,
    thinking_enable: bool | None = None,
    reasoning_effort: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    max_retries: int = 2,
) -> ChatModelBase:
    from agentscope.credential import DeepSeekCredential
    from agentscope.model import DeepSeekChatModel

    credential = DeepSeekCredential(
        api_key=settings.deepseek_api_key,
        base_url=settings.deepseek_base_url or "https://api.deepseek.com",
    )
    parameters = DeepSeekChatModel.Parameters(
        thinking_enable=thinking_enable,
        reasoning_effort=reasoning_effort,  # type: ignore[arg-type]
        temperature=temperature,
        max_tokens=max_tokens,
    )
    return DeepSeekChatModel(
        credential=credential,
        model=model_name,
        parameters=parameters,
        stream=stream,
        max_retries=max_retries,
        context_size=131072,
    )


def build_models(settings: Settings) -> ModelsBundle:
    """Create the isolated model instances used by the assistant."""
    if not settings.configured:
        raise AgentNotConfiguredError(_missing_key_message(settings))

    if settings.provider == "dashscope":
        model = _dashscope_model
        extra_fast: dict[str, Any] = {"thinking_enable": False}
        extra_standard: dict[str, Any] = {"thinking_enable": None}
        extra_strong: dict[str, Any] = {
            "thinking_enable": True,
            "thinking_budget": 8192,
        }
        prefetch: ChatModelBase | None = None
        if settings.prefetch_enabled:
            prefetch = model(
                settings,
                settings.prefetch_model,
                stream=False,
                thinking_enable=False,
                temperature=0.1,
                max_tokens=1200,
                max_retries=0,
            )
    else:  # deepseek: no DashScope-style enable_search prefetch
        model = _deepseek_model
        # tier -> thinking: fast off, standard provider default, strong on/high
        extra_fast = {"thinking_enable": False}
        extra_standard = {"thinking_enable": None}
        extra_strong = {"thinking_enable": True, "reasoning_effort": "high"}
        prefetch = None

    return ModelsBundle(
        fast=model(
            settings,
            settings.fast_model,
            stream=True,
            max_retries=2,
            **extra_fast,
        ),
        standard=model(
            settings,
            settings.standard_model,
            stream=True,
            max_retries=2,
            **extra_standard,
        ),
        strong=model(
            settings,
            settings.strong_model,
            stream=True,
            max_retries=2,
            **extra_strong,
        ),
        classifier=model(
            settings,
            settings.classifier_model,
            stream=False,
            temperature=0.0,
            max_tokens=300,
            max_retries=0,
            **extra_fast,
        ),
        prefetch=prefetch,
    )


def _missing_key_message(settings: Settings) -> str:
    env_name = (
        "DASHSCOPE_API_KEY"
        if settings.provider == "dashscope"
        else "DEEPSEEK_API_KEY"
    )
    return (
        f"未配置模型密钥：请在项目根目录 .env 文件中设置 {env_name}=你的密钥"
        f"（或在环境变量中设置后重启）。当前 provider={settings.provider}。"
    )


# ----------------------------------------------------------------------
# Runtime
# ----------------------------------------------------------------------
class Runtime:
    """Long-lived resources shared by CLI and WebUI sessions."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or Settings.from_env()
        self.settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.dictionary = Dictionary(
            self.settings.dictionary_dir,
            index_path=self.settings.data_dir / "kb" / "dictionary_materials.sqlite",
        )
        self.store = WorkspaceStore(
            self.settings.workspace_dir,
            single_pass_tokens=int(
                self.dictionary.threshold("single_pass_tokens", 12000),
            ),
            long_attachment_tokens=int(
                self.dictionary.threshold("long_attachment_tokens", 12000),
            ),
        )
        self.models: ModelsBundle | None = None
        self._model_error: str | None = None
        if self.settings.configured:
            try:
                self.models = build_models(self.settings)
            except Exception as exc:  # keep UI alive, report on chat
                self._model_error = f"模型初始化失败: {type(exc).__name__}: {exc}"
        else:
            self._model_error = _missing_key_message(self.settings)

    @property
    def configured(self) -> bool:
        return self.models is not None

    @property
    def model_error(self) -> str | None:
        return self._model_error

    # ------------------------------------------------------------------
    # Budgets from dictionary/quantification.yml
    # ------------------------------------------------------------------
    def _history_budget(self, section: str) -> HistoryBudget:
        d = self.dictionary
        return HistoryBudget(
            max_turns=int(
                d.budget(section, "history_turns", self.settings.history_turns),
            ),
            per_user_chars=int(
                d.budget(
                    section,
                    "per_user_chars",
                    self.settings.history_per_user_chars,
                ),
            ),
            per_assistant_chars=int(
                d.budget(
                    section,
                    "per_assistant_chars",
                    self.settings.history_per_assistant_chars,
                ),
            ),
            total_chars=int(
                d.budget(
                    section,
                    "history_total_chars",
                    self.settings.history_total_chars,
                ),
            ),
        )

    def _max_iters(self) -> dict[str, int]:
        result = dict(self.settings.max_iters)
        tiers = self.dictionary.get("budgets", "router", "tiers", default={})
        if isinstance(tiers, dict):
            for mode, cfg in tiers.items():
                if isinstance(cfg, dict) and isinstance(cfg.get("max_iters"), int):
                    result[str(mode)] = int(cfg["max_iters"])
        return result

    # ------------------------------------------------------------------
    # Assembly
    # ------------------------------------------------------------------
    def build_toolkit(self, models: ModelsBundle) -> Toolkit:
        tools = []
        tools.extend(
            build_attachment_tools(
                self.store,
                dictionary=self.dictionary,
                card_model=models.fast,
            ),
        )
        tools.extend(
            build_dictionary_tools(self.dictionary, store=self.store),
        )
        tools.extend(
            build_reference_tools(
                self.settings.skills_dir,
                self.settings.dictionary_dir,
            ),
        )
        skill_loader = LocalSkillLoader(
            str(self.settings.skills_dir),
            scan_subdir=True,
        )
        return Toolkit(tools=tools, skills_or_loaders=[skill_loader])

    def build_middlewares(self, models: ModelsBundle) -> list[MiddlewareBase]:
        d = self.dictionary
        router_budget = self._history_budget("router")
        prefetch_budget = self._history_budget("prefetch")
        default_mode = str(
            d.budget("router", "default_mode", self.settings.router_default_mode),
        )
        # Effective timeout = max(dictionary budget, configured timeout).
        # dictionary keeps the doc's 2.5 s reference; Settings raises the
        # default to 6 s for deepseek and honours AGENT_ROUTER_TIMEOUT.
        router_timeout = max(
            float(
                d.budget(
                    "router",
                    "timeout_seconds",
                    self.settings.router_timeout,
                ),
            ),
            float(self.settings.router_timeout),
        )
        max_retained = int(
            d.budget("router", "max_decisions_retained", 50),
        )

        router = ThinkingRouterMiddleware(
            classifier=models.classifier,
            models={
                "simple": models.fast,
                "medium": models.standard,
                "complex": models.strong,
            },
            default_mode=default_mode,
            timeout=router_timeout,
            max_iters=self._max_iters(),
            lexicons=self.dictionary.lexicons,
            history_budget=router_budget,
            max_decisions_retained=max_retained,
            timezone_label=self.settings.timezone,
        )

        middlewares: list[MiddlewareBase] = []
        prefetcher = None
        if models.prefetch is not None and self.settings.prefetch_enabled:
            prefetcher = FreshnessPrefetcher(
                models.prefetch,
                timeout=float(
                    d.budget(
                        "prefetch",
                        "timeout_seconds",
                        self.settings.prefetch_timeout,
                    ),
                ),
                max_chars=int(
                    d.budget(
                        "prefetch",
                        "max_chars",
                        self.settings.prefetch_max_chars,
                    ),
                ),
                max_facts=int(
                    d.budget(
                        "prefetch",
                        "max_facts",
                        self.settings.prefetch_max_facts,
                    ),
                ),
                max_fact_chars=int(
                    d.budget("prefetch", "max_summary_fact_chars", 200),
                ),
                timezone_label=self.settings.timezone,
            )
        # The prefetch middleware is always registered (outer layer) so the
        # order contract stays fixed; with ``prefetcher=None`` it behaves as
        # disabled (no injection, logs a warning once). This is the case for
        # providers without server-side search (e.g. deepseek).
        prefetch = FreshnessPrefetchMiddleware(
            prefetcher,
            router_key=ROUTER_KEY,
            ttl=float(
                d.budget("prefetch", "ttl_seconds", self.settings.prefetch_ttl),
            ),
            history_budget=prefetch_budget,
            timezone_label=self.settings.timezone,
        )
        # Outer first, router inner: Router handles ReplyStartEvent first,
        # writes the decision and switches model; Prefetch reads it next.
        middlewares.append(prefetch)
        middlewares.append(router)
        return middlewares

    def build_agent(
        self,
        state: AgentState | None = None,
        *,
        models: ModelsBundle | None = None,
    ) -> Agent:
        bundle = models or self.models
        if bundle is None:
            raise AgentNotConfiguredError(
                self._model_error or _missing_key_message(self.settings),
            )
        toolkit = self.build_toolkit(bundle)
        middlewares = self.build_middlewares(bundle)
        default_mode = str(
            self.dictionary.budget(
                "router",
                "default_mode",
                self.settings.router_default_mode,
            ),
        )
        max_iters = self._max_iters()
        return Agent(
            name=self.settings.agent_name,
            system_prompt=BASE_SYSTEM_PROMPT,
            model=bundle.standard,
            toolkit=toolkit,
            middlewares=middlewares,
            state=state or AgentState(),
            model_config=ModelConfig(max_retries=0),
            react_config=ReActConfig(
                max_iters=int(max_iters.get(default_mode, 8)),
            ),
            context_config=ContextConfig(
                trigger_ratio=0.8,
                reserve_ratio=0.1,
            ),
            injection_config=InjectionConfig(
                inject_runtime_state=True,
                timezone=self.settings.timezone,
                emit_hint_event=True,
            ),
        )


def create_runtime(env_file: Path | None = None) -> Runtime:
    """Convenience factory loading ``.env`` from the project root."""
    load_dotenv(env_file)
    return Runtime(Settings.from_env(env_file))
