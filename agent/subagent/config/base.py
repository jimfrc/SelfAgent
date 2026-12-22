# -*- coding: utf-8 -*-
"""Shared contracts for sub-agents: config, context, artifacts, results.

Every specialist agent (knowledge assistant, drawing, PPT, ...) lives under
:mod:`agent.subagent`.  Each sub-agent's ``agent.py`` is a declarative
configuration file (:class:`SubAgentConfig`) listing its:

* ``skills``  — skill folder names under ``agent/skills/``
* ``tools``   — tool names provided by the skills' ``scripts/`` packages
* ``mcps``    — MCP server connection configs (stdio / http)
* ``max_iters`` — ReAct loop iterations
* ``model_tier`` / ``middlewares`` / ``system_prompt``

Tool implementations, prompts, chart renderers and PPT writers live in
separate modules under the sub-agent package or in ``agent/skills/`` — never
inside ``agent.py``.  Sub-agents run fresh isolated ``AgentState`` instances and
write deliverables into ``data/outputs/<agent>/``.
"""
from __future__ import annotations

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agentscope.agent import (
    Agent,
    InjectionConfig,
    ModelConfig,
    ReActConfig,
)
from agentscope.message import UserMsg
from agentscope.skill import LocalSkillLoader
from agentscope.state import AgentState
from agentscope.tool import Toolkit

_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_KNOWN_SUFFIXES = (".svg", ".pptx", ".html", ".txt", ".json", ".md", ".png", ".pdf")


class SubAgentError(RuntimeError):
    """Raised when a sub-agent cannot complete its task."""


class SubAgentNotConfiguredError(SubAgentError):
    """Raised when a sub-agent is invoked without model credentials."""


# ----------------------------------------------------------------------
# Filenames / artifacts
# ----------------------------------------------------------------------
def sanitize_filename(
    name: str | None,
    *,
    default_stem: str = "output",
    suffix: str = "",
    max_len: int = 80,
) -> str:
    """Turn an arbitrary user/model supplied name into a safe file name.

    Path separators and traversal segments are dropped, illegal characters
    are replaced, Windows reserved device names are prefixed with ``_`` and
    the requested suffix is enforced.
    """
    raw = (name or "").strip().replace("\\", "/").split("/")[-1]
    raw = re.sub(r'[<>:"|?*\x00-\x1f]', "_", raw).strip(" .")
    lower = raw.lower()
    if suffix and lower.endswith(suffix.lower()):
        raw = raw[: -len(suffix)]
    elif suffix:
        for known in _KNOWN_SUFFIXES:
            if lower.endswith(known):
                raw = raw[: -len(known)]
                break
        raw = raw.strip(" .")
    if not raw or raw in (".", ".."):
        raw = default_stem
    raw = raw.strip(" .") or default_stem
    if raw.upper() in _WINDOWS_RESERVED:
        raw = f"_{raw}"
    raw = raw[:max_len].strip(" .") or default_stem
    return f"{raw}{suffix}"


def sanitize_segment(name: str, fallback: str = "misc") -> str:
    raw = re.sub(r"[^0-9A-Za-z_.-]", "_", (name or "").strip()).strip("._")
    return raw or fallback


def unique_path(directory: Path, filename: str) -> Path:
    """Return a non-existing path inside *directory* (adds ``-2`` etc.)."""
    directory.mkdir(parents=True, exist_ok=True)
    candidate = directory / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    index = 2
    while True:
        candidate = directory / f"{stem}-{index}{suffix}"
        if not candidate.exists():
            return candidate
        index += 1


@dataclass
class Artifact:
    """A file produced by a sub-agent (SVG chart, PPTX deck, ...)."""

    kind: str
    filename: str
    path: str
    relative_path: str = ""
    description: str = ""
    bytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "filename": self.filename,
            "path": self.path,
            "relative_path": self.relative_path,
            "description": self.description,
            "bytes": self.bytes,
        }

    def render(self) -> str:
        location = self.relative_path or self.path
        suffix = f" — {self.description}" if self.description else ""
        return f"[{self.kind}] {self.filename}（{location}）{suffix}"


@dataclass
class SubAgentContext:
    """Per-run execution context handed to a sub-agent.

    ``runtime`` is the long-lived :class:`agent.agent_factory.Runtime`
    (shared model bundle, dictionary, workspace store, settings).  Each run
    gets its own context and artifact list so concurrent runs do not mix.
    """

    runtime: Any
    output_dir: Path
    session_id: str | None = None
    depth: int = 0
    artifacts: list[Artifact] = field(default_factory=list)

    def save_artifact(
        self,
        *,
        kind: str,
        content: str | bytes,
        suffix: str,
        filename: str = "",
        default_stem: str = "output",
        description: str = "",
        subdir: str = "",
    ) -> Artifact:
        """Persist generated content under ``output_dir`` and register it."""
        safe_name = sanitize_filename(
            filename,
            default_stem=default_stem,
            suffix=suffix,
        )
        directory = Path(self.output_dir)
        if subdir:
            directory = directory / sanitize_segment(subdir)
        path = unique_path(directory, safe_name)
        if isinstance(content, str):
            path.write_text(content, encoding="utf-8")
            size = len(content.encode("utf-8"))
        else:
            path.write_bytes(content)
            size = len(content)
        resolved = path.resolve()
        try:
            relative = resolved.relative_to(
                Path(self.runtime.settings.data_dir).resolve(),
            ).as_posix()
        except ValueError:
            relative = str(resolved)
        artifact = Artifact(
            kind=kind,
            filename=resolved.name,
            path=str(resolved),
            relative_path=relative,
            description=description,
            bytes=size,
        )
        self.artifacts.append(artifact)
        return artifact


@dataclass
class SubAgentResult:
    """Result returned by :meth:`SubAgent.run`."""

    agent: str
    text: str = ""
    artifacts: list[Artifact] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent": self.agent,
            "text": self.text,
            "artifacts": [artifact.to_dict() for artifact in self.artifacts],
            "metadata": dict(self.metadata),
        }

    def render(self) -> str:
        """Plain-text rendering consumed by the calling agent's tool result."""
        lines: list[str] = []
        if (self.text or "").strip():
            lines.append(self.text.strip())
        if self.artifacts:
            if lines:
                lines.append("")
            lines.append("生成的产物:")
            lines.extend(f"- {artifact.render()}" for artifact in self.artifacts)
        return "\n".join(lines) or "（子 Agent 未返回内容）"


def extract_message_text(msg: Any) -> str:
    """Best-effort plain-text extraction from an AgentScope ``Msg``."""
    getter = getattr(msg, "get_text_content", None)
    if callable(getter):
        try:
            return (getter() or "").strip()
        except Exception:
            pass
    parts: list[str] = []
    for block in getattr(msg, "content", []) or []:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return "\n".join(parts).strip()


# ----------------------------------------------------------------------
# Declarative sub-agent configuration
# ----------------------------------------------------------------------
@dataclass(frozen=True)
class SubAgentConfig:
    """Declarative configuration of one sub-agent.

    ``agent.py`` files instantiate this class only.  Each configured skill is
    a directory under ``agent/skills/<skill>/`` containing ``SKILL.md`` and
    optionally ``scripts/`` (a lazy-loaded Python package exporting
    ``build_tools(runtime, bundle, context)``).  Business tools are executed
    on demand through the generic ``skill_call`` dispatcher, so their JSON
    schemas never sit in the prompt until the skill is actually used.
    """

    name: str
    title: str
    description: str
    capabilities: tuple[str, ...] = ()
    # Skills under agent/skills/<name>/ (SKILL.md + optional scripts/) loaded
    # into this sub-agent.  Skills with scripts/ are callable via skill_call.
    skills: tuple[str, ...] = ()
    # Business tool names provided by the skills' scripts/ (informational;
    # actually executed via skill_call(skill=..., tool=..., arguments=...)).
    tools: tuple[str, ...] = ()
    # Explicit skill -> tool-builder references, e.g.
    # (("drawing", "agent.tools.drawing:build_drawing_tools"),).
    # Each target is "python.module.path:function" returning list[ToolBase];
    # several targets may share one skill (results are merged), and all are
    # imported lazily on the first skill_call for that skill.
    tool_scripts: tuple[tuple[str, str], ...] = ()
    # MCP server config dicts (stdio / http), disabled when empty.
    mcps: tuple[dict[str, Any], ...] = ()
    # ReAct loop iterations for this sub-agent.
    max_iters: int = 12
    model_tier: str = "standard"
    # Middleware names (informational; sub-agents currently run without
    # reply middlewares — routing/prefetch live on the main agent).
    middlewares: tuple[str, ...] = ()
    system_prompt: str = ""
    max_retries: int = 0

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("SubAgentConfig.name 不能为空。")
        if int(self.max_iters) < 1:
            raise ValueError("SubAgentConfig.max_iters 必须 >= 1。")
        for skill in self.skills:
            if "/" in skill or "\\" in skill or ".." in skill:
                raise ValueError(f"技能名不合法: {skill!r}")
        for pair in self.tool_scripts:
            if not isinstance(pair, tuple) or len(pair) != 2:
                raise ValueError("tool_scripts 每项必须是 (skill, 'module:function') 二元组。")
            skill, target = pair
            if not isinstance(skill, str) or skill not in self.skills:
                raise ValueError(
                    f"tool_scripts 引用的技能 {skill!r} 不在 skills={self.skills!r} 中。",
                )
            if not isinstance(target, str) or ":" not in target:
                raise ValueError(
                    f"tool_scripts 目标必须为 'module.path:function'，收到 {target!r}。",
                )
            module_name, func_name = target.split(":", 1)
            if not module_name.strip() or not func_name.strip():
                raise ValueError(f"tool_scripts 目标不完整: {target!r}")


def _resolve_mcp_type(entry: dict[str, Any]) -> str:
    raw = str(entry.get("type") or "").strip().lower()
    if not raw:
        raw = "stdio" if entry.get("command") else "http"
    if raw in ("stdio", "stdio_mcp"):
        return "stdio"
    if raw in ("http", "http_mcp"):
        return "http"
    raise SubAgentError(f"不支持的 MCP 类型: {raw!r}（可选 stdio / http）")


def build_mcp_client(entry: dict[str, Any]) -> Any | None:
    """Create an AgentScope ``MCPClient`` from a declarative config dict.

    Supported keys:
      * common: ``name``, ``type`` (``stdio``/``http``), ``enabled`` (default
        ``True``), ``stateful`` (default ``True`` for stdio, ``False`` for
        http)
      * stdio: ``command``, ``args``, ``env``, ``cwd``
      * http: ``url``, ``headers``, ``timeout``
    Returns ``None`` for disabled entries.
    """
    if not entry.get("enabled", True):
        return None
    kind = _resolve_mcp_type(entry)
    from agentscope.mcp import HttpMCPConfig, MCPClient, StdioMCPConfig

    if kind == "stdio":
        command = str(entry.get("command") or "").strip()
        if not command:
            raise SubAgentError("stdio MCP 配置缺少 command。")
        config = StdioMCPConfig(
            command=command,
            args=list(entry["args"]) if entry.get("args") else None,
            env=dict(entry["env"]) if entry.get("env") else None,
            cwd=entry.get("cwd"),
        )
        return MCPClient(
            name=str(entry.get("name") or "stdio_mcp"),
            is_stateful=bool(entry.get("stateful", True)),
            mcp_config=config,
        )
    url = str(entry.get("url") or "").strip()
    if not url:
        raise SubAgentError("http MCP 配置缺少 url。")
    config = HttpMCPConfig(
        url=url,
        headers=dict(entry["headers"]) if entry.get("headers") else None,
        timeout=float(entry.get("timeout") or 30.0),
    )
    return MCPClient(
        name=str(entry.get("name") or "http_mcp"),
        is_stateful=bool(entry.get("stateful", False)),
        mcp_config=config,
    )


def build_mcp_clients(entries: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> list[Any]:
    clients = []
    for entry in entries or ():
        if not isinstance(entry, dict):
            raise SubAgentError("MCP 配置项必须是字典。")
        client = build_mcp_client(entry)
        if client is not None:
            clients.append(client)
    return clients


def build_skill_loaders(runtime: Any, skills: tuple[str, ...]) -> list[LocalSkillLoader]:
    """Resolve configured skill names under ``agent/skills/<name>/SKILL.md``."""
    loaders: list[LocalSkillLoader] = []
    skills_dir = Path(runtime.settings.skills_dir)
    for skill in skills:
        skill_dir = skills_dir / skill
        if not (skill_dir / "SKILL.md").is_file():
            raise SubAgentError(
                f"技能 '{skill}' 不存在：{skill_dir / 'SKILL.md'}",
            )
        loaders.append(LocalSkillLoader(str(skill_dir), scan_subdir=True))
    return loaders


def _mcps_info(entries: tuple[dict[str, Any], ...]) -> list[dict[str, Any]]:
    result = []
    for entry in entries or ():
        if not isinstance(entry, dict):
            continue
        result.append(
            {
                "name": str(entry.get("name") or ""),
                "type": str(entry.get("type") or ("stdio" if entry.get("command") else "http")),
                "enabled": bool(entry.get("enabled", True)),
            },
        )
    return result


# ----------------------------------------------------------------------
# Sub-agent base classes
# ----------------------------------------------------------------------
class SubAgent(ABC):
    """Base class for every specialist agent registered in the system."""

    name: str = ""
    title: str = ""
    description: str = ""
    capabilities: tuple[str, ...] = ()

    def info(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "capabilities": list(self.capabilities),
        }

    @abstractmethod
    async def run(
        self,
        task: str,
        context: SubAgentContext,
    ) -> SubAgentResult:
        """Execute a self-contained task and return text + artifacts."""


class AgentSubAgent(SubAgent):
    """Sub-agent backed by an isolated AgentScope ``Agent``.

    Subclasses only declare ``config = SubAgentConfig(...)`` (see each
    package's ``agent.py``).  Runtime behaviour is driven entirely by that
    configuration:

    * skills ─ loaders created from ``agent/skills/<skill>/SKILL.md``
    * tools ─ lazily loaded from ``agent/skills/<skill>/scripts/`` and executed
      through the small ``skill_call`` dispatcher (no business tool schemas in
      the base prompt)
    * mcps ─ ``config.mcps`` converted to AgentScope ``MCPClient`` instances
    * ``config.max_iters`` ─ passed to ``ReActConfig(max_iters=...)``
    """

    config: SubAgentConfig

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def title(self) -> str:
        return self.config.title

    @property
    def description(self) -> str:
        return self.config.description

    @property
    def capabilities(self) -> tuple[str, ...]:
        return self.config.capabilities

    def info(self) -> dict[str, Any]:
        cfg = self.config
        return {
            "name": cfg.name,
            "title": cfg.title,
            "description": cfg.description,
            "capabilities": list(cfg.capabilities),
            "skills": list(cfg.skills),
            "tool_scripts": [
                {"skill": skill, "target": target}
                for skill, target in cfg.tool_scripts
            ],
            "tools": list(cfg.tools),
            "mcps": _mcps_info(cfg.mcps),
            "middlewares": list(cfg.middlewares),
            "max_iters": cfg.max_iters,
            "model_tier": cfg.model_tier,
        }

    def build_system_prompt(self) -> str:
        return self.config.system_prompt

    def build_toolkit(
        self,
        runtime: Any,
        bundle: Any,
        context: SubAgentContext,
        *,
        mcps: list[Any] | None = None,
    ) -> Toolkit:
        cfg = self.config
        loaders = build_skill_loaders(runtime, cfg.skills)
        from .skill_runner import SkillToolRunner, build_skill_call_tool

        runner = SkillToolRunner(
            runtime,
            bundle,
            context,
            cfg.skills,
            tool_scripts=cfg.tool_scripts,
        )
        tools: list[Any] = []
        if runner.script_skills():
            tools.append(build_skill_call_tool(runner))
        return Toolkit(
            tools=tools,
            skills_or_loaders=loaders,
            mcps=list(mcps or []),
        )

    def build_middlewares(
        self,
        runtime: Any,
        bundle: Any,
        context: SubAgentContext,
    ) -> list[Any]:
        return []

    def select_model(self, bundle: Any) -> Any:
        tier = self.config.model_tier
        if tier not in ("fast", "standard", "strong"):
            tier = "standard"
        return getattr(bundle, tier)

    async def run(
        self,
        task: str,
        context: SubAgentContext,
    ) -> SubAgentResult:
        task = (task or "").strip()
        if not task:
            raise SubAgentError("子任务内容不能为空。")
        cfg = self.config
        runtime = context.runtime
        bundle = getattr(runtime, "models", None)
        if bundle is None:
            raise SubAgentNotConfiguredError(
                getattr(runtime, "model_error", None) or "模型未配置，无法执行子任务。",
            )
        mcp_clients = build_mcp_clients(cfg.mcps)
        connected: list[Any] = []
        try:
            for client in mcp_clients:
                if getattr(client, "is_stateful", False):
                    await client.connect()
                    connected.append(client)
            toolkit = self.build_toolkit(
                runtime,
                bundle,
                context,
                mcps=mcp_clients,
            )
            middlewares = self.build_middlewares(runtime, bundle, context)
            agent = Agent(
                name=cfg.name,
                system_prompt=self.build_system_prompt(),
                model=self.select_model(bundle),
                toolkit=toolkit,
                middlewares=middlewares or None,
                state=AgentState(),
                model_config=ModelConfig(max_retries=cfg.max_retries),
                react_config=ReActConfig(max_iters=cfg.max_iters),
                injection_config=InjectionConfig(
                    inject_runtime_state=True,
                    timezone=runtime.settings.timezone,
                ),
            )
            msg = await agent.reply(UserMsg(name="user", content=task))
        finally:
            for client in connected:
                try:
                    await client.close()
                except Exception:
                    pass
        text = extract_message_text(msg)
        if not text and not context.artifacts:
            text = "（子 Agent 未返回可读结果）"
        return SubAgentResult(
            agent=cfg.name,
            text=text,
            artifacts=list(context.artifacts),
            metadata={
                "tier": cfg.model_tier,
                "max_iters": cfg.max_iters,
                "skills": list(cfg.skills),
            },
        )


class ConfiguredSubAgent(AgentSubAgent):
    """Explicit alias for config-driven sub-agents."""
