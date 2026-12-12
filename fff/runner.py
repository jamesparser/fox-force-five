"""Fox Force Five runner: turns any model or agent into a teammate that answers.

The runner keeps one outbound long-poll open to the hub. When work is pushed to
it, it acks at once (that is the "answer"), keeps a heartbeat going while the
adapter works, then hands in the result. Reviews arrive the same way. The
runner never moves cards: the hub decides what happens next.

    fff-runner --hub http://hub:8787 --token-env FFF_TOKEN_GROK \
               --adapter xai --model <grok-model>
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import threading
import time

from . import adapters
from .client import Hub, HubError

URL_RE = re.compile(r"https?://[^\s)\]>'\"]+")
DELEGATE_RE = re.compile(r"^\s*DELEGATE\s+@?([\w.-]+)\s*:\s*(.+?)(?:\s*::\s*(.+))?\s*$", re.M)
VERDICT_RE = re.compile(r"VERDICT\s*:\s*(PASS|FAIL)\b\s*[-:]?\s*(.*)", re.I)


def log(me: str, msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')} {me}] {msg}", flush=True)


def team_lines(agents: list[dict], me: str) -> str:
    rows = []
    for a in agents:
        if a["id"] == me:
            continue
        skills = ", ".join(a.get("skills") or []) or "general"
        state = "online" if a.get("online") else "offline"
        rows.append(f"- {a['id']} ({a.get('name') or a['id']}; {skills}; {state})")
    return "\n".join(rows) or "- (no teammates registered)"


def work_prompt(card: dict, me: dict, agents: list[dict], deps: list[dict]) -> str:
    parts = [
        f"You are {me.get('name') or me['id']}, one agent in a team coordinated by Fox Force Five.",
        "Your teammates:", team_lines(agents, me["id"]), "",
        f"CARD {card['id']}",
        f"TITLE: {card['title']}",
    ]
    if card.get("detail"):
        parts += ["DETAIL:", card["detail"]]
    if card.get("acceptance"):
        parts += ["ACCEPTANCE CRITERIA (a teammate will check your result against these):",
                  card["acceptance"]]
    for d in deps:
        parts += ["", f"RESULT FROM CARD {d['id']} ({d['title']}) by {d.get('assignee')}:",
                  (d.get("result") or "")[:6000]]
    if card.get("feedback"):
        parts += ["", "EARLIER ATTEMPTS WERE REJECTED. Fix these problems:", card["feedback"][-3000:]]
    parts += [
        "",
        "Do the work now and give the finished result. Do not ask questions and do not stop at a plan.",
        "If part of the work clearly fits a teammate better, you may hand it off with one line each:",
        "DELEGATE <teammate id or skill>: <task title> :: <details and what done looks like>",
        "Handed-off cards run in parallel, then you get a follow-up card with their results to combine.",
        "If the task is impossible, reply starting with IMPOSSIBLE: and the reason.",
    ]
    return "\n".join(parts)


def review_prompt(card: dict) -> str:
    return "\n".join([
        f"You are reviewing work that teammate {card.get('assignee')} handed in for card {card['id']}.",
        f"TITLE: {card['title']}",
        "DETAIL:", card.get("detail") or "(none)",
        "ACCEPTANCE CRITERIA:", card.get("acceptance") or "(none given: judge whether the task was really done)",
        "", "RESULT HANDED IN:", (card.get("result") or "")[:12000], "",
        "Check that the result really does the task and meets the acceptance criteria. Reject filler,",
        "refusals, made-up claims and results that only describe what they would do. If the result hands",
        "work off to teammates and names a follow-up card, judge only whether the split is sensible.",
        "Reply with exactly one line: VERDICT: PASS - <why>  or  VERDICT: FAIL - <what is wrong>",
    ])


class Runner:
    def __init__(self, hub: Hub, adapter: adapters.Adapter, wait: float = 25,
                 heartbeat_every: float = 15):
        self.hub = hub
        self.adapter = adapter
        self.wait = wait
        self.heartbeat_every = heartbeat_every
        self.me = hub.me()
        self.id = self.me["id"]
        self.stop = threading.Event()

    # ------------------------------------------------------------- loop
    def serve(self, once: bool = False) -> None:
        log(self.id, f"online via {self.adapter.name}; waiting for work")
        backoff = 1.0
        while not self.stop.is_set():
            try:
                got = self.hub.poll(self.wait)
                backoff = 1.0
            except Exception as e:
                log(self.id, f"hub unreachable ({e}); retrying in {backoff:.0f}s")
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)
                continue
            offer = got.get("offer")
            if not offer:
                continue
            self.handle(offer, got.get("kind") or offer.get("offer_kind"))
            if once:
                return

    def handle(self, card: dict, kind: str) -> None:
        cid = card["id"]
        try:
            card = self.hub.ack(cid)  # answer straight away: this is what keeps the card ours
        except HubError as e:
            log(self.id, f"could not ack {cid}: {e}")
            return
        log(self.id, f"took {kind} card {cid}: {card['title'][:70]}")
        beat = threading.Event()
        silent = getattr(self.adapter, "behaviour", "") == "ghost"
        if not silent:
            threading.Thread(target=self._heartbeat, args=(cid, kind, beat), daemon=True).start()
        try:
            if kind == "review":
                self._review(card)
            else:
                self._work(card)
        finally:
            beat.set()

    def _heartbeat(self, cid: str, kind: str, done: threading.Event) -> None:
        started = time.time()
        while not done.wait(self.heartbeat_every):
            try:
                self.hub.heartbeat(cid, f"{kind} in progress ({int(time.time() - started)}s)")
            except HubError as e:
                log(self.id, f"heartbeat on {cid} refused ({e.status}); card was taken back")
                return
            except Exception:
                pass

    # ------------------------------------------------------------- work
    def _work(self, card: dict) -> None:
        cid = card["id"]
        try:
            agents = self.hub.agents()
        except Exception:
            agents = []
        deps = []
        for d in card.get("depends_on") or []:
            try:
                deps.append(self.hub.card(d))
            except Exception:
                pass
        if isinstance(self.adapter, adapters.Webhook):
            self.adapter.card = card
        try:
            text = self.adapter.run(work_prompt(card, self.me, agents, deps))
        except Exception as e:
            log(self.id, f"failed {cid}: {e}")
            self._safe(self.hub.fail, cid, f"{type(e).__name__}: {e}"[:500])
            return
        handoffs = self._delegate(card, text, agents)
        if handoffs:
            text = text.rstrip() + "\n\n" + handoffs
        artifacts = list(dict.fromkeys(URL_RE.findall(text)))[:10]
        if self._safe(self.hub.result, cid, text, artifacts) is not None:
            log(self.id, f"handed in {cid} ({len(text)} chars)")

    def _delegate(self, card: dict, text: str, agents: list[dict]) -> str:
        found = DELEGATE_RE.findall(text)
        if not found:
            return ""
        if card.get("parent_id"):
            # one level of handoff only: a handed-off card cannot hand off again,
            # so a team can never loop work around forever
            log(self.id, f"ignoring handoffs from {card['id']}: it is already a handed-off card")
            return ""
        ids = {a["id"] for a in agents}
        children = []
        for target, title, detail in found[:8]:
            kw = {"to": target} if target in ids else {"skill": target}
            try:
                child = self.hub.create(title.strip()[:200], detail=(detail or "").strip(),
                                        acceptance=(detail or "").strip(), parent_id=card["id"], **kw)
                children.append(child)
                log(self.id, f"handed off {child['id']} to {target}: {title[:60]}")
            except HubError as e:
                log(self.id, f"handoff to {target} refused: {e}")
        if not children:
            return ""
        follow = self.hub.create(
            f"Combine: {card['title']}"[:200],
            detail=(card.get("detail") or "") + "\n\nCombine the teammates' results below into the final answer.",
            acceptance=card.get("acceptance") or "", to=self.id, parent_id=card["id"],
            depends_on=[c["id"] for c in children])
        lines = [f"- card {c['id']} -> {c['to_agent'] or c['skill']}: {c['title']}" for c in children]
        return ("HANDED OFF to teammates:\n" + "\n".join(lines) +
                f"\nFollow-up card {follow['id']} assembles the final result when they are done.")

    # ----------------------------------------------------------- review
    def _review(self, card: dict) -> None:
        cid = card["id"]
        try:
            text = self.adapter.run(review_prompt(card))
        except Exception as e:
            log(self.id, f"review of {cid} failed to run: {e}; letting the lease lapse")
            return
        m = VERDICT_RE.search(text or "")
        if m:
            passed, notes = m.group(1).upper() == "PASS", (m.group(2) or "").strip()
        else:
            up = (text or "").upper()
            passed = "PASS" in up and "FAIL" not in up
            notes = (text or "no verdict given").strip()[:500]
        self._safe(self.hub.verdict, cid, passed, notes or ("ok" if passed else "rejected"))
        log(self.id, f"reviewed {cid}: {'PASS' if passed else 'FAIL'} {notes[:60]}")

    def _safe(self, fn, *args):
        try:
            return fn(*args)
        except HubError as e:
            log(self.id, f"hub refused {fn.__name__}: {e}")
            return None


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Fox Force Five runner")
    ap.add_argument("--hub", default=os.environ.get("FFF_HUB", "http://127.0.0.1:8787"))
    ap.add_argument("--token", default="")
    ap.add_argument("--token-env", default="FFF_TOKEN")
    ap.add_argument("--adapter", required=True,
                    help="openai|anthropic|cli|webhook|mock, a provider name "
                         f"({', '.join(adapters.PROVIDERS)}) or a CLI preset ({', '.join(adapters.CLI_PRESETS)})")
    ap.add_argument("--provider", default="")
    ap.add_argument("--model", default="")
    ap.add_argument("--base-url", default="")
    ap.add_argument("--api-key-env", default="")
    ap.add_argument("--command", default="", help="cli adapter command; use {prompt} where the prompt goes")
    ap.add_argument("--url", default="", help="webhook adapter URL")
    ap.add_argument("--workdir", default="")
    ap.add_argument("--behaviour", default="ok", help="mock adapter: ok|slow|fail|ghost|sloppy")
    ap.add_argument("--delay", type=float, default=1.0)
    ap.add_argument("--persona", default="")
    ap.add_argument("--wait", type=float, default=25)
    ap.add_argument("--timeout", type=float, default=600,
                    help="give up on one model call after this many seconds (the card is then rerouted)")
    ap.add_argument("--once", action="store_true", help="handle one card then exit")
    a = ap.parse_args(argv)
    token = a.token or os.environ.get(a.token_env, "")
    if not token:
        sys.exit(f"no agent token: pass --token or set {a.token_env}")
    adapter = adapters.build(a.adapter, provider=a.provider, model=a.model, base_url=a.base_url,
                             api_key_env=a.api_key_env, command=a.command, url=a.url,
                             workdir=a.workdir, behaviour=a.behaviour, delay=a.delay,
                             persona=a.persona or a.adapter, timeout=a.timeout)
    hub = Hub(a.hub, token)
    try:
        Runner(hub, adapter, wait=a.wait).serve(once=a.once)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
