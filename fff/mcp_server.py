"""MCP server: lets any MCP client (Claude, Hermes, Codex, Cursor ...) hand work
to its teammates and get verified results back.

    {"mcpServers": {"fox-force-five": {
        "command": "fff-mcp",
        "env": {"FFF_HUB": "http://127.0.0.1:8787", "FFF_TOKEN": "<this agent's token>"}}}}
"""
from __future__ import annotations

import os
import time

try:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server

from .client import Hub, HubError

mcp = _Server("fox-force-five")
_hub: Hub | None = None


def hub() -> Hub:
    global _hub
    if _hub is None:
        token = os.environ.get("FFF_TOKEN", "")
        if not token:
            raise RuntimeError("set FFF_TOKEN to this agent's token (or the admin token)")
        _hub = Hub(os.environ.get("FFF_HUB", "http://127.0.0.1:8787"), token)
    return _hub


def brief(c: dict) -> dict:
    keys = ("id", "title", "state", "to_agent", "skill", "assignee", "attempt", "max_attempts",
            "reason", "parent_id", "depends_on")
    return {k: c.get(k) for k in keys}


def _call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except HubError as e:
        return {"error": str(e)}


@mcp.tool()
def fff_team() -> list[dict] | dict:
    """List the agents on the team: id, skills, whether each is online and how busy it is."""
    out = _call(hub().agents)
    if isinstance(out, dict):
        return out
    return [{"id": a["id"], "name": a["name"], "skills": a["skills"], "online": a["online"],
             "busy": a["load"], "stats": a["stats"]} for a in out]


@mcp.tool()
def fff_assign(title: str, detail: str = "", acceptance: str = "", to: str = "", skill: str = "",
               depends_on: list[str] | None = None, parent_id: str = "",
               verify: bool = True) -> dict:
    """Hand a task to a teammate. The hub pushes it to them; they must answer within seconds or it
    goes to the next agent. A different agent checks the result before it counts as done.

    title: short task name. detail: everything they need. acceptance: what done looks like.
    to: a teammate id (see fff_team), or leave empty and give a skill, or neither for anyone.
    depends_on: card ids that must finish first; their results are passed to this card.
    """
    c = _call(hub().create, title, detail=detail, acceptance=acceptance, to=to, skill=skill,
              depends_on=depends_on or [], parent_id=parent_id, verify=verify)
    return c if "error" in c else brief(c)


@mcp.tool()
def fff_status(card_id: str) -> dict:
    """Current state of a card, who has it, its result and review notes, and its full history."""
    c = _call(hub().card, card_id)
    if "error" in c:
        return c
    out = brief(c) | {"result": c["result"], "review_notes": c["review_notes"],
                      "feedback": c["feedback"], "progress": c["progress"]}
    out["history"] = [f"{time.strftime('%H:%M:%S', time.localtime(e['ts']))} {e['type']} "
                      f"{e['actor']} {e['data'] or ''}".strip() for e in c["history"]]
    return out


@mcp.tool()
def fff_wait(card_id: str, timeout_s: int = 300) -> dict:
    """Wait until a card is done, blocked or cancelled (or the timeout passes) and return its result."""
    end = time.time() + max(1, min(timeout_s, 1800))
    while time.time() < end:
        c = _call(hub().card, card_id)
        if "error" in c:
            return c
        if c["state"] in ("done", "blocked", "cancelled"):
            return brief(c) | {"result": c["result"], "review_notes": c["review_notes"]}
        time.sleep(3)
    return {"id": card_id, "state": "still running", "hint": "call fff_wait again or fff_status"}


@mcp.tool()
def fff_list(state: str = "", agent: str = "", limit: int = 30) -> list[dict] | dict:
    """List cards, newest first. state: todo|offered|doing|review|done|blocked|cancelled."""
    out = _call(hub().cards, state=state, agent=agent, limit=limit)
    return out if isinstance(out, dict) else [brief(c) for c in out]


@mcp.tool()
def fff_cancel(card_id: str, reason: str = "") -> dict:
    """Cancel a card you created."""
    c = _call(hub().cancel, card_id, reason)
    return c if "error" in c else brief(c)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
