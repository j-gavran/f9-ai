"""ATLAS Search for the agents: the ATLAS OpenSearch knowledge base of ATLAS's documents, papers, meetings, code and
tickets, for ATLAS members alone, through the MCP server of the UChicago Analysis Facility.

Each user who adds it at `f9-swarm login` keeps a personal access token in their private folder, and it serves their
work alone: their own sessions, and the agents of their subforums and their subagents, wherever these run, whose
calls go through the daemon to that user's runner, which makes them with the token.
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
PASSAGE_CHARS = 800  # of the best passage of a hit of aos_search: aos_inspect reads the whole record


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
        ident = self.last  # its own, while other threads send theirs
        answer = self._post({"jsonrpc": "2.0", "id": ident, "method": method, "params": params}, ident)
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


def compact(name: str, text: str) -> str:
    """Return the answer `text` of tool `name` of ATLAS Search in plain lines, without the wrapping of its search
    engine, which takes over half of it: the hits of aos_search, and the record of aos_inspect. Any other answer, and
    one of a shape the server did not use before, comes as it is.
    """
    try:
        found = json.loads(text)
    except json.JSONDecodeError:
        return text
    try:
        if name == "aos_search":
            return hits_text(found)
        if name == "aos_inspect":
            return record_text(found)
    except (KeyError, IndexError, TypeError, AttributeError, ValueError):
        pass  # a new shape: the answer as it came is still right
    return text


def hits_text(found: dict[str, Any]) -> str:
    """Return the hits of aos_search, each with its title, where it is from, its id and url, and its best passage."""
    hits = found["hits"]
    total = found.get("total") or {}
    count = f"{'over ' if total.get('relation') == 'gte' else ''}{total['value']}" if "value" in total else "?"
    lines = [f"{len(hits)} of {count} records:"]
    for number, hit in enumerate(hits, 1):
        fields = dict(hit["_source"])
        title, url = fields.pop("title", ""), fields.pop("url", "")
        about = ", ".join(
            str(value) for value in fields.values() if isinstance(value, str | int | float) and value != ""
        )
        lines.append(f"{number}. {title} [{about}] id: {hit['_id']}")
        if url:
            lines.append(f"   {url}")
        passages = passages_of(hit)
        if passages:
            passage = passages[0][1]  # the best: the engine gives them by how well they match
            lines.append(f"   {passage[: PASSAGE_CHARS - 3]}..." if len(passage) > PASSAGE_CHARS else f"   {passage}")
    return "\n".join(lines)


def record_text(found: list[dict[str, Any]]) -> str:
    """Return the record of aos_inspect: its fields, its passages in their order, and its relations to others."""
    hit = found[0]["hits"]["hits"][0]
    fields = dict(hit["_source"])
    lines = [str(fields.pop("title", "")), f"id: {hit['_id']}"]
    for key, value in fields.items():
        if value in ("", None, [], {}):
            continue
        shown = value if isinstance(value, str | int | float) else json.dumps(value, separators=(",", ":"))
        lines.append(f"{key}: {shown}")
    passages = sorted(passages_of(hit))  # in their order in the record
    total = len(passages)  # of the record's: the engine gives a few
    for inner in (hit.get("inner_hits") or {}).values():
        total = max(total, int(((inner.get("hits") or {}).get("total") or {}).get("value") or 0))
    if passages:
        lines.append(f"Passages {len(passages)} of {total}:")
        lines.extend(text for _, text in passages)
    relations = found[1]["hits"]["hits"] if len(found) > 1 else []
    if relations:
        lines.append("Relations:")
    for relation in relations:
        about = dict(relation["_source"])
        kind, target = about.pop("rel_type", "related"), about.pop("dst_id", "")
        rest = ", ".join(f"{key} {value}" for key, value in about.items())
        lines.append(f"- {kind} {target}" + (f" ({rest})" if rest else ""))
    return "\n".join(lines)


def passages_of(hit: dict[str, Any]) -> list[tuple[int, str]]:
    """Return the passages of `hit` that the search engine gave, as it gave them, each with its place in the record
    and on one line.
    """
    found = []
    for inner in (hit.get("inner_hits") or {}).values():
        for passage in (inner.get("hits") or {}).get("hits") or []:
            text = " ".join(str(passage["_source"].get("text") or "").split())
            if text:
                found.append((int((passage.get("_nested") or {}).get("offset", 0)), text))
    return found
