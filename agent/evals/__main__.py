# -*- coding: utf-8 -*-
"""CLI: ``python -m agent.evals replay --suite golden``."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from ..agent_factory import Runtime
from ..config import Settings
from .judge import JudgeClient
from .runner import replay_suite


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m agent.evals")
    sub = parser.add_subparsers(dest="command", required=True)
    replay = sub.add_parser("replay", help="回放评测集并输出报告")
    replay.add_argument("--suite", default="golden", help="评测集名称（golden/memory）")
    replay.add_argument("--limit", type=int, default=0, help="只回放前 N 条")
    replay.add_argument("--no-judge", action="store_true", help="跳过判官模型打分")
    replay.add_argument("--evals-dir", default="", help="评测集目录（默认 evals/）")
    replay.add_argument("--report-dir", default="", help="报告输出目录")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command != "replay":
        return 2
    settings = Settings.from_env()
    runtime = Runtime(settings)
    if args.suite != "memory" and not runtime.configured:
        print(runtime.model_error or "模型未配置，无法回放 golden 评测集", file=sys.stderr)
        return 1
    judge = None if args.no_judge else JudgeClient.from_settings(settings)
    report = asyncio.run(
        replay_suite(
            runtime,
            suite=args.suite,
            evals_dir=Path(args.evals_dir) if args.evals_dir else None,
            report_dir=Path(args.report_dir) if args.report_dir else None,
            limit=args.limit,
            use_judge=not args.no_judge,
            judge=judge,
        ),
    )
    print(json.dumps(report["metrics"], ensure_ascii=False, indent=2))
    print(f"报告已写入: {report.get('report_path')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
