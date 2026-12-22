# -*- coding: utf-8 -*-
"""Build and load the SQLite FTS5 ranking extension once per source/platform.

Adapted from Zleap-AI/SAG-Benchmark sag2 (MIT License). On Windows this can
find MSVC through vswhere/vcvars when ``cl`` is not on PATH; if no compiler is
available it returns ``None`` and callers fall back to FTS5's built-in bm25().
"""
from __future__ import annotations

import glob
import hashlib
import logging
import os
import platform
import shlex
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile
from functools import lru_cache
from pathlib import Path

LOG = logging.getLogger(__name__)


def _source_dir() -> Path:
    return Path(__file__).with_name("native")


@lru_cache(maxsize=1)
def extension_path() -> Path | None:
    source = _source_dir()
    digest = hashlib.sha256()
    for name in ("sag_rank.c", "sqlite3.h", "sqlite3ext.h"):
        digest.update((source / name).read_bytes())
    digest.update(f"{sys.platform}-{platform.machine()}".encode())
    base = Path(
        os.environ.get("AGENT_KB_NATIVE_DIR")
        or Path.home() / ".cache" / "selfagent" / "kb-native",
    )
    cache = base / digest.hexdigest()
    target = cache / ("sag_rank.dll" if sys.platform == "win32" else "sag_rank.so")
    if target.exists():
        return target
    try:
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=cache) as temporary:
            output = Path(temporary) / target.name
            _compile(source, output)
            try:
                os.link(output, target)
            except FileExistsError:
                pass
            except OSError:
                shutil.copyfile(output, target)
    except Exception as exc:  # pragma: no cover - depends on local toolchain
        LOG.info("FTS5 ranking extension unavailable (%s); using built-in bm25()", exc)
        return None
    return target


def _find_vcvars() -> Path | None:
    """Locate vcvars64.bat for an installed MSVC C++ toolset."""
    program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    vswhere = (
        Path(program_files_x86)
        / "Microsoft Visual Studio"
        / "Installer"
        / "vswhere.exe"
    )
    if vswhere.is_file():
        try:
            completed = subprocess.run(
                [
                    str(vswhere),
                    "-latest",
                    "-products",
                    "*",
                    "-requires",
                    "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                    "-property",
                    "installationPath",
                ],
                capture_output=True,
                text=True,
                encoding="mbcs",
                errors="replace",
                timeout=30,
                check=False,
            )
            for line in completed.stdout.splitlines():
                candidate = (
                    Path(line.strip())
                    / "VC"
                    / "Auxiliary"
                    / "Build"
                    / "vcvars64.bat"
                )
                if candidate.is_file():
                    return candidate
        except Exception:  # pragma: no cover - defensive
            pass
    roots = {
        os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        os.environ.get("ProgramFiles", r"C:\Program Files"),
        os.environ.get("ProgramW6432", r"C:\Program Files"),
    }
    for root in sorted(root for root in roots if root):
        pattern = str(
            Path(root)
            / "Microsoft Visual Studio"
            / "*"
            / "*"
            / "VC"
            / "Auxiliary"
            / "Build"
            / "vcvars64.bat",
        )
        for match in glob.glob(pattern):
            candidate = Path(match)
            if candidate.is_file():
                return candidate
    return None


def _compile(source: Path, output: Path) -> None:
    if sys.platform == "win32":
        compiler = os.environ.get("CC", "cl")
        if shutil.which(compiler):
            subprocess.run(
                [
                    compiler,
                    "/nologo",
                    "/LD",
                    "/O2",
                    f"/I{source}",
                    str(source / "sag_rank.c"),
                    "/link",
                    f"/OUT:{output}",
                ],
                check=True,
                cwd=output.parent,
                capture_output=True,
                text=True,
                encoding="mbcs",
                errors="replace",
            )
            return
        vcvars = _find_vcvars()
        if vcvars is None:
            raise RuntimeError(
                "MSVC cl.exe not found; install Visual Studio Build Tools (C++ workload)",
            )
        command = (
            f'call "{vcvars}" >nul && cl /nologo /LD /O2 /I"{source}" '
            f'"{source / "sag_rank.c"}" /link /OUT:"{output}"'
        )
        completed = subprocess.run(
            command,
            shell=True,
            cwd=output.parent,
            capture_output=True,
            text=True,
            encoding="mbcs",
            errors="replace",
        )
        if completed.returncode != 0:
            raise RuntimeError(
                f"MSVC build failed (exit {completed.returncode}): "
                f"{completed.stdout}\n{completed.stderr}",
            )
        return
    compiler = shlex.split(
        os.environ.get("CC") or sysconfig.get_config_var("CC") or "cc",
    )
    flags = (
        ["-bundle", "-undefined", "dynamic_lookup"]
        if sys.platform == "darwin"
        else ["-shared", "-fPIC"]
    )
    subprocess.run(
        [
            *compiler,
            "-O3",
            *flags,
            f"-I{source}",
            str(source / "sag_rank.c"),
            "-o",
            str(output),
            "-lm",
        ],
        check=True,
        cwd=output.parent,
        capture_output=True,
        text=True,
    )


def load_rank_extension(connection: sqlite3.Connection) -> bool:
    """Load sag_stats()/sag_bm25() into ``connection``; False if unavailable."""
    path = extension_path()
    if path is None:
        return False
    try:
        connection.enable_load_extension(True)
        try:
            connection.load_extension(str(path))
        finally:
            connection.enable_load_extension(False)
        return True
    except Exception as exc:  # pragma: no cover - platform dependent
        LOG.info("Could not load FTS5 ranking extension: %s", exc)
        return False
