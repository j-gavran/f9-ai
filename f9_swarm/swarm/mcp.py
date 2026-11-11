"""An MCP server over stdio with the board tools of one task, or the Admin's tools, for a Claude Code session.

Claude Code starts it with the agent's token, or the Admin's, in `$F9_SWARM_TOKEN`:

    python -m f9_swarm.swarm.mcp SWARM_DIR TASK
    python -m f9_swarm.swarm.mcp SWARM_DIR admin

It speaks JSON-RPC 2.0, one message per line, and answers only what a tool server needs: initialize,
tools/list, tools/call and ping. It asks a client that has them for its roots, its workspace folders, when a tool
needs to know where the user works, as VS Code's chat has them.
"""

import json
import os
import sys
from collections import deque
from pathlib import Path
from typing import Any, Protocol, TextIO
from urllib.parse import unquote, urlparse

from f9_swarm.agents.tools import ToolsConfig
from f9_swarm.swarm.admin import AdminTools
from f9_swarm.swarm.client import API_VARIABLE, HubClient, api_client
from f9_swarm.swarm.member import Changes
from f9_swarm.swarm.resources import ResourceTools
from f9_swarm.swarm.tools import SwarmTools

PROTOCOL = "2025-06-18"  # answered when the client asks for none
ROOT_SCHEMES = ("file", "vscode-remote")  # the roots whose paths are folders of this machine


class ToolSet(Protocol):
    """Tools that a server offers: their OpenAI definitions, and a call of one with its JSON arguments."""

    def schemas(self) -> list[dict[str, Any]]: ...

    def call(self, name: str, arguments: str) -> str: ...


class BoardServer:
    """Answer the MCP requests of one Claude Code session with the board tools of its task, or the Admin's, or with
    the swarm's resources without a board, as `f9-swarm mcp` serves them.
    """

    def __init__(self, tools: ToolSet) -> None:
        self.tools = tools
        self.client_roots = False  # whether the client has roots to give
        self._roots: list[Path] | None = None  # as the client last gave them
        self._asked = 0
        self._stdin: TextIO | None = None
        self._stdout: TextIO | None = None
        self._pending: deque[str] = deque()  # what the client sent while a tool waited for its roots

    def roots(self) -> list[Path]:
        """Return the client's roots, the folders it works in, such as VS Code's workspace folder: asked for once, and
        again when they change; [] when it has none to give.
        """
        if self._roots is not None:
            return self._roots
        self._roots = []
        if not self.client_roots or self._stdin is None or self._stdout is None:
            return self._roots
        self._asked += 1
        ident = f"f9-swarm-roots-{self._asked}"
        self._send({"jsonrpc": "2.0", "id": ident, "method": "roots/list"})
        while True:
            line = self._stdin.readline()
            if not line:
                break
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                message = None
            if isinstance(message, dict) and message.get("id") == ident and "method" not in message:
                for root in (message.get("result") or {}).get("roots") or []:
                    found = urlparse(str(root.get("uri") or ""))
                    path = Path(unquote(found.path))
                    if found.scheme in ROOT_SCHEMES and path.is_dir():
                        self._roots.append(path)
                break
            self._pending.append(line)  # answered after the tool's call
        return self._roots

    def _send(self, message: dict[str, Any]) -> None:
        assert self._stdout is not None  # noqa: S101  only while it serves
        self._stdout.write(json.dumps(message) + "\n")
        self._stdout.flush()

    def tool_list(self) -> list[dict[str, Any]]:
        """Return the tools in the shape MCP wants."""
        listed = []
        for schema in self.tools.schemas():
            function = schema["function"]
            listed.append(
                {
                    "name": function["name"],
                    "description": function["description"],
                    "inputSchema": function["parameters"],
                }
            )
        return listed

    def answer(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """Return the response to `request`, or None for a notification."""
        method = request.get("method")
        if method == "notifications/roots/list_changed":
            self._roots = None  # asked for again when a tool needs them
        if "id" not in request:
            return None  # notifications, such as notifications/initialized, get no answer
        params = request.get("params") or {}
        if method == "initialize":
            self.client_roots = "roots" in (params.get("capabilities") or {})
            result: dict[str, Any] = {
                "protocolVersion": params.get("protocolVersion", PROTOCOL),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "f9-swarm", "version": "0.1.0"},
            }
        elif method == "tools/list":
            result = {"tools": self.tool_list()}
        elif method == "tools/call":
            text = self.tools.call(str(params.get("name", "")), json.dumps(params.get("arguments") or {}))
            result = {"content": [{"type": "text", "text": text}], "isError": text.startswith("Error")}
        elif method == "ping":
            result = {}
        else:
            return {"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32601, "message": f"No method {method}."}}
        return {"jsonrpc": "2.0", "id": request["id"], "result": result}

    def serve(self, stdin: TextIO, stdout: TextIO) -> None:
        """Answer requests from `stdin` on `stdout` until stdin closes."""
        self._stdin, self._stdout = stdin, stdout
        while True:
            line = self._pending.popleft() if self._pending else stdin.readline()
            if not line:
                break
            if not line.strip():
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError:
                response: dict[str, Any] | None = {
                    "jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "The request is not JSON."},
                }  # fmt: skip
            else:
                response = self.answer(request)
            if response is not None:
                self._send(response)


def main(argv: list[str]) -> int:
    """Serve the board tools of task `argv[1]` of the swarm in directory `argv[0]`, or the Admin's tools; or with
    `sources` alone, the shared sources of a user's subagent, with its token, through its runner.
    """
    if argv[:1] == ["sources"]:
        client = HubClient(0, os.environ["F9_SWARM_TOKEN"], base=os.environ[API_VARIABLE])
        BoardServer(ResourceTools(Path.cwd(), "none", ToolsConfig(), client)).serve(sys.stdin, sys.stdout)
        return 0
    directory = Path(argv[0])
    client = api_client(directory, os.environ["F9_SWARM_TOKEN"])
    BoardServer(tools_of(directory, argv[1:], client)).serve(sys.stdin, sys.stdout)
    return 0


def tools_of(directory: Path, which: list[str], client: Any) -> SwarmTools | AdminTools:
    """Return the tools to serve: the Admin's, or those of task `which[0]`. With its worktree and branch after
    it, the work there is committed before each post and the report, as for a local agent.
    """
    if which[0] == "admin":
        return AdminTools(client)
    task = client.get(f"/api/tasks/{int(which[0])}")
    checkout = Path(client.get("/api/state")["workdir"])
    tools = SwarmTools(checkout, "none", ToolsConfig(), client, task)
    if len(which) == 3:
        changes = Changes(checkout, directory, task, client.get("/api/me")["name"], Path(which[1]), which[2])
        tools.before_report = changes.for_report
        tools.before_post = changes.for_post
    return tools


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
