# -*- coding: utf-8 -*-
"""Session management: persistent AgentState, transcript and event stream.

A :class:`ChatSession` owns one :class:`AgentScope Agent <agentscope.agent.Agent>`
whose ``AgentState`` is persisted to ``data/sessions/<id>/state.json`` after
every reply. The transcript kept for the UI is stored separately in
``transcript.json`` with only user-visible items (thinking, text blocks and
tool cards for display).
"""
from __future__ import annotations

import asyncio
import json
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncGenerator

from agentscope import logger
from agentscope.event import (
    CustomEvent,
    ExternalExecutionResultEvent,
    HintBlockEvent,
    ModelCallEndEvent,
    ModelCallStartEvent,
    ReplyEndEvent,
    ReplyStartEvent,
    RequireExternalExecutionEvent,
    RequireUserConfirmEvent,
    TextBlockDeltaEvent,
    TextBlockEndEvent,
    TextBlockStartEvent,
    ThinkingBlockDeltaEvent,
    ThinkingBlockEndEvent,
    ThinkingBlockStartEvent,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    ToolResultEndEvent,
    ToolResultStartEvent,
    ToolResultTextDeltaEvent,
)
from agentscope.message import DataBlock, Msg, TextBlock, UserMsg
from agentscope.state import AgentState

from .agent_factory import Runtime
from .config import AgentNotConfiguredError
from .evolution import build_trace, classify_feedback, make_trace_id
from .history import format_attachment_placeholder
from .memory import capture_turn


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _atomic_write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _friendly_error(
    raw_message: str,
    error_type: str,
) -> tuple[str, str]:
    """Turn a chat-model exception into an actionable Chinese message.

    Returns ``(type, message)``. The original error text is appended (bounded)
    so debugging stays possible without digging into server logs.
    """
    raw = (raw_message or "").strip()
    lowered = raw.lower()
    env_name = "DEEPSEEK_API_KEY"
    detail = raw[:240]
    hint: str | None = None
    mapped_type = error_type or "error"
    if (
        error_type == "authentication"
        or "401" in raw
        or "invalid api-key" in lowered
        or "invalid api key" in lowered
        or "incorrect api key" in lowered
    ):
        mapped_type = "authentication"
        hint = (
            f"模型鉴权失败（401）：请检查 .env 中的 {env_name} 是否填写正确、未过期"
            "（聊天模型统一使用 DeepSeek API）。"
        )
    elif error_type == "permission" or "403" in raw:
        mapped_type = "permission"
        hint = f"模型服务拒绝访问（403）：请确认 {env_name} 的权限与可用模型。"
    elif (
        error_type == "rate_limit"
        or "429" in raw
        or "rate limit" in lowered
    ):
        mapped_type = "rate_limit"
        hint = "模型服务限流（429）：请求过于频繁或额度不足，请稍后重试。"
    elif "insufficient balance" in lowered or "余额不足" in raw:
        mapped_type = "rate_limit"
        hint = f"模型账户余额不足：请为 DeepSeek 账户充值或更换 {env_name}。"
    elif (
        "model_not_found" in lowered
        or "model not found" in lowered
        or "model not exist" in lowered
        or "invalid model" in lowered
        or ("does not exist" in lowered and "model" in lowered)
    ):
        mapped_type = "invalid_request"
        hint = (
            "模型名称不可用：请确认 DeepSeek 密钥有权访问所配置的模型，"
            "可通过 AGENT_FAST_MODEL / AGENT_STANDARD_MODEL / AGENT_STRONG_MODEL "
            "/ AGENT_CLASSIFIER_MODEL 调整。"
        )
    elif error_type == "connection" or "connection" in lowered or "timed out" in lowered or "timeout" in lowered:
        mapped_type = "connection"
        hint = "无法连接模型服务（网络错误或超时）：请检查网络/代理与 BASE_URL 配置后重试。"
    if hint is None:
        return mapped_type, raw[:500]
    return mapped_type, f"{hint}（原始错误：{detail}）"


class ChatSession:
    """One conversation with persistent state and a serialized event stream."""

    def __init__(
        self,
        runtime: Runtime,
        session_id: str,
        *,
        state: AgentState | None = None,
        transcript: list[dict] | None = None,
        meta: dict | None = None,
        persist: bool = True,
    ) -> None:
        self.runtime = runtime
        self.id = session_id
        self.state = state or AgentState(session_id=session_id)
        if not self.state.session_id:
            self.state.session_id = session_id
        self.transcript: list[dict] = transcript or []
        self.meta: dict = meta or {
            "id": session_id,
            "title": "新对话",
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        self._agent = None
        self._lock = asyncio.Lock()
        self.persist = persist

    # ------------------------------------------------------------------
    # Paths / persistence
    # ------------------------------------------------------------------
    @property
    def dir(self) -> Path:
        return self.runtime.settings.sessions_dir / self.id

    def _ensure_dir(self) -> None:
        if self.persist:
            self.dir.mkdir(parents=True, exist_ok=True)

    def save(self) -> None:
        if not self.persist:
            return
        self._ensure_dir()
        self.meta["updated_at"] = _now_iso()
        _atomic_write_json(self.dir / "meta.json", self.meta)
        _atomic_write_json(self.dir / "transcript.json", self.transcript)
        _atomic_write_json(
            self.dir / "state.json",
            json.loads(self.state.model_dump_json()),
        )

    # ------------------------------------------------------------------
    # Agent access
    # ------------------------------------------------------------------
    def ensure_agent(self):
        if self._agent is None:
            self._agent = self.runtime.build_agent(state=self.state)
        return self._agent

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    # ------------------------------------------------------------------
    # Attachments
    # ------------------------------------------------------------------
    def add_attachment(self, filename: str, data: bytes) -> dict:
        """Normalize an uploaded file into the workspace and return info."""
        doc = self.runtime.store.add_document(filename, data)
        return self.runtime.store.public_info(doc)

    def _build_user_message(
        self,
        text: str,
        attachment_ids: list[str],
    ) -> tuple[Msg, list[dict]]:
        text = (text or "").strip()
        infos: list[dict] = []
        for doc_id in attachment_ids or []:
            doc = self.runtime.store.get(doc_id)
            if doc is None:
                raise ValueError(f"找不到附件 doc_id='{doc_id}'，请重新上传。")
            infos.append(self.runtime.store.public_info(doc))
        if not text and not infos:
            raise ValueError("消息内容不能为空。")
        lines = []
        if text:
            lines.append(text)
        if infos:
            if lines:
                lines.append("")
            lines.extend(format_attachment_placeholder(info) for info in infos)
        msg = UserMsg(
            name="user",
            content="\n".join(lines),
            metadata={"attachments": infos},
        )
        return msg, infos

    # ------------------------------------------------------------------
    # Turn execution
    # ------------------------------------------------------------------
    async def run_turn(
        self,
        text: str,
        attachment_ids: list[str] | None = None,
    ) -> AsyncGenerator[dict, None]:
        """Run one user turn and yield normalized UI events."""
        try:
            user_msg, infos = self._build_user_message(
                text,
                list(attachment_ids or []),
            )
        except ValueError as exc:
            yield {"type": "error", "message": str(exc)}
            yield {"type": "done"}
            return

        if self._lock.locked():
            yield {
                "type": "error",
                "message": "当前会话正在生成回复，请等待完成或先停止生成。",
            }
            yield {"type": "done"}
            return

        async with self._lock:
            try:
                agent = self.ensure_agent()
            except AgentNotConfiguredError as exc:
                yield {"type": "error", "message": str(exc)}
                yield {"type": "done"}
                return

            # Feedback on the previous turn (accepted / corrected / reasked).
            feedback, correction = "none", ""
            pending = self.meta.get("pending_trace")
            if isinstance(pending, dict) and (text or "").strip():
                feedback, correction = classify_feedback(
                    text,
                    prev_goal=str(pending.get("goal") or ""),
                    prev_reply=str(pending.get("reply") or ""),
                )
                if feedback != "none":
                    try:
                        self.runtime.trajectories.record_feedback(
                            str(pending.get("trace_id") or ""),
                            feedback,
                            correction=correction,
                            session_id=self.id,
                        )
                    except Exception:  # pragma: no cover - disk issues
                        logger.exception("failed to record feedback")
            trace_id = make_trace_id()
            started_monotonic = time.monotonic()

            # Record the user message for the UI transcript.
            user_entry = {
                "role": "user",
                "content": (text or "").strip(),
                "attachments": infos,
                "created_at": _now_iso(),
            }
            self.transcript.append(user_entry)
            if self.meta.get("title", "新对话") == "新对话":
                if user_entry["content"]:
                    self.meta["title"] = user_entry["content"][:28]
                elif infos:
                    self.meta["title"] = infos[0]["filename"][:28]
            yield {"type": "user", "message": user_entry}

            assistant: dict[str, Any] = {
                "role": "assistant",
                "reply_id": "",
                "items": [],
                "route": None,
                "prefetch": None,
                "memory": None,
                "proactive": None,
                "finished_reason": None,
                "error": None,
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
                "created_at": _now_iso(),
            }
            items: list[dict] = assistant["items"]
            tools_by_id: dict[str, dict] = {}
            stream = agent.reply_stream(inputs=user_msg, yield_final_msg=False)
            cancelled = False
            end_emitted = False
            pending_end: dict | None = None

            try:
                async for event in stream:
                    if isinstance(event, ReplyStartEvent):
                        assistant["reply_id"] = event.reply_id
                        assistant["route"] = event.metadata.get("route")
                        assistant["prefetch"] = event.metadata.get("prefetch")
                        assistant["memory"] = event.metadata.get("memory")
                        assistant["proactive"] = event.metadata.get("proactive")
                        yield {
                            "type": "start",
                            "reply_id": event.reply_id,
                            "session_id": event.session_id,
                            "route": assistant["route"],
                            "prefetch": assistant["prefetch"],
                            "proactive": assistant["proactive"],
                        }
                    elif isinstance(event, ThinkingBlockStartEvent):
                        item = {
                            "kind": "thinking",
                            "id": event.block_id,
                            "text": "",
                        }
                        items.append(item)
                        yield {"type": "thinking_start", "id": event.block_id}
                    elif isinstance(event, ThinkingBlockDeltaEvent):
                        item = self._find_item(items, "thinking", event.block_id)
                        if item is not None:
                            item["text"] += event.delta
                        yield {
                            "type": "thinking_delta",
                            "id": event.block_id,
                            "delta": event.delta,
                        }
                    elif isinstance(event, ThinkingBlockEndEvent):
                        yield {"type": "thinking_end", "id": event.block_id}
                    elif isinstance(event, TextBlockStartEvent):
                        item = {
                            "kind": "text",
                            "id": event.block_id,
                            "text": "",
                        }
                        items.append(item)
                        yield {"type": "text_start", "id": event.block_id}
                    elif isinstance(event, TextBlockDeltaEvent):
                        item = self._find_item(items, "text", event.block_id)
                        if item is not None:
                            item["text"] += event.delta
                        yield {
                            "type": "text_delta",
                            "id": event.block_id,
                            "delta": event.delta,
                        }
                    elif isinstance(event, TextBlockEndEvent):
                        if event.text is not None:
                            item = self._find_item(items, "text", event.block_id)
                            if item is not None:
                                item["text"] = event.text
                        yield {"type": "text_end", "id": event.block_id}
                    elif isinstance(event, ToolCallStartEvent):
                        item = {
                            "kind": "tool",
                            "id": event.tool_call_id,
                            "name": event.tool_call_name,
                            "input": "",
                            "output": "",
                            "state": "pending",
                        }
                        items.append(item)
                        tools_by_id[event.tool_call_id] = item
                        yield {
                            "type": "tool_start",
                            "id": event.tool_call_id,
                            "name": event.tool_call_name,
                        }
                    elif isinstance(event, ToolCallDeltaEvent):
                        item = tools_by_id.get(event.tool_call_id)
                        if item is not None:
                            item["input"] += event.delta
                        yield {
                            "type": "tool_input_delta",
                            "id": event.tool_call_id,
                            "delta": event.delta,
                        }
                    elif isinstance(event, ToolCallEndEvent):
                        yield {"type": "tool_call_end", "id": event.tool_call_id}
                    elif isinstance(event, ToolResultStartEvent):
                        item = tools_by_id.get(event.tool_call_id)
                        if item is not None:
                            item["state"] = "running"
                        yield {
                            "type": "tool_result_start",
                            "id": event.tool_call_id,
                            "name": event.tool_call_name,
                        }
                    elif isinstance(event, ToolResultTextDeltaEvent):
                        item = tools_by_id.get(event.tool_call_id)
                        if item is not None:
                            item["output"] += event.delta
                        yield {
                            "type": "tool_result_delta",
                            "id": event.tool_call_id,
                            "delta": event.delta,
                        }
                    elif isinstance(event, ToolResultEndEvent):
                        item = tools_by_id.get(event.tool_call_id)
                        state = str(getattr(event.state, "value", event.state))
                        if item is not None:
                            item["state"] = state
                        yield {
                            "type": "tool_result_end",
                            "id": event.tool_call_id,
                            "state": state,
                        }
                    elif isinstance(event, ModelCallEndEvent):
                        usage = assistant["usage"]
                        usage["input_tokens"] += int(event.input_tokens or 0)
                        usage["output_tokens"] += int(event.output_tokens or 0)
                        usage["cache_input_tokens"] += int(
                            event.cache_input_tokens or 0,
                        )
                        usage["cache_creation_input_tokens"] += int(
                            event.cache_creation_input_tokens or 0,
                        )
                    elif isinstance(event, ReplyEndEvent):
                        assistant["finished_reason"] = str(
                            getattr(event.finished_reason, "value", event.finished_reason),
                        )
                        payload = {
                            "type": "end",
                            "reply_id": event.reply_id,
                            "finished_reason": assistant["finished_reason"],
                            "error": None,
                            "usage": assistant["usage"],
                        }
                        if event.error is not None:
                            raw_type = str(
                                getattr(event.error.type, "value", event.error.type),
                            )
                            mapped_type, mapped_message = _friendly_error(
                                event.error.message,
                                raw_type,
                            )
                            assistant["error"] = {
                                "type": mapped_type,
                                "message": mapped_message,
                            }
                            payload["error"] = assistant["error"]
                            # The raw exception follows right after this event
                            # in Agent._reply_impl; hold the end event so its
                            # message can be mapped to an actionable hint.
                            pending_end = payload
                        else:
                            end_emitted = True
                            yield payload
                    elif isinstance(event, HintBlockEvent):
                        continue
                    elif isinstance(event, ModelCallStartEvent):
                        continue
                    elif isinstance(event, CustomEvent):
                        yield {
                            "type": "custom",
                            "name": event.name,
                            "value": event.value,
                        }
                    elif isinstance(
                        event,
                        (RequireUserConfirmEvent, RequireExternalExecutionEvent),
                    ):
                        yield {
                            "type": "notice",
                            "message": "工具调用需要人工确认或外部执行，当前界面不支持交互确认。",
                        }
                    elif isinstance(event, Msg):
                        continue
                    elif isinstance(event, DataBlock):
                        continue
                await stream.aclose()
            except asyncio.CancelledError:
                cancelled = True
                try:
                    await stream.aclose()
                except Exception:
                    pass
            except Exception as exc:  # model / network / internal error
                logger.exception("agent reply failed")
                mapped_type, mapped_message = _friendly_error(
                    str(exc),
                    type(exc).__name__,
                )
                if assistant["finished_reason"] is None:
                    assistant["finished_reason"] = "error"
                # Prefer the mapped message over the raw ReplyEndEvent text.
                assistant["error"] = {
                    "type": mapped_type,
                    "message": mapped_message,
                }
                if pending_end is not None:
                    pending_end["error"] = assistant["error"]
                    end_emitted = True
                    yield pending_end
                    pending_end = None
                elif not end_emitted:
                    yield {"type": "error", "message": mapped_message}

            if pending_end is not None:
                end_emitted = True
                yield pending_end

            if cancelled:
                assistant["finished_reason"] = "cancelled"
                yield {"type": "cancelled"}

            # Persist the assistant turn + agent state.
            if items or assistant["route"] or assistant["error"]:
                self.transcript.append(assistant)
            self.state = agent.state

            # Experience trajectory (P0) + long-term memory capture (P1).
            assistant_text = "\n".join(
                str(item.get("text") or "")
                for item in items
                if item.get("kind") == "text"
            ).strip()
            try:
                self._record_trace(
                    trace_id=trace_id,
                    user_text=text,
                    assistant=assistant,
                    assistant_text=assistant_text,
                    started_monotonic=started_monotonic,
                )
            except Exception:  # pragma: no cover - disk/model issues
                logger.exception("failed to record trajectory")
            try:
                capture_turn(
                    self.runtime.memory,
                    session_id=self.id,
                    turn_id=trace_id,
                    user_text=text,
                    feedback=feedback,
                    correction=correction,
                    recalled_ids=list(
                        (assistant.get("memory") or {}).get("recalled") or [],
                    )
                    if isinstance(assistant.get("memory"), dict)
                    else [],
                )
                self.runtime.memory.prune()
            except Exception:  # pragma: no cover - memory failures never break chat
                logger.exception("failed to capture memories")
            try:
                self.save()
            except Exception:  # pragma: no cover - disk issues
                logger.exception("failed to persist session %s", self.id)
            yield {"type": "done"}

    def _record_trace(
        self,
        *,
        trace_id: str,
        user_text: str,
        assistant: dict[str, Any],
        assistant_text: str,
        started_monotonic: float,
    ) -> None:
        """Build and append a structured trajectory for this turn."""
        tool_calls: list[dict[str, Any]] = []
        subagent_calls: list[dict[str, Any]] = []
        for item in assistant.get("items") or []:
            if item.get("kind") != "tool":
                continue
            state = str(item.get("state") or "")
            ok = state in {"success", "ok", "completed"} or state == ""
            tool_calls.append(
                {"name": item.get("name"), "ok": ok, "state": state},
            )
            if item.get("name") == "subagent_run":
                try:
                    arguments = json.loads(item.get("input") or "{}")
                except (json.JSONDecodeError, TypeError):
                    arguments = {}
                subagent_calls.append(
                    {
                        "agent": str(arguments.get("agent") or ""),
                        "task": str(arguments.get("task") or "")[:200],
                        "ok": ok,
                        "output_chars": len(str(item.get("output") or "")),
                    },
                )
        usage = assistant.get("usage") or {}
        errors = []
        if isinstance(assistant.get("error"), dict):
            errors.append(str(assistant["error"].get("message") or ""))
        trace = build_trace(
            trace_id=trace_id,
            session_id=self.id,
            goal=user_text,
            route=assistant.get("route") or {},
            memory=assistant.get("memory") or {},
            subagent_calls=subagent_calls,
            tool_calls=tool_calls,
            outcome={"user_feedback": None, "correction": "", "errors": errors},
            cost={
                "tokens_in": int(usage.get("input_tokens") or 0),
                "tokens_out": int(usage.get("output_tokens") or 0),
                "wall_ms": int((time.monotonic() - started_monotonic) * 1000),
            },
        )
        self.runtime.trajectories.record_trace(trace)
        self.meta["pending_trace"] = {
            "trace_id": trace_id,
            "goal": (user_text or "")[:300],
            "reply": assistant_text[:500],
        }

    @staticmethod
    def _find_item(
        items: list[dict],
        kind: str,
        item_id: str,
    ) -> dict | None:
        for item in reversed(items):
            if item.get("kind") == kind and item.get("id") == item_id:
                return item
        return None

    # ------------------------------------------------------------------
    # Views
    # ------------------------------------------------------------------
    def public_summary(self) -> dict:
        return {
            "id": self.id,
            "title": self.meta.get("title", "新对话"),
            "created_at": self.meta.get("created_at"),
            "updated_at": self.meta.get("updated_at"),
            "message_count": len(self.transcript),
        }

    def public_detail(self) -> dict:
        return {
            **self.public_summary(),
            "transcript": self.transcript,
        }


class SessionManager:
    """Creates, caches and persists chat sessions."""

    def __init__(self, runtime: Runtime) -> None:
        self.runtime = runtime
        self._sessions: dict[str, ChatSession] = {}
        self.runtime.settings.sessions_dir.mkdir(parents=True, exist_ok=True)

    def create_session(self) -> ChatSession:
        session_id = "s_" + uuid.uuid4().hex[:12]
        session = ChatSession(self.runtime, session_id)
        session.save()
        self._sessions[session_id] = session
        return session

    def get_session(self, session_id: str) -> ChatSession | None:
        if session_id in self._sessions:
            return self._sessions[session_id]
        folder = self.runtime.settings.sessions_dir / session_id
        if not (folder / "meta.json").is_file():
            return None
        try:
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
            transcript = []
            if (folder / "transcript.json").is_file():
                transcript = json.loads(
                    (folder / "transcript.json").read_text(encoding="utf-8"),
                )
            state = None
            if (folder / "state.json").is_file():
                raw = json.loads((folder / "state.json").read_text(encoding="utf-8"))
                state = AgentState.model_validate(raw)
        except Exception as exc:
            logger.warning("failed to load session %s: %s", session_id, exc)
            return None
        session = ChatSession(
            self.runtime,
            session_id,
            state=state,
            transcript=transcript,
            meta=meta,
        )
        self._sessions[session_id] = session
        return session

    def list_sessions(self) -> list[dict]:
        root = self.runtime.settings.sessions_dir
        summaries: dict[str, dict] = {}
        for folder in root.iterdir() if root.is_dir() else []:
            if not folder.is_dir():
                continue
            meta_path = folder / "meta.json"
            if not meta_path.is_file():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            sid = meta.get("id", folder.name)
            transcript_path = folder / "transcript.json"
            count = 0
            if transcript_path.is_file():
                try:
                    count = len(
                        json.loads(transcript_path.read_text(encoding="utf-8")),
                    )
                except (OSError, json.JSONDecodeError):
                    count = 0
            summaries[sid] = {
                "id": sid,
                "title": meta.get("title", "新对话"),
                "created_at": meta.get("created_at"),
                "updated_at": meta.get("updated_at"),
                "message_count": count,
            }
        return sorted(
            summaries.values(),
            key=lambda item: str(item.get("updated_at") or ""),
            reverse=True,
        )

    def delete_session(self, session_id: str) -> bool:
        session = self._sessions.pop(session_id, None)
        folder = self.runtime.settings.sessions_dir / session_id
        removed = False
        if folder.is_dir():
            shutil.rmtree(folder, ignore_errors=True)
            removed = True
        return removed or session is not None
