"""Adapters against local fakes: no API keys or network needed."""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from fff import adapters


class Fake(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Fake.seen.append((self.path, dict(self.headers), body))
        if self.path.endswith("/chat/completions"):
            out = {"choices": [{"message": {"content": "hello from " + body["model"]}}]}
        else:
            out = {"result": "hook got: " + body["prompt"][:20]}
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def server():
    srv = HTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    Fake.seen.clear()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_openai_compatible(server, monkeypatch):
    monkeypatch.setenv("MY_KEY", "sk-test")
    a = adapters.build("openai", model="grok-test", base_url=server + "/v1", api_key_env="MY_KEY")
    assert a.run("hi", system="be brief") == "hello from grok-test"
    path, headers, body = Fake.seen[-1]
    assert path == "/v1/chat/completions"
    assert headers["Authorization"] == "Bearer sk-test"
    assert body["messages"][0] == {"role": "system", "content": "be brief"}


def test_provider_presets_need_model():
    with pytest.raises(adapters.AdapterError):
        adapters.build("xai")
    a = adapters.build("xai", model="m")
    assert a.base_url == "https://api.x.ai/v1"


def test_webhook(server):
    a = adapters.build("webhook", url=server + "/hook")
    assert a.run("do the thing").startswith("hook got: do the thing")


def test_cli_prompt_as_argument():
    a = adapters.CLI(command=f"{sys.executable} -c \"import sys; print('ARG:' + sys.argv[1])\" {{prompt}}")
    assert a.run("hello world").strip() == "ARG:hello world"


def test_cli_prompt_on_stdin():
    a = adapters.CLI(command=f"{sys.executable} -c \"import sys; print('IN:' + sys.stdin.read())\"")
    assert a.run("piped").strip() == "IN:piped"


def test_cli_errors_are_reported():
    a = adapters.CLI(command="definitely-not-a-real-binary-xyz {prompt}")
    with pytest.raises(adapters.AdapterError, match="not found"):
        a.run("x")
    a = adapters.CLI(command=f"{sys.executable} -c \"import sys; sys.exit(3)\"")
    with pytest.raises(adapters.AdapterError, match="exited 3"):
        a.run("x")
