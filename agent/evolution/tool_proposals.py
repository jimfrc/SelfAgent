# -*- coding: utf-8 -*-
"""Self-written tool / skill proposals: validation, tests and publishing (P4).

Workflow::

    submit_tool_proposal / submit_skill_proposal
        → static AST checks + sandbox test cases
        → proposal stored as kind=tool|skill with gate result
        → human approves in WebUI (EvolutionStore.approve)
        → artifact copied to data/evolution/published/{tools,skills}/<name>/
        → registry.json published_{tools,skills} entry status=active
        → main agent calls it via evolved_tool_call / evolved_skill_read
        → rollback / disable removes it from the active registry

Generated code never runs in-process: every test and invocation goes through
``run_tool_in_sandbox`` (isolated child process, allow-listed imports, safe
builtins, timeout, temp cwd, no direct filesystem/network access).
"""
from __future__ import annotations

import json
import re
import tempfile
from datetime import timezone
from pathlib import Path
from typing import Any

from .sandbox import (
    run_tool_in_sandbox,
    validate_skill_bundle,
    validate_tool_code,
)

TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,30}$")
DEFAULT_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "required": [],
}


def _normalize_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    entrypoint = str(manifest.get("entrypoint") or "run").strip() or "run"
    try:
        timeout = float(manifest.get("timeout_seconds", 10))
    except (TypeError, ValueError):
        timeout = 10.0
    timeout = max(0.5, min(30.0, timeout))
    parameters = manifest.get("parameters")
    if not isinstance(parameters, dict):
        parameters = dict(DEFAULT_PARAMETERS)
    return {
        "name": str(manifest.get("name") or "").strip().lower(),
        "description": str(manifest.get("description") or "").strip()[:500],
        "entrypoint": entrypoint,
        "parameters": parameters,
        "timeout_seconds": timeout,
    }


def _check_result(result: dict[str, Any], test: dict[str, Any]) -> str:
    """Return an error message or empty string if the test passed."""
    if not result.get("ok"):
        return str(result.get("error") or "执行失败")
    text = str(result.get("result") or "")
    expect = test.get("expect_contains")
    if isinstance(expect, str):
        expect = [expect]
    for needle in expect or []:
        if str(needle) not in text:
            return f"结果不包含期望内容: {needle}"
    forbid = test.get("expect_not_contains")
    if isinstance(forbid, str):
        forbid = [forbid]
    for needle in forbid or []:
        if str(needle) in text:
            return f"结果包含禁止内容: {needle}"
    if "expect_equals" in test and text.strip() != str(test["expect_equals"]).strip():
        return f"结果不等于期望值: {test['expect_equals']}"
    return ""


def evaluate_tool_artifact(
    artifact: dict[str, Any],
    *,
    output_root: Path | None = None,
) -> dict[str, Any]:
    """Validate a tool artifact and run its sandboxed test cases."""
    manifest = _normalize_manifest(artifact.get("manifest") or {})
    code = str(artifact.get("code") or "")
    tests = artifact.get("tests")
    checks: dict[str, bool] = {}
    errors: list[str] = []

    manifest_errors: list[str] = []
    if not TOOL_NAME_RE.match(manifest["name"]):
        manifest_errors.append(
            "工具名不合法（需小写字母开头，3-31 位小写字母/数字/下划线）",
        )
    if not manifest["description"]:
        manifest_errors.append("工具描述不能为空")
    if not isinstance(manifest["parameters"], dict):
        manifest_errors.append("parameters 必须是 JSON Schema 对象")
    checks["manifest"] = not manifest_errors
    errors.extend(manifest_errors)

    static_errors = validate_tool_code(code, manifest["entrypoint"])
    checks["static"] = not static_errors
    errors.extend(f"静态检查: {e}" for e in static_errors)

    tests_list = tests if isinstance(tests, list) else []
    checks["tests_present"] = len(tests_list) >= 1
    if not checks["tests_present"]:
        errors.append("必须提供至少 1 条沙箱测试用例（tests）")

    passed_tests = 0
    if checks["manifest"] and checks["static"] and checks["tests_present"]:
        for index, test in enumerate(tests_list, start=1):
            if not isinstance(test, dict) or not isinstance(
                test.get("arguments", {}),
                dict,
            ):
                errors.append(f"测试 #{index} 格式错误（需要 arguments 对象）")
                continue
            if output_root is None:
                with tempfile.TemporaryDirectory(
                    prefix="evolved_tool_test_",
                ) as tmp_dir:
                    result = run_tool_in_sandbox(
                        code,
                        test.get("arguments") or {},
                        entrypoint=manifest["entrypoint"],
                        timeout=manifest["timeout_seconds"],
                        output_dir=Path(tmp_dir),
                    )
            else:
                result = run_tool_in_sandbox(
                    code,
                    test.get("arguments") or {},
                    entrypoint=manifest["entrypoint"],
                    timeout=manifest["timeout_seconds"],
                    output_dir=output_root,
                )
            problem = _check_result(result, test)
            if problem:
                errors.append(f"测试 #{index} 失败: {problem}")
            else:
                passed_tests += 1
    checks["tests"] = (
        checks["tests_present"]
        and passed_tests == len(tests_list)
        and not any(e.startswith("测试 #") for e in errors)
    )
    passed = all(checks.values()) and not errors
    return {
        "passed": passed,
        "checks": checks,
        "tests_total": len(tests_list),
        "tests_passed": passed_tests,
        "manifest": manifest,
        "error": "; ".join(errors)[:1000],
    }


def submit_tool_proposal(
    store: Any,
    *,
    name: str,
    description: str,
    code: str,
    parameters: dict[str, Any] | None = None,
    tests: list[dict[str, Any]] | None = None,
    title: str = "",
    rationale: str = "",
) -> dict[str, Any]:
    """Create a tool proposal and record its static/test gate result."""
    manifest = _normalize_manifest(
        {
            "name": name,
            "description": description,
            "parameters": parameters,
            "entrypoint": "run",
            "timeout_seconds": 10,
        },
    )
    artifact = {
        "type": "tool",
        "manifest": manifest,
        "code": code or "",
        "tests": list(tests or []),
    }
    proposal = store.submit_proposal(
        kind="tool",
        title=title or f"工具 {manifest['name'] or '未命名'}",
        content=f"自进化工具 {manifest['name']}: {manifest['description']}",
        rationale=rationale,
        artifact=artifact,
    )
    result = evaluate_tool_artifact(artifact)
    updated = store.record_gate(
        proposal["id"],
        baseline={},
        candidate={
            "tests_total": result["tests_total"],
            "tests_passed": result["tests_passed"],
            "tool_name": manifest["name"],
        },
        passed=result["passed"],
        checks=result["checks"],
        error=result["error"],
    )
    return updated or proposal


def submit_skill_proposal(
    store: Any,
    *,
    name: str,
    description: str,
    skill_md: str,
    files: dict[str, str] | None = None,
    title: str = "",
    rationale: str = "",
) -> dict[str, Any]:
    """Create a skill proposal (SKILL.md + optional reference files)."""
    manifest = {
        "name": str(name or "").strip().lower(),
        "description": str(description or "").strip()[:500],
    }
    file_map = {str(k): str(v) for k, v in (files or {}).items()}
    artifact = {
        "type": "skill",
        "manifest": manifest,
        "skill_md": skill_md or "",
        "files": file_map,
    }
    proposal = store.submit_proposal(
        kind="skill",
        title=title or f"技能 {manifest['name'] or '未命名'}",
        content=f"自进化技能 {manifest['name']}: {manifest['description']}",
        rationale=rationale,
        artifact=artifact,
    )
    errors = validate_skill_bundle(manifest, skill_md or "", file_map)
    checks = {
        "manifest": bool(manifest["name"]) and bool(manifest["description"]),
        "skill_md": len((skill_md or "").strip()) >= 20,
        "files": not any(e.startswith(("附件路径", "不支持", "附件过大", ".py")) for e in errors),
        "static": not errors,
    }
    updated = store.record_gate(
        proposal["id"],
        baseline={},
        candidate={
            "skill_name": manifest["name"],
            "files": len(file_map),
            "chars": len(skill_md or ""),
        },
        passed=not errors,
        checks=checks,
        error="; ".join(errors)[:1000],
    )
    return updated or proposal


# ----------------------------------------------------------------------
# Publishing (called from EvolutionStore.approve)
# ----------------------------------------------------------------------
def publish_proposal_artifact(
    store: Any,
    proposal: dict[str, Any],
    registry: dict[str, Any],
    *,
    now: str,
) -> dict[str, Any]:
    """Re-validate and copy an approved tool/skill artifact into published/."""
    artifact = proposal.get("artifact")
    if not isinstance(artifact, dict):
        raise ValueError("提案缺少 artifact，无法发布")
    kind = proposal.get("kind")
    if kind == "tool":
        manifest = _normalize_manifest(artifact.get("manifest") or {})
        code = str(artifact.get("code") or "")
        errors = validate_tool_code(code, manifest["entrypoint"])
        if not TOOL_NAME_RE.match(manifest["name"]):
            errors.append("工具名不合法")
        if errors:
            raise ValueError("工具静态检查未通过: " + "; ".join(errors))
        rel_dir = f"published/tools/{manifest['name']}"
        directory = store.root / rel_dir
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (directory / "tool.py").write_text(code, encoding="utf-8")
        (directory / "tests.json").write_text(
            json.dumps(artifact.get("tests") or [], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        entries = registry.setdefault("published_tools", [])
        for entry in entries:
            if entry.get("name") == manifest["name"] and entry.get("status") == "active":
                entry["status"] = "superseded"
        entries.append(
            {
                "proposal_id": proposal["id"],
                "version": proposal["id"],
                "name": manifest["name"],
                "description": manifest["description"],
                "kind": "tool",
                "status": "active",
                "directory": rel_dir,
                "published_at": now,
                "parameters": manifest["parameters"],
            },
        )
        return registry
    if kind == "subagent":
        from .subagent_proposals import publish_subagent_artifact

        return publish_subagent_artifact(store, proposal, registry, now=now)
    if kind == "skill":
        manifest = artifact.get("manifest") or {}
        skill_md = str(artifact.get("skill_md") or "")
        files = artifact.get("files") or {}
        errors = validate_skill_bundle(manifest, skill_md, files)
        if errors:
            raise ValueError("技能校验未通过: " + "; ".join(errors))
        name = str(manifest.get("name") or "")
        rel_dir = f"published/skills/{name}"
        directory = store.root / rel_dir
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "SKILL.md").write_text(skill_md, encoding="utf-8")
        (directory / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        for rel, content in files.items():
            target = (directory / str(rel).replace("\\", "/")).resolve()
            try:
                target.relative_to(directory.resolve())
            except ValueError as exc:
                raise ValueError(f"附件路径越界: {rel}") from exc
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(content), encoding="utf-8")
        entries = registry.setdefault("published_skills", [])
        for entry in entries:
            if entry.get("name") == name and entry.get("status") == "active":
                entry["status"] = "superseded"
        entries.append(
            {
                "proposal_id": proposal["id"],
                "version": proposal["id"],
                "name": name,
                "description": str(manifest.get("description") or ""),
                "kind": "skill",
                "status": "active",
                "directory": rel_dir,
                "published_at": now,
            },
        )
        return registry
    return registry


# ----------------------------------------------------------------------
# Runtime accessors
# ----------------------------------------------------------------------
def _active_entries(store: Any, key: str, name: str = "") -> list[dict[str, Any]]:
    registry = store._load_registry()
    entries = [
        entry for entry in registry.get(key) or []
        if entry.get("status") == "active"
        and (not name or entry.get("name") == name)
    ]
    entries.sort(key=lambda e: str(e.get("published_at") or ""), reverse=True)
    return entries


def active_published_tools(store: Any) -> list[dict[str, Any]]:
    return [
        {
            "name": e.get("name"),
            "description": e.get("description"),
            "proposal_id": e.get("proposal_id"),
            "parameters": e.get("parameters") or DEFAULT_PARAMETERS,
            "published_at": e.get("published_at"),
        }
        for e in _active_entries(store, "published_tools")
    ]


def active_published_skills(store: Any) -> list[dict[str, Any]]:
    return [
        {
            "name": e.get("name"),
            "description": e.get("description"),
            "proposal_id": e.get("proposal_id"),
            "published_at": e.get("published_at"),
        }
        for e in _active_entries(store, "published_skills")
    ]


def load_published_tool(store: Any, name: str) -> dict[str, Any] | None:
    entries = _active_entries(store, "published_tools", name=name)
    if not entries:
        return None
    entry = entries[0]
    directory = store.root / str(entry["directory"])
    try:
        manifest = json.loads(
            (directory / "manifest.json").read_text(encoding="utf-8"),
        )
        code = (directory / "tool.py").read_text(encoding="utf-8")
    except (OSError, json.JSONDecodeError):
        return None
    return {
        "name": entry["name"],
        "manifest": manifest,
        "code": code,
        "entry": entry,
    }


def read_published_skill(store: Any, name: str) -> str | None:
    entries = _active_entries(store, "published_skills", name=name)
    if not entries:
        return None
    path = store.root / str(entries[0]["directory"]) / "SKILL.md"
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8")


def set_published_enabled(store: Any, proposal_id: str, enabled: bool) -> dict[str, Any] | None:
    """Disable/re-enable an active published tool/skill via registry status."""
    proposal = store.get_proposal(proposal_id)
    if proposal is None:
        return None
    if proposal.get("kind") not in ("tool", "skill", "subagent") or proposal.get("status") != "active":
        return None
    key = {
        "tool": "published_tools",
        "skill": "published_skills",
        "subagent": "published_subagents",
    }.get(proposal["kind"], "published_tools")
    with store._lock:
        registry = store._load_registry()
        found = False
        for entry in registry.get(key) or []:
            if entry.get("proposal_id") == proposal_id:
                entry["status"] = "active" if enabled else "disabled"
                found = True
        if not found:
            return None
        store._save_registry(registry)
        proposal["disabled"] = not enabled
        proposal["updated_at"] = store._now().astimezone(timezone.utc).isoformat(
            timespec="seconds",
        )
        store._write_proposal(proposal)
    store.audit(
        "published_toggled",
        proposal_id=proposal_id,
        enabled=bool(enabled),
    )
    return proposal


def call_published_tool(
    store: Any,
    name: str,
    arguments: dict[str, Any] | None,
    *,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Invoke an active published tool in the sandbox."""
    tool = load_published_tool(store, name)
    if tool is None:
        return {"ok": False, "error": f"未找到已生效的自进化工具 '{name}'"}
    manifest = tool["manifest"]
    output_dir = store.root.parent / "outputs" / "evolved" / name
    output_dir.mkdir(parents=True, exist_ok=True)
    result = run_tool_in_sandbox(
        tool["code"],
        arguments if isinstance(arguments, dict) else {},
        entrypoint=str(manifest.get("entrypoint") or "run"),
        timeout=timeout or float(manifest.get("timeout_seconds") or 10),
        output_dir=output_dir,
    )
    artifacts = []
    for filename in result.get("artifacts") or []:
        artifacts.append(
            (Path("outputs") / "evolved" / name / filename).as_posix(),
        )
    if artifacts:
        result["artifact_paths"] = artifacts
    return result
