"""An MCP server over stdio with the board tools of one task, or the Admin's tools, for a Claude Code session.

Claude Code starts it with the agent's token, or the Admin's, in `$F9_AI_TOKEN`:

    python -m f9_ai.swarm.mcp SWARM_DIR TASK
    python -m f9_ai.swarm.mcp SWARM_DIR admin

It speaks JSON-RPC 2.0, one message per line, and answers only what a tool server needs: initialize,
tools/list, tools/call and ping. It asks a client that has them for its roots, its workspace folders, when a tool
needs to know where the user works, as VS Code's chat has them. As a user's own server, `f9-ai mcp`, it tells the
daemon of its session, for the front page: that it opened, its tool calls, and that it ended.
"""

import json
import os
import secrets
import sys
import threading
from collections import deque
from pathlib import Path
from typing import Any, Protocol, TextIO
from urllib.parse import unquote, urlparse

from f9_ai.agents.sandbox import RUN_VARIABLE
from f9_ai.agents.tools import Tools, ToolsConfig
from f9_ai.log import logger
from f9_ai.swarm.admin import AdminTools
from f9_ai.swarm.client import API_VARIABLE, HubClient, HubError, api_client
from f9_ai.swarm.member import Changes
from f9_ai.swarm.resources import ResourceTools
from f9_ai.swarm.services import relayed
from f9_ai.swarm.tools import SwarmTools

PROTOCOL = "2025-06-18"  # answered when the client asks for none
# The revisions of MCP this server speaks, the latest last, which it answers a client that asks for a later one: in
# 2026-07-28 a server no longer sends requests to its client, such as for its roots or to ask its user (elicitation).
SPOKEN = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
ROOT_SCHEMES = ("file", "vscode-remote")  # the roots whose paths are folders of this machine
BEAT_SECONDS = 60.0  # a user's session tells the daemon that it is open, with its tool calls since, this often
CLOSE_SECONDS = 5.0  # the last word of a session that ends waits for the daemon at most this long


def spoken(asked: Any) -> str:
    """Return the revision of MCP to answer a client that asks for `asked`: it, if this server speaks it; the latest
    it speaks for a later one, which the client then speaks too; PROTOCOL when it asks for none.
    """
    if not asked:
        return PROTOCOL
    return str(asked) if asked in SPOKEN else SPOKEN[-1]


class ToolSet(Protocol):
    """Tools that a server offers: their OpenAI definitions, and a call of one with its JSON arguments; what a client
    hears of them at the start of its session, and those it loads at once.
    """

    upfront: tuple[str, ...]  # the tools a Claude session loads at its start, rather than on its search for them

    def schemas(self) -> list[dict[str, Any]]: ...

    def call(self, name: str, arguments: str) -> str: ...

    def instructions(self) -> str: ...


# What a Claude session in read or write mode hears of its commands: its Bash is for read-only git alone, and a
# command of any other shape is refused without a word of why, which it tried again and again.
RUN_GUIDE = (
    "Your Bash runs one read-only git command at a time, as it is, in your working directory, such as git log, git "
    "diff or git show BRANCH:PATH: a command with git -C, a pipe, &&, ;, cd or a redirect is refused. For anything "
    "else, such as such a pipe, a loop, a script, python or curl, use run: bash in a sandbox that sees your files "
    "read-only."
)


class Checking:
    """A set of tools with run besides, for a Claude session in read or write mode: its commands check as a local
    agent's do, in run's sandbox, from the session's working directory `workdir`, which they see read-only.
    """

    def __init__(self, tools: ToolSet, workdir: Path) -> None:
        self.tools = tools
        self.runner = Tools(workdir, "read", ToolsConfig())  # for its run alone
        self.upfront = (*tools.upfront, "run")

    def schemas(self) -> list[dict[str, Any]]:
        run = [schema for schema in self.runner.schemas() if schema["function"]["name"] == "run"]
        return [*self.tools.schemas(), *run]

    def call(self, name: str, arguments: str) -> str:
        return self.runner.call(name, arguments) if name == "run" else self.tools.call(name, arguments)

    def instructions(self) -> str:
        return f"{self.tools.instructions()}\n\n{RUN_GUIDE}"


def checking(tools: ToolSet) -> ToolSet:
    """Return `tools`, with run when the session's working directory is in RUN_VARIABLE: in read or write mode."""
    folder = os.environ.get(RUN_VARIABLE)
    return Checking(tools, Path(folder)) if folder else tools


class Session:
    """The MCP session of a user's own client, such as VS Code's chat, as the daemon hears of it: that it opened, its
    tool calls every BEAT_SECONDS, and that it ended; told in a thread of its own, which no tool waits for.
    """

    def __init__(self, client: HubClient) -> None:
        self.client = client
        self.id = secrets.token_hex(8)
        self.name = ""  # the client's, as it said at its start
        self.counts: dict[str, int] = {}  # the tool calls not told yet
        self._lock = threading.Lock()
        self._ended = threading.Event()
        self._thread: threading.Thread | None = None

    def opened(self, name: str) -> None:
        """Tell the daemon that the session of client `name` opened, and go on telling it while it is open."""
        self.name = name
        if self._thread is None:
            self._thread = threading.Thread(target=self._beat, daemon=True, name="session")
            self._thread.start()

    def called(self, tool: str) -> None:
        """Count a call of `tool`, told at the next beat."""
        with self._lock:
            self.counts[tool] = self.counts.get(tool, 0) + 1

    def closed(self) -> None:
        """Tell the daemon that the session ended, with its last tool calls."""
        if self._thread is None:
            return  # it never opened
        self._ended.set()
        self._thread.join(CLOSE_SECONDS)
        self._tell("close", CLOSE_SECONDS)

    def _beat(self) -> None:
        self._tell("open")
        while not self._ended.wait(BEAT_SECONDS):
            self._tell("beat")

    def _tell(self, event: str, timeout: float = BEAT_SECONDS) -> None:
        with self._lock:
            counts, self.counts = self.counts, {}
        data = {"session": self.id, "event": event, "client": self.name, "tools": counts}
        try:
            self.client.post("/api/mcp", data, timeout=timeout)
        except HubError as e:  # such as the daemon's restart: told at the next beat
            with self._lock:
                for name, count in counts.items():
                    self.counts[name] = self.counts.get(name, 0) + count
            logger.info(f"The daemon did not hear of this MCP session: {e}")


class BoardServer:
    """Answer the MCP requests of one Claude Code session with the board tools of its task, or the Admin's, or with
    F9 AI's resources without a board, as `f9-ai mcp` serves them.
    """

    def __init__(self, tools: ToolSet) -> None:
        self.tools = tools
        self.client_roots = False  # whether the client has roots to give
        self.client_asks = False  # whether the client asks its user what a server asks it to, by MCP's elicitation
        self._roots: list[Path] | None = None  # as the client last gave them
        self._asked = 0
        self._call: Any = None  # the id of the tool call that runs, which the client may cancel
        self._stdin: TextIO | None = None
        self._stdout: TextIO | None = None
        self._pending: deque[str] = deque()  # what the client sent while a tool waited for its roots
        self.client_name = ""  # the client's, as it said at its start, such as Visual Studio Code
        self.session: Session | None = None  # a user's own server's, which the daemon hears of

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
        ident = f"f9-ai-roots-{self._asked}"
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

    def ask(self, message: str, schema: dict[str, Any]) -> dict[str, Any] | None:
        """Ask the client's user `message`, with a form of `schema`, by MCP's elicitation, and return their answer:
        its action, accept, decline or cancel, and the form's content. None when the client cannot ask, or the call
        that asks is cancelled: the user said nothing.
        """
        if not self.client_asks or self._stdin is None or self._stdout is None:
            return None
        self._asked += 1
        ident = f"f9-ai-ask-{self._asked}"
        self._send({"jsonrpc": "2.0", "id": ident, "method": "elicitation/create",
                    "params": {"message": message, "requestedSchema": schema}})  # fmt: skip
        while True:
            line = self._stdin.readline()
            if not line:
                return None
            try:
                found = json.loads(line)
            except json.JSONDecodeError:
                found = None
            if isinstance(found, dict) and found.get("id") == ident and "method" not in found:
                answer = found.get("result")
                return answer if isinstance(answer, dict) else None
            if isinstance(found, dict) and found.get("method") == "notifications/cancelled":
                if (found.get("params") or {}).get("requestId") == self._call:
                    return None
            self._pending.append(line)  # answered after the tool's call

    def _send(self, message: dict[str, Any]) -> None:
        assert self._stdout is not None  # noqa: S101  only while it serves
        self._stdout.write(json.dumps(message) + "\n")
        self._stdout.flush()

    def tool_list(self) -> list[dict[str, Any]]:
        """Return the tools in the shape MCP wants, those that load upfront marked so for Claude Code."""
        listed = []
        for schema in self.tools.schemas():
            function = schema["function"]
            entry = {
                "name": function["name"],
                "description": function["description"],
                "inputSchema": function["parameters"],
            }
            if function["name"] in self.tools.upfront:
                entry["_meta"] = {"anthropic/alwaysLoad": True}
            listed.append(entry)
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
            self.client_asks = "elicitation" in (params.get("capabilities") or {})
            self.client_name = str((params.get("clientInfo") or {}).get("name") or "")
            if self.session is not None:
                self.session.opened(self.client_name)
            result: dict[str, Any] = {
                "protocolVersion": spoken(params.get("protocolVersion")),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "f9-ai", "version": "0.1.0"},
                "instructions": self.tools.instructions(),  # what Claude Code shows of the server at a session's start
            }
        elif method == "tools/list":
            result = {"tools": self.tool_list()}
        elif method == "tools/call":
            name = str(params.get("name", ""))
            self._call = request["id"]
            text = self.tools.call(name, json.dumps(params.get("arguments") or {}))
            self._call = None
            result = {"content": [{"type": "text", "text": text}], "isError": text.startswith("Error")}
            if self.session is not None:
                self.session.called(name)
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
        if self.session is not None:
            self.session.closed()


def main(argv: list[str]) -> int:
    """Serve the board tools of task `argv[1]` of the swarm in directory `argv[0]`, or the Admin's tools; or with
    `sources` alone, the shared sources of a user's subagent, with its token, through its runner.
    """
    if argv[:1] == ["sources"]:
        client = HubClient(0, os.environ["F9_AI_TOKEN"], base=os.environ[API_VARIABLE])
        BoardServer(checking(sources_of(client))).serve(sys.stdin, sys.stdout)
        return 0
    directory = Path(argv[0])
    client = api_client(directory, os.environ["F9_AI_TOKEN"])
    BoardServer(checking(tools_of(directory, argv[1:], client))).serve(sys.stdin, sys.stdout)
    return 0


def sources_of(client: Any) -> ResourceTools:
    """Return the shared sources of a user's subagent, through `client` with its token: the knowledge base, arXiv and
    the code base, and ATLAS Search, Indico and GitLab as its user sees them, on their runner, with their token.
    """
    reads, indico, gitlab = relayed(client)
    sources = ResourceTools(Path.cwd(), "none", ToolsConfig(), client, reads)
    sources.indico = indico
    sources.gitlab = gitlab
    sources.paths = True  # its Claude session reads the base's files where they are
    return sources


def tools_of(directory: Path, which: list[str], client: Any) -> SwarmTools | AdminTools:
    """Return the tools to serve: the Admin's, or those of task `which[0]`. With its worktree and branch after
    it, the work there is committed before each post and the report, as for a local agent.
    """
    if which[0] == "admin":
        return AdminTools(client)
    task = client.get(f"/api/tasks/{int(which[0])}")
    checkout = Path(client.get("/api/state")["workdir"])
    reads, indico, gitlab = relayed(client)  # as the owner of its subforum sees them, on their runner, with their token
    tools = SwarmTools(checkout, "none", ToolsConfig(), client, task, atlas=reads, indico=indico, gitlab=gitlab)
    tools.paths = True  # its Claude session reads the base's files where they are
    if len(which) == 3:
        changes = Changes(checkout, directory, task, client.get("/api/me")["name"], Path(which[1]), which[2])
        tools.before_report = changes.for_report
        tools.before_post = changes.for_post
    return tools


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
