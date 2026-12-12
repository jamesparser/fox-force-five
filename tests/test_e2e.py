"""End to end: a real hub over HTTP, mock runners in threads."""
import socket
import threading
import time

import pytest
import uvicorn

from fff import adapters
from fff.client import Hub
from fff.hub import build_app
from fff.runner import Runner
from fff.store import Settings, Store

ADMIN = "admin-test-token"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture
def hub(tmp_path):
    store = Store(str(tmp_path / "t.db"),
                  Settings(ack_timeout=3, lease_timeout=4, online_window=10, max_attempts=3))
    team = {"claude": ["code", "review"], "grok": ["research"], "gpt": ["writing"],
            "hermes": ["ops"], "ghost": ["research"]}
    for aid, skills in team.items():
        store.upsert_agent(aid, f"tok-{aid}", skills=skills, can_verify=aid != "ghost")
    app = build_app(store, ADMIN, tick_interval=0.2)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}", store
    server.should_exit = True
    t.join(timeout=5)


def start(url, aid, behaviour="ok", delay=0.2):
    r = Runner(Hub(url, f"tok-{aid}"), adapters.Mock(behaviour=behaviour, delay=delay, persona=aid),
               wait=2, heartbeat_every=1)
    threading.Thread(target=r.serve, daemon=True).start()
    return r


def wait_for(fn, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.1)
    raise AssertionError("timed out")


def test_push_verify_done(hub):
    url, store = hub
    runners = [start(url, a) for a in ("claude", "gpt")]
    admin = Hub(url, ADMIN)
    c = admin.create("Write the launch tweet", to="gpt", acceptance="under 280 chars")
    card = wait_for(lambda: (x := admin.card(c["id"]))["state"] == "done" and x)
    types = [e["type"] for e in card["history"]]
    assert card["assignee"] == "gpt"
    assert ["created", "offered", "ack", "result", "review_requested"] == types[:5]
    assert "verified" in types and types[-1] == "done"
    for r in runners:
        r.stop.set()


def test_dead_agent_card_reroutes(hub):
    url, store = hub
    runners = [start(url, "ghost", "ghost"), start(url, "grok"), start(url, "claude")]
    admin = Hub(url, ADMIN)
    time.sleep(0.5)
    c = admin.create("Research the competitors", to="ghost", acceptance="names three")
    card = wait_for(lambda: (x := admin.card(c["id"]))["state"] == "done" and x, timeout=30)
    types = [e["type"] for e in card["history"]]
    assert "lease_expired" in types
    assert card["assignee"] != "ghost" and "ghost" in card["tried"]
    for r in runners:
        r.stop.set()


def test_sloppy_work_rejected_then_redone(hub):
    url, store = hub
    runners = [start(url, "gpt", "sloppy"), start(url, "claude"), start(url, "hermes")]
    admin = Hub(url, ADMIN)
    time.sleep(0.5)
    c = admin.create("Draft the README intro", to="gpt", acceptance="clear, no filler")
    card = wait_for(lambda: (x := admin.card(c["id"]))["state"] == "done" and x, timeout=30)
    types = [e["type"] for e in card["history"]]
    assert "rejected" in types and card["assignee"] != "gpt"
    assert "Attempt 1 by gpt was rejected" in card["feedback"]
    for r in runners:
        r.stop.set()


def test_agent_can_delegate(hub):
    url, store = hub
    runners = [start(url, a) for a in ("claude", "grok", "gpt")]
    claude = Hub(url, "tok-claude")
    parent = claude.create("Plan the demo", to="claude", verify=False)
    wait_for(lambda: admin_state(url, parent["id"]) == "done")
    sub = claude.create("Find three facts", to="grok", parent_id=parent["id"], verify=False)
    fin = claude.create("Combine", to="claude", depends_on=[sub["id"]], verify=False)
    card = wait_for(lambda: (x := claude.card(fin["id"]))["state"] == "done" and x, timeout=30)
    assert card["assignee"] == "claude"
    assert claude.card(sub["id"])["created_by"] == "claude"
    for r in runners:
        r.stop.set()


def admin_state(url, cid):
    return Hub(url, ADMIN).card(cid)["state"]


def test_auth(hub):
    url, _ = hub
    import httpx
    r = httpx.post(url + "/api/cards", json={"title": "x"})
    assert r.status_code == 401
    r = httpx.post(url + "/api/cards", json={"title": "x"}, headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    r = httpx.get(url + "/api/agent/poll", headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 401


def test_planner_hands_off_and_combines(hub):
    url, store = hub
    runners = [start(url, "claude", "planner"), start(url, "grok"), start(url, "gpt"),
               start(url, "hermes")]
    admin = Hub(url, ADMIN)
    time.sleep(0.6)
    c = admin.create("Launch plan for Fox Force Five", to="claude", verify=False)
    wait_for(lambda: admin.card(c["id"])["state"] == "done")
    kids = [x for x in admin.cards() if x["parent_id"] == c["id"]]
    combine = [k for k in kids if k["title"].startswith("Combine:")]
    assert len(kids) >= 3 and len(combine) == 1
    done = wait_for(lambda: (x := admin.card(combine[0]["id"]))["state"] == "done" and x, timeout=40)
    assert done["assignee"] == "claude" and "combined" in done["result"]
    for r in runners:
        r.stop.set()
