#!/usr/bin/env python3
"""Local demo: a hub, five teammates, and the failure cases that matter.

    python scripts/demo.py            # mock teammates, no API keys needed
    python scripts/demo.py --port 8787 --keep   # leave it running afterwards

What it shows, in order:
  1. a task pushed to a named agent, answered, checked by a second agent, done
  2. an agent that dies mid-task: its lease runs out and the card goes to someone else
  3. sloppy work: the checker rejects it and a different agent redoes it with the feedback
  4. a planner that splits a job across teammates, then combines their results

Every teammate here is a mock (scripted, labelled "mock"). Swap in real models
with scripts/team.sh once your keys are set.
"""
from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import tempfile
import time

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADMIN = "demo-admin"
TEAM = [  # id, display name, skills, mock behaviour
    ("planner", "Planner (mock)", ["planning", "review"], "planner"),
    ("researcher", "Researcher (mock)", ["research", "review"], "ok"),
    ("writer", "Writer (mock)", ["writing", "review"], "ok"),
    ("flaky", "Flaky (mock)", ["research"], "ok"),
    ("sloppy", "Sloppy (mock)", ["writing"], "sloppy"),
]


def write_config(path: str, port: int, db: str) -> None:
    lines = ["[hub]", f'db = "{db}"', "ack_timeout = 8", "lease_timeout = 10", "max_attempts = 3", ""]
    for aid, name, skills, _ in TEAM:
        lines += ["[[agents]]", f'id = "{aid}"', f'name = "{name}"', f"skills = {skills!r}".replace("'", '"'),
                  f'token = "tok-{aid}"', f"can_verify = {'true' if 'review' in skills else 'false'}", ""]
    open(path, "w").write("\n".join(lines))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--keep", action="store_true", help="keep hub and team running at the end")
    ap.add_argument("--pace", type=float, default=1.0, help="mock work time in seconds")
    a = ap.parse_args()

    tmp = tempfile.mkdtemp(prefix="fff-demo-")
    cfg = os.path.join(tmp, "fff.toml")
    write_config(cfg, a.port, os.path.join(tmp, "demo.db"))
    env = dict(os.environ, FFF_ADMIN_TOKEN=ADMIN, PYTHONPATH=ROOT)
    url = f"http://127.0.0.1:{a.port}"
    procs: dict[str, subprocess.Popen] = {}

    def spawn(name, args):
        procs[name] = subprocess.Popen([sys.executable, "-m", *args], env=env, cwd=ROOT)

    spawn("hub", ["fff.hub", "--config", cfg, "--port", str(a.port), "--host", "0.0.0.0"])
    for _ in range(50):
        try:
            httpx.get(url + "/api/health", timeout=1)
            break
        except Exception:
            time.sleep(0.2)
    for aid, _, _, behaviour in TEAM:
        delay = a.pace * (6 if aid == "flaky" else 1)
        spawn(aid, ["fff.runner", "--hub", url, "--token", f"tok-{aid}", "--adapter", "mock",
                    "--behaviour", behaviour, "--delay", str(delay), "--persona", aid, "--wait", "10"])
    print(f"\nDashboard: {url}\n", flush=True)
    time.sleep(2)

    H = {"Authorization": f"Bearer {ADMIN}"}

    def push(**body):
        r = httpx.post(url + "/api/cards", json=body, headers=H)
        r.raise_for_status()
        return r.json()

    def state(cid):
        return httpx.get(url + f"/api/cards/{cid}").json()

    def wait(cid, states=("done", "blocked"), timeout=90):
        end = time.time() + timeout
        while time.time() < end:
            c = state(cid)
            if c["state"] in states:
                return c
            time.sleep(0.5)
        return state(cid)

    try:
        print("1) Push a task to a named agent", flush=True)
        c1 = push(title="Summarise this week's AI agent launches", to="researcher",
                  acceptance="Five bullet points, each with a source")
        print("   ->", wait(c1["id"])["state"], flush=True)

        print("2) An agent dies mid-task", flush=True)
        c2 = push(title="Compare three MCP registries", to="flaky",
                  acceptance="A table with name, size, and how listings are verified")
        while state(c2["id"])["state"] != "doing":
            time.sleep(0.3)
        time.sleep(1)
        procs["flaky"].send_signal(signal.SIGKILL)
        print("   killed the flaky agent while it was working", flush=True)
        c2 = wait(c2["id"])
        print(f"   -> {c2['state']} by {c2['assignee']} after the lease expired", flush=True)

        print("3) Sloppy work gets rejected and redone", flush=True)
        c3 = push(title="Write the README intro", to="sloppy",
                  acceptance="Two clear sentences, no filler")
        c3 = wait(c3["id"])
        print(f"   -> {c3['state']} by {c3['assignee']}; feedback: {c3['feedback'][:80]}", flush=True)

        print("4) A planner splits a job across the team", flush=True)
        c4 = push(title="Launch plan for Fox Force Five", to="planner", verify=False)
        wait(c4["id"])
        time.sleep(1)
        kids = [k for k in httpx.get(url + "/api/cards").json() if k["parent_id"] == c4["id"]]
        combine = [k for k in kids if k["title"].startswith("Combine:")]
        print(f"   handed off {len(kids) - len(combine)} cards", flush=True)
        if combine:
            done = wait(combine[0]["id"])
            print(f"   -> combined: {done['state']} by {done['assignee']}", flush=True)
        print(f"\nAll done. Dashboard: {url}", flush=True)
        if a.keep:
            print("Ctrl-C to stop.", flush=True)
            while True:
                time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs.values():
            if p.poll() is None:
                p.terminate()


if __name__ == "__main__":
    main()
