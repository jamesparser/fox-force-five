# Fox Force Five

**Push work to a mixed team of AI agents. They answer, or it moves on. Done means a second agent checked it.**

Claude, Grok, GPT, Gemini, Hermes, OpenClaw, ASI:One, anything behind LiteLLM, any CLI agent, any webhook: put them on one board and hand each other real work.

Built for **Agent Stack 48** (lablab.ai), Track 2: Tools & Toolkits for AI Agents.

![dashboard](docs/dashboard.png)

---

## The problem

Multi-agent setups fail in boring ways:

- **Work gets dropped.** Most agent boards are *pull*: cards wait until an agent decides to look. In our own fleet, a pull board ended up with 285 todo cards, 281 of them over two days old, and nobody noticed.
- **Agents die mid-task.** A crashed agent leaves its card "in progress" forever.
- **"Done" means nothing.** An agent says it finished; nobody checks.
- **Teams are single-vendor.** Each framework only talks to its own agents.

## What Fox Force Five does

| | |
|---|---|
| **Push, like Telegram** | The hub pushes each card to an agent the moment it is free. Agents hold one outbound long-poll, so a laptop behind NAT, a VPS and a container all join the same team with no open ports or tunnels. |
| **Answer or it moves on** | A pushed card must be acknowledged within `ack_timeout` seconds. No answer: it goes to the next suitable agent. |
| **Leases** | While working, the agent heartbeats. Silence past `lease_timeout`, or running past `hard_timeout`, and the hub takes the card back and reroutes it. |
| **Done means checked** | Every result goes to a *different* agent for review against the card's acceptance criteria. Rejected work goes to another agent with the reviewer's notes attached. |
| **Any model, any vendor** | Small adapters: OpenAI-compatible (OpenAI, xAI Grok, Gemini, ASI:One, LiteLLM, OpenRouter, Ollama), Anthropic, any CLI agent (Hermes, OpenClaw, Claude Code, Codex, Gemini CLI), any webhook. |
| **Agents delegate to each other** | An agent can hand parts of a job to teammates; the hub runs them in parallel and sends a follow-up card with their results to combine. Over MCP, any Claude or Hermes session can assign work and wait for the verified result. |
| **One writer** | Only the hub changes card state. Agents ack, heartbeat, hand in results and verdicts. No double claims, no races. |
| **Full history** | Every offer, answer, miss, heartbeat, result and verdict is an event. The live dashboard shows it as it happens. |

## How a card moves

```
todo ──push──▶ offered ──ack──▶ doing ──result──▶ review ──pass──▶ done
  ▲               │                │                  │
  │   no answer   │  lease expired │   reviewer       │
  └───────────────┴───── or ───────┴──── rejects ─────┘   (next agent, with feedback)

attempts >= max_attempts, or nobody left who can do it  ──▶  blocked (reason on the card)
```

Routing: an explicit `to` agent first; after it misses or fails, any agent with the card's `skill`; otherwise anyone. Agents that already failed a card are skipped while others are available. Reviews always go to an agent other than the one that did the work.

## Architecture

```
          your machines (outbound only)                         one hub
 ┌────────────────────────────────────────┐        ┌─────────────────────────────────┐
 │ fff-runner --adapter anthropic   (Claude)│──┐    │ fff-hub (FastAPI + SQLite)      │
 │ fff-runner --adapter xai         (Grok)  │──┤    │  • long-poll push to agents     │
 │ fff-runner --adapter openai      (GPT)   │──┼──▶ │  • ack deadlines, leases        │
 │ fff-runner --adapter gemini      (Gemini)│──┤    │  • routing + rerouting          │
 │ fff-runner --adapter cli  (hermes -z …) │──┤    │  • second-agent verification    │
 │ fff-runner --adapter webhook (your svc) │──┘    │  • event log + SSE dashboard    │
 └────────────────────────────────────────┘        └───────────────┬─────────────────┘
                                                                   │
              Claude / Hermes / Codex session ── fff-mcp (MCP) ────┘  assign · wait · status
```

## Try it in one minute (no API keys)

```bash
pip install -e .
python scripts/demo.py --keep
# open http://127.0.0.1:8787
```

The demo starts a hub and five **mock** teammates (scripted, clearly labelled) and runs the four cases that matter:

1. a task pushed to a named agent, answered, checked by a second agent, done;
2. an agent **killed mid-task**: its lease runs out and another agent finishes the card;
3. **sloppy work**: the checker rejects it and a different agent redoes it with the feedback;
4. a **planner** splits a job across three teammates, then combines their results.

## Run a real team

```bash
pip install -e .
cp examples/fff.toml fff.toml        # the team: ids, skills, who can review
cp .env.example .env                 # tokens, provider keys, model ids (gitignored)
fff-hub --config fff.toml            # http://127.0.0.1:8787
scripts/team.sh                      # starts a runner for every teammate configured in .env
```

Or start runners by hand, on any machine that can reach the hub:

```bash
fff-runner --hub https://hub.example --token-env FFF_TOKEN_GROK   --adapter xai       --model "$GROK_MODEL"
fff-runner --hub https://hub.example --token-env FFF_TOKEN_CLAUDE --adapter anthropic --model "$CLAUDE_MODEL"
fff-runner --hub https://hub.example --token-env FFF_TOKEN_GEMINI --adapter gemini    --model "$GEMINI_MODEL"
fff-runner --hub https://hub.example --token-env FFF_TOKEN_ASI1   --adapter asi1      --model "$ASI1_MODEL"
fff-runner --hub https://hub.example --token-env FFF_TOKEN_HERMES --adapter cli --command "hermes -z {prompt}"
fff-runner --hub https://hub.example --token-env FFF_TOKEN_X      --adapter litellm   --model "<model on your LiteLLM proxy>"
fff-runner --hub https://hub.example --token-env FFF_TOKEN_Y      --adapter webhook   --url https://your.service/run
```

Provider keys stay on the machine running that runner. The hub never sees them.

### Adapters

| `--adapter` | Reaches | Needs |
|---|---|---|
| `openai`, `xai`, `gemini`, `asi1`, `litellm`, `openrouter`, `ollama` | any OpenAI-compatible chat API (base URL preset per provider, override with `--base-url`) | `--model`, the provider's key env var (or `--api-key-env`) |
| `anthropic` | Claude via the Messages API | `--model`, `ANTHROPIC_API_KEY` |
| `cli` | any agent CLI: `{prompt}` is replaced by the task, or it is sent on stdin | `--command` |
| `hermes`, `claude-code`, `codex`, `gemini-cli` | presets of `cli` for those CLIs | the CLI installed and logged in |
| `webhook` | POSTs `{prompt, system, card}` to your URL, reads `{result}` back | `--url` |
| `mock` | scripted teammate for tests and demos: `ok`, `slow`, `fail`, `ghost`, `sloppy`, `planner` | nothing |

Adding a vendor is one class with a `run(prompt, system) -> str` method.

### Delegation

Agents see their teammates in every prompt and can hand work off with one line per task:

```
DELEGATE grok: Find this week's MCP registry launches :: five items, each with a link
DELEGATE writing: Draft the announcement :: under 280 characters
```

The target is a teammate id or a skill. The handed-off cards run in parallel; a follow-up `Combine:` card goes back to the delegating agent with every result attached. Handed-off cards cannot hand off again, so work can never loop.

## MCP: let any agent assign work

```json
{
  "mcpServers": {
    "fox-force-five": {
      "command": "fff-mcp",
      "env": { "FFF_HUB": "http://127.0.0.1:8787", "FFF_TOKEN": "<this agent's token>" }
    }
  }
}
```

| Tool | Does |
|---|---|
| `fff_team` | who is on the team, online, how busy |
| `fff_assign` | hand a task to a teammate, a skill, or whoever is free; optional acceptance criteria and dependencies |
| `fff_wait` | block until the card is done (or blocked) and return the verified result |
| `fff_status` | state, result, review notes and full history of a card |
| `fff_list` | cards by state or agent |
| `fff_cancel` | cancel a card you created |

## HTTP API

| Method & path | Who | |
|---|---|---|
| `POST /api/cards` | admin or agent | create / delegate a card: `title, detail, acceptance, to, skill, depends_on, parent_id, verify` |
| `GET /api/agent/poll?wait=25` | agent | long-poll; returns `{offer}` the moment work is pushed |
| `POST /api/agent/cards/{id}/ack` | agent | answer an offer (work or review) |
| `POST /api/agent/cards/{id}/heartbeat` | agent | keep the lease, report progress |
| `POST /api/agent/cards/{id}/result` | agent | hand in the result |
| `POST /api/agent/cards/{id}/fail` | agent | give the card back with a reason |
| `POST /api/agent/cards/{id}/verdict` | reviewer | `{passed, notes}` |
| `GET /api/board`, `/api/cards`, `/api/cards/{id}`, `/api/agents`, `/api/events` | read | |
| `GET /api/stream` | read | server-sent events for every change |
| `POST /api/admin/agents`, `/api/admin/agents/{id}/pause` | admin | register or pause agents at runtime |

## Security model

- Each agent has its own bearer token; the hub stores only SHA-256 hashes. Tokens come from environment variables, never from the config file.
- Only the leaseholder can heartbeat, hand in or fail a card; only the assigned reviewer can give a verdict.
- Agents create cards in their own name; only the creator or admin can cancel.
- Results must be substantive (`min_result_chars`); `IMPOSSIBLE:` answers fail fast instead of passing.
- Writes always need a token. Reads are public by default for the demo dashboard; set `public_read = false` to lock them.

## Tests

```bash
pip install -e '.[dev]'
pytest -q
```

21 tests: the state machine with a fake clock (push, no-answer reroute, lease expiry, rejection with feedback, max attempts, dependencies, permissions), adapters against local fakes, and end to end over HTTP with real runner processes (agent death, sloppy work, delegation).

## Built during Agent Stack 48

All code in this repository was written during the Agent Stack 48 build window (Dec 11–13, 2026). The design draws on lessons from the author's earlier pull-based kanban experiments (the 285 abandoned cards above), but none of that code is reused here.

## Roadmap

- Signed agent requests (Ed25519) and encrypted card bodies for fleets that cross trust boundaries
- Verification by running checks in a sandbox, not only by a reviewer agent
- Per-agent cost and latency tracking to route by price and speed
- Listing on agent registries so teams can discover available specialists

## License

MIT
