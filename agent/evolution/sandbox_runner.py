# -*- coding: utf-8 -*-
"""Isolated child-process runner for auto-generated tools.

Invoked as ``python -I sandbox_runner.py`` with a JSON payload on stdin and
a JSON result on stdout.  Runtime restrictions (allow-listed imports, safe
builtins, no ``open``, no network, temp working dir) back up the static AST
checks in ``sandbox.py``.  This file must stay dependency-free.
"""
from __future__ import annotations

import asyncio
import builtins as _builtins
import inspect
import json
import os
import re
import sys
from pathlib import Path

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

_real_import = _builtins.__import__
_real_print = _builtins.print
_FILENAME_RE = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff][A-Za-z0-9_.\-\u4e00-\u9fff]*$")


class _SafeModule:
    """Proxy hiding dunder attributes (e.g. ``json.__builtins__``)."""

    __slots__ = ("_module",)

    def __init__(self, module) -> None:
        object.__setattr__(self, "_module", module)

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError("访问被禁止的属性")
        return getattr(object.__getattribute__(self, "_module"), name)

    def __repr__(self) -> str:  # pragma: no cover - debugging helper
        return f"<safe module {object.__getattribute__(self, '_module').__name__}>"


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level != 0:
        raise ImportError("禁止相对导入")
    top = str(name).split(".")[0]
    if top not in ALLOWED_MODULES:
        raise ImportError(f"禁止导入模块: {name}")
    module = _real_import(name, globals, locals, fromlist, level)
    return _SafeModule(module)


def _safe_builtins() -> dict:
    names = [
        "abs", "all", "any", "bool", "dict", "enumerate", "filter",
        "float", "format", "frozenset", "int", "isinstance", "issubclass",
        "len", "list", "map", "max", "min", "pow", "range", "repr",
        "reversed", "round", "set", "sorted", "str", "sum", "tuple", "zip",
        "object", "property", "staticmethod", "classmethod", "super",
        "callable", "hasattr", "chr", "ord", "bin", "hex", "oct", "divmod",
        "Exception", "ValueError", "TypeError", "KeyError", "IndexError",
        "RuntimeError", "ZeroDivisionError", "StopIteration", "OverflowError",
        "NotImplementedError", "AssertionError", "ArithmeticError",
        "__build_class__",
    ]
    result = {
        name: getattr(_builtins, name)
        for name in names
        if hasattr(_builtins, name)
    }
    result["__import__"] = _safe_import
    result["True"] = True
    result["False"] = False
    result["None"] = None
    return result


def _make_output_writer(output_dir: str | None):
    written: list[str] = []
    base = Path(output_dir).resolve() if output_dir else None

    def write_output(filename: str, content) -> str:
        if base is None:
            raise RuntimeError("当前运行未开放文件输出")
        name = str(filename or "").strip()
        if not name or not _FILENAME_RE.match(name) or ".." in name:
            raise ValueError("文件名不合法（禁止路径分隔符与 ..）")
        text = content if isinstance(content, str) else json.dumps(
            content,
            ensure_ascii=False,
            default=str,
        )
        data = text.encode("utf-8")
        if len(data) > 2 * 1024 * 1024:
            raise ValueError("输出文件超过 2MB 限制")
        target = (base / name).resolve()
        try:
            target.relative_to(base)
        except ValueError as exc:
            raise ValueError("输出路径越界") from exc
        target.write_bytes(data)
        written.append(name)
        return name

    return write_output, written


def main() -> int:
    raw = sys.stdin.read()
    payload = json.loads(raw or "{}")
    code = str(payload.get("code") or "")
    entrypoint = str(payload.get("entrypoint") or "run")
    arguments = payload.get("arguments")
    if not isinstance(arguments, dict):
        arguments = {}
    output_dir = payload.get("output_dir")

    try:
        write_output, written = _make_output_writer(output_dir)
        namespace: dict = {
            "__builtins__": _safe_builtins(),
            "write_output": write_output,
        }
        exec(compile(code, "<evolved_tool>", "exec"), namespace, namespace)
        fn = namespace.get(entrypoint)
        if not callable(fn):
            _real_print(
                json.dumps(
                    {
                        "ok": False,
                        "error": f"未找到入口函数 {entrypoint}",
                        "artifacts": written,
                    },
                    ensure_ascii=False,
                ),
            )
            return 0
        if inspect.iscoroutinefunction(fn):
            result = asyncio.run(fn(**arguments))
        else:
            result = fn(**arguments)
            if inspect.iscoroutine(result):
                result = asyncio.run(result)
        if isinstance(result, str):
            text = result
        else:
            text = json.dumps(result, ensure_ascii=False, default=str)
        if len(text) > 20000:
            text = text[:20000] + "…"
        _real_print(
            json.dumps(
                {"ok": True, "result": text, "artifacts": written},
                ensure_ascii=False,
            ),
        )
        return 0
    except Exception as exc:  # noqa: BLE001 - sandbox reports all failures
        _real_print(
            json.dumps(
                {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {str(exc)[:400]}",
                    "artifacts": [],
                },
                ensure_ascii=False,
            ),
        )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
