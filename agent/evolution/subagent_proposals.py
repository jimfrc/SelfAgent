# -*- coding: utf-8 -*-
"""Self-written SubAgent proposals and dynamic registry loading (P5).

Generated sub-agents are declarative: they may only reuse existing built-in
skills (and their whitelisted tool builders), never arbitrary Python modules,
MCP servers, or other generated sub-agents.  Approved manifests are published
to ``data/evolution/published/subagents/<name>/manifest.json`` and registered
into the live ``SubAgentRegistry`` through ``Runtime.refresh_evolved_subagents``.

Runtime safeguards live in ``SubAgentRegistry.run``:

* evolved sub-agents can only be called directly by the main agent (depth 0);
* per-session call budget (``max_calls_per_session``);
* hard wall-clock timeout (``max_runtime_seconds``);
* consecutive failures auto-disable the published entry.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ..subagent.config.base import ConfiguredSubAgent, SubAgentConfig

SUBAGENT_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,30}$")
RESERVED_NAMES = {"knowledge", "drawing", "ppt", "main_assistant", "kb", "chart", "slides"}

# Only existing built-in skills are allowed; generated agents cannot bring
# their own scripts or import arbitrary builders.
SKILL_TOOL_BUILDERS: dict[str, str] = {
    "knowledge": "agent.tools.knowledge:build_knowledge_tools",
    "drawing": "agent.tools.drawing:build_drawing_tools",
    "ppt": "agent.tools.ppt:build_ppt_tools",
}
SKILL_TOOLS: dict[str, tuple[str, ...]] = {
    "knowledge": (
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
    ),
    "drawing": ("Skill", "skill_call", "drawing_chart", "drawing_create_svg"),
    "ppt": ("Skill", "skill_call", "ppt_create"),
}
ALLOWED_SKILLS = ("knowledge", "attachment-summary", "drawing", "ppt")
MODEL_TIERS = ("fast", "standard", "strong")


def _normalize_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    try:
        max_iters = int(manifest.get("max_iters", 8))
    except (TypeError, ValueError):
        max_iters = 8
    try:
        max_seconds = float(manifest.get("max_runtime_seconds", 90))
    except (TypeError, ValueError):
        max_seconds = 90.0
    try:
        max_calls = int(manifest.get("max_calls_per_session", 5))
    except (TypeError, ValueError):
        max_calls = 5
    skills = manifest.get("skills")
    if not isinstance(skills, list):
        skills = []
    capabilities = manifest.get("capabilities")
    if not isinstance(capabilities, list):
        capabilities = []
    return {
        "name": str(manifest.get("name") or "").strip().lower(),
        "title": str(manifest.get("title") or "").strip()[:80],
        "description": str(manifest.get("description") or "").strip()[:500],
        "capabilities": [str(c)[:80] for c in capabilities][:10],
        "system_prompt": str(manifest.get("system_prompt") or "").strip()[:4000],
        "skills": [str(s).strip() for s in skills],
        "model_tier": str(manifest.get("model_tier") or "standard").strip().lower(),
        "max_iters": max(1, min(12, max_iters)),
        "max_runtime_seconds": max(5.0, min(300.0, max_seconds)),
        "max_calls_per_session": max(1, min(50, max_calls)),
    }


def validate_subagent_manifest(manifest: dict[str, Any]) -> list[str]:
    """Validate a normalized sub-agent manifest (empty list = valid)."""
    errors: list[str] = []
    name = str(manifest.get("name") or "")
    if not SUBAGENT_NAME_RE.match(name):
        errors.append(
            "子 Agent 名称不合法（需小写字母开头，3-31 位小写字母/数字/下划线）",
        )
    if name in RESERVED_NAMES:
        errors.append(f"子 Agent 名称 '{name}' 与内置 Agent 冲突，禁止使用")
    if not str(manifest.get("title") or "").strip():
        errors.append("title 不能为空")
    if not str(manifest.get("description") or "").strip():
        errors.append("description 不能为空")
    prompt = str(manifest.get("system_prompt") or "").strip()
    if len(prompt) < 10 or len(prompt) > 4000:
        errors.append("system_prompt 长度需在 10~4000 字之间")
    tier = str(manifest.get("model_tier") or "")
    if tier not in MODEL_TIERS:
        errors.append(f"model_tier 必须是 {'/'.join(MODEL_TIERS)}")
    skills = manifest.get("skills") or []
    if not isinstance(skills, list):
        errors.append("skills 必须是列表")
    else:
        unknown = [s for s in skills if s not in ALLOWED_SKILLS]
        if unknown:
            errors.append(f"不允许的技能: {', '.join(map(str, unknown))}")
        if len(set(skills)) != len(skills):
            errors.append("skills 存在重复项")
    if "mcps" in manifest and manifest.get("mcps"):
        errors.append("自进化子 Agent 禁止配置 MCP 服务")
    if not 1 <= int(manifest.get("max_iters") or 0) <= 12:
        errors.append("max_iters 必须在 1~12 之间")
    if not 5 <= float(manifest.get("max_runtime_seconds") or 0) <= 300:
        errors.append("max_runtime_seconds 必须在 5~300 之间")
    if not 1 <= int(manifest.get("max_calls_per_session") or 0) <= 50:
        errors.append("max_calls_per_session 必须在 1~50 之间")
    if not errors:
        try:
            _config_from_manifest(manifest)
        except Exception as exc:  # pragma: no cover - defensive
            errors.append(f"配置构建失败: {exc}")
    return errors


def _config_from_manifest(manifest: dict[str, Any]) -> SubAgentConfig:
    skills = tuple(manifest.get("skills") or [])
    tool_scripts = tuple(
        (skill, SKILL_TOOL_BUILDERS[skill])
        for skill in skills
        if skill in SKILL_TOOL_BUILDERS
    )
    tools: list[str] = []
    for skill in skills:
        for tool_name in SKILL_TOOLS.get(skill, ()):
            if tool_name not in tools:
                tools.append(tool_name)
    return SubAgentConfig(
        name=str(manifest["name"]),
        title=str(manifest.get("title") or manifest["name"]),
        description=str(manifest.get("description") or ""),
        capabilities=tuple(manifest.get("capabilities") or []),
        skills=skills,
        tools=tuple(tools),
        tool_scripts=tool_scripts,
        mcps=(),
        max_iters=int(manifest.get("max_iters") or 8),
        model_tier=str(manifest.get("model_tier") or "standard"),
        middlewares=(),
        system_prompt=str(manifest.get("system_prompt") or ""),
    )


class EvolvedSubAgent(ConfiguredSubAgent):
    """Runtime wrapper for an approved, published generated sub-agent."""

    origin = "evolved"

    def __init__(
        self,
        manifest: dict[str, Any],
        *,
        proposal_id: str = "",
    ) -> None:
        self.manifest = manifest
        self.proposal_id = proposal_id
        self.max_runtime_seconds = float(manifest.get("max_runtime_seconds") or 90)
        self.max_calls_per_session = int(manifest.get("max_calls_per_session") or 5)
        self.config = _config_from_manifest(manifest)

    def info(self) -> dict[str, Any]:
        info = super().info()
        info.update(
            {
                "origin": "evolved",
                "proposal_id": self.proposal_id,
                "max_runtime_seconds": self.max_runtime_seconds,
                "max_calls_per_session": self.max_calls_per_session,
            },
        )
        return info


def submit_subagent_proposal(
    store: Any,
    *,
    name: str,
    title: str = "",
    description: str,
    system_prompt: str,
    skills: list[str] | None = None,
    capabilities: list[str] | None = None,
    model_tier: str = "standard",
    max_iters: int = 8,
    max_runtime_seconds: float = 90,
    max_calls_per_session: int = 5,
    rationale: str = "",
) -> dict[str, Any]:
    """Create a sub-agent proposal and record its structural gate."""
    manifest = _normalize_manifest(
        {
            "name": name,
            "title": title or name,
            "description": description,
            "system_prompt": system_prompt,
            "skills": skills or [],
            "capabilities": capabilities or [],
            "model_tier": model_tier,
            "max_iters": max_iters,
            "max_runtime_seconds": max_runtime_seconds,
            "max_calls_per_session": max_calls_per_session,
        },
    )
    artifact = {"type": "subagent", "manifest": manifest}
    proposal = store.submit_proposal(
        kind="subagent",
        title=title or f"子 Agent {manifest['name'] or '未命名'}",
        content=f"自进化子 Agent {manifest['name']}: {manifest['description']}",
        rationale=rationale,
        artifact=artifact,
    )
    errors = validate_subagent_manifest(manifest)
    checks = {
        "manifest": not errors,
        "name_available": manifest["name"] not in RESERVED_NAMES
        and bool(SUBAGENT_NAME_RE.match(manifest["name"])),
        "skills": all(s in ALLOWED_SKILLS for s in manifest["skills"]),
        "budget": manifest["max_iters"] <= 12
        and manifest["max_runtime_seconds"] <= 300,
    }
    updated = store.record_gate(
        proposal["id"],
        baseline={},
        candidate={
            "subagent_name": manifest["name"],
            "skills": manifest["skills"],
            "model_tier": manifest["model_tier"],
            "max_iters": manifest["max_iters"],
            "max_runtime_seconds": manifest["max_runtime_seconds"],
        },
        passed=not errors,
        checks=checks,
        error="; ".join(errors)[:1000],
    )
    return updated or proposal


def publish_subagent_artifact(
    store: Any,
    proposal: dict[str, Any],
    registry: dict[str, Any],
    *,
    now: str,
) -> dict[str, Any]:
    """Re-validate and publish a sub-agent manifest (called by approve)."""
    artifact = proposal.get("artifact") or {}
    manifest = _normalize_manifest(artifact.get("manifest") or {})
    errors = validate_subagent_manifest(manifest)
    if errors:
        raise ValueError("子 Agent 校验未通过: " + "; ".join(errors))
    name = manifest["name"]
    # Names must not collide with built-ins or other active published agents.
    entries = registry.setdefault("published_subagents", [])
    for entry in entries:
        if entry.get("name") == name and entry.get("status") == "active":
            entry["status"] = "superseded"
    rel_dir = f"published/subagents/{name}"
    directory = store.root / rel_dir
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    entries.append(
        {
            "proposal_id": proposal["id"],
            "version": proposal["id"],
            "name": name,
            "title": manifest["title"],
            "description": manifest["description"],
            "kind": "subagent",
            "status": "active",
            "directory": rel_dir,
            "published_at": now,
            "manifest": manifest,
            "success_count": 0,
            "failure_count": 0,
            "consecutive_failures": 0,
            "last_error": "",
            "last_used_at": "",
        },
    )
    return registry


def load_active_subagents(store: Any) -> list[EvolvedSubAgent]:
    registry = store._load_registry()
    agents: list[EvolvedSubAgent] = []
    for entry in registry.get("published_subagents") or []:
        if entry.get("status") != "active":
            continue
        directory = store.root / str(entry.get("directory") or "")
        manifest_path = directory / "manifest.json"
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            manifest = entry.get("manifest") or {}
        manifest = _normalize_manifest(manifest)
        errors = validate_subagent_manifest(manifest)
        if errors:
            continue
        agents.append(
            EvolvedSubAgent(
                manifest,
                proposal_id=str(entry.get("proposal_id") or ""),
            ),
        )
    return agents
