"""FastAPI application — the AI Employer orchestrator.

Endpoints:
  GET  /api/health                  readiness probe (Electron sidecar check)
  CRUD /api/agents                  agent personas & tool permissions
  CRUD /api/tasks                   task creation, listing, dispatch
  POST /api/tasks/{id}/dispatch     enqueue a task for execution
  GET  /api/tasks/{id}/stream       SSE stream of agent events
  POST /api/tasks/{id}/approve      human-in-the-loop approval verdicts
  GET  /api/metrics                 queue depth + token bucket snapshots
  GET  /api/usage                   aggregate token usage
  POST /api/chat/login              team-chat session (see routes/chat.py)
  WS   /api/chat/ws                 live team chat + @mentions
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse
from sqlalchemy import select

from backend.agent_runner import EventSink, make_client, run_agent
from backend.db import DB, Agent, Provider, Project, Task, event_to_dict, utcnow
from backend.rate_limiter import Orchestrator, RunRequest
from backend.routes.auth import router as auth_router
from backend.routes.settings import router as settings_router
from backend.routes.providers import router as providers_router, seed_from_env
from backend.routes.projects import router as projects_router, seed_default as seed_default_project
from backend.routes.claude_sync import router as claude_sync_router
from backend.routes.chat import router as chat_router
from backend.tools import ApprovalRequired, build_default_registry

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("aiemployer.api")


def _load_dotenv() -> None:
    """Minimal .env loader (KEY=VALUE lines) so the packaged sidecar picks up
    the project .env without an extra dependency."""
    import os

    env_file = Path(__file__).resolve().parent.parent / ".env"
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


_load_dotenv()

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATA_DIR.mkdir(exist_ok=True)
WORKSPACE = DATA_DIR / "workspace"
WORKSPACE.mkdir(exist_ok=True)

db = DB(DATA_DIR / "aiemployer.db")
registry = build_default_registry()
client = make_client()  # import-time fallback; rebuilt from settings in lifespan


async def _default_provider(session: Any = None) -> Provider | None:
    """The Connections profile flagged as default, if any."""
    async def _query(s: Any) -> Provider | None:
        return (await s.execute(select(Provider).where(Provider.is_default == True))).scalars().first()  # noqa: E712

    if session is not None:
        return await _query(session)
    async with db.session() as s:
        return await _query(s)


async def _default_client() -> Any:
    """The API client for agents with provider_id == 'default': the
    Connections profile flagged is_default, else the import-time env client."""
    prov = await _default_provider()
    if prov and (prov.base_url or prov.api_key):
        return make_client({"base_url": prov.base_url, "api_key": prov.api_key})
    return client


async def _active_workspace() -> Path:
    """The active Project's folder; falls back to the sandbox dir if none
    is set or its folder no longer exists on disk."""
    async with db.session() as s:
        row = (await s.execute(select(Project).where(Project.is_active == True))).scalars().first()  # noqa: E712
    if row and Path(row.path).is_dir():
        return Path(row.path)
    return WORKSPACE


# ---- SSE hub + approval gate ---------------------------------------------------

sse_queues: dict[int, set[asyncio.Queue]] = {}
pending_approvals: dict[str, asyncio.Future] = {}


class SSEHub(EventSink):
    """Fan-out runner events to SSE subscribers and persist them to the DB."""

    def __init__(self, task_id: int, agent_id: int | None) -> None:
        self.task_id = task_id
        self.agent_id = agent_id

    async def emit(self, kind: str, data: dict[str, Any]) -> None:
        await db.log_event(self.task_id, self.agent_id, kind, data)
        for q in sse_queues.get(self.task_id, set()):
            await q.put({"kind": kind, "payload": data})

    async def request_approval(self, detail: dict[str, Any]) -> str:
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        call_id = f"ap_{id(fut):x}"
        pending_approvals[call_id] = fut
        await self.emit("approval_request", {**detail, "call_id": call_id})
        await db.update_task(self.task_id, status="waiting_approval")
        try:
            return await asyncio.wait_for(fut, timeout=300)
        except asyncio.TimeoutError:
            return "deny"
        finally:
            pending_approvals.pop(call_id, None)
            await db.update_task(self.task_id, status="running")


def _norm_name(s: str) -> str:
    """Normalization for @mention matching: lowercase, drop spaces/hyphens/
    underscores so '@Software-Developer' finds 'Software Developer'."""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


async def _effective_model(agent: Agent, session: Any) -> str:
    """Model an agent will actually run on: its own pin, else the assigned
    provider profile's default_model (falling back to the is_default
    Connections profile when the agent uses "default"). Empty = inactive."""
    model = (agent.model or "").strip()
    if not model:
        pid = str(agent.provider_id or "default")
        prov = await session.get(Provider, int(pid)) if pid.isdigit() else None
        if prov is None:
            prov = await _default_provider(session)
        model = ((prov.default_model if prov else "") or "").strip()
    return model


async def _run_handler(req: RunRequest) -> dict[str, int]:
    """Orchestrator callback: execute one task run end-to-end."""
    async with db.session() as s:
        task = await s.get(Task, req.task_id)
        agent = await s.get(Agent, req.agent_id) if req.agent_id else None
        if task is None:
            return {"input_tokens": 0, "output_tokens": 0}
        task.status = "running"
        task.started_at = utcnow()
        # Resolve the agent's provider profile up front (sync lookup in the
        # runner later); "default" = the runtime settings-panel connection.
        provider_settings: dict | None = None
        pid = str(agent.provider_id) if agent and agent.provider_id else "default"
        if pid != "default":
            prov = await s.get(Provider, int(pid)) if pid.isdigit() else None
            if prov and (prov.base_url or prov.api_key):
                provider_settings = {
                    "provider": prov.kind,
                    "base_url": prov.base_url,
                    "api_key": prov.api_key,
                }
        agent_snapshot = {
            "id": agent.id if agent else None,
            "persona": agent.persona if agent else "You are a general-purpose assistant.",
            "permission_level": agent.permission_level if agent else "standard",
            "allowed_tools": agent.allowed_tools if agent else list(registry.tools.keys()),
            "provider_id": pid,
            "model": agent.model if agent else None,
        }
        # Active-gate: an agent is only considered ACTIVE (runnable) when a
        # model is actually assigned — its own pin, else its provider's
        # default_model. Without one the run would silently use the wrong
        # provider's model; fail the task loudly instead.
        if agent is not None:
            effective = await _effective_model(agent, s)
            if not effective:
                task.status = "failed"
                task.finished_at = utcnow()
                task.result = (
                    f"{agent.name} has no assigned model — assign one in "
                    f"Studio (model pin or provider default) to activate it."
                )
                await s.commit()
            agent_snapshot["model"] = effective or None
        task_snapshot = {"id": task.id, "description": task.description, "title": task.title}
        await s.commit()

    if agent_snapshot["model"] is None and agent_snapshot["id"] is not None:
        # Inactive agent (no assigned model): task already marked failed above.
        await _broadcast_task_done(req.task_id, "failed", task_snapshot["title"])
        return {"input_tokens": 0, "output_tokens": 0}

    hub = SSEHub(req.task_id, agent_snapshot["id"])
    await hub.emit("run_started", {"task": task_snapshot["title"]})
    try:
        # Honor the proxy configured in the settings panel; model/client
        # defaults come from the Connections profile flagged is_default.
        from backend.routes.settings import _load_raw

        saved = await _load_raw(db)
        default_prov = await _default_provider()
        settings_model = ((default_prov.default_model if default_prov else "") or "").strip() or None
        run_client = await _default_client()
        workspace = await _active_workspace()

        def _client_factory(resolved_model: str):
            """Per-agent provider routing: rebuild a dedicated client from the
            agent's resolved Provider profile; None keeps the runtime client.
            The saved runtime proxy applies to all outbound connections."""
            if provider_settings is None:
                return None  # "default" or missing profile → runtime client
            return make_client({**provider_settings, "proxy": saved.get("proxy") or {}})

        tools = registry.to_api_schema(agent_snapshot["allowed_tools"])
        usage = await run_agent(
            run_client, registry, agent_snapshot, task_snapshot, hub, workspace,
            settings_model=settings_model,
            client_factory=_client_factory,
        )

        tools = registry.to_api_schema(agent_snapshot["allowed_tools"])
        usage = await run_agent(
            run_client, registry, agent_snapshot, task_snapshot, hub, workspace,
            settings_model=settings_model,
            client_factory=_client_factory if agent_snapshot.get("model") else None,
        )
        await db.record_usage(req.task_id, usage["input_tokens"], usage["output_tokens"])
        result_text = ""
        for ev in await db.list_events(req.task_id):
            if ev.kind == "text_delta":
                result_text += ev.payload.get("text", "")
        await db.update_task(
            req.task_id, status="done", finished_at=utcnow(), result=result_text[-8000:] or None
        )
        await hub.emit("run_finished", {"status": "done"})
        await _broadcast_task_done(req.task_id, "done", result_text)
        return usage
    except Exception as e:  # noqa: BLE001
        log.exception("task %s failed", req.task_id)
        await hub.emit("run_failed", {"error": str(e)})
        await db.update_task(req.task_id, status="failed", finished_at=utcnow())
        await _broadcast_task_done(req.task_id, "failed", str(e))
        return {"input_tokens": 0, "output_tokens": 0}


async def _broadcast_task_done(task_id: int, status: str, text: str) -> None:
    """If this run came from a chat @mention, post the answer back into chat."""
    from backend.routes import chat as chat_mod

    async with db.session() as s:
        task = await s.get(Task, task_id)
        if not task or not task.title.startswith("chat:"):
            return
        agent = await s.get(Agent, task.agent_id) if task.agent_id else None

    if agent is None:
        return
    await chat_mod.manager.broadcast(
        {
            "type": "message",
            "id": f"m_{asyncio.get_running_loop().time():.0f}",
            "sender": {
                "id": f"agent_{agent.id}",
                "username": agent.name,
                "role": "AI Agent",
                "badge": "BOT",
                "color": agent.color,
                "kind": "bot",
                "status": "online",
            },
            "text": text or "(no output)",
            "mentions": [],
            "ts": utcnow().isoformat(timespec="seconds"),
        }
    )


# ---- lifecycle -----------------------------------------------------------------

orchestrator: Orchestrator | None = None

DEFAULT_AGENTS = [
    {
        "name": "Software Developer",
        "persona": (
            "You are a meticulous senior software developer. You write clean, "
            "well-structured code, read existing files before changing them, and "
            "verify your work before reporting done."
        ),
        "permission_level": "standard",
        "allowed_tools": ["read_file", "write_file", "list_dir"],
        "color": "#00FF9D",
    },
    {
        "name": "Researcher",
        "persona": (
            "You are a thorough research analyst. You gather information, compare "
            "sources, and deliver concise, well-structured findings with clear "
            "recommendations."
        ),
        "permission_level": "readonly",
        "allowed_tools": ["read_file", "list_dir", "web_search"],
        "color": "#6366F1",
    },
    {
        "name": "QA Tester",
        "persona": (
            "You are a detail-obsessed QA engineer. You probe for edge cases, "
            "document reproduction steps precisely, and report bugs with severity "
            "assessments."
        ),
        "permission_level": "standard",
        "allowed_tools": ["read_file", "write_file", "list_dir", "terminal"],
        "color": "#F59E0B",
    },
]


async def _seed_default_agents() -> None:
    """One-time seed: populate a starter workforce on an empty roster."""
    from sqlalchemy import func

    async with db.session() as s:
        count = (await s.execute(select(func.count(Agent.id)))).scalar() or 0
        if count > 0:
            return
        for spec in DEFAULT_AGENTS:
            s.add(Agent(**spec))
        await s.commit()
        log.info("seeded %d default agents", len(DEFAULT_AGENTS))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    global orchestrator
    await db.init()
    seed_from_env(db)
    seed_default_project(db, WORKSPACE)
    await _seed_default_agents()
    orchestrator = Orchestrator(run_handler=_run_handler, rpm=50, itpm=200_000, otpm=80_000, workers=4)
    await orchestrator.start()

    # Wire chat hooks so routes/chat.py never imports main (circular import).
    from backend.routes import chat as chat_mod

    def _dispatch(agent_row: dict, text: str, client_id: str) -> None:
        _enqueue_chat_task(agent_row, text, client_id)

    chat_mod.hooks["db"] = db
    chat_mod.hooks["get_agent_by_name"] = _agent_row_by_name
    chat_mod.hooks["dispatch_agent_chat_task"] = _dispatch

    log.info("orchestrator online; workspace=%s", WORKSPACE)
    yield
    await orchestrator.stop()


# ---- chat wiring helpers ---------------------------------------------------------

async def _agent_row_by_name(name: str) -> dict | None:
    """Resolve a chat @mention to an agent. Matching is normalized
    (case/separator-insensitive: '@Software-Developer' finds 'Software
    Developer'). Only ACTIVE agents (assigned model) resolve — inactive
    ones are invisible to chat so @mentioning them can't queue dead runs."""
    async with db.session() as s:
        rows = (await s.execute(select(Agent))).scalars().all()
        target = _norm_name(name)
        a = next((x for x in rows if _norm_name(x.name) == target), None)
        if a is None:
            return None
        if not await _effective_model(a, s):
            return None  # inactive — mention silently ignored
        return {
            "id": a.id,
            "name": a.name,
            "persona": a.persona,
            "allowed_tools": a.allowed_tools,
            "color": a.color,
            "provider_id": a.provider_id or "default",
            "model": a.model,
        }


def _enqueue_chat_task(agent_row: dict, text: str, client_id: str) -> None:
    """Synthesize a Task from a chat @mention and submit it to the queue."""

    async def _go() -> None:
        async with db.session() as s:
            t = Task(
                title=f"chat: {text[:60]}",
                description=(
                    f"{text}\n\n(You were @mentioned in team chat by the Project "
                    f"Director. Reply with your answer — it will be posted to chat.)"
                ),
                agent_id=agent_row["id"],
                status="pending",
                priority=10,
            )
            s.add(t)
            await s.commit()
        if orchestrator is not None:
            await orchestrator.submit(
                RunRequest(
                    task_id=t.id,
                    agent_id=agent_row["id"],
                    est_input_tokens=4_000,
                    est_output_tokens=2_000,
                    meta={"source": "chat", "client_id": client_id},
                )
            )

    asyncio.get_running_loop().create_task(_go())


app = FastAPI(title="AI Employer Orchestrator", lifespan=lifespan)
app.include_router(auth_router)
app.include_router(settings_router)
app.include_router(providers_router)
app.include_router(projects_router)
app.include_router(claude_sync_router)
app.include_router(chat_router)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],  # Vite dev server
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---- schemas --------------------------------------------------------------------

class AgentIn(BaseModel):
    name: str
    persona: str = ""
    permission_level: str = Field(default="standard", pattern="^(readonly|standard|elevated)$")
    allowed_tools: list[str] = Field(default_factory=lambda: ["read_file", "write_file", "list_dir"])
    color: str = "#6366F1"
    provider_id: str = "default"       # "default" = runtime settings provider
    model: str | None = None           # None = provider's configured model


class TaskIn(BaseModel):
    title: str
    description: str = ""
    agent_id: int | None = None
    priority: int = 0
    parent_task_id: int | None = None


# ---- routes ---------------------------------------------------------------------

@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {"status": "ok", "version": "0.1.0"}


@app.get("/api/agents")
async def list_agents() -> list[dict[str, Any]]:
    async with db.session() as s:
        rows = (await s.execute(select(Agent))).scalars().all()
    return [_agent_dict(a) for a in rows]


def _agent_dict(a: Agent) -> dict[str, Any]:
    return {
        "id": a.id,
        "name": a.name,
        "persona": a.persona,
        "permission_level": a.permission_level,
        "allowed_tools": a.allowed_tools,
        "color": a.color,
        "provider_id": a.provider_id or "default",
        "model": a.model,
    }


@app.post("/api/agents", status_code=201)
async def create_agent(body: AgentIn) -> dict[str, Any]:
    async with db.session() as s:
        a = Agent(**body.model_dump())
        s.add(a)
        await s.commit()
        return _agent_dict(a)


@app.put("/api/agents/{agent_id}")
async def update_agent(agent_id: int, body: AgentIn) -> dict[str, Any]:
    async with db.session() as s:
        a = await s.get(Agent, agent_id)
        if not a:
            raise HTTPException(404, "agent not found")
        for k, v in body.model_dump().items():
            setattr(a, k, v)
        await s.commit()
        return _agent_dict(a)


@app.patch("/api/agents/{agent_id}")
async def patch_agent(agent_id: int, body: dict[str, Any]) -> dict[str, Any]:
    """Partial update — used by the studio's inline model selector."""
    allowed = {"persona", "permission_level", "allowed_tools", "color", "provider_id", "model"}
    async with db.session() as s:
        a = await s.get(Agent, agent_id)
        if not a:
            raise HTTPException(404, "agent not found")
        for k, v in body.items():
            if k in allowed:
                setattr(a, k, v)
        await s.commit()
        return _agent_dict(a)


@app.delete("/api/agents/{agent_id}")
async def delete_agent(agent_id: int) -> dict[str, str]:
    async with db.session() as s:
        a = await s.get(Agent, agent_id)
        if a:
            await s.delete(a)
            await s.commit()
    return {"status": "deleted"}


@app.get("/api/tasks")
async def list_tasks() -> list[dict[str, Any]]:
    async with db.session() as s:
        rows = (await s.execute(select(Task).order_by(Task.priority.desc(), Task.id))).scalars().all()
    return [_task_dict(t) for t in rows]


def _task_dict(t: Task) -> dict[str, Any]:
    return {
        "id": t.id,
        "title": t.title,
        "description": t.description,
        "agent_id": t.agent_id,
        "status": t.status,
        "priority": t.priority,
        "parent_task_id": t.parent_task_id,
        "result": t.result,
        "input_tokens": t.input_tokens,
        "output_tokens": t.output_tokens,
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }


@app.post("/api/tasks", status_code=201)
async def create_task(body: TaskIn) -> dict[str, Any]:
    async with db.session() as s:
        t = Task(**body.model_dump())
        s.add(t)
        await s.commit()
        return _task_dict(t)


@app.post("/api/tasks/{task_id}/dispatch")
async def dispatch_task(task_id: int) -> dict[str, Any]:
    async with db.session() as s:
        task = await s.get(Task, task_id)
        if not task:
            raise HTTPException(404, "task not found")
        if task.agent_id is None:
            raise HTTPException(400, "task has no assigned agent")
        agent = await s.get(Agent, task.agent_id)
        if agent is None:
            raise HTTPException(400, "assigned agent no longer exists")
        # Only agents with an assigned model (own pin or provider default)
        # are active and dispatchable.
        if not await _effective_model(agent, s):
            raise HTTPException(
                409,
                f"{agent.name} is inactive — assign a model in Studio to activate it",
            )
    assert orchestrator is not None
    await orchestrator.submit(
        RunRequest(task_id=task_id, agent_id=task.agent_id, est_input_tokens=4_000, est_output_tokens=4_000)
    )
    await db.update_task(task_id, status="pending")
    return {"status": "queued"}


@app.get("/api/tasks/{task_id}/stream")
async def stream_task(task_id: int, since: int = 0) -> EventSourceResponse:
    """Replay history from `since`, then live-tail the SSE hub."""

    async def gen() -> AsyncIterator[dict[str, Any]]:
        # Backfill: everything already logged, so late subscribers get context.
        last_id = since
        for ev in await db.list_events(task_id, since_id=last_id):
            yield {"id": str(ev.id), "event": ev.kind, "data": json.dumps(event_to_dict(ev)["payload"])}
            last_id = ev.id

        q: asyncio.Queue = asyncio.Queue()
        sse_queues.setdefault(task_id, set()).add(q)
        try:
            yield {"event": "stream_attached", "data": json.dumps({"since": last_id})}
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=20)
                except asyncio.TimeoutError:
                    yield {"event": "ping", "data": "{}"}  # keepalive
                    continue
                # Events arriving on the live queue carry no DB id; forward
                # with the id the backfill stopped at so the client stays
                # monotonic (they only matter for reconnect cursors).
                last_id += 1
                yield {
                    "id": str(last_id),
                    "event": item["kind"],
                    "data": json.dumps(item["payload"]),
                }
        finally:
            sse_queues.get(task_id, set()).discard(q)

    return EventSourceResponse(gen())


@app.post("/api/tasks/{task_id}/approve")
async def approve(task_id: int, body: dict[str, Any]) -> dict[str, str]:
    call_id = body.get("call_id")
    fut = pending_approvals.get(str(call_id))
    if not fut or fut.done():
        raise HTTPException(404, "no pending approval")
    fut.set_result("approve" if body.get("verdict") == "approve" else "deny")
    return {"status": "recorded"}


@app.get("/api/metrics")
async def metrics() -> dict[str, Any]:
    assert orchestrator is not None
    return orchestrator.metrics()


@app.get("/api/usage")
async def usage() -> dict[str, Any]:
    from sqlalchemy import func

    async with db.session() as s:
        row = (await s.execute(select(func.sum(Task.input_tokens), func.sum(Task.output_tokens)))).one()
    return {"input_tokens": row[0] or 0, "output_tokens": row[1] or 0}