"""ATLAS Search for the agents: the ATLAS OpenSearch knowledge base of ATLAS's documents, papers, meetings, code and
tickets, for ATLAS members alone, through the MCP server of the UChicago Analysis Facility.

Each user who adds it at `f9-swarm login` keeps a personal access token in their private folder. An agent gets its
read-only tools when the owner of its subforum added it, and the runner that runs it belongs to a user who added it
too, whose token it uses: nobody's token serves someone who did not.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

PROTOCOL = "2025-06-18"  # the version of MCP the client asks for; it speaks the one the server answers
CLIENT = {"name": "f9-swarm", "version": "1"}
TOOLS = ["aos_describe", "aos_search", "aos_inspect", "aos_aggregate"]  # read-only, with no side effects
SERVER = "atlas"  # the name of the server in a Claude session: its tools are mcp__atlas__<tool>
OPEN_SECONDS = 15.0  # how long a task waits for the server at its start, before it goes on without it


class McpError(RuntimeError):
    """The MCP server refused a request, did not answer, or answered against the protocol."""


@dataclass
class AtlasConfig:
    """ATLAS Search through an MCP server, from the `atlas` section of the config."""

    url: str = "https://mcp.af.uchicago.edu/mcp/"  # the MCP server, over streamable HTTP
    tokens: str = "https://mcp-portal.af.uchicago.edu/tokens/"  # where a user mints a personal access token
    token_file: str = "atlas-mcp.token"  # noqa: S105  the name of the token's file in cern.private_dir
    tools: list[str] = field(default_factory=lambda: list(TOOLS))  # the server's tools the agents get
    timeout: float = 60.0  # seconds a request may take

    def __post_init__(self) -> None:
        self.url = str(self.url)
        self.tokens = str(self.tokens)
        self.token_file = str(self.token_file)
        if not self.token_file or "/" in self.token_file:
            raise ValueError(f"atlas.token_file must be a file name, in cern.private_dir, got {self.token_file!r}.")
        if not self.url.startswith(("https://", "http://127.0.0.1:")):
            raise ValueError(f"atlas.url must be an https URL, got {self.url!r}.")
        if not isinstance(self.tools, list) or not self.tools or not all(isinstance(name, str) for name in self.tools):
            raise ValueError(f"atlas.tools must be a list of the server's tool names, got {self.tools!r}.")
        self.timeout = float(self.timeout)
        if self.timeout <= 0:
            raise ValueError("atlas.timeout must be positive.")

    def token_path(self, private: Path) -> Path:
        """Return the path of the token in the private folder `private`."""
        return private / self.token_file

    def token(self, private: Path) -> str | None:
        """Return the token of the user this runs as, None when they did not add ATLAS Search."""
        path = self.token_path(private)
        found = path.read_text().strip() if path.is_file() else ""
        return found or None


class McpClient:
    """A session with an MCP server over streamable HTTP: JSON-RPC requests, each answered in JSON or as server-sent
    events, with a bearer token.
    """

    def __init__(self, url: str, token: str, timeout: float) -> None:
        self.url = url
        self.timeout = timeout
        self.headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
        self.last = 0  # the id of the last request

    def open(self) -> None:
        """Start the session: the client and the server agree on the protocol."""
        found = self.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": CLIENT})
        self.headers["MCP-Protocol-Version"] = str(found.get("protocolVersion") or PROTOCOL)
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, None)

    def tools(self) -> list[dict[str, Any]]:
        """Return the tools of the server, each with its name, description and inputSchema."""
        found: list[dict[str, Any]] = []
        cursor = None
        while True:
            page = self.request("tools/list", {"cursor": cursor} if cursor else {})
            found.extend(page.get("tools") or [])
            cursor = page.get("nextCursor")
            if not cursor:
                return found

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        """Return the text that tool `name` answers with `arguments`; raise McpError with it when the tool failed."""
        found = self.request("tools/call", {"name": name, "arguments": arguments})
        texts = []
        for item in found.get("content") or []:
            if item.get("type") == "text":
                texts.append(str(item.get("text", "")))
        if not texts and found.get("structuredContent") is not None:
            texts.append(json.dumps(found["structuredContent"]))
        text = "\n".join(texts)
        if found.get("isError"):
            raise McpError(text or f"{name} failed.")
        return text

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Send request `method` with `params`, and return its result."""
        self.last += 1
        answer = self._post({"jsonrpc": "2.0", "id": self.last, "method": method, "params": params}, self.last)
        if answer is None:
            raise McpError(f"{self.url} gave no answer to {method}.")
        if "error" in answer:
            error = answer["error"]
            raise McpError(f"{method}: {error.get('message') if isinstance(error, dict) else error}")
        return dict(answer.get("result") or {})

    def _post(self, message: dict[str, Any], wanted: int | None) -> dict[str, Any] | None:
        """Post `message`, and return the answer whose id is `wanted`, from JSON or from the server-sent events, which
        are read only until it comes.
        """
        try:
            with httpx.stream("POST", self.url, json=message, headers=self.headers, timeout=self.timeout) as response:
                if response.status_code in (401, 403):
                    raise McpError(f"{self.url} refused the token, HTTP {response.status_code}: mint a new one.")
                if response.status_code >= 400:
                    response.read()
                    raise McpError(f"{self.url} answered HTTP {response.status_code}: {response.text[:300]}")
                session = response.headers.get("mcp-session-id")
                if session:
                    self.headers["Mcp-Session-Id"] = session
                if wanted is None:
                    return None
                if response.headers.get("content-type", "").startswith("text/event-stream"):
                    return self._event(response, wanted)
                response.read()
                return self._pick(response.json(), wanted)
        except httpx.HTTPError as e:
            raise McpError(f"{self.url} did not answer: {e}") from e

    def _event(self, response: httpx.Response, wanted: int) -> dict[str, Any] | None:
        """Return the message of id `wanted` among the server-sent events of `response`."""
        data: list[str] = []
        for line in [*response.iter_lines(), ""]:
            if line.startswith("data:"):
                data.append(line[5:].removeprefix(" "))
            elif not line and data:
                found = self._pick(json.loads("\n".join(data)), wanted)
                if found is not None:
                    return found
                data = []
        return None

    @staticmethod
    def _pick(found: Any, wanted: int) -> dict[str, Any] | None:
        """Return the message of id `wanted` in `found`, a message or a batch of them."""
        for message in found if isinstance(found, list) else [found]:
            if isinstance(message, dict) and message.get("id") == wanted:
                return message
        return None


class AtlasTools:
    """The read-only tools of ATLAS Search that an agent gets, as the server describes them, and their calls."""

    def __init__(self, client: McpClient, specs: dict[str, tuple[str, dict[str, Any]]]) -> None:
        self.client = client
        self.specs = specs  # by name: the description and the JSON schema of the arguments

    @classmethod
    def connect(cls, settings: AtlasConfig, token: str) -> "AtlasTools":
        """Open a session with the server, as the user of `token`, and keep those of its tools that `settings`
        names: none of the others, such as those that submit jobs.
        """
        client = McpClient(settings.url, token, min(settings.timeout, OPEN_SECONDS))
        client.open()
        specs: dict[str, tuple[str, dict[str, Any]]] = {}
        for tool in client.tools():
            if tool.get("name") in settings.tools:
                schema = tool.get("inputSchema") or {"type": "object", "properties": {}}
                specs[str(tool["name"])] = (str(tool.get("description") or ""), schema)
        client.timeout = settings.timeout  # a search may take longer than the start
        return cls(client, specs)

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        """Return what tool `name` answers with `arguments`."""
        if name not in self.specs:
            raise McpError(f"{name} is no tool of ATLAS Search here.")
        return self.client.call(name, arguments)


def claude_server(settings: AtlasConfig, token: str) -> dict[str, Any]:
    """Return the entry of ATLAS Search in the MCP config of a Claude session, with the token in a header: the file
    is its owner's alone, as a command line would show it to everyone.
    """
    return {"type": "http", "url": settings.url, "headers": {"Authorization": f"Bearer {token}"}}
