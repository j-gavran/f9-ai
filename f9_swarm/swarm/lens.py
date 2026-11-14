"""Lens, codebase-memory-mcp's pages of the code base's index, on the website: the daemon passes them on, at the host
lens.localhost of its own port, which a browser takes for this machine, so that they keep the paths they have at
codebase-memory-mcp's port of 127.0.0.1, which no user's tunnel reaches. A user opens Lens from the Code base page with
their token, which its first request trades for a cookie of Lens alone; every request after shows it.

Lens reads the index, and the users write a repository's decision record in it. It never indexes a folder, deletes an
index or changes codebase-memory-mcp's settings, nor browses the machine's folders: the code base indexes its
repositories after each clone and update, and deletes their indexes with them.
"""

import http.client
import json
import secrets
import threading
import time
from email.message import Message

HOST = "lens."  # the start of the host of Lens's pages, such as lens.localhost:8765
COOKIE = "f9_lens"  # the session of Lens of a user, in their browser
HOURS = 12.0  # a session lasts this long: then the user opens Lens again from the Code base page
TIMEOUT = 300.0  # seconds for codebase-memory-mcp's answer to a page or a call of Lens
REFUSED = {("POST", "/api/index"), ("DELETE", "/api/project"), ("POST", "/api/config"), ("GET", "/api/browse")}
REFUSED_TOOLS = ("index_repository", "delete_project")  # the tools of its MCP calls, at /rpc, that it may not call
# The headers of a request that are the browser's own: codebase-memory-mcp hears the request as from its own page.
DROPPED = ("host", "origin", "referer", "cookie", "connection", "keep-alive", "te", "trailer", "upgrade")
HOP = ("connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade")  # of an answer: not passed on


class Lens:
    """Lens of codebase-memory-mcp on `port` of 127.0.0.1, for the users: their sessions, and their requests passed
    on, those that change what the code base does refused.
    """

    def __init__(self, port: int) -> None:
        self.port = port
        self._sessions: dict[str, tuple[str, float]] = {}  # the user and the end of each session, by its cookie
        self._lock = threading.Lock()

    def open(self, user: str) -> str:
        """Return a new session of `user`, the value of its cookie."""
        now = time.time()
        session = secrets.token_urlsafe(24)
        with self._lock:
            self._sessions = {key: found for key, found in self._sessions.items() if found[1] > now}
            self._sessions[session] = (user, now + HOURS * 3600)
        return session

    def user(self, cookies: str) -> str | None:
        """Return the user of the session of `cookies`, a Cookie header; None without one that lasts."""
        for part in cookies.split(";"):
            key, _, value = part.strip().partition("=")
            if key != COOKIE:
                continue
            with self._lock:
                found = self._sessions.get(value)
            if found is not None and found[1] > time.time():
                return found[0]
        return None

    def refusal(self, method: str, path: str, body: bytes) -> str | None:
        """Return why Lens may not make request `method` `path` with `body`; None when it may."""
        route = path.split("?")[0]
        if (method, route) in REFUSED:
            return "Lens shows the code base: its page adds, updates and removes repositories."
        if method == "POST" and route == "/rpc":
            try:
                calls = json.loads(body or b"{}")
            except ValueError:
                return "A call of Lens that is not JSON."
            for call in calls if isinstance(calls, list) else [calls]:
                params = call.get("params") if isinstance(call, dict) else None
                if isinstance(params, dict) and params.get("name") in REFUSED_TOOLS:
                    return f"Lens does not call {params['name']}: the code base indexes its repositories."
        return None

    def forward(self, method: str, path: str, headers: Message, body: bytes) -> http.client.HTTPResponse:
        """Send request `method` `path` with `headers` and `body` to codebase-memory-mcp as from its own page, and
        return its answer.
        """
        sent = {key: value for key, value in headers.items() if key.lower() not in DROPPED}  # its Host: the port's
        if headers.get("Origin"):
            sent["Origin"] = f"http://127.0.0.1:{self.port}"
        sent["Connection"] = "close"  # one request a connection: the answer closes it when it is read
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=TIMEOUT)
        connection.request(method, path, body=body or None, headers=sent)
        return connection.getresponse()
