"""Adapters: one small class per way of reaching a model or agent.

Every adapter does the same thing: take a prompt, return text. That is all the
runner needs, so any model or agent you can reach becomes a teammate.

    openai     any OpenAI-compatible API: OpenAI, xAI Grok, Gemini, ASI:One,
               LiteLLM, OpenRouter, Ollama, vLLM ... (pick with --provider)
    anthropic  Claude through the Anthropic Messages API
    cli        any local agent CLI: Hermes, OpenClaw, Claude Code, Codex, Gemini CLI
    webhook    POST the card to your own service, read the result back
    mock       scripted behaviour for tests and demos (ok / slow / fail / ghost / sloppy)
"""
from __future__ import annotations

import os
import shlex
import subprocess
import time
from dataclasses import dataclass, field

import httpx

# Base URLs and key variables for OpenAI-compatible providers. Override any of
# them with --base-url / --api-key-env if your endpoint differs.
PROVIDERS: dict[str, tuple[str, str]] = {
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY"),
    "xai": ("https://api.x.ai/v1", "XAI_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
    "asi1": ("https://api.asi1.ai/v1", "ASI1_API_KEY"),
    "litellm": ("http://localhost:4000/v1", "LITELLM_API_KEY"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    "ollama": ("http://localhost:11434/v1", "OLLAMA_API_KEY"),
}

# Command templates for agent CLIs. {prompt} is replaced by the prompt; if a
# template has no {prompt}, the prompt is sent on stdin instead.
CLI_PRESETS: dict[str, str] = {
    "hermes": "hermes -z {prompt}",
    "claude-code": "claude -p {prompt}",
    "codex": "codex exec {prompt}",
    "gemini-cli": "gemini -p {prompt}",
}


class AdapterError(RuntimeError):
    pass


class Adapter:
    name = "base"

    def run(self, prompt: str, system: str = "") -> str:  # pragma: no cover - interface
        raise NotImplementedError


@dataclass
class OpenAICompat(Adapter):
    model: str
    base_url: str
    api_key: str = ""
    timeout: float = 600
    temperature: float | None = None
    name = "openai"

    @classmethod
    def from_provider(cls, provider: str, model: str, base_url: str = "",
                      api_key_env: str = "", **kw) -> "OpenAICompat":
        default_url, default_env = PROVIDERS.get(provider, ("", "OPENAI_API_KEY"))
        url = base_url or default_url
        if not url:
            raise AdapterError(f"unknown provider {provider!r}; pass --base-url")
        key = os.environ.get(api_key_env or default_env, "")
        return cls(model=model, base_url=url, api_key=key, **kw)

    def run(self, prompt: str, system: str = "") -> str:
        msgs = ([{"role": "system", "content": system}] if system else []) + \
               [{"role": "user", "content": prompt}]
        body: dict = {"model": self.model, "messages": msgs}
        if self.temperature is not None:
            body["temperature"] = self.temperature
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        r = httpx.post(self.base_url.rstrip("/") + "/chat/completions", json=body,
                       headers=headers, timeout=self.timeout)
        if r.status_code >= 400:
            raise AdapterError(f"{self.base_url} {r.status_code}: {r.text[:300]}")
        data = r.json()
        try:
            return data["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            raise AdapterError(f"unexpected response: {str(data)[:300]}")


@dataclass
class Anthropic(Adapter):
    model: str
    api_key: str = ""
    max_tokens: int = 4096
    timeout: float = 600
    name = "anthropic"

    def run(self, prompt: str, system: str = "") -> str:
        key = self.api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        body = {"model": self.model, "max_tokens": self.max_tokens,
                "messages": [{"role": "user", "content": prompt}]}
        if system:
            body["system"] = system
        r = httpx.post("https://api.anthropic.com/v1/messages", json=body, timeout=self.timeout,
                       headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
        if r.status_code >= 400:
            raise AdapterError(f"anthropic {r.status_code}: {r.text[:300]}")
        return "".join(b.get("text", "") for b in r.json().get("content", []))


@dataclass
class CLI(Adapter):
    """Run a local agent CLI headless. Lessons from running Hermes this way:
    stdin must be closed (or the CLI waits forever on an inherited console), and
    output often only appears at exit, so an empty log does not mean a dead job."""
    command: str
    workdir: str = ""
    timeout: float = 1800
    name = "cli"

    def run(self, prompt: str, system: str = "") -> str:
        full = f"{system}\n\n{prompt}" if system else prompt
        template = CLI_PRESETS.get(self.command, self.command)
        parts = shlex.split(template)
        if "{prompt}" in parts:
            argv = [full if p == "{prompt}" else p for p in parts]
            kw = {"stdin": subprocess.DEVNULL}
        else:
            argv = parts
            kw = {"input": full}
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=self.timeout,
                                  cwd=self.workdir or None, **kw)
        except FileNotFoundError:
            raise AdapterError(f"command not found: {argv[0]}")
        except subprocess.TimeoutExpired:
            raise AdapterError(f"{argv[0]} timed out after {self.timeout}s")
        if proc.returncode != 0:
            raise AdapterError(f"{argv[0]} exited {proc.returncode}: {(proc.stderr or proc.stdout)[-400:]}")
        return proc.stdout


@dataclass
class Webhook(Adapter):
    url: str
    token: str = ""
    timeout: float = 600
    name = "webhook"
    card: dict = field(default_factory=dict)

    def run(self, prompt: str, system: str = "") -> str:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        r = httpx.post(self.url, json={"prompt": prompt, "system": system, "card": self.card},
                       headers=headers, timeout=self.timeout)
        if r.status_code >= 400:
            raise AdapterError(f"webhook {r.status_code}: {r.text[:300]}")
        try:
            data = r.json()
            return data.get("result") or data.get("text") or data.get("output") or ""
        except ValueError:
            return r.text


@dataclass
class Mock(Adapter):
    """Scripted teammate for tests and the demo.

    behaviour: ok      answers after `delay` seconds
               slow    like ok, but takes 4x longer
               fail    raises an error
               ghost   never returns (simulates an agent that dies mid-task)
               sloppy  hands in junk that a reviewer should reject
    """
    behaviour: str = "ok"
    delay: float = 1.0
    persona: str = "mock"
    name = "mock"

    def run(self, prompt: str, system: str = "") -> str:
        b = self.behaviour
        if b == "ghost":
            while True:
                time.sleep(3600)
        time.sleep(self.delay * (4 if b == "slow" else 1))
        if b == "fail":
            raise AdapterError("mock failure")
        if "VERDICT" in prompt and "Reply with exactly one line" in prompt:
            bad = "SLOPPY" in prompt or "lorem" in prompt.lower()
            return ("VERDICT: FAIL - the result is filler text and does not meet the acceptance criteria"
                    if bad else "VERDICT: PASS - meets the acceptance criteria")
        if b == "sloppy":
            return "SLOPPY lorem ipsum, did not really do it."
        title = ""
        for line in prompt.splitlines():
            if line.startswith("TITLE:"):
                title = line[6:].strip()
                break
        if b == "planner" and "plan" in title.lower() and "for '" not in title and not title.startswith("Combine:"):
            mates = [ln[2:].split(" ", 1)[0] for ln in prompt.splitlines()
                     if ln.startswith("- ") and "; online)" in ln][:3]
            jobs = ["Research the facts", "Draft the copy", "Check the numbers"]
            lines = [f"Plan for: {title}. Splitting it across the team."]
            lines += [f"DELEGATE {m}: {jobs[i]} for '{title}' :: concrete, checkable output"
                      for i, m in enumerate(mates)]
            return "\n".join(lines)
        if title.startswith("Combine:"):
            got = prompt.count("RESULT FROM CARD")
            return (f"RESULT\n{self.persona} combined {got} teammate results into the final answer "
                    f"for '{title[8:].strip()}'.")
        return (f"RESULT\n{self.persona} completed: {title}\n"
                f"- worked the task end to end\n- checked it against the acceptance criteria")


def build(kind: str, **o) -> Adapter:
    kind = kind.lower()
    if kind in ("openai", "openai-compat") or kind in PROVIDERS:
        provider = o.get("provider") or (kind if kind in PROVIDERS else "openai")
        if not o.get("model"):
            raise AdapterError("--model is required for API adapters")
        return OpenAICompat.from_provider(provider, o["model"], o.get("base_url", ""),
                                          o.get("api_key_env", ""), timeout=float(o.get("timeout", 600)))
    if kind in ("anthropic", "claude"):
        if not o.get("model"):
            raise AdapterError("--model is required for the anthropic adapter")
        key = os.environ.get(o.get("api_key_env") or "ANTHROPIC_API_KEY", "")
        return Anthropic(model=o["model"], api_key=key, timeout=float(o.get("timeout", 600)))
    if kind == "cli" or kind in CLI_PRESETS:
        cmd = o.get("command") or kind
        if cmd == "cli":
            raise AdapterError("--command is required for the cli adapter")
        return CLI(command=cmd, workdir=o.get("workdir", ""), timeout=float(o.get("timeout", 1800)))
    if kind == "webhook":
        if not o.get("url"):
            raise AdapterError("--url is required for the webhook adapter")
        return Webhook(url=o["url"], token=os.environ.get(o.get("api_key_env") or "", ""),
                       timeout=float(o.get("timeout", 600)))
    if kind == "mock":
        return Mock(behaviour=o.get("behaviour", "ok"), delay=float(o.get("delay", 1.0)),
                    persona=o.get("persona", "mock"))
    raise AdapterError(f"unknown adapter {kind!r}")
