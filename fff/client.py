"""Tiny HTTP client for the hub, shared by the runner, the MCP server and scripts."""
from __future__ import annotations

from typing import Any

import httpx


class HubError(RuntimeError):
    def __init__(self, status: int, detail: Any):
        super().__init__(f"hub {status}: {detail}")
        self.status = status
        self.detail = detail


class Hub:
    def __init__(self, url: str, token: str, timeout: float = 30.0):
        self.url = url.rstrip("/")
        self.http = httpx.Client(base_url=self.url, timeout=timeout,
                                 headers={"Authorization": f"Bearer {token}"})

    def _do(self, method: str, path: str, **kw) -> Any:
        r = self.http.request(method, path, **kw)
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except Exception:
                detail = r.text
            raise HubError(r.status_code, detail)
        return r.json() if r.content else None

    # agent loop
    def me(self) -> dict:
        return self._do("GET", "/api/agent/me")

    def poll(self, wait: float = 25) -> dict:
        return self._do("GET", "/api/agent/poll", params={"wait": wait}, timeout=wait + 15)

    def ack(self, cid: str) -> dict:
        return self._do("POST", f"/api/agent/cards/{cid}/ack")

    def heartbeat(self, cid: str, progress: str = "") -> dict:
        return self._do("POST", f"/api/agent/cards/{cid}/heartbeat", json={"progress": progress})

    def result(self, cid: str, result: str, artifacts: list[str] | None = None) -> dict:
        return self._do("POST", f"/api/agent/cards/{cid}/result",
                        json={"result": result, "artifacts": artifacts or []})

    def fail(self, cid: str, reason: str) -> dict:
        return self._do("POST", f"/api/agent/cards/{cid}/fail", json={"reason": reason})

    def verdict(self, cid: str, passed: bool, notes: str) -> dict:
        return self._do("POST", f"/api/agent/cards/{cid}/verdict",
                        json={"passed": passed, "notes": notes})

    # anyone
    def create(self, title: str, **kw) -> dict:
        return self._do("POST", "/api/cards", json={"title": title, **kw})

    def card(self, cid: str) -> dict:
        return self._do("GET", f"/api/cards/{cid}")

    def cards(self, **params) -> list[dict]:
        return self._do("GET", "/api/cards", params=params)

    def agents(self) -> list[dict]:
        return self._do("GET", "/api/agents")

    def cancel(self, cid: str, reason: str = "") -> dict:
        return self._do("POST", f"/api/cards/{cid}/cancel", json={"reason": reason})
