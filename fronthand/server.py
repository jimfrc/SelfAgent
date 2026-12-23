# -*- coding: utf-8 -*-
"""Starlette backend for the knowledge assistant WebUI.

Endpoints
---------
GET    /                              static SPA
GET    /api/health                    runtime status (no secrets)
GET    /api/sessions                  list sessions
POST   /api/sessions                  create session
GET    /api/sessions/{sid}            session detail (transcript + busy)
DELETE /api/sessions/{sid}            delete session
POST   /api/sessions/{sid}/upload     multipart upload -> normalized attachments
POST   /api/sessions/{sid}/chat       send message, returns SSE event stream
POST   /api/sessions/{sid}/cancel     cancel the running reply

Run from the project root with the project virtualenv::

    python -m fronthand.server
    # or: python fronthand/server.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator

# Allow running as a plain script (``python fronthand/server.py``).
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

import uvicorn  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import (  # noqa: E402
    FileResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Mount, Route  # noqa: E402
from starlette.staticfiles import StaticFiles  # noqa: E402

from agent import __version__ as AGENT_VERSION  # noqa: E402
from agent.agent_factory import Runtime  # noqa: E402
from agent.config import Settings  # noqa: E402
from agent.evolution import ReflectionScheduler  # noqa: E402
from agent.evolution.dashboard import build_dashboard  # noqa: E402
from agent.evolution.subagent_proposals import (  # noqa: E402
    submit_subagent_proposal,
)
from agent.evolution.tool_proposals import (  # noqa: E402
    set_published_enabled,
    submit_skill_proposal,
    submit_tool_proposal,
)
from agent.session import ChatSession, SessionManager  # noqa: E402
from agent.skills.knowledge.scripts.workspace.parsers import SUPPORTED_EXTENSIONS  # noqa: E402

STATIC_DIR = Path(__file__).resolve().parent / "static"


class ChatHub:
    """Tracks running chat tasks so they can be cancelled per session."""

    def __init__(self) -> None:
        self.running: dict[str, dict[str, Any]] = {}

    def is_running(self, session_id: str) -> bool:
        entry = self.running.get(session_id)
        return bool(entry and not entry["task"].done())

    async def start(
        self,
        session: ChatSession,
        text: str,
        attachment_ids: list[str],
    ) -> "asyncio.Queue[dict | None]":
        queue: asyncio.Queue[dict | None] = asyncio.Queue()
        entry: dict[str, Any] = {"cancelled": False}

        async def runner() -> None:
            try:
                async for evt in session.run_turn(text, attachment_ids):
                    await queue.put(evt)
            except asyncio.CancelledError:
                await queue.put({"type": "cancelled"})
                await queue.put({"type": "done"})
            except Exception as exc:  # pragma: no cover - defensive
                await queue.put(
                    {"type": "error", "message": f"{type(exc).__name__}: {exc}"},
                )
                await queue.put({"type": "done"})
            finally:
                self.running.pop(session.id, None)
                await queue.put(None)

        entry["task"] = asyncio.create_task(runner())
        self.running[session.id] = entry
        return queue

    def cancel(self, session_id: str) -> bool:
        entry = self.running.get(session_id)
        if not entry or entry["task"].done():
            return False
        entry["task"].cancel()
        return True

    async def wait_idle(self, session_id: str) -> None:
        entry = self.running.get(session_id)
        if entry and not entry["task"].done():
            try:
                await asyncio.wait_for(asyncio.shield(entry["task"]), timeout=10)
            except Exception:
                pass


def _sse(payload: dict) -> bytes:
    data = json.dumps(payload, ensure_ascii=False)
    return f"data: {data}\n\n".encode("utf-8")


def _json_error(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def create_app(
    runtime: Runtime | None = None,
    manager: SessionManager | None = None,
) -> Starlette:
    """Build the Starlette application."""

    @asynccontextmanager
    async def lifespan(app: Starlette):
        rt = runtime or Runtime(Settings.from_env())
        app.state.runtime = rt
        app.state.manager = manager or SessionManager(rt)
        app.state.hub = ChatHub()
        loop_seconds = max(
            5.0,
            float(
                (getattr(rt, "proactive_config", {}) or {}).get(
                    "loop_seconds",
                    30,
                ),
            ),
        )

        async def _proactive_loop() -> None:
            try:
                while True:
                    await asyncio.sleep(loop_seconds)
                    try:
                        rt.proactive.process_due()
                    except Exception:
                        pass
            except asyncio.CancelledError:
                return

        proactive_task = (
            asyncio.create_task(_proactive_loop())
            if getattr(rt, "proactive", None) is not None
            else None
        )
        evo_cfg = dict(getattr(rt, "evolution_config", {}) or {})
        reflection_scheduler = ReflectionScheduler(
            getattr(rt, "reflection", None),
            reflect_at=str(evo_cfg.get("reflect_at", "18:00")),
            enabled=bool(evo_cfg.get("enabled", True)),
            timezone_label=rt.settings.timezone,
        )
        app.state.reflection_scheduler = reflection_scheduler
        reflection_scheduler.start()
        app.state.reflection_task = None
        try:
            yield
        finally:
            reflection_scheduler.stop()
            if proactive_task is not None:
                proactive_task.cancel()
                try:
                    await proactive_task
                except (asyncio.CancelledError, Exception):
                    pass

    async def index(_: Request) -> Response:
        return FileResponse(STATIC_DIR / "index.html")

    async def health(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        summary = rt.settings.public_summary()
        summary["configured"] = rt.configured
        if rt.models is not None:
            summary["models"] = {
                "fast": rt.models.fast.model,
                "standard": rt.models.standard.model,
                "strong": rt.models.strong.model,
                "classifier": rt.models.classifier.model,
                "prefetch": (
                    rt.models.prefetch.model
                    if rt.models.prefetch is not None
                    else None
                ),
            }
            summary["prefetch_enabled"] = bool(
                rt.models.prefetch is not None
                and rt.settings.prefetch_enabled,
            )
        summary.update(
            {
                "status": "ok",
                "version": AGENT_VERSION,
                "model_error": rt.model_error,
                "router_key": "ThinkingRouterMiddleware",
                "subagents": rt.subagents.list_info(),
                "supported_extensions": sorted(SUPPORTED_EXTENSIONS),
                "max_upload_mb": rt.settings.max_upload_mb,
                "dictionary": {
                    "terms": len(rt.dictionary.glossary),
                    "scenarios": [
                        {"id": s["id"], "title": s.get("title", s["id"])}
                        for s in rt.dictionary.scenarios
                    ],
                    "metrics": len(rt.dictionary.metrics),
                },
            },
        )
        return JSONResponse(summary)

    async def list_sessions(request: Request) -> Response:
        mgr: SessionManager = request.app.state.manager
        return JSONResponse({"sessions": mgr.list_sessions()})

    async def create_session(request: Request) -> Response:
        mgr: SessionManager = request.app.state.manager
        session = mgr.create_session()
        return JSONResponse({"session": session.public_detail()}, status_code=201)

    async def get_session_detail(request: Request) -> Response:
        mgr: SessionManager = request.app.state.manager
        hub: ChatHub = request.app.state.hub
        sid = request.path_params["sid"]
        session = mgr.get_session(sid)
        if session is None:
            return _json_error("会话不存在", 404)
        try:
            request.app.state.runtime.proactive.process_due(session_id=sid)
        except Exception:
            pass
        detail = session.public_detail()
        detail["busy"] = hub.is_running(sid)
        return JSONResponse({"session": detail})

    async def delete_session(request: Request) -> Response:
        mgr: SessionManager = request.app.state.manager
        hub: ChatHub = request.app.state.hub
        sid = request.path_params["sid"]
        hub.cancel(sid)
        await hub.wait_idle(sid)
        if not mgr.delete_session(sid):
            return _json_error("会话不存在", 404)
        return JSONResponse({"ok": True})

    async def upload(request: Request) -> Response:
        mgr: SessionManager = request.app.state.manager
        rt: Runtime = request.app.state.runtime
        sid = request.path_params["sid"]
        session = mgr.get_session(sid)
        if session is None:
            return _json_error("会话不存在", 404)
        try:
            form = await request.form()
        except Exception as exc:
            return _json_error(f"上传表单解析失败: {exc}", 400)
        uploads = form.getlist("files")
        if not uploads:
            return _json_error("没有收到文件（字段名应为 files）", 400)
        max_bytes = int(rt.settings.max_upload_mb) * 1024 * 1024
        attachments: list[dict] = []
        errors: list[dict] = []
        for item in uploads:
            filename = getattr(item, "filename", None) or "未命名"
            try:
                data = await item.read()
            except Exception as exc:
                errors.append({"filename": filename, "error": f"读取失败: {exc}"})
                continue
            finally:
                try:
                    await item.close()
                except Exception:
                    pass
            if len(data) > max_bytes:
                errors.append(
                    {
                        "filename": filename,
                        "error": f"文件超过大小限制（{rt.settings.max_upload_mb} MB）",
                    },
                )
                continue
            try:
                info = session.add_attachment(filename, data)
            except ValueError as exc:
                errors.append({"filename": filename, "error": str(exc)})
                continue
            except Exception as exc:  # pragma: no cover - defensive
                errors.append(
                    {"filename": filename, "error": f"解析失败: {type(exc).__name__}: {exc}"},
                )
                continue
            attachments.append(info)
        return JSONResponse({"attachments": attachments, "errors": errors})

    async def chat(request: Request) -> Response:
        mgr: SessionManager = request.app.state.manager
        hub: ChatHub = request.app.state.hub
        sid = request.path_params["sid"]
        session = mgr.get_session(sid)
        if session is None:
            return _json_error("会话不存在", 404)
        try:
            body = await request.json()
        except Exception:
            return _json_error("请求体必须为 JSON：{text, attachments}", 400)
        text = str(body.get("text") or "").strip()
        attachment_ids = [
            str(x) for x in (body.get("attachments") or []) if isinstance(x, str)
        ]
        if not text and not attachment_ids:
            return _json_error("消息内容不能为空", 400)

        async def error_stream(message: str) -> AsyncGenerator[bytes, None]:
            yield _sse({"type": "error", "message": message})
            yield _sse({"type": "done"})

        if hub.is_running(sid):
            return StreamingResponse(
                error_stream("当前会话正在生成回复，请等待完成或先停止生成。"),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        queue = await hub.start(session, text, attachment_ids)

        async def event_stream() -> AsyncGenerator[bytes, None]:
            try:
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    yield _sse(item)
            except asyncio.CancelledError:
                # Client disconnected: let the generation finish in background.
                raise

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def cancel(request: Request) -> Response:
        hub: ChatHub = request.app.state.hub
        sid = request.path_params["sid"]
        cancelled = hub.cancel(sid)
        return JSONResponse({"ok": True, "cancelled": cancelled})

    async def list_subagents(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        return JSONResponse({"subagents": rt.subagents.list_info()})

    async def get_output(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        raw = request.path_params.get("path", "")
        root = (rt.settings.data_dir / "outputs").resolve()
        try:
            target = (root / raw).resolve()
            target.relative_to(root)
        except (ValueError, OSError):
            return _json_error("文件不存在", 404)
        if not target.is_file():
            return _json_error("文件不存在", 404)
        media_type = {
            ".svg": "image/svg+xml",
            ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            ".html": "text/html",
            ".json": "application/json",
            ".txt": "text/plain",
            ".md": "text/markdown; charset=utf-8",
        }.get(target.suffix.lower(), "application/octet-stream")
        return FileResponse(target, media_type=media_type, filename=target.name)

    async def list_memory(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        scope = request.query_params.get("scope") or None
        status = request.query_params.get("status") or "all"
        try:
            limit = int(request.query_params.get("limit") or 100)
        except ValueError:
            limit = 100
        memories = rt.memory.list_memories(
            scope=scope,
            status=status,
            limit=max(1, min(limit, 500)),
        )
        return JSONResponse(
            {"memories": memories, "stats": rt.memory.stats()},
        )

    async def confirm_memory(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        mid = request.path_params["mid"]
        record = rt.memory.confirm(mid)
        if record is None:
            return _json_error("记忆条目不存在或已删除", 404)
        return JSONResponse({"memory": record})

    async def forget_memory(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        mid = request.path_params["mid"]
        if not rt.memory.forget(mid):
            return _json_error("记忆条目不存在", 404)
        return JSONResponse({"ok": True})

    async def list_proactive(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        session_id = request.query_params.get("session_id") or None
        unread_only = request.query_params.get("unread") in ("1", "true", "yes")
        try:
            limit = int(request.query_params.get("limit") or 50)
        except ValueError:
            limit = 50
        try:
            rt.proactive.process_due(session_id=session_id)
        except Exception:
            pass
        messages = rt.task_store.list_proactive(
            session_id=session_id,
            unread_only=unread_only,
            limit=max(1, min(limit, 200)),
        )
        return JSONResponse(
            {
                "messages": messages,
                "mutes": rt.task_store.list_mutes(),
                "remaining_budget": rt.proactive.remaining_budget(),
            },
        )

    async def read_proactive(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        mid = request.path_params["mid"]
        if not rt.task_store.mark_read(int(mid)):
            return _json_error("主动消息不存在", 404)
        return JSONResponse({"ok": True})

    async def read_all_proactive(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        session_id = request.query_params.get("session_id") or None
        if not session_id:
            try:
                body = await request.json()
                session_id = (body or {}).get("session_id") or None
            except Exception:
                session_id = None
        count = rt.task_store.mark_all_read(session_id)
        return JSONResponse({"ok": True, "read": count})

    async def mute_proactive(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        try:
            body = await request.json()
        except Exception:
            body = {}
        kind = str((body or {}).get("kind") or "global").strip().lower()
        key = str((body or {}).get("key") or "").strip()
        try:
            rt.proactive.mute(kind, key)
        except Exception as exc:
            return _json_error(str(exc), 400)
        return JSONResponse({"ok": True, "mutes": rt.task_store.list_mutes()})

    async def ack_proactive(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        mid = request.path_params["mid"]
        try:
            message = rt.task_store.get_proactive(int(mid))
        except ValueError:
            message = None
        if message is None:
            return _json_error("主动消息不存在", 404)
        decision = request.query_params.get("decision") or "confirm"
        try:
            body = await request.json()
            decision = str((body or {}).get("decision") or decision)
        except Exception:
            pass
        rt.task_store.mark_read(int(mid))
        task = None
        if message.get("task_id"):
            if decision == "decline":
                task = rt.proactive.decline_task(message["task_id"])
            else:
                task = rt.proactive.confirm_task(message["task_id"])
        return JSONResponse({"ok": True, "message": message, "task": task})

    async def list_tasks(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        session_id = request.query_params.get("session_id") or None
        status = request.query_params.get("status") or "all"
        tasks = rt.task_store.list_tasks(
            session_id=session_id,
            status=status,
            limit=200,
        )
        return JSONResponse({"tasks": tasks})

    async def submit_tool(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        try:
            body = await request.json()
        except Exception:
            return _json_error("请求体必须是 JSON", 400)
        name = str((body or {}).get("name") or "")
        description = str((body or {}).get("description") or "")
        code = str((body or {}).get("code") or "")
        if not code:
            return _json_error("缺少 code（工具源码）", 400)
        proposal = submit_tool_proposal(
            rt.evolution,
            name=name,
            description=description,
            code=code,
            parameters=(body or {}).get("parameters"),
            tests=(body or {}).get("tests") or [],
            title=str((body or {}).get("title") or ""),
            rationale=str((body or {}).get("rationale") or ""),
        )
        return JSONResponse({"proposal": proposal}, status_code=201)

    async def submit_skill(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        try:
            body = await request.json()
        except Exception:
            return _json_error("请求体必须是 JSON", 400)
        skill_md = str((body or {}).get("skill_md") or "")
        if not skill_md:
            return _json_error("缺少 skill_md", 400)
        proposal = submit_skill_proposal(
            rt.evolution,
            name=str((body or {}).get("name") or ""),
            description=str((body or {}).get("description") or ""),
            skill_md=skill_md,
            files=(body or {}).get("files") or {},
            title=str((body or {}).get("title") or ""),
            rationale=str((body or {}).get("rationale") or ""),
        )
        return JSONResponse({"proposal": proposal}, status_code=201)

    async def toggle_proposal(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        pid = request.path_params["pid"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        enabled = bool((body or {}).get("enabled", True))
        proposal = set_published_enabled(rt.evolution, pid, enabled)
        if proposal is None:
            return _json_error("提案不存在或不是已生效的工具/技能/子 Agent", 404)
        if proposal.get("kind") == "subagent":
            rt.refresh_evolved_subagents()
        return JSONResponse({"proposal": proposal})

    async def submit_subagent(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        try:
            body = await request.json()
        except Exception:
            return _json_error("请求体必须是 JSON", 400)
        data = body or {}
        proposal = submit_subagent_proposal(
            rt.evolution,
            name=str(data.get("name") or ""),
            title=str(data.get("title") or ""),
            description=str(data.get("description") or ""),
            system_prompt=str(data.get("system_prompt") or ""),
            skills=list(data.get("skills") or []),
            capabilities=list(data.get("capabilities") or []),
            model_tier=str(data.get("model_tier") or "standard"),
            max_iters=int(data.get("max_iters") or 8),
            max_runtime_seconds=float(data.get("max_runtime_seconds") or 90),
            max_calls_per_session=int(data.get("max_calls_per_session") or 5),
            rationale=str(data.get("rationale") or ""),
        )
        return JSONResponse({"proposal": proposal}, status_code=201)

    async def evolution_dashboard(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        return JSONResponse(
            build_dashboard(rt.evolution, rt.trajectories),
        )

    async def list_proposals(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        status = request.query_params.get("status") or "all"
        return JSONResponse(
            {
                "proposals": rt.evolution.list_proposals(status=status),
                "active": rt.evolution.active_entries(),
                "audit": rt.evolution.read_audit(limit=30),
            },
        )

    async def approve_proposal(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        pid = request.path_params["pid"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        canary = int((body or {}).get("canary_percent", 100))
        try:
            proposal = rt.evolution.approve(pid, canary_percent=canary)
        except ValueError as exc:
            return _json_error(str(exc), 400)
        if proposal.get("kind") == "subagent":
            rt.refresh_evolved_subagents()
        return JSONResponse({"proposal": proposal})

    async def reject_proposal(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        pid = request.path_params["pid"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            proposal = rt.evolution.reject(
                pid,
                reason=str((body or {}).get("reason") or ""),
            )
        except ValueError as exc:
            return _json_error(str(exc), 400)
        return JSONResponse({"proposal": proposal})

    async def rollback_proposal(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        pid = request.path_params["pid"]
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            proposal = rt.evolution.rollback(
                pid,
                reason=str((body or {}).get("reason") or ""),
            )
        except ValueError as exc:
            return _json_error(str(exc), 400)
        if proposal.get("kind") == "subagent":
            rt.refresh_evolved_subagents()
        return JSONResponse({"proposal": proposal})

    async def run_reflection(request: Request) -> Response:
        rt: Runtime = request.app.state.runtime
        force = request.query_params.get("force") in ("1", "true", "yes")
        sync = request.query_params.get("sync") in ("1", "true", "yes")
        reflection = getattr(rt, "reflection", None)
        if reflection is None:
            return _json_error("反思服务不可用", 400)
        if sync:
            try:
                result = await reflection.run_once(force=force)
            except Exception as exc:
                return _json_error(f"反思任务失败: {exc}", 500)
            return JSONResponse({"result": result})
        running = getattr(request.app.state, "reflection_task", None)
        if running is not None and not running.done():
            return JSONResponse({"started": False, "reason": "already_running"})
        request.app.state.reflection_task = asyncio.create_task(
            reflection.run_once(force=force),
        )
        return JSONResponse({"started": True})

    routes = [
        Route("/", index, methods=["GET"]),
        Route("/api/health", health, methods=["GET"]),
        Route("/api/sessions", list_sessions, methods=["GET"]),
        Route("/api/sessions", create_session, methods=["POST"]),
        Route("/api/sessions/{sid}", get_session_detail, methods=["GET"]),
        Route("/api/sessions/{sid}", delete_session, methods=["DELETE"]),
        Route("/api/sessions/{sid}/upload", upload, methods=["POST"]),
        Route("/api/sessions/{sid}/chat", chat, methods=["POST"]),
        Route("/api/sessions/{sid}/cancel", cancel, methods=["POST"]),
        Route("/api/subagents", list_subagents, methods=["GET"]),
        Route("/api/memory", list_memory, methods=["GET"]),
        Route("/api/memory/{mid}", forget_memory, methods=["DELETE"]),
        Route("/api/memory/{mid}/confirm", confirm_memory, methods=["POST"]),
        Route("/api/proactive", list_proactive, methods=["GET"]),
        Route("/api/proactive/read-all", read_all_proactive, methods=["POST"]),
        Route("/api/proactive/mute", mute_proactive, methods=["POST"]),
        Route("/api/proactive/{mid}/read", read_proactive, methods=["POST"]),
        Route("/api/proactive/{mid}/ack", ack_proactive, methods=["POST"]),
        Route("/api/tasks", list_tasks, methods=["GET"]),
        Route("/api/evolution/proposals", list_proposals, methods=["GET"]),
        Route("/api/evolution/run", run_reflection, methods=["POST"]),
        Route("/api/evolution/proposals/tool", submit_tool, methods=["POST"]),
        Route("/api/evolution/proposals/skill", submit_skill, methods=["POST"]),
        Route("/api/evolution/proposals/subagent", submit_subagent, methods=["POST"]),
        Route("/api/evolution/dashboard", evolution_dashboard, methods=["GET"]),
        Route("/api/evolution/proposals/{pid}/toggle", toggle_proposal, methods=["POST"]),
        Route("/api/evolution/proposals/{pid}/approve", approve_proposal, methods=["POST"]),
        Route("/api/evolution/proposals/{pid}/reject", reject_proposal, methods=["POST"]),
        Route("/api/evolution/proposals/{pid}/rollback", rollback_proposal, methods=["POST"]),
        Route("/api/outputs/{path:path}", get_output, methods=["GET"]),
        Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
    ]

    return Starlette(
        debug=False,
        routes=routes,
        lifespan=lifespan,
    )


app = create_app()


def main() -> None:
    settings = Settings.from_env()
    print("=" * 64)
    print("知识助手 WebUI")
    print(f"地址: http://{settings.webui_host}:{settings.webui_port}")
    if not settings.configured:
        print(
            "⚠ 未检测到 API Key：请在项目根目录 .env 中配置 "
            "DEEPSEEK_API_KEY=... 后重启（界面仍可打开，但对话会提示未配置）。",
        )
    print("=" * 64)
    uvicorn.run(
        app,
        host=settings.webui_host,
        port=settings.webui_port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
