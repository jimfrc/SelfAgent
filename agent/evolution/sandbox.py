# -*- coding: utf-8 -*-
"""Static validation and subprocess sandbox for auto-generated tools/skills.

Defense in depth:

1. AST checks reject forbidden imports, file/network/process access,
   dynamic code execution, and dunder attribute access before anything runs.
2. ``run_tool_in_sandbox`` executes approved code in an isolated child
   process (``python -I``) with a temporary cwd, minimal environment, timeout,
   allow-listed imports, safe builtins and no direct filesystem access (only
   ``write_output(name, content)`` into a controlled directory).
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ALLOWED_MODULES = {
    "json",
    "math",
    "re",
    "datetime",
    "statistics",
    "collections",
    "itertools",
    "functools",
    "typing",
    "dataclasses",
    "decimal",
    "fractions",
    "uuid",
    "hashlib",
    "base64",
    "html",
    "string",
    "textwrap",
    "unicodedata",
    "random",
    "operator",
}
FORBIDDEN_NAMES = {
    "open",
    "eval",
    "exec",
    "compile",
    "__import__",
    "input",
    "globals",
    "locals",
    "vars",
    "getattr",
    "setattr",
    "delattr",
    "breakpoint",
    "memoryview",
}
_SKILL_FILE_RE = (
    "^[A-Za-z0-9_][A-Za-z0-9_.\\-/]*$",
)
_ALLOWED_SKILL_EXT = {".md", ".txt", ".json", ".py"}


def validate_tool_code(code: str, entrypoint: str = "run") -> list[str]:
    """Return human-readable static check errors (empty means safe to run)."""
    errors: list[str] = []
    if not isinstance(code, str) or not code.strip():
        return ["工具代码为空"]
    if len(code) > 60_000:
        errors.append("工具代码超过 60KB 限制")
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [f"代码语法错误: 第 {exc.lineno} 行 {exc.msg}"]

    defined_entry = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == entrypoint:
                defined_entry = True
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top not in ALLOWED_MODULES:
                    errors.append(f"禁止导入模块: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                errors.append("禁止相对导入")
            top = str(node.module or "").split(".")[0]
            if top not in ALLOWED_MODULES:
                errors.append(f"禁止导入模块: {node.module}")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__"):
                errors.append(f"禁止访问双下划线属性: {node.attr}")
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_NAMES or node.id.startswith("__"):
                errors.append(f"禁止使用名称: {node.id}")
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in FORBIDDEN_NAMES:
                errors.append(f"禁止调用: {func.id}")
    if errors:
        # Deduplicate while preserving order.
        errors = list(dict.fromkeys(errors))
    if not defined_entry:
        errors.append(f"缺少入口函数 {entrypoint}(**kwargs)")
    return errors


def validate_skill_bundle(
    manifest: dict[str, Any],
    skill_md: str,
    files: dict[str, str] | None = None,
) -> list[str]:
    """Validate a skill proposal (markdown + optional reference/script files)."""
    import re

    errors: list[str] = []
    name = str(manifest.get("name") or "")
    if not re.match(r"^[a-z][a-z0-9_]{2,30}$", name):
        errors.append("技能名不合法（需小写字母开头，3-31 位小写字母/数字/下划线）")
    if not str(manifest.get("description") or "").strip():
        errors.append("技能描述不能为空")
    if not isinstance(skill_md, str) or len(skill_md.strip()) < 20:
        errors.append("SKILL.md 内容过短或为空")
    elif len(skill_md) > 20_000:
        errors.append("SKILL.md 超过 20KB 限制")
    if "## " not in skill_md and "```" not in skill_md:
        errors.append("SKILL.md 需包含章节标题（##）或示例代码块")
    for rel, content in (files or {}).items():
        rel_text = str(rel).replace("\\", "/")
        if (
            not re.match(_SKILL_FILE_RE[0], rel_text)
            or ".." in rel_text
            or rel_text.startswith("/")
        ):
            errors.append(f"附件路径不合法: {rel}")
            continue
        suffix = Path(rel_text).suffix.lower()
        if suffix not in _ALLOWED_SKILL_EXT:
            errors.append(f"不支持的附件类型: {rel}")
            continue
        if len(str(content)) > 60_000:
            errors.append(f"附件过大: {rel}")
        if suffix == ".py":
            errors.extend(
                f"{rel}: {err}" for err in validate_tool_code(str(content))
            )
    return errors


def _parse_runner_output(stdout: str, stderr: str, returncode: int) -> dict[str, Any]:
    text = (stdout or "").strip()
    if text:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and "ok" in data:
                return data
    return {
        "ok": False,
        "error": f"沙箱进程异常退出（code={returncode}）: {(stderr or '')[-300:]}",
        "artifacts": [],
    }


def run_tool_in_sandbox(
    code: str,
    arguments: dict[str, Any] | None = None,
    *,
    entrypoint: str = "run",
    timeout: float = 10.0,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    """Validate and execute tool code in an isolated child process."""
    errors = validate_tool_code(code, entrypoint)
    if errors:
        return {
            "ok": False,
            "error": "静态检查未通过: " + "; ".join(errors),
            "artifacts": [],
        }
    runner = Path(__file__).with_name("sandbox_runner.py")
    payload = {
        "code": code,
        "entrypoint": entrypoint,
        "arguments": arguments or {},
        "output_dir": str(output_dir) if output_dir is not None else None,
    }
    env = {
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    }
    with tempfile.TemporaryDirectory(prefix="evolved_tool_") as tmp:
        try:
            proc = subprocess.run(
                [sys.executable, "-I", str(runner)],
                input=json.dumps(payload, ensure_ascii=False),
                text=True,
                encoding="utf-8",
                capture_output=True,
                cwd=tmp,
                env=env,
                timeout=max(0.2, float(timeout)),
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "error": f"执行超时（>{timeout}s）",
                "artifacts": [],
            }
        except Exception as exc:  # pragma: no cover - OS/process failure
            return {
                "ok": False,
                "error": f"沙箱启动失败: {type(exc).__name__}: {exc}",
                "artifacts": [],
            }
    return _parse_runner_output(proc.stdout, proc.stderr, proc.returncode)
