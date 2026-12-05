"""`f9-ai mcp` stays up: its client finds the daemon again and reads your token once you log in, a tunnel that does not
open says how to renew your tickets, and a call the client cancelled is never answered.
"""

import io
import json
import os
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from f9_ai.compute.tunnel import free_port
from f9_ai.swarm.client import HubError
from f9_ai.swarm.link import FORUM_HEADER, DaemonConfig, DaemonLink, LinkedClient
from f9_ai.swarm.mcp import BoardServer


class Echo(BaseHTTPRequestHandler):
    """A daemon that answers every GET with what it got: the path with its query, the token and the subforum."""

    def do_GET(self) -> None:
        heard = {"path": self.path, "token": self.headers.get("Authorization"), "forum": self.headers.get(FORUM_HEADER)}
        body = json.dumps(heard).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  the name of the base class
        pass


def test_the_client_reads_your_token_once_you_log_in_and_waits_for_a_daemon_that_restarts(tmp_path):
    port = free_port()
    client = LinkedClient(DaemonLink(DaemonConfig(), [], tmp_path, base=f"http://127.0.0.1:{port}"), tmp_path / "token")
    with pytest.raises(HubError, match="You are not logged in to F9 AI: log in with `f9-ai login` in a terminal"):
        client.get("/api/front")
    (tmp_path / "token").write_text("secret\n")  # f9-ai login, while the client runs
    started: list[ThreadingHTTPServer] = []

    def restart() -> None:
        server = ThreadingHTTPServer(("127.0.0.1", port), Echo)
        started.append(server)
        server.serve_forever()

    threading.Timer(1.0, restart).start()  # the daemon listens again a second later: until then, refused
    try:
        found = client.get("/api/knowledge/search", q="charm quarks")
        assert found == {"path": "/api/knowledge/search?q=charm+quarks", "token": "Bearer secret", "forum": None}
        owner = client.acting(client.token, {FORUM_HEADER: "tidy"})  # as the owner of a subforum, the same way
        assert owner.get("/api/crew/settings")["forum"] == "tidy" and client.headers == {}
    finally:
        while not started:
            time.sleep(0.1)
        started[0].shutdown()


def test_a_tunnel_that_does_not_open_says_how_to_renew_your_tickets(tmp_path, monkeypatch):
    link = DaemonLink(DaemonConfig(host="nowhere", dir="/srv/f9", forums="/srv/forums"), [], tmp_path)
    assert link._tunnel is not None

    def fail() -> None:
        raise RuntimeError("ssh to nowhere exited with code 255, see tunnel.log.")

    monkeypatch.setattr(link._tunnel, "open", fail)
    with pytest.raises(HubError) as raised:
        link.call("GET", "/health", "", retry=0)
    assert str(raised.value) == (
        "No tunnel to the F9 AI daemon on nowhere (ssh to nowhere exited with code 255, see tunnel.log.): when your "
        "Kerberos ticket or AFS token expired, `kinit && aklog` renews them, and it opens again at the next call."
    )


def test_a_call_the_client_cancels_is_never_answered_and_the_next_goes_on_while_it_ends():
    heard = threading.Event()  # the slow call heard of its cancel, in its own thread
    release = threading.Event()

    class Tools:
        upfront: tuple[str, ...] = ()

        def schemas(self) -> list[dict[str, Any]]:
            return []

        def instructions(self) -> str:
            return ""

        def call(self, name: str, arguments: str) -> str:
            if name == "quick":
                return "quick"
            deadline = time.monotonic() + 10
            while not server.cancelled() and time.monotonic() < deadline:
                time.sleep(0.01)
            if server.cancelled():
                heard.set()
            release.wait(10)  # it ends only once the test lets it
            return "late"

    def send(message: dict[str, Any]) -> None:
        os.write(writer, (json.dumps(message) + "\n").encode())

    def until(done: Callable[[], bool]) -> bool:
        deadline = time.monotonic() + 5
        while not done() and time.monotonic() < deadline:
            time.sleep(0.01)
        return done()

    server = BoardServer(Tools())
    reader, writer = os.pipe()
    out = io.StringIO()
    serving = threading.Thread(target=server.serve, args=(os.fdopen(reader), out), daemon=True)
    serving.start()
    send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    send({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "slow", "arguments": {}}})
    send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2, "reason": "Esc"}})
    send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "quick", "arguments": {}}})
    assert until(lambda: '"id": 3' in out.getvalue()) and heard.wait(5)  # while the cancelled call still runs
    release.set()
    assert until(lambda: 2 not in server._working)  # it ended, and the server heard so
    os.close(writer)
    serving.join(5)
    sent = [json.loads(line) for line in out.getvalue().splitlines()]
    assert [message["id"] for message in sent] == [1, 3]  # no late answer, which a client takes for a broken link
    assert sent[1]["result"]["content"][0]["text"] == "quick"
