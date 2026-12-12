"""Fox Force Five hub: the one place that owns the board.

Agents connect *outbound* and long-poll for work, the way a Telegram bot polls
getUpdates. When the hub has an offer for an agent, the waiting poll returns at
once. The agent must ack within `ack_timeout` seconds or the card moves on to
the next agent. Nothing has to reach *into* an agent's machine, so a laptop
behind NAT, a VPS and a container all join the same team.

Run:  fff-hub --config fff.toml          (or: python -m fff.hub)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import tomllib
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .store import Settings, Store

STATIC = Path(__file__).parent / "static"


# ----------------------------------------------------------------- requests
class CardIn(BaseModel):
    title: str
    detail: str = ""
    acceptance: str = ""
    to: str = Field("", description="agent id to push this card to (optional)")
    skill: str = Field("", description="route to any agent with this skill (optional)")
    parent_id: str = ""
    depends_on: list[str] = []
    max_attempts: int | None = None
    verify: bool | None = None


class ResultIn(BaseModel):
    result: str
    artifacts: list[str] = []


class ProgressIn(BaseModel):
    progress: str = ""


class FailIn(BaseModel):
    reason: str = ""


class VerdictIn(BaseModel):
    passed: bool
    notes: str = ""


class AgentIn(BaseModel):
    id: str
    token: str
    name: str = ""
    kind: str = ""
    model: str = ""
    skills: list[str] = []
    can_verify: bool = True
    max_jobs: int = 1


# ------------------------------------------------------------------- app
def load_config(path: str | None) -> dict:
    if not path:
        return {}
    with open(path, "rb") as f:
        return tomllib.load(f)


def build_app(store: Store, admin_token: str = "", public_read: bool = True,
              tick_interval: float = 1.0) -> FastAPI:
    wakers: dict[str, asyncio.Event] = {}
    subscribers: set[asyncio.Queue] = set()
    loop_ref: dict[str, Any] = {}

    def waker(agent_id: str) -> asyncio.Event:
        return wakers.setdefault(agent_id, asyncio.Event())

    def on_event(ev: dict) -> None:
        loop = loop_ref.get("loop")
        if not loop:
            return
        for q in list(subscribers):
            loop.call_soon_threadsafe(_put, q, ev)

    def _put(q: asyncio.Queue, ev: dict) -> None:
        try:
            q.put_nowait(ev)
        except asyncio.QueueFull:
            pass

    store.listeners.append(on_event)
    store.require_polling = True

    def run_tick() -> None:
        loop = loop_ref.get("loop")
        for agent_id in store.tick():
            ev = waker(agent_id)
            if loop is None:
                ev.set()
            else:  # tick may run in a worker thread; asyncio.Event is not thread-safe
                loop.call_soon_threadsafe(ev.set)

    async def ticker() -> None:
        while True:
            try:
                run_tick()
            except Exception as e:  # keep the hub alive whatever one pass does
                print("tick error:", repr(e), flush=True)
            await asyncio.sleep(tick_interval)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        loop_ref["loop"] = asyncio.get_running_loop()
        task = asyncio.create_task(ticker())
        yield
        task.cancel()

    app = FastAPI(title="Fox Force Five", version="0.1.0", lifespan=lifespan)

    # ---------------------------------------------------------------- auth
    def bearer(authorization: str | None) -> str:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(401, "missing bearer token")
        return authorization.split(" ", 1)[1].strip()

    def agent_auth(authorization: str | None = Header(None)) -> dict:
        tok = bearer(authorization)
        a = store.auth_agent(tok)
        if not a:
            raise HTTPException(401, "unknown agent token")
        return a

    def caller(authorization: str | None = Header(None)) -> str:
        """Admin or any agent may create cards; returns the actor id."""
        tok = bearer(authorization)
        if admin_token and tok == admin_token:
            return "admin"
        a = store.auth_agent(tok)
        if not a:
            raise HTTPException(401, "bad token")
        return a["id"]

    def admin(authorization: str | None = Header(None)) -> None:
        if not admin_token or bearer(authorization) != admin_token:
            raise HTTPException(403, "admin token required")

    def reader(authorization: str | None = Header(None)) -> None:
        if public_read:
            return
        caller(authorization)

    def guard(fn, *args, **kw):
        try:
            out = fn(*args, **kw)
        except KeyError:
            raise HTTPException(404, "no such card")
        except PermissionError as e:
            raise HTTPException(409, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))
        run_tick()  # react immediately rather than on the next tick
        return out

    # ------------------------------------------------------------ public
    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/logo.jpg", include_in_schema=False)
    def logo():
        return FileResponse(STATIC / "logo.jpg", headers={"Cache-Control": "max-age=86400"})

    @app.get("/api/health")
    def health():
        return {"ok": True, "agents": len(store.agents()), "version": app.version}

    @app.get("/api/agents", dependencies=[Depends(reader)])
    def list_agents():
        return store.agents()

    @app.get("/api/board", dependencies=[Depends(reader)])
    def board():
        return store.board()

    @app.get("/api/cards", dependencies=[Depends(reader)])
    def list_cards(state: str = "", agent: str = "", limit: int = 200):
        return store.cards(state=state, agent=agent, limit=limit)

    @app.get("/api/cards/{card_id}", dependencies=[Depends(reader)])
    def get_card(card_id: str):
        c = store.get_card(card_id)
        if not c:
            raise HTTPException(404, "no such card")
        c["history"] = store.history(card_id)
        return c

    @app.get("/api/events", dependencies=[Depends(reader)])
    def events(since: int = 0, limit: int = 200):
        return store.events_since(since, limit)

    @app.get("/api/stream", dependencies=[Depends(reader)])
    async def stream(request: Request, since: int = 0):
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        subscribers.add(q)

        async def gen():
            try:
                for ev in store.events_since(since, 500):
                    yield f"id: {ev['seq']}\ndata: {json.dumps(ev)}\n\n"
                while not await request.is_disconnected():
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15)
                        yield f"id: {ev['seq']}\ndata: {json.dumps(ev)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                subscribers.discard(q)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ------------------------------------------------- create / delegate
    @app.post("/api/cards")
    def create_card(body: CardIn, actor: str = Depends(caller)):
        return guard(store.create_card, body.title, actor, detail=body.detail,
                     acceptance=body.acceptance, to_agent=body.to, skill=body.skill,
                     parent_id=body.parent_id, depends_on=body.depends_on,
                     max_attempts=body.max_attempts, verify=body.verify)

    @app.post("/api/cards/{card_id}/cancel")
    def cancel(card_id: str, body: FailIn, actor: str = Depends(caller)):
        c = store.get_card(card_id)
        if c and actor not in ("admin", c["created_by"]):
            raise HTTPException(403, "only the creator or admin can cancel")
        return guard(store.cancel, card_id, actor, body.reason)

    # --------------------------------------------------------- agent loop
    @app.get("/api/agent/me")
    def me(agent: dict = Depends(agent_auth)):
        return agent

    @app.get("/api/agent/poll")
    async def poll(wait: float = Query(25, ge=0, le=60), agent: dict = Depends(agent_auth)):
        """Long-poll. Returns {"offer": card} the moment one exists, else {"offer": null}."""
        aid = agent["id"]
        store.touch(aid)
        ev = waker(aid)
        deadline = asyncio.get_running_loop().time() + wait
        store.polling[aid] = store.polling.get(aid, 0) + 1
        try:
            return await _poll_loop(aid, ev, deadline)
        finally:
            store.polling[aid] = max(0, store.polling.get(aid, 1) - 1)

    async def _poll_loop(aid: str, ev: asyncio.Event, deadline: float):
        while True:
            offer = store.offer_for(aid)
            if offer:
                ev.clear()
                return {"offer": offer, "kind": offer["offer_kind"]}
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                store.touch(aid)
                return {"offer": None}
            ev.clear()
            run_tick()  # an agent just came online: maybe there is work for it now
            if store.offer_for(aid):
                continue
            try:
                await asyncio.wait_for(ev.wait(), timeout=min(remaining, 5))
            except asyncio.TimeoutError:
                store.touch(aid)

    @app.post("/api/agent/cards/{card_id}/ack")
    def ack(card_id: str, agent: dict = Depends(agent_auth)):
        return guard(store.ack, card_id, agent["id"])

    @app.post("/api/agent/cards/{card_id}/heartbeat")
    def heartbeat(card_id: str, body: ProgressIn, agent: dict = Depends(agent_auth)):
        store.touch(agent["id"])
        return guard(store.heartbeat, card_id, agent["id"], body.progress)

    @app.post("/api/agent/cards/{card_id}/result")
    def result(card_id: str, body: ResultIn, agent: dict = Depends(agent_auth)):
        return guard(store.submit_result, card_id, agent["id"], body.result, body.artifacts)

    @app.post("/api/agent/cards/{card_id}/fail")
    def fail(card_id: str, body: FailIn, agent: dict = Depends(agent_auth)):
        return guard(store.fail, card_id, agent["id"], body.reason)

    @app.post("/api/agent/cards/{card_id}/verdict")
    def verdict(card_id: str, body: VerdictIn, agent: dict = Depends(agent_auth)):
        return guard(store.verdict, card_id, agent["id"], body.passed, body.notes)

    # ------------------------------------------------------------- admin
    @app.post("/api/admin/agents", dependencies=[Depends(admin)])
    def add_agent(body: AgentIn):
        return store.upsert_agent(body.id, body.token, body.name, body.kind, body.model,
                                  body.skills, body.can_verify, body.max_jobs)

    @app.post("/api/admin/agents/{agent_id}/pause", dependencies=[Depends(admin)])
    def pause(agent_id: str, paused: bool = True):
        if not store.get_agent(agent_id):
            raise HTTPException(404, "no such agent")
        store.set_paused(agent_id, paused)
        return store.get_agent(agent_id)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        return JSONResponse({"error": type(exc).__name__, "detail": str(exc)[:300]}, status_code=500)

    return app


def store_from_config(cfg: dict, db: str | None = None) -> Store:
    hub = cfg.get("hub", {})
    settings = Settings(**{k: hub[k] for k in Settings.__dataclass_fields__ if k in hub})
    store = Store(db or hub.get("db", "fff.db"), settings)
    for a in cfg.get("agents", []):
        token = os.environ.get(a.get("token_env", ""), "") or a.get("token", "")
        if not token:
            print(f"skipping agent {a['id']}: set {a.get('token_env')} to give it a token", flush=True)
            continue
        store.upsert_agent(a["id"], token, a.get("name", ""), a.get("kind", ""), a.get("model", ""),
                           a.get("skills", []), a.get("can_verify", True), a.get("max_jobs", 1))
    return store


def main() -> None:
    ap = argparse.ArgumentParser(description="Fox Force Five hub")
    ap.add_argument("--config", default=os.environ.get("FFF_CONFIG", "fff.toml"))
    ap.add_argument("--db", default=os.environ.get("FFF_DB"))
    ap.add_argument("--host", default=os.environ.get("FFF_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int, default=int(os.environ.get("FFF_PORT", "8787")))
    a = ap.parse_args()
    cfg = load_config(a.config if os.path.exists(a.config) else None)
    hub = cfg.get("hub", {})
    admin_token = os.environ.get(hub.get("admin_token_env", "FFF_ADMIN_TOKEN"), "")
    if not admin_token:
        print("warning: no admin token set (FFF_ADMIN_TOKEN); only agents can create cards", flush=True)
    store = store_from_config(cfg, a.db)
    app = build_app(store, admin_token, public_read=hub.get("public_read", True))
    import uvicorn
    uvicorn.run(app, host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
