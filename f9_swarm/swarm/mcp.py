"""An MCP server over stdio with the board tools of one task, for a Claude Code session that works on it.

Claude Code starts it with the agent's token in `$F9_SWARM_TOKEN`:

    python -m f9_swarm.swarm.mcp SWARM_DIR TASK

It speaks JSON-RPC 2.0, one message per line, and answers only what a tool server needs: initialize,
tools/list, tools/call and ping.
"""

import json
import os
import sys
from pathlib import Path
from typing import Any, TextIO

from f9_swarm.agents.tools import ToolsConfig
from f9_swarm.swarm.client import HubClient
from f9_swarm.swarm.tools import SwarmTools

PROTOCOL = "2025-06-18"  # answered when the client asks for none


class BoardServer:
    """Answer the MCP requests of one Claude Code session with the board tools of its task."""

    def __init__(self, tools: SwarmTools) -> None:
        self.tools = tools

    def tool_list(self) -> list[dict[str, Any]]:
        """Return the board tools in the shape MCP wants."""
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
        if "id" not in request:
            return None  # notifications, such as notifications/initialized, get no answer
        params = request.get("params") or {}
        if method == "initialize":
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
        for line in stdin:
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
                stdout.write(json.dumps(response) + "\n")
                stdout.flush()


def main(argv: list[str]) -> int:
    """Serve the board tools of task `argv[1]` of the swarm in directory `argv[0]`."""
    directory, task_id = Path(argv[0]), int(argv[1])
    port = int(json.loads((directory / "hub.json").read_text())["port"])
    client = HubClient(port, os.environ["F9_SWARM_TOKEN"])
    task = client.get(f"/api/tasks/{task_id}")
    workdir = Path(client.get("/api/state")["workdir"])
    BoardServer(SwarmTools(workdir, "none", ToolsConfig(), client, task)).serve(sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
