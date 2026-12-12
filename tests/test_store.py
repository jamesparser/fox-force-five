"""Lifecycle tests for the hub's state machine, using a fake clock."""
import pytest

from fff.store import Settings, Store


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, s):
        self.t += s


@pytest.fixture
def env():
    clock = Clock()
    s = Store(":memory:", Settings(ack_timeout=10, lease_timeout=30, online_window=60,
                                   max_attempts=3, hard_timeout=600), clock=clock)
    for aid, skills in [("claude", ["code", "review"]), ("grok", ["research"]),
                        ("hermes", ["ops"]), ("gpt", ["writing"])]:
        s.upsert_agent(aid, f"tok-{aid}", skills=skills)
        s.touch(aid)
    return s, clock


def offered_to(s, cid):
    c = s.get_card(cid)
    return c["offered_to"], c["offer_kind"], c["state"]


def test_push_ack_result_review_done(env):
    s, _ = env
    c = s.create_card("write tests", "admin", to_agent="claude", acceptance="has tests")
    s.tick()
    assert offered_to(s, c["id"]) == ("claude", "work", "offered")
    s.ack(c["id"], "claude")
    s.submit_result(c["id"], "claude", "RESULT: wrote 12 tests, all passing")
    assert s.get_card(c["id"])["state"] == "review"
    s.tick()
    who, kind, _ = offered_to(s, c["id"])
    assert kind == "review" and who != "claude"
    s.ack(c["id"], who)
    s.verdict(c["id"], who, True, "looks right")
    done = s.get_card(c["id"])
    assert done["state"] == "done" and done["assignee"] == "claude"


def test_no_answer_moves_to_next_agent(env):
    s, clock = env
    c = s.create_card("triage alert", "admin", to_agent="grok")
    s.tick()
    assert offered_to(s, c["id"])[0] == "grok"
    clock.advance(11)          # grok never answers
    s.tick()
    who, kind, state = offered_to(s, c["id"])
    assert who and who != "grok" and state == "offered"
    assert "grok" in s.get_card(c["id"])["tried"]
    types = [e["type"] for e in s.history(c["id"])]
    assert "no_answer" in types


def test_silent_worker_loses_lease(env):
    s, clock = env
    c = s.create_card("long job", "admin", to_agent="hermes")
    s.tick()
    s.ack(c["id"], "hermes")
    clock.advance(20)
    s.heartbeat(c["id"], "hermes", "halfway")
    clock.advance(25)          # still inside the renewed lease
    s.tick()
    assert s.get_card(c["id"])["state"] == "doing"
    clock.advance(40)          # now silent past the lease
    for a in ("claude", "grok", "gpt"):
        s.touch(a)
    s.tick()
    card = s.get_card(c["id"])
    assert card["attempt"] == 1 and "hermes" in card["tried"]
    assert card["state"] == "offered" and card["offered_to"] != "hermes"


def test_rejected_result_goes_to_someone_else_with_feedback(env):
    s, _ = env
    c = s.create_card("summarise", "admin", to_agent="gpt", acceptance="three bullet points")
    s.tick()
    s.ack(c["id"], "gpt")
    s.submit_result(c["id"], "gpt", "lorem ipsum filler that misses the point")
    s.tick()
    rev = s.get_card(c["id"])["offered_to"]
    s.ack(c["id"], rev)
    s.verdict(c["id"], rev, False, "not three bullets")
    s.tick()
    card = s.get_card(c["id"])
    assert card["state"] == "offered" and card["offered_to"] != "gpt"
    assert "not three bullets" in card["feedback"] and card["attempt"] == 1


def test_blocks_after_max_attempts(env):
    s, _ = env
    c = s.create_card("doomed", "admin", max_attempts=2)
    for _ in range(2):
        s.tick()
        who = s.get_card(c["id"])["offered_to"]
        s.ack(c["id"], who)
        s.fail(c["id"], who, "cannot")
    card = s.get_card(c["id"])
    assert card["state"] == "blocked" and "2 attempts" in card["reason"]


def test_dependencies_wait_then_run(env):
    s, _ = env
    a = s.create_card("part a", "claude", to_agent="grok", verify=False)
    b = s.create_card("combine", "claude", to_agent="claude", depends_on=[a["id"]], verify=False)
    s.tick()
    assert s.get_card(b["id"])["state"] == "todo"
    s.ack(a["id"], "grok")
    s.submit_result(a["id"], "grok", "RESULT: part a is finished and checked")
    assert s.get_card(a["id"])["state"] == "done"
    s.tick()
    assert offered_to(s, b["id"]) == ("claude", "work", "offered")


def test_only_leaseholder_can_act(env):
    s, _ = env
    c = s.create_card("mine", "admin", to_agent="claude")
    s.tick()
    with pytest.raises(PermissionError):
        s.ack(c["id"], "grok")
    s.ack(c["id"], "claude")
    with pytest.raises(PermissionError):
        s.submit_result(c["id"], "grok", "RESULT: stolen work that is long enough")


def test_short_result_is_not_accepted(env):
    s, _ = env
    c = s.create_card("real work", "admin", to_agent="claude")
    s.tick()
    s.ack(c["id"], "claude")
    s.submit_result(c["id"], "claude", "ok")
    card = s.get_card(c["id"])
    assert card["state"] in ("todo", "offered") and card["attempt"] == 1


def test_offline_agents_get_nothing(env):
    s, clock = env
    clock.advance(120)        # everyone goes quiet
    s.touch("gpt")
    c = s.create_card("anything", "admin")
    s.tick()
    assert s.get_card(c["id"])["offered_to"] == "gpt"


def test_named_agent_gone_falls_through(env):
    s, clock = env
    clock.advance(120)                  # everyone silent...
    for a in ("claude", "gpt"):
        s.touch(a)                      # ...except these two
    c = s.create_card("needs doing", "admin", to_agent="grok")
    s.tick()
    assert s.get_card(c["id"])["state"] == "todo"   # grok gets first refusal for an ack window
    clock.advance(11)
    s.touch("claude"); s.touch("gpt")
    s.tick()
    assert s.get_card(c["id"])["offered_to"] in ("claude", "gpt")
