# -*- coding: utf-8 -*-
"""Configuration loading for the knowledge assistant.

All values come from environment variables, optionally seeded from a
``.env`` file at the project root (existing environment variables win).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DICTIONARY_DIR = PROJECT_ROOT / "dictionary"
DEFAULT_SKILLS_DIR = PROJECT_ROOT / "agent" / "skills"
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"

Provider = Literal["deepseek"]


class AgentNotConfiguredError(RuntimeError):
    """Raised when the agent is asked to run without model credentials."""


def load_dotenv(path: Path | None = None) -> None:
    """Load ``KEY=VALUE`` lines from a ``.env`` file into ``os.environ``.

    Existing environment variables are never overwritten. Lines starting with
    ``#`` and blank lines are ignored. Quotes around values are stripped.
    """
    path = path or (PROJECT_ROOT / ".env")
    if not path.is_file():
        return
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def _env_str(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value.strip() if value and value.strip() else default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if not raw:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# Active DeepSeek models per agentscope 2.0.13 model cards and the
# ``/models`` endpoint of the official API (``deepseek-chat`` /
# ``deepseek-reasoner`` are sunset; ``deepseek-flash`` and
# ``deepseek-v4-pro`` are the models currently exposed to API keys).
# DashScope is only used for the knowledge-base decision model, never as a
# chat LLM; DeepSeek has no server-side search, so prefetch stays disabled.
_DEEPSEEK_DEFAULTS = {
    "fast": "deepseek-flash",
    "standard": "deepseek-flash",
    "strong": "deepseek-v4-pro",
    "classifier": "deepseek-flash",
    "prefetch": "",
}


@dataclass
class Settings:
    """Runtime settings for the knowledge assistant."""

    provider: Provider = "deepseek"

    # Credentials
    dashscope_api_key: str = ""
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"

    # Grsai judge model (evaluation / RSI reflection only)
    grsai_api_key: str = ""
    grsai_base_url: str = "https://api.grsai.com/v1/chat/completions"
    grsai_judge_model: str = "gpt-6.2-sol"

    # Alibaba Bailian decision model (knowledge-base material reranking)
    decision_enabled: bool = True
    dashscope_workspace_id: str = ""
    decision_region: str = "cn-beijing"
    decision_model: str = "decision-model"
    decision_endpoint: str = ""
    decision_timeout: float = 8.0

    # Model tiers (DeepSeek only; DashScope is reserved for the decision model)
    fast_model: str = "deepseek-flash"
    standard_model: str = "deepseek-flash"
    strong_model: str = "deepseek-v4-pro"
    classifier_model: str = "deepseek-flash"

    # Router / prefetch knobs (overridden by dictionary/quantification.yml
    # when the dictionary is loaded)
    router_timeout: float = 2.5
    router_default_mode: str = "medium"
    prefetch_enabled: bool = True
    prefetch_timeout: float = 8.0
    prefetch_max_chars: int = 600
    prefetch_max_facts: int = 5
    prefetch_ttl: float = 600.0
    history_turns: int = 3
    history_per_user_chars: int = 400
    history_per_assistant_chars: int = 500
    history_total_chars: int = 1800
    max_iters: dict[str, int] = field(
        default_factory=lambda: {"simple": 3, "medium": 8, "complex": 24},
    )

    # Paths
    dictionary_dir: Path = DEFAULT_DICTIONARY_DIR
    skills_dir: Path = DEFAULT_SKILLS_DIR
    data_dir: Path = DEFAULT_DATA_DIR

    # Misc
    timezone: str = "Asia/Shanghai"
    agent_name: str = "main_assistant"

    # WebUI
    webui_host: str = "127.0.0.1"
    webui_port: int = 8000
    max_upload_mb: int = 25

    @property
    def api_key(self) -> str:
        return self.deepseek_api_key

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    @property
    def workspace_dir(self) -> Path:
        return self.data_dir / "workspace"

    @property
    def sessions_dir(self) -> Path:
        return self.data_dir / "sessions"

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> "Settings":
        """Build settings from environment variables (loading ``.env``)."""
        load_dotenv(env_file)

        defaults = _DEEPSEEK_DEFAULTS

        def data_path(name: str, default: Path) -> Path:
            raw = os.environ.get(name)
            if raw and raw.strip():
                candidate = Path(raw.strip())
                if not candidate.is_absolute():
                    candidate = PROJECT_ROOT / candidate
                return candidate
            return default

        return cls(
            provider="deepseek",
            dashscope_api_key=_env_str("DASHSCOPE_API_KEY", ""),
            deepseek_api_key=_env_str("DEEPSEEK_API_KEY", ""),
            deepseek_base_url=_env_str(
                "DEEPSEEK_BASE_URL",
                "https://api.deepseek.com",
            ),
            grsai_api_key=_env_str("GRSAI_API_KEY", ""),
            grsai_base_url=_env_str(
                "GRSAI_BASE_URL",
                "https://api.grsai.com/v1/chat/completions",
            ),
            grsai_judge_model=_env_str("GRSAI_JUDGE_MODEL", "gpt-6.2-sol"),
            decision_enabled=_env_bool("AGENT_DECISION_ENABLED", True),
            dashscope_workspace_id=_env_str("DASHSCOPE_WORKSPACE_ID", ""),
            decision_region=_env_str("DASHSCOPE_DECISION_REGION", "cn-beijing"),
            decision_model=_env_str("DASHSCOPE_DECISION_MODEL", "decision-model"),
            decision_endpoint=_env_str("DASHSCOPE_DECISION_ENDPOINT", ""),
            decision_timeout=_env_float("AGENT_DECISION_TIMEOUT", 8.0),
            fast_model=_env_str("AGENT_FAST_MODEL", defaults["fast"]),
            standard_model=_env_str(
                "AGENT_STANDARD_MODEL",
                defaults["standard"],
            ),
            strong_model=_env_str("AGENT_STRONG_MODEL", defaults["strong"]),
            classifier_model=_env_str(
                "AGENT_CLASSIFIER_MODEL",
                defaults["classifier"],
            ),
            # DeepSeek classifier calls regularly take 1–4 s; give the router more
            # headroom there so it does not fall back to heuristics.
            router_timeout=_env_float("AGENT_ROUTER_TIMEOUT", 6.0),
            router_default_mode=_env_str("AGENT_ROUTER_DEFAULT_MODE", "medium"),
            prefetch_enabled=_env_bool("AGENT_PREFETCH_ENABLED", True),
            prefetch_timeout=_env_float("AGENT_PREFETCH_TIMEOUT", 8.0),
            prefetch_max_chars=_env_int("AGENT_PREFETCH_MAX_CHARS", 600),
            prefetch_max_facts=_env_int("AGENT_PREFETCH_MAX_FACTS", 5),
            prefetch_ttl=_env_float("AGENT_PREFETCH_TTL", 600.0),
            dictionary_dir=data_path(
                "AGENT_DICTIONARY_DIR",
                DEFAULT_DICTIONARY_DIR,
            ),
            skills_dir=data_path("AGENT_SKILLS_DIR", DEFAULT_SKILLS_DIR),
            data_dir=data_path("AGENT_DATA_DIR", DEFAULT_DATA_DIR),
            timezone=_env_str("AGENT_TIMEZONE", "Asia/Shanghai"),
            agent_name=_env_str("AGENT_NAME", "main_assistant"),
            webui_host=_env_str("WEBUI_HOST", "127.0.0.1"),
            webui_port=_env_int("WEBUI_PORT", 8000),
            max_upload_mb=_env_int("WEBUI_MAX_UPLOAD_MB", 25),
        )

    def public_summary(self) -> dict:
        """Non-secret summary for health endpoints and logs."""
        return {
            "provider": self.provider,
            "configured": self.configured,
            "models": {
                "fast": self.fast_model,
                "standard": self.standard_model,
                "strong": self.strong_model,
                "classifier": self.classifier_model,
                "prefetch": None,
            },
            "prefetch_enabled": self.prefetch_enabled,
            "decision_model": {
                "enabled": bool(
                    self.decision_enabled
                    and self.dashscope_api_key
                    and (self.dashscope_workspace_id or self.decision_endpoint)
                ),
                "model": self.decision_model,
                "region": self.decision_region,
                "workspace_configured": bool(
                    self.dashscope_workspace_id or self.decision_endpoint
                ),
            },
            "judge": {
                "configured": bool(self.grsai_api_key),
                "model": self.grsai_judge_model,
            },
            "timezone": self.timezone,
        }
