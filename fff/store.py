"""SQLite-backed state for the Fox Force Five hub.

One writer (the hub process) owns every state change. Agents never move cards
themselves; they answer offers (ack), report progress (heartbeat) and hand in
results or verdicts. The hub decides what happens next.

Card lifecycle
--------------
    todo --offer--> offered --ack--> doing --result--> review --pass--> done
      ^                |               |                  |
      |   no ack in    |   lease       |   reviewer       |  fail: notes added,
      +---- time ------+-- expired ----+---- rejects -----+  next agent tries

    attempts >= max_attempts, or nobody left to try -> blocked
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Any

OPEN_STATES = ("todo", "offered", "doing", "review")
FINAL_STATES = ("done", "blocked", "cancelled")

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    skills TEXT NOT NULL DEFAULT '[]',
    can_verify INTEGER NOT NULL DEFAULT 1,
    max_jobs INTEGER NOT NULL DEFAULT 1,
    token_hash TEXT NOT NULL,
    last_seen REAL NOT NULL DEFAULT 0,
    paused INTEGER NOT NULL DEFAULT 0,
    stats TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS cards (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    acceptance TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    to_agent TEXT NOT NULL DEFAULT '',
    skill TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'todo',
    assignee TEXT NOT NULL DEFAULT '',
    offer_kind TEXT NOT NULL DEFAULT '',
    offered_to TEXT NOT NULL DEFAULT '',
    offer_deadline REAL NOT NULL DEFAULT 0,
    lease_until REAL NOT NULL DEFAULT 0,
    started REAL NOT NULL DEFAULT 0,
    reviewer TEXT NOT NULL DEFAULT '',
    attempt INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    tried TEXT NOT NULL DEFAULT '[]',
    review_tried TEXT NOT NULL DEFAULT '[]',
    result TEXT NOT NULL DEFAULT '',
    artifacts TEXT NOT NULL DEFAULT '[]',
    review_notes TEXT NOT NULL DEFAULT '',
    feedback TEXT NOT NULL DEFAULT '',
    progress TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    parent_id TEXT NOT NULL DEFAULT '',
    depends_on TEXT NOT NULL DEFAULT '[]',
    verify INTEGER NOT NULL DEFAULT 1,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    finished REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS cards_state ON cards(state);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    card_id TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL,
    data TEXT NOT NULL DEFAULT '{}'
);
"""

JSON_FIELDS = ("skills", "stats", "tried", "review_tried", "artifacts", "depends_on")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_id() -> str:
    return secrets.token_hex(4)


@dataclass
class Settings:
    ack_timeout: float = 20.0      # seconds an agent has to answer an offer
    lease_timeout: float = 120.0   # seconds of silence before a running card is taken back
    hard_timeout: float = 1800.0   # longest any one attempt may run, heartbeats or not
    online_window: float = 40.0    # an agent counts as online if it polled this recently
    max_attempts: int = 3
    verify: bool = True            # results go through a second agent before done
    min_result_chars: int = 20


@dataclass
class Store:
    path: str = ":memory:"
    settings: Settings = field(default_factory=Settings)
    clock: Any = time.time

    def __post_init__(self) -> None:
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL") if self.path != ":memory:" else None
        self.db.executescript(SCHEMA)
        self.listeners: list = []  # callables(event_dict)
        # Agents with a long-poll open right now. When require_polling is on (the hub
        # turns it on), only these get new offers, so a crashed agent stops getting work
        # the moment its connection is gone instead of after the online window.
        self.polling: dict[str, int] = {}
        self.require_polling = False

    # ------------------------------------------------------------------ util
    def _row(self, row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        d = dict(row)
        for k in JSON_FIELDS:
            if k in d and isinstance(d[k], str):
                d[k] = json.loads(d[k] or "null")
        d.pop("token_hash", None)
        return d

    def event(self, type_: str, card_id: str = "", actor: str = "", **data: Any) -> dict:
        ts = self.clock()
        cur = self.db.execute(
            "INSERT INTO events(ts, card_id, actor, type, data) VALUES (?,?,?,?,?)",
            (ts, card_id, actor, type_, json.dumps(data)),
        )
        ev = {"seq": cur.lastrowid, "ts": ts, "card_id": card_id, "actor": actor,
              "type": type_, "data": data}
        for fn in list(self.listeners):
            try:
                fn(ev)
            except Exception:
                pass
        return ev

    def _set(self, card_id: str, **cols: Any) -> None:
        cols["updated"] = self.clock()
        for k in JSON_FIELDS:
            if k in cols and not isinstance(cols[k], str):
                cols[k] = json.dumps(cols[k])
        keys = ", ".join(f"{k}=?" for k in cols)
        self.db.execute(f"UPDATE cards SET {keys} WHERE id=?", (*cols.values(), card_id))

    # ---------------------------------------------------------------- agents
    def upsert_agent(self, id: str, token: str, name: str = "", kind: str = "", model: str = "",
                     skills: list[str] | None = None, can_verify: bool = True,
                     max_jobs: int = 1) -> dict:
        with self.lock:
            self.db.execute(
                """INSERT INTO agents(id, name, kind, model, skills, can_verify, max_jobs, token_hash)
                   VALUES (?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET name=excluded.name, kind=excluded.kind,
                     model=excluded.model, skills=excluded.skills, can_verify=excluded.can_verify,
                     max_jobs=excluded.max_jobs, token_hash=excluded.token_hash""",
                (id, name or id, kind, model, json.dumps(skills or []), int(can_verify),
                 max(1, int(max_jobs)), hash_token(token)),
            )
            return self.get_agent(id)

    def auth_agent(self, token: str) -> dict | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM agents WHERE token_hash=?",
                                  (hash_token(token),)).fetchone()
            return self._row(row)

    def get_agent(self, agent_id: str) -> dict | None:
        with self.lock:
            return self._row(self.db.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone())

    def agents(self) -> list[dict]:
        now = self.clock()
        with self.lock:
            out = []
            for r in self.db.execute("SELECT * FROM agents ORDER BY id"):
                a = self._row(r)
                a["online"] = (now - a["last_seen"]) <= self.settings.online_window and not a["paused"]
                a["listening"] = self.polling.get(a["id"], 0) > 0
                a["load"] = self._load(a["id"])
                out.append(a)
            return out

    def touch(self, agent_id: str) -> None:
        with self.lock:
            a = self.get_agent(agent_id)
            was_online = a and (self.clock() - a["last_seen"]) <= self.settings.online_window
            self.db.execute("UPDATE agents SET last_seen=? WHERE id=?", (self.clock(), agent_id))
            if a and not was_online:
                self.event("agent_online", actor=agent_id)

    def set_paused(self, agent_id: str, paused: bool) -> None:
        with self.lock:
            self.db.execute("UPDATE agents SET paused=? WHERE id=?", (int(paused), agent_id))
            self.event("agent_paused" if paused else "agent_resumed", actor=agent_id)

    def _bump(self, agent_id: str, key: str) -> None:
        a = self.get_agent(agent_id)
        if not a:
            return
        stats = a["stats"] or {}
        stats[key] = stats.get(key, 0) + 1
        self.db.execute("UPDATE agents SET stats=? WHERE id=?", (json.dumps(stats), agent_id))

    def _load(self, agent_id: str) -> int:
        q = """SELECT COUNT(*) FROM cards WHERE
               (state='doing' AND assignee=?) OR (state='offered' AND offered_to=?)
               OR (state='review' AND (reviewer=? OR offered_to=?))"""
        return self.db.execute(q, (agent_id,) * 4).fetchone()[0]

    def _online(self, a: dict) -> bool:
        return (self.clock() - a["last_seen"]) <= self.settings.online_window and not a["paused"]

    # ----------------------------------------------------------------- cards
    def create_card(self, title: str, created_by: str, detail: str = "", acceptance: str = "",
                    to_agent: str = "", skill: str = "", parent_id: str = "",
                    depends_on: list[str] | None = None, max_attempts: int | None = None,
                    verify: bool | None = None) -> dict:
        if not title.strip():
            raise ValueError("title required")
        with self.lock:
            if to_agent and not self.get_agent(to_agent):
                raise ValueError(f"unknown agent {to_agent!r}")
            for dep in depends_on or []:
                if not self.get_card(dep):
                    raise ValueError(f"unknown dependency {dep!r}")
            cid = new_id()
            now = self.clock()
            self.db.execute(
                """INSERT INTO cards(id, title, detail, acceptance, created_by, to_agent, skill,
                   parent_id, depends_on, max_attempts, verify, created, updated)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (cid, title.strip(), detail, acceptance, created_by, to_agent, skill, parent_id,
                 json.dumps(depends_on or []),
                 int(max_attempts or self.settings.max_attempts),
                 int(self.settings.verify if verify is None else verify), now, now),
            )
            self.event("created", cid, created_by, title=title.strip(), to=to_agent or skill or "any",
                       parent=parent_id)
            return self.get_card(cid)

    def get_card(self, card_id: str) -> dict | None:
        with self.lock:
            return self._row(self.db.execute("SELECT * FROM cards WHERE id=?", (card_id,)).fetchone())

    def cards(self, state: str = "", agent: str = "", limit: int = 200) -> list[dict]:
        q, args = "SELECT * FROM cards WHERE 1=1", []
        if state:
            q += " AND state=?"
            args.append(state)
        if agent:
            q += " AND (assignee=? OR offered_to=? OR reviewer=? OR created_by=? OR to_agent=?)"
            args += [agent] * 5
        q += " ORDER BY created DESC LIMIT ?"
        args.append(limit)
        with self.lock:
            return [self._row(r) for r in self.db.execute(q, args)]

    def history(self, card_id: str) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM events WHERE card_id=? ORDER BY seq", (card_id,))
            return [{**dict(r), "data": json.loads(r["data"])} for r in rows]

    def events_since(self, seq: int = 0, limit: int = 200) -> list[dict]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT ?",
                                   (seq, limit))
            return [{**dict(r), "data": json.loads(r["data"])} for r in rows]

    def cancel(self, card_id: str, actor: str, reason: str = "") -> dict:
        with self.lock:
            c = self._need(card_id)
            if c["state"] in FINAL_STATES:
                raise ValueError(f"card is already {c['state']}")
            self._set(card_id, state="cancelled", reason=reason, offered_to="", offer_kind="",
                      finished=self.clock())
            self.event("cancelled", card_id, actor, reason=reason)
            return self.get_card(card_id)

    def _need(self, card_id: str) -> dict:
        c = self.get_card(card_id)
        if not c:
            raise KeyError(card_id)
        return c

    # ------------------------------------------------------- agent answers
    def offer_for(self, agent_id: str) -> dict | None:
        """The open offer waiting for this agent, if any (idempotent on re-poll)."""
        with self.lock:
            row = self.db.execute(
                "SELECT * FROM cards WHERE offered_to=? AND state IN ('offered','review') "
                "AND offer_kind!='' ORDER BY updated LIMIT 1", (agent_id,)).fetchone()
            return self._row(row)

    def ack(self, card_id: str, agent_id: str) -> dict:
        with self.lock:
            c = self._need(card_id)
            if c["offered_to"] != agent_id or not c["offer_kind"]:
                raise PermissionError("no open offer for this agent on this card")
            lease = self.clock() + self.settings.lease_timeout
            if c["offer_kind"] == "work":
                self._set(card_id, state="doing", assignee=agent_id, offered_to="", offer_kind="",
                          offer_deadline=0, lease_until=lease, progress="", started=self.clock())
                self.event("ack", card_id, agent_id, kind="work", attempt=c["attempt"] + 1)
            else:
                self._set(card_id, reviewer=agent_id, offered_to="", offer_kind="",
                          offer_deadline=0, lease_until=lease)
                self.event("ack", card_id, agent_id, kind="review")
            return self.get_card(card_id)

    def heartbeat(self, card_id: str, agent_id: str, progress: str = "") -> dict:
        with self.lock:
            c = self._need(card_id)
            mine = (c["state"] == "doing" and c["assignee"] == agent_id) or \
                   (c["state"] == "review" and c["reviewer"] == agent_id)
            if not mine:
                raise PermissionError("card is not leased to this agent")
            cols = {"lease_until": self.clock() + self.settings.lease_timeout}
            if progress:
                cols["progress"] = progress[:500]
            self._set(card_id, **cols)
            if progress and progress != c["progress"]:
                self.event("progress", card_id, agent_id, note=progress[:300])
            return self.get_card(card_id)

    def submit_result(self, card_id: str, agent_id: str, result: str,
                      artifacts: list[str] | None = None) -> dict:
        with self.lock:
            c = self._need(card_id)
            if c["state"] != "doing" or c["assignee"] != agent_id:
                raise PermissionError("card is not leased to this agent")
            text = (result or "").strip()
            if text.upper().startswith("IMPOSSIBLE"):
                return self._failed(c, agent_id, "agent said: " + text[:300])
            if len(text) < self.settings.min_result_chars:
                return self._failed(c, agent_id, f"result too short ({len(text)} chars)")
            self._bump(agent_id, "results")
            self._set(card_id, result=text[:20000], artifacts=artifacts or [], lease_until=0,
                      progress="")
            self.event("result", card_id, agent_id, chars=len(text), artifacts=artifacts or [])
            if c["verify"] and any(a["can_verify"] for a in self.agents() if a["id"] != agent_id):
                self._set(card_id, state="review", reviewer="", review_tried=[])
                self.event("review_requested", card_id, "hub")
            else:
                self._done(card_id, agent_id, verified=False)
            return self.get_card(card_id)

    def fail(self, card_id: str, agent_id: str, reason: str) -> dict:
        with self.lock:
            c = self._need(card_id)
            if c["state"] != "doing" or c["assignee"] != agent_id:
                raise PermissionError("card is not leased to this agent")
            return self._failed(c, agent_id, reason or "agent reported failure")

    def verdict(self, card_id: str, agent_id: str, passed: bool, notes: str = "") -> dict:
        with self.lock:
            c = self._need(card_id)
            if c["state"] != "review" or c["reviewer"] != agent_id:
                raise PermissionError("card is not under review by this agent")
            self._bump(agent_id, "reviews")
            self._set(card_id, review_notes=notes[:4000], lease_until=0)
            if passed:
                self.event("verified", card_id, agent_id, notes=notes[:300])
                self._done(card_id, c["assignee"], verified=True)
            else:
                self.event("rejected", card_id, agent_id, notes=notes[:300])
                fb = (c["feedback"] + "\n\n" if c["feedback"] else "") + \
                    f"Attempt {c['attempt'] + 1} by {c['assignee']} was rejected by {agent_id}: {notes}"
                self._set(card_id, feedback=fb[-6000:], reviewer="")
                self._failed(self.get_card(card_id), c["assignee"], "rejected in review: " + notes[:200],
                             event=False)
            return self.get_card(card_id)

    def _done(self, card_id: str, worker: str, verified: bool) -> None:
        self._set(card_id, state="done", finished=self.clock(), offered_to="", offer_kind="",
                  lease_until=0)
        self._bump(worker, "done")
        self.event("done", card_id, worker, verified=verified)

    def _failed(self, c: dict, agent_id: str, reason: str, event: bool = True) -> dict:
        tried = list(dict.fromkeys([*c["tried"], agent_id]))
        attempt = c["attempt"] + 1
        self._bump(agent_id, "failed")
        if event:
            self.event("failed", c["id"], agent_id, reason=reason[:300], attempt=attempt)
        if attempt >= c["max_attempts"]:
            self._block(c["id"], f"gave up after {attempt} attempts; last: {reason}")
        else:
            self._set(c["id"], state="todo", assignee="", reviewer="", attempt=attempt, tried=tried,
                      reason=reason[:500], lease_until=0, offered_to="", offer_kind="")
        return self.get_card(c["id"])

    def _block(self, card_id: str, reason: str) -> None:
        self._set(card_id, state="blocked", reason=reason[:500], offered_to="", offer_kind="",
                  lease_until=0, finished=self.clock())
        self.event("blocked", card_id, "hub", reason=reason[:300])

    # ------------------------------------------------------------ scheduler
    def _pick(self, c: dict, kind: str) -> tuple[dict | None, bool]:
        """Choose who gets this offer. Returns (agent, anyone_left_at_all)."""
        agents = self.agents()
        if kind == "review":
            pool = [a for a in agents if a["can_verify"] and a["id"] != c["assignee"]]
            excluded = set(c["review_tried"])
        else:
            target = next((a for a in agents if a["id"] == c["to_agent"]), None)
            target_ok = target and target["online"] and (target["listening"] or not self.require_polling)
            waited = self.clock() - c["created"] > self.settings.ack_timeout
            if c["to_agent"] and c["to_agent"] not in c["tried"] and (target_ok or not waited):
                # the named agent gets first refusal; if it is gone for longer than an
                # ack window, the card falls through to anyone with the skill
                pool = [target] if target else []
            elif c["skill"]:
                pool = [a for a in agents if c["skill"] in (a["skills"] or [])] or agents
            else:
                pool = agents
            excluded = set(c["tried"])
        fresh = [a for a in pool if a["id"] not in excluded]
        if not fresh and pool and kind == "work":
            # everyone suitable has had a go; let them try again with the feedback
            fresh = pool
        ready = [a for a in fresh if a["online"] and a["load"] < a["max_jobs"]
                 and (a["listening"] or not self.require_polling)]
        if not ready:
            return None, bool(fresh)
        ready.sort(key=lambda a: (a["load"], (a["stats"] or {}).get("offers", 0)))
        return ready[0], True

    def tick(self) -> set[str]:
        """Expire silent offers and leases, then hand out work. Returns agents to wake."""
        wake: set[str] = set()
        now = self.clock()
        with self.lock:
            # 1. offers nobody answered
            for c in self.cards(state="offered") + self.cards(state="review"):
                if c["offer_kind"] and c["offer_deadline"] and now > c["offer_deadline"]:
                    who = c["offered_to"]
                    self._bump(who, "missed")
                    self.event("no_answer", c["id"], who, kind=c["offer_kind"],
                               waited=round(now - c["offer_deadline"] + self.settings.ack_timeout))
                    if c["offer_kind"] == "work":
                        self._set(c["id"], state="todo", offered_to="", offer_kind="",
                                  offer_deadline=0, tried=list(dict.fromkeys([*c["tried"], who])))
                    else:
                        self._set(c["id"], offered_to="", offer_kind="", offer_deadline=0,
                                  review_tried=list(dict.fromkeys([*c["review_tried"], who])))
            # 2. leases that went silent
            for c in self.cards(state="doing"):
                if c["lease_until"] and now > c["lease_until"]:
                    self.event("lease_expired", c["id"], c["assignee"])
                    self._failed(c, c["assignee"], "went silent (lease expired)", event=False)
                elif c["started"] and now - c["started"] > self.settings.hard_timeout:
                    self.event("hard_timeout", c["id"], c["assignee"])
                    self._failed(c, c["assignee"], "ran past the hard timeout", event=False)
            for c in self.cards(state="review"):
                if c["reviewer"] and c["lease_until"] and now > c["lease_until"]:
                    self.event("lease_expired", c["id"], c["reviewer"], kind="review")
                    self._set(c["id"], reviewer="", lease_until=0,
                              review_tried=list(dict.fromkeys([*c["review_tried"], c["reviewer"]])))
            # 3. hand out work, oldest first
            for c in sorted(self.cards(state="todo", limit=1000), key=lambda c: c["created"]):
                deps = [self.get_card(d) for d in c["depends_on"]]
                if any(d and d["state"] in ("blocked", "cancelled") for d in deps):
                    self._block(c["id"], "a card it depends on did not finish")
                    continue
                if not all(d and d["state"] == "done" for d in deps):
                    continue
                agent, anyone = self._pick(c, "work")
                if agent:
                    self._offer(c, agent["id"], "work")
                    wake.add(agent["id"])
                elif not anyone:
                    self._block(c["id"], "no agent can take this card")
            # 4. reviews that need a reviewer
            for c in self.cards(state="review"):
                if c["reviewer"] or c["offer_kind"]:
                    continue
                agent, anyone = self._pick(c, "review")
                if agent:
                    self._offer(c, agent["id"], "review")
                    wake.add(agent["id"])
                elif not anyone:
                    # nobody left to verify: accept on the hub's basic checks, say so
                    self.event("review_skipped", c["id"], "hub", reason="no reviewer available")
                    self._done(c["id"], c["assignee"], verified=False)
        return wake

    def _offer(self, c: dict, agent_id: str, kind: str) -> None:
        deadline = self.clock() + self.settings.ack_timeout
        cols = {"offered_to": agent_id, "offer_kind": kind, "offer_deadline": deadline}
        if kind == "work":
            cols["state"] = "offered"
        self._set(c["id"], **cols)
        self._bump(agent_id, "offers")
        self.event("offered", c["id"], agent_id, kind=kind, ack_within=self.settings.ack_timeout)

    def board(self) -> dict:
        cols: dict[str, list] = {s: [] for s in (*OPEN_STATES, *FINAL_STATES)}
        for c in self.cards(limit=500):
            cols.setdefault(c["state"], []).append(c)
        return cols
