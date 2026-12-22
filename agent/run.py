# -*- coding: utf-8 -*-
"""Command-line entry point for the knowledge assistant agent.

Usage (from the project root, using the project virtualenv):

    python -m agent.run                       # interactive chat
    python -m agent.run --attach report.pdf   # interactive chat with attachments
    python -m agent.run --once "总结这份附件" --attach report.pdf
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from .agent_factory import Runtime
from .config import Settings
from .session import ChatSession, SessionManager


def _print_banner(runtime: Runtime) -> None:
    s = runtime.settings
    print("=" * 64)
    print("知识助手 Agent（AgentScope）— 命令行模式")
    print(f"provider: {s.provider} | configured: {runtime.configured}")
    if runtime.configured and runtime.models is not None:
        print(
            f"模型档位: simple={s.fast_model} / medium={s.standard_model} / "
            f"complex={s.strong_model}",
        )
        print(
            f"路由分类: {s.classifier_model} | 时效预取: "
            f"{s.prefetch_model if runtime.models.prefetch else '未启用'}",
        )
    elif runtime.model_error:
        print(f"⚠ {runtime.model_error}")
    print("命令: /attach <路径> 添加附件 | /new 新会话 | /history 查看会话列表 | /quit 退出")
    print("=" * 64)


async def _run_once(
    runtime: Runtime,
    text: str,
    file_paths: list[str],
) -> int:
    manager = SessionManager(runtime)
    session = manager.create_session()
    attachment_ids: list[str] = []
    for raw in file_paths:
        path = Path(raw).expanduser()
        if not path.is_file():
            print(f"文件不存在: {path}", file=sys.stderr)
            return 2
        try:
            info = session.add_attachment(path.name, path.read_bytes())
        except ValueError as exc:
            print(f"附件处理失败: {exc}", file=sys.stderr)
            return 2
        attachment_ids.append(info["doc_id"])
        print(f"已上传附件: {info['filename']} ({info['kind']}, {info['pages']} 页, 约 {info['est_tokens']} 估计 token)")

    answer_parts: list[str] = []
    async for event in session.run_turn(text, attachment_ids):
        kind = event.get("type")
        if kind == "start":
            route = event.get("route") or {}
            prefetch = event.get("prefetch") or {}
            print(
                f"[路由] mode={route.get('mode')} tier={route.get('tier')} "
                f"need_search={route.get('need_search')} degraded={route.get('degraded')} "
                f"prefetch={prefetch.get('status')}",
                file=sys.stderr,
            )
        elif kind == "text_delta":
            answer_parts.append(event.get("delta", ""))
            sys.stdout.write(event.get("delta", ""))
            sys.stdout.flush()
        elif kind == "tool_start":
            print(f"\n[工具] {event.get('name')} ...", file=sys.stderr)
        elif kind == "error":
            print(f"\n[错误] {event.get('message')}", file=sys.stderr)
        elif kind == "cancelled":
            print("\n[已停止]", file=sys.stderr)
    print()
    return 0


async def _interactive(
    runtime: Runtime,
    initial_files: list[str],
) -> int:
    _print_banner(runtime)
    manager = SessionManager(runtime)
    session: ChatSession = manager.create_session()
    attachment_ids: list[str] = []

    async def attach(raw: str) -> None:
        path = Path(raw.strip().strip('"').expanduser())
        if not path.is_file():
            print(f"文件不存在: {path}")
            return
        try:
            info = session.add_attachment(path.name, path.read_bytes())
        except ValueError as exc:
            print(f"附件处理失败: {exc}")
            return
        attachment_ids.append(info["doc_id"])
        print(
            f"已添加附件: {info['filename']} [{info['doc_id']}] "
            f"({info['kind']}, {info['pages']} 页, 约 {info['est_tokens']} 估计 token"
            f"{', 长文档' if info['long'] else ''}"
            f"{', OCR' if info['ocr_suspected'] else ''})",
        )

    for raw in initial_files:
        await attach(raw)

    while True:
        try:
            line = await asyncio.to_thread(input, "\n你> ")
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        text = line.strip()
        if not text:
            continue
        if text in ("/quit", "/exit", "exit", "quit"):
            return 0
        if text == "/help":
            print("命令: /attach <路径> 添加附件 | /new 新会话 | /history 查看会话列表 | /quit 退出；直接输入问题开始对话。")
            continue
        if text == "/new":
            session = manager.create_session()
            attachment_ids = []
            print(f"已创建新会话: {session.id}")
            continue
        if text == "/history":
            for item in manager.list_sessions()[:10]:
                print(f"- {item['id']} | {item['title']} | {item['updated_at']} | {item['message_count']} 条")
            continue
        if text.startswith("/attach "):
            await attach(text[len("/attach ") :])
            continue

        print()
        try:
            async for event in session.run_turn(text, attachment_ids):
                kind = event.get("type")
                if kind == "start":
                    route = event.get("route") or {}
                    prefetch = event.get("prefetch") or {}
                    print(
                        f"[路由] mode={route.get('mode')} tier={route.get('tier')} "
                        f"model={route.get('model')} need_search={route.get('need_search')} "
                        f"degraded={route.get('degraded')} | prefetch={prefetch.get('status')}",
                    )
                elif kind == "thinking_delta":
                    pass
                elif kind == "text_delta":
                    sys.stdout.write(event.get("delta", ""))
                    sys.stdout.flush()
                elif kind == "text_end":
                    pass
                elif kind == "tool_start":
                    print(f"\n[调用工具] {event.get('name')}")
                elif kind == "tool_result_end":
                    print(f"[工具完成] state={event.get('state')}")
                elif kind == "end":
                    usage = event.get("usage") or {}
                    print(
                        f"\n[结束] reason={event.get('finished_reason')} "
                        f"tokens in/out={usage.get('input_tokens')}/{usage.get('output_tokens')}",
                    )
                elif kind == "error":
                    print(f"\n[错误] {event.get('message')}")
                elif kind == "cancelled":
                    print("\n[已停止]")
        except KeyboardInterrupt:
            print("\n[已中断]")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="知识助手 Agent 命令行入口")
    parser.add_argument("--once", help="只发送一条消息并输出回复后退出")
    parser.add_argument(
        "--attach",
        action="append",
        default=[],
        help="要附加的文件路径（可重复）",
    )
    parser.add_argument("--provider", help="覆盖 provider: dashscope / deepseek")
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    if args.provider:
        settings.provider = args.provider.strip().lower()  # type: ignore[assignment]
    runtime = Runtime(settings)

    if args.once:
        return asyncio.run(_run_once(runtime, args.once, args.attach))
    try:
        return asyncio.run(_interactive(runtime, args.attach))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
