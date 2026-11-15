"""A stand-in MCP server over streamable HTTP, in a thread: it answers initialize, tools/list (in two pages) and
tools/call, in JSON or as server-sent events, to the token it is given alone.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

TOOLS = [
    {"name": "aos_describe", "description": "Says what this server can search.", "inputSchema": {"type": "object", "properties": {"scope": {"type": "string"}}}},
    {"name": "aos_search", "description": "Finds ATLAS records.", "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    {"name": "rucio_submit", "description": "Submits a grid job.", "inputSchema": {"type": "object", "properties": {}}},
]  # fmt: skip


class FakeMcp(ThreadingHTTPServer):
    """The server, on 127.0.0.1: `token` is the one it accepts, `events` whether it answers as server-sent events."""

    daemon_threads = True

    def __init__(self, token: str, events: bool = False) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.token = token
        self.events = events
        self.seen: list[dict[str, Any]] = []  # each message with the headers it came with
        self.session_gone = False  # it forgot its sessions, as after a restart: the next request of one is refused
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/mcp/"


class Handler(BaseHTTPRequestHandler):
    server: FakeMcp

    def log_message(self, format, *args):  # noqa: A002  the signature of the base class
        pass

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append({"message": message, "headers": dict(self.headers)})
        if self.headers.get("Authorization") != f"Bearer {self.server.token}":
            self._send(401, {"error": "invalid token"})
            return
        if self.server.session_gone and message.get("method") != "initialize" and self.headers.get("Mcp-Session-Id"):
            self.server.session_gone = False
            self._send(404, {"error": "unknown session"})
            return
        if "id" not in message:  # a notification
            self.send_response(202)
            self.end_headers()
            return
        method, params = message["method"], message.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake"}}
        elif method == "tools/list":
            result = {"tools": TOOLS[:2], "nextCursor": "2"} if not params.get("cursor") else {"tools": TOOLS[2:]}
        elif method == "tools/call" and params["name"] == "aos_search":
            query = params["arguments"].get("query", "")
            result = {"content": [{"type": "text", "text": f"8 records for {query}: ANA-SUSY-2019-09"}]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": "No such scope."}], "isError": True}
        else:
            self._send(
                200, {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "No such method"}}
            )
            return
        self._send(200, {"jsonrpc": "2.0", "id": message["id"], "result": result})

    def _send(self, status: int, data: dict[str, Any]) -> None:
        if self.server.events and status == 200:
            note = {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}}
            body = f"event: message\ndata: {json.dumps(note)}\n\nevent: message\ndata: {json.dumps(data)}\n\n".encode()
            kind = "text/event-stream"
        else:
            body, kind = json.dumps(data).encode(), "application/json"
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Mcp-Session-Id", "session-1")
        self.end_headers()
        self.wfile.write(body)
