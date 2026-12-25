"""An MCP server over stdio with the board tools of one task, or the Admin's tools, for a Claude Code session.

Claude Code starts it with the agent's token, or the Admin's, in `$F9_AI_TOKEN`:

    python -m f9_ai.swarm.mcp SWARM_DIR TASK
    python -m f9_ai.swarm.mcp SWARM_DIR admin

It speaks JSON-RPC 2.0, one message per line, and answers only what a tool server needs: initialize,
tools/list, tools/call and ping. It asks a client that has them for its roots, its workspace folders, when a tool
needs to know where the user works, as VS Code's chat has them. A tool call runs in a thread of its own, so that the
client's cancel of it is heard while it runs: its answer is then never sent, which a client may take for a broken
connection. As a user's own server, `f9-ai mcp`, it tells the daemon of its session, for the front page: that it
opened, its tool calls, and that it ended.
"""

import json
import os
import queue
import secrets
import sys
import threading
from collections import deque
from pathlib import Path
from typing import Any, Protocol, TextIO
from urllib.parse import unquote, urlparse

from f9_ai.agents.sandbox import BASH_VARIABLE, RUN_VARIABLE
from f9_ai.agents.tools import Tools, ToolsConfig
from f9_ai.log import logger
from f9_ai.review.talk import TalkTools
from f9_ai.swarm.admin import AdminTools
from f9_ai.swarm.board import ADMIN_SERVER
from f9_ai.swarm.client import API_VARIABLE, HubClient, HubError, api_client
from f9_ai.swarm.member import Changes
from f9_ai.swarm.resources import ResourceTools
from f9_ai.swarm.services import relayed
from f9_ai.swarm.subagents import FORUM_VARIABLE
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
    agent's do, in run's sandbox, from the session's working directory `workdir`, which they see read-only. With
    `bash_seconds`, the longest a command may take, it has bash instead, for a session in full mode in the sandbox.
    """

    def __init__(self, tools: ToolSet, workdir: Path, bash_seconds: int = 0) -> None:
        self.tools = tools
        self.name = "bash" if bash_seconds else "run"
        limits = ToolsConfig(max_bash_timeout=bash_seconds) if bash_seconds else ToolsConfig()
        self.runner = Tools(workdir, "full" if bash_seconds else "read", limits)  # for its commands alone
        self.upfront = (*tools.upfront, self.name)

    def schemas(self) -> list[dict[str, Any]]:
        run = [schema for schema in self.runner.schemas() if schema["function"]["name"] == self.name]
        return [*self.tools.schemas(), *run]

    def call(self, name: str, arguments: str) -> str:
        return self.runner.call(name, arguments) if name == self.name else self.tools.call(name, arguments)

    def instructions(self) -> str:
        guide = "" if self.name == "bash" else f"\n\n{RUN_GUIDE}"  # the session's own instructions tell it of bash
        return f"{self.tools.instructions()}{guide}"


def checking(tools: ToolSet) -> ToolSet:
    """Return `tools`, with run when the session's working directory is in RUN_VARIABLE: in read or write mode; or
    with bash, when BASH_VARIABLE says how many seconds a command may take: in full mode in the sandbox.
    """
    folder = os.environ.get(RUN_VARIABLE)
    return Checking(tools, Path(folder), int(os.environ.get(BASH_VARIABLE) or 0)) if folder else tools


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
    F9 AI's resources without a board, as `f9-ai mcp` serves them; with `parallel`, its tool calls at once, as
    `f9-ai mcp` does for the agents of a client that share it, such as opencode's.
    """

    def __init__(self, tools: ToolSet, parallel: bool = False) -> None:
        self.tools = tools
        self.parallel = parallel
        self.client_roots = False  # whether the client has roots to give
        self._roots: list[Path] | None = None  # as the client last gave them
        self._asked = 0
        self._stdout: TextIO | None = None
        self._events: queue.Queue[tuple[str, Any]] = queue.Queue()  # a line of the client, its end, a call done
        self._pending: deque[str] = deque()  # what the client sent while a tool call ran, answered after it
        self._running: Any = None  # the id of the tool call whose answer the next ones wait for
        self._changed = threading.Condition()  # of what follows, which a tool call waits on for the client
        self._answers: dict[str, Any] = {}  # the client's answers to this server's requests, by their id
        self._working: set[Any] = set()  # the tool calls whose thread runs, by their id
        self._cancelled: set[Any] = set()  # those of them the client cancelled
        self._ended = False  # the client closed stdin
        self._writing = threading.Lock()
        self._local = threading.local()  # the id of the call a thread runs
        self.client_name = ""  # the client's, as it said at its start, such as Visual Studio Code
        self.session: Session | None = None  # a user's own server's, which the daemon hears of

    def roots(self) -> list[Path]:
        """Return the client's roots, the folders it works in, such as VS Code's workspace folder: asked for once, and
        again when they change; [] when it has none to give.
        """
        if self._roots is not None:
            return self._roots
        if not self.client_roots or self._stdout is None:
            self._roots = []
            return self._roots
        answer = self._request("roots", "roots/list")
        if answer is None and (self.cancelled() or self._ended):
            return []  # asked again at the next call
        found = []
        for root in (answer or {}).get("roots") or []:
            parsed = urlparse(str(root.get("uri") or ""))
            path = Path(unquote(parsed.path))
            if parsed.scheme in ROOT_SCHEMES and path.is_dir():
                found.append(path)
        self._roots = found
        return found

    def _request(self, kind: str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Send request `method` to the client, with `params`, and return its result: None when it is none, or the
        tool call that asks is cancelled, or the client leaves, first.
        """
        call = getattr(self._local, "call", None)
        with self._changed:
            self._asked += 1
            ident = f"f9-ai-{kind}-{self._asked}"
        request: dict[str, Any] = {"jsonrpc": "2.0", "id": ident, "method": method}
        if params is not None:
            request["params"] = params
        self._send(request)
        with self._changed:
            self._changed.wait_for(lambda: ident in self._answers or call in self._cancelled or self._ended)
            found = self._answers.pop(ident, None)
        result = found.get("result") if isinstance(found, dict) else None
        return result if isinstance(result, dict) else None

    def cancelled(self) -> bool:
        """Return whether the client cancelled the tool call that this thread runs."""
        with self._changed:
            return getattr(self._local, "call", None) in self._cancelled

    def _send(self, message: dict[str, Any]) -> None:
        assert self._stdout is not None  # noqa: S101  only while it serves
        with self._writing:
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
            try:
                text = self.tools.call(name, json.dumps(params.get("arguments") or {}))
            except Exception as e:  # noqa: BLE001  one failing call must not end the session
                text = f"Error: {type(e).__name__}: {e}"
            result = {"content": [{"type": "text", "text": text}], "isError": text.startswith("Error")}
            if self.session is not None:
                self.session.called(name)
        elif method == "ping":
            result = {}
        else:
            return {"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32601, "message": f"No method {method}."}}
        return {"jsonrpc": "2.0", "id": request["id"], "result": result}

    def serve(self, stdin: TextIO, stdout: TextIO) -> None:
        """Answer requests from `stdin` on `stdout` until stdin closes, in their order, or a tool call while others
        run with `parallel`: a tool call in a thread of its own, while this one hears the client's answers to what the
        call asks it, and its cancel.
        """
        self._stdout = stdout
        threading.Thread(target=self._read, args=(stdin,), daemon=True, name="mcp-stdin").start()
        # The answers still due are sent before it ends: those of cancelled calls never are.
        while not (self._ended and self._running is None and not self._pending and self._working <= self._cancelled):
            if self._running is None and self._pending:
                self._take(self._pending.popleft())
                continue
            kind, item = self._events.get()
            if kind == "line":
                self._take(item)
            elif kind == "done":
                self._done(*item)
            else:
                with self._changed:
                    self._ended = True
                    self._changed.notify_all()
        if self.session is not None:
            self.session.closed()

    def _read(self, stdin: TextIO) -> None:
        """Pass on what the client sends, a line at a time, then the end of stdin."""
        try:
            for line in iter(stdin.readline, ""):
                self._events.put(("line", line))
        finally:  # a stdin that fails ends the session too
            self._events.put(("end", None))

    def _take(self, line: str) -> None:
        """Answer `line` of the client, or keep it for after the tool call that runs, unless `parallel`: the client's
        answers to this server's requests, and a cancel, are taken at once.
        """
        if not line.strip():
            return
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            self._send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "The request is not JSON."}})
            return
        if isinstance(message, dict) and "id" in message and "method" not in message:  # an answer to this server
            with self._changed:
                self._answers[str(message["id"])] = message
                self._changed.notify_all()
            return
        if isinstance(message, dict) and message.get("method") == "notifications/cancelled":
            call = (message.get("params") or {}).get("requestId")
            with self._changed:
                if call in self._working:
                    self._cancelled.add(call)
                    self._changed.notify_all()
            if call == self._running:
                self._running = None  # the next ones go on: its answer is never sent
            return
        if self._running is not None:
            self._pending.append(line)
            return
        if isinstance(message, dict) and message.get("method") == "tools/call" and "id" in message:
            if not self.parallel:
                self._running = message["id"]
            with self._changed:
                self._working.add(message["id"])
            threading.Thread(target=self._work, args=(message,), daemon=True, name="mcp-call").start()
            return
        response = self.answer(message)
        if response is not None:
            self._send(response)

    def _work(self, request: dict[str, Any]) -> None:
        """Run tool call `request`, in a thread of its own, and hand its answer to the loop of `serve`."""
        self._local.call = request["id"]
        response = None
        try:
            response = self.answer(request)
        finally:  # the loop waits for it, whatever happened
            self._events.put(("done", (request["id"], response)))

    def _done(self, call: Any, response: dict[str, Any] | None) -> None:
        """Send the answer `response` of tool call `call`, unless the client cancelled it."""
        with self._changed:
            self._working.discard(call)
            cancelled = call in self._cancelled
            self._cancelled.discard(call)
        if call == self._running:
            self._running = None
        if response is not None and not cancelled:
            self._send(response)


def main(argv: list[str]) -> int:
    """Serve the board tools of task `argv[1]` of the swarm in directory `argv[0]`, or the Admin's tools with `admin`;
    or with `sources` alone, the shared sources of a user's subagent, with its token, through its runner.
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
    the code base, and ATLAS Search, Indico, GitLab and CDS as its user sees them, on their runner, with their token;
    and the forum of its review, when its agents talk.
    """
    reads, indico, gitlab, cds = relayed(client)
    kind = TalkTools if FORUM_VARIABLE in os.environ else ResourceTools
    sources = kind(Path.cwd(), "none", ToolsConfig(), client, reads)
    sources.indico = indico
    sources.gitlab = gitlab
    sources.cds = cds
    sources.paths = True  # its Claude session reads the base's files where they are
    return sources


def tools_of(directory: Path, which: list[str], client: Any) -> SwarmTools | AdminTools:
    """Return the tools to serve: the Admin's, or those of task `which[0]`. With its worktree and branch after it, the
    work there is committed before each post and the report, as for a local agent.
    """
    if which[0] == ADMIN_SERVER:
        return AdminTools(client)
    task = client.get(f"/api/tasks/{int(which[0])}")
    checkout = Path(client.get("/api/state")["workdir"])
    reads, indico, gitlab, cds = relayed(client)  # as the owner of its subforum sees them, on their runner
    tools = SwarmTools(
        checkout, "none", ToolsConfig(), client, task, atlas=reads, indico=indico, gitlab=gitlab, cds=cds
    )
    tools.paths = True  # its Claude session reads the base's files where they are
    if len(which) == 3:
        changes = Changes(checkout, directory, task, client.get("/api/me")["name"], Path(which[1]), which[2])
        tools.before_report = changes.for_report
        tools.before_post = changes.for_post
    return tools


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
