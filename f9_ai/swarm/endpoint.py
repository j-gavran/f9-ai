"""Your runner's endpoint: F9 AI's models behind OpenAI's and Anthropic's APIs on 127.0.0.1 of your machine, for
`f9-ai chat`, Claude Code, and the assistants of VS Code, used the classical way, without a board.

A request names a model of F9 AI. A local one starts on a free GPU of the pcs when it is not up, as for
`f9-ai run`, and the request goes to its server through the ssh tunnel: llama.cpp speaks both APIs. One of the
CERN AI Gateway gets the request through the eduVPN tunnel, as OpenAI's, which Anthropic's become on the way: on
your own key, or, when your runner has none, on the key of a pledge with room, whose runner answers it and the daemon
relays it, in your fair share. A Claude model is not served here: a Claude login serves Claude Code alone, so
`f9-ai chat` runs Claude on your own login, and agents on Claude run whole on the runners of its pledges.

Only you reach it: it answers a connection of your own user on this machine, such as VS Code's or your editor's,
whatever key it gives; another user's needs your key, from the file that `endpoint_file` names, in your private
folder, as a bearer token or Anthropic's x-api-key.
"""

import contextlib
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import select
import socket
import threading
import time
from collections.abc import Callable, Iterable, Iterator, MutableMapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol

import httpx
import openai

from f9_ai.agents.model import Reply, stream_reply
from f9_ai.agents.runs import Run, RunStore
from f9_ai.cern.gateway import CernModel, GatewayError, api_key, proxy_url
from f9_ai.compute.hosts import (
    MOVE_SECONDS,
    Aborted,
    Host,
    HostUnavailable,
    LocalModel,
    Server,
    choose_server,
    free_slot,
)
from f9_ai.config import Config, Model, nearest_effort
from f9_ai.log import logger
from f9_ai.swarm.allocations import hosts_for, taken_out, why_out
from f9_ai.swarm.board import client_name
from f9_ai.swarm.client import HubError
from f9_ai.swarm.specs import slots
from f9_ai.swarm.translate import (
    called_tools,
    count_tokens,
    from_openai,
    normalized,
    stop_of,
    stream_events,
    text_of,
    to_openai,
    usage_of,
)

ENDPOINT_FILE = "endpoint.json"  # the port and key of your endpoint, in your private folder
TRIES = 20  # ports tried from the configured one, when another user's runner on the machine has it
READ_SECONDS = 1800.0  # a long answer of a slow model
PATIENCE = 900.0  # seconds a request waits for its turn at a local model, in its user's fair share
# How long a client of the endpoint waits for an answer to begin, in ms: longer than a turn's wait and a model's
# load together, which the endpoint bounds itself. A client that gives up sooner asks again while its first
# request still waits, and each holds a slot of the model.
ANSWER_WAIT_MS = 3_600_000
ANTHROPIC = ("/v1/messages", "/v1/messages/count_tokens")
OPENAI = ("/v1/chat/completions", "/v1/completions")
COUNT = "/v1/messages/count_tokens"  # an estimate, which no model makes
WHOLE_BYTES = 4_000_000  # of an answer that is no stream, the first bytes, where it says what it used
AGENT = "f9-ai"  # the User-Agent of f9-ai's own requests, such as those of `f9-ai run`
HOST_HEADER = "X-F9-AI-Host"  # the pc a request asks its local model on, as `f9-ai run --host` does
ADMIN_HEADER = "X-F9-AI-Admin"  # the subforum of a request of its Admin's session, which meters what it uses itself
REPLY_TOKENS = 16_384  # the most a reply of a local model takes: Claude Code keeps that much of the window free
# Claude Code's tools that no model of the endpoint runs: Anthropic's own search, on its servers.
NO_ENDPOINT = ("WebSearch",)
QUIET_SECONDS = 300.0  # a conversation holds its slot this long after an answer that calls tools: they run
FORGET_SECONDS = 3600.0  # a conversation quiet this long is forgotten: should it go on, it is placed as a new one
ENDED = re.compile(rb'"(?:stop|finish)_reason":\s*"')  # a line of a stream that says why its answer ended


TCP_TABLES = (Path("/proc/net/tcp"), Path("/proc/net/tcp6"))  # every connection of this machine, with its user


def peer_uid(table: str, client: int, server: int) -> int | None:
    """Return the user of the connection from local port `client` to port `server` in a `/proc/net/tcp` table, its
    client's side: whoever connected; None when it is not there.
    """
    for line in table.splitlines():
        fields = line.split()
        # fields[1] and fields[2] are the local and remote addresses as HEXIP:HEXPORT, fields[3] the state, 01 is
        # ESTABLISHED, fields[7] the uid.
        if len(fields) < 8 or fields[3] != "01":
            continue
        try:
            local, remote = (int(address.rsplit(":", 1)[1], 16) for address in fields[1:3])
        except (ValueError, IndexError):
            continue
        if local == client and remote == server:
            return int(fields[7])
    return None


def tcp_tables() -> str:
    """Return the connections of this machine, as /proc has them."""
    found = []
    for table in TCP_TABLES:
        with contextlib.suppress(OSError):
            found.append(table.read_text())
    return "\n".join(found)


def endpoint_file(config: Config) -> Path:
    """Return the file of your endpoint's port and key, in your private folder."""
    return config.cern.private() / ENDPOINT_FILE


def endpoint_of(config: Config) -> dict[str, Any] | None:
    """Return the port, key and process of your endpoint, as your runner wrote them; None without a runner that
    serves one.
    """
    try:
        found = json.loads(endpoint_file(config).read_text())
    except (OSError, ValueError):
        return None
    try:
        os.kill(int(found["pid"]), 0)
    except (ProcessLookupError, KeyError, ValueError):
        return None
    except PermissionError:
        pass
    return dict(found)


def endpoint_env(found: dict[str, Any]) -> dict[str, str]:
    """Return the environment of Claude Code on your runner's endpoint `found`, as `endpoint_of` gives it, in place of
    Anthropic's API.
    """
    return {
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{found['port']}", "ANTHROPIC_AUTH_TOKEN": str(found["key"]),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",  # nothing else goes to Anthropic
        "API_TIMEOUT_MS": str(ANSWER_WAIT_MS),  # a model may take minutes to load
    }  # fmt: skip


def on_endpoint(
    env: MutableMapping[str, str], found: dict[str, Any], model: Model, small: Model, tokens: int | None
) -> None:
    """Point Claude Code's environment `env` at your runner's endpoint `found`, as `endpoint_of` gives it, in place of
    your own Claude: on F9 AI's `model`, and `small` for its quick tasks, compacting in time with a window of `tokens`
    when known.
    """
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_CUSTOM_HEADERS"):  # your own Claude's, which would win
        env.pop(name, None)
    env.update(endpoint_env(found))
    env.update({
        "ANTHROPIC_MODEL": model.name,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model.name,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model.name,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": small.name,
        "CLAUDE_CODE_SUBAGENT_MODEL": model.name,
        "ENABLE_TOOL_SEARCH": "false",  # every tool at once: only Anthropic's API loads a tool later
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",  # nor the fields of its betas, which the models lack
        # The claude.ai connectors need your claude.ai login, which the endpoint's key stands in for here: off,
        # without Claude Code's warning that they are.
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false",
    })  # fmt: skip
    if tokens is not None:  # Claude Code knows no window of F9 AI's names: it compacts in time with it
        env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(tokens)
        if isinstance(model, LocalModel):  # a request holds few tokens: Claude Code keeps less free, needs fewer
            env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] = str(min(REPLY_TOKENS, tokens // 4))


def chat_models(config: Config) -> list[Model]:
    """Return the models the endpoint serves: the local chat models, and those of the CERN AI Gateway."""
    found: list[Model] = []
    for model in config.models.values():
        if (isinstance(model, LocalModel) and model.kind == "chat") or isinstance(model, CernModel):
            found.append(model)
    return found


def default_model(config: Config) -> Model | None:
    """Return the model a request gets that names none the endpoint knows: the first of `agent.models` it serves."""
    served = {model.name: model for model in chat_models(config)}
    for name in config.agent.models:
        if name in served:
            return served[name]
    return next(iter(served.values()), None)


def model_named(config: Config, name: str) -> Model | None:
    """Return the model of the endpoint a request names, None for one it has not."""
    found = config.models.get(name)
    return found if found is not None and found in chat_models(config) else None


def asked_effort(path: str, request: dict[str, Any]) -> tuple[str, bool]:
    """Return the effort `request` at `path` asks for, empty for none, and whether it asks for thinking: Claude Code
    says them in output_config.effort and thinking, which it leaves out with thinking off; an OpenAI client in
    reasoning_effort, where none turns it off.
    """
    if path in ANTHROPIC:
        effort = str((request.get("output_config") or {}).get("effort") or "")
        return effort, (request.get("thinking") or {}).get("type") in ("adaptive", "enabled")
    effort = str(request.get("reasoning_effort") or "")
    return ("", False) if effort == "none" else (effort, True)


def efforts_of(model: Model) -> list[str]:
    """Return the efforts a request may ask `model` for: a CERN model's, a local one's that has a default, else none,
    as one without a default thinks as its chat template likes.
    """
    if isinstance(model, CernModel) or (isinstance(model, LocalModel) and model.effort is not None):
        return model.efforts
    return []


def effort_of(model: LocalModel | CernModel, asked: str) -> str | None:
    """Return the effort `model` answers a request asked at `asked` at: the nearest of its own, else its default."""
    levels = efforts_of(model)
    return nearest_effort(levels, asked) if asked and levels else model.effort


@contextmanager
def answer(
    config: Config,
    model: Model,
    path: str,
    request: dict[str, Any],
    root: str = "",
    slot: int | None = None,
) -> Iterator[tuple[int, str, Iterator[bytes]]]:
    """Yield the answer of `model` to `request` at `path`, made here: its status, its kind and its body as it comes.
    A local model's from its server at `root`, which speaks both APIs, on its `slot` if given; a CERN one's from the
    gateway on this user's key, Anthropic's API translated to OpenAI's.
    """
    timeout = httpx.Timeout(READ_SECONDS, connect=30.0)
    asked, think = asked_effort(path, request)
    if isinstance(model, LocalModel):
        body = {**(normalized(request) if path in ANTHROPIC else request), "model": model.name}
        if path != "/v1/completions":  # a chat, through the model's chat template at the effort it takes
            body.pop("reasoning_effort", None)  # said again as the model takes it, in its template's kwargs
            given = {key: value for key, value in (body.pop("output_config", None) or {}).items() if key != "effort"}
            body.update({"output_config": given} if given else {})
            kwargs = model.chat_template_kwargs(effort_of(model, asked), think)
            kwargs.update(body.get("chat_template_kwargs") or {})
            body.update({"chat_template_kwargs": kwargs} if kwargs else {})
        if path in OPENAI and body.get("stream"):  # its last event says what it used, for F9 AI's books
            body["stream_options"] = {**(body.get("stream_options") or {}), "include_usage": True}
        if slot is not None:
            body["id_slot"] = slot
        with httpx.Client(timeout=timeout) as http, http.stream("POST", f"{root}{path}", json=body) as found:
            yield found.status_code, found.headers.get("Content-Type", "application/json"), found.iter_bytes()
        return
    if not isinstance(model, CernModel):
        raise ValueError(f"{model.name} is no chat model.")
    settings = config.cern
    sent = {"Authorization": f"Bearer {api_key(settings, model)}"}
    proxy = proxy_url(settings)
    if path == "/v1/messages/count_tokens":
        yield 200, "application/json", iter([json.dumps({"input_tokens": count_tokens(request)}).encode()])
        return
    with httpx.Client(proxy=proxy, timeout=timeout) as http:
        if path in OPENAI:
            given = {key: value for key, value in request.items() if key != "reasoning_effort"}
            body = {**given, **model.extra_body(effort_of(model, asked), think), "model": model.id}
            body["max_tokens"] = min(int(body.get("max_tokens") or model.max_tokens), model.max_tokens)
            url = f"{settings.url.rstrip('/')}{path.removeprefix('/v1')}"
            with http.stream("POST", url, json=body, headers=sent) as found:
                yield found.status_code, found.headers.get("Content-Type", "application/json"), found.iter_bytes()
            return
        body = {**to_openai(request, model.id, model.max_tokens), **model.extra_body(effort_of(model, asked), think)}
        url = f"{settings.url.rstrip('/')}/chat/completions"
        if not request.get("stream"):
            found = http.post(url, json=body, headers=sent)
            if found.status_code != 200:
                yield found.status_code, "application/json", iter([found.content])
                return
            yield 200, "application/json", iter([json.dumps(from_openai(found.json(), model.name)).encode()])
            return
        with http.stream("POST", url, json=body, headers=sent) as found:
            if found.status_code != 200:
                yield found.status_code, "application/json", iter([found.read()])
                return
            yield 200, "text/event-stream", stream_events(found.iter_lines(), model.name)


def conversation_key(model: LocalModel, request: dict[str, Any]) -> str:
    """Return the key of the conversation with `model` that `request` goes on: a hash of its start, the system prompt
    and the first turn, which a client sends alike at each of its requests. Every subagent of opencode or Claude Code
    starts its own, though their requests carry the session of the main one. The text counts, not the marks of a
    prompt cache, which move from turn to turn; a prompt without turns, of /v1/completions, goes on one of its own.
    """
    start = [model.name, text_of(request.get("system"))]
    for message in request.get("messages") or []:
        start.append(f"{message.get('role')}: {text_of(message.get('content'))}")
        if message.get("role") != "system":
            break
    return hashlib.sha256(json.dumps(start).encode()).hexdigest()


def window(model: Model, largest: bool = False) -> int | None:
    """Return the context of one request of `model`: of a CERN model, as its config says; of a local one, the
    smallest its server may start with, by the free GPU, or the `largest`, a free GPU's, shared by its slots unless
    they share their memory; None when its args set none.
    """
    if isinstance(model, CernModel):
        return model.context
    if not isinstance(model, LocalModel) or model.context is None:
        return None
    contexts = [model.context, *(context for context, _ in model.fallbacks)]
    found = max(contexts) if largest else min(contexts)
    return found if "--kv-unified" in model.args or "-kvu" in model.args else found // slots(model.args)


def too_long(body: bytes) -> bytes | None:
    """Return llama.cpp's error of a request longer than its slot as Anthropic's API says it, which Claude Code
    knows as a context too full; None for another error.
    """
    text = body.decode(errors="replace")
    if "exceed" not in text or "context" not in text:
        return None
    try:
        found = json.loads(text)
    except ValueError:
        found = {}
    error = found.get("error") if isinstance(found, dict) else None
    error = error if isinstance(error, dict) else {}
    tokens, most = error.get("n_prompt_tokens"), error.get("n_ctx")
    message = "prompt is too long"
    if isinstance(tokens, int) and isinstance(most, int):
        message = f"prompt is too long: {tokens} tokens > {most} maximum"
    return json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": message}}).encode()


class EndpointClient:
    """Chat with a local or CERN model of F9 AI through your runner's endpoint, `found` as `endpoint_of` gives
    it, as `ModelClient` does with a server: a local one's slots leased in your fair share, a CERN one on your key or
    a pledge's.
    """

    def __init__(
        self, found: dict[str, Any], model: Model, max_tokens: int, effort: str | None, timeout: float, host: str = ""
    ) -> None:
        self.spec = model
        self.model = model.name
        self.n_ctx = window(model) or 32768
        self.max_tokens = min(max_tokens, model.max_tokens) if isinstance(model, CernModel) else max_tokens
        self.effort = effort
        self._client = openai.OpenAI(
            base_url=f"http://127.0.0.1:{found['port']}/v1",
            api_key=str(found["key"]),
            timeout=timeout,
            max_retries=0,
            default_headers={"User-Agent": AGENT, **({HOST_HEADER: host} if host else {})},  # on pc `host` alone
        )

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        think: bool = True,
        max_tokens: int | None = None,
        calls: bool = True,
    ) -> Reply:
        """Send `messages` and return the assembled reply, without thinking if not `think`, and, without `calls`,
        with `tools` the model may not call.
        """
        extra: dict[str, Any] = {}
        if isinstance(self.spec, LocalModel):
            kwargs = self.spec.chat_template_kwargs(self.effort, think)
            if kwargs:
                extra["chat_template_kwargs"] = kwargs
        elif isinstance(self.spec, CernModel) and self.effort:
            extra["reasoning_effort"] = self.effort if think or not self.spec.efforts else self.spec.efforts[0]
        limit = max_tokens or self.max_tokens
        return stream_reply(self._client, self.model, messages, tools, limit, extra or None, calls=calls)


def forget(store: RunStore) -> None:
    """Delete the records of `store` that this process made before it restarted itself, as your runner does: they
    would count as places for good, as it keeps its pid.
    """
    for path in store.directory.glob("*.json"):
        try:
            run = store.load(str(path))
        except (OSError, ValueError, TypeError):  # being replaced, or unreadable: it holds no place
            continue
        if run.client == socket.gethostname() and run.pid == os.getpid():
            store.remove(run)


@dataclass
class Conversation:
    """A conversation of the endpoint's requests with a local model, which has a server of its own as an agent's run
    has: its place there counts as a run's while it holds it.
    """

    run: Run  # its place, the pc and the model, in the endpoint's store while it holds it
    server: Server | None = None
    held: bool = False  # its place counts on its server
    asking: int = 0  # its requests answered now
    until: float = 0.0  # when its place frees, by time.monotonic(), once none of its requests is answered
    looks: float = math.inf  # when it looks next for a slot free on another pc
    lock: threading.Lock = field(default_factory=threading.Lock)  # its requests choose its server one at a time
    slot: tuple[str, int, int] | None = None  # the pc, the slot of its server that caches it and its task there
    calls: bool = False  # the answer to its last turn calls tools, which its client runs next


class Places:
    """The servers that the endpoint's conversations with local models go on, chosen as agents' runs choose theirs:
    conversations at once spread over the free slots of a model's pcs, and start a server on a free GPU when none
    has room; each goes on on its own, which caches its transcript.
    """

    def __init__(self, config: Config) -> None:
        self.config = config
        self.store = RunStore(config.state_dir / "endpoint")
        self.conversations: dict[str, Conversation] = {}
        self.lock = threading.Lock()
        forget(self.store)

    def hosts(self, model: LocalModel, found: dict[str, Any], host: str = "") -> list[Host]:
        """Return the pcs a server of `model` may start on now: those not out of the model, by `found`, the pcs out
        as the daemon says, as for an agent's server; pc `host` alone if asked, and why not when it is out now.
        """
        hosts = hosts_for(self.config, model.name, found.get("out") or {})
        if not host:
            return hosts
        if host in self.config.swarm.skip_hosts or host not in {known.name for known in self.config.make_hosts()}:
            raise ValueError(f"{host} is no pc of F9 AI.")
        if taken_out(found.get("out") or {}, host, model.name):
            raise HostUnavailable(f"{why_out(found, host, model.name)}: ask on another pc, or on none")
        return [known for known in hosts if known.name == host]

    @contextmanager
    def place(
        self,
        model: LocalModel,
        found: dict[str, Any],
        key: str,
        tools: bool,
        host: str = "",
        gone: Callable[[], bool] | None = None,
    ) -> Iterator[Server]:
        """Yield the server of conversation `key` with `model` that answers its request, which offers `tools` or none:
        on a pc not out of the model by `found`, or on pc `host` alone if asked, waiting while it loads unless `gone`
        says the client hung up, when Aborted comes instead. After an answer that calls tools, as
        `served` keeps it, the conversation holds its place until it has been quiet for QUIET_SECONDS, while its
        client runs them; after any other, such as a subagent's last, it frees it at once. A request that brings
        no answer, such as one that failed or one that counts tokens, leaves it as it was. One whose client hung
        up while its server loads holds its place there as long: a client that gave up asks again, and waits for
        that server rather than start another.
        """
        hosts = self.hosts(model, found, host)
        conversation = self.conversation(model, key)
        aborted = False
        try:
            try:
                server = self.server(model, hosts, conversation, tools, gone)
            except Aborted:
                aborted = True
                raise
            yield server
        finally:
            with self.lock:
                conversation.asking -= 1
                if not conversation.asking:
                    waits = conversation.calls or (aborted and conversation.held)
                    conversation.until = time.monotonic() + (QUIET_SECONDS if waits else 0.0)

    def conversation(self, model: LocalModel, key: str) -> Conversation:
        """Return conversation `key` with `model`, a new one the first time, as one more of its requests is answered:
        the places of the others that have been quiet long enough free, and those quiet for FORGET_SECONDS are
        forgotten.
        """
        now = time.monotonic()
        with self.lock:  # its record goes before any new request of it can place it again
            for name, other in list(self.conversations.items()):
                if other.asking or other.until > now:
                    continue
                if other.held:
                    self.store.remove(other.run)
                    other.held = False
                if now - other.until >= FORGET_SECONDS:
                    del self.conversations[name]
            found = self.conversations.get(key)
            if found is None:
                run = Run.new(f"A conversation of the endpoint with {model.name}", "none", Path.home(), "")
                run.client = socket.gethostname()
                run.pid = os.getpid()
                found = self.conversations[key] = Conversation(run)
            found.asking += 1
            return found

    def server(
        self,
        model: LocalModel,
        hosts: list[Host],
        conversation: Conversation,
        tools: bool,
        gone: Callable[[], bool] | None = None,
    ) -> Server:
        """Return the server `conversation` goes on with `model`, on a pc of `hosts`, for a request with `tools` or
        without: its own while it holds its place and the server answers there, or one with a free slot on another
        pc when others crowd it; else one chosen as a run chooses, its pc of before first, whose server may still
        cache its transcript. A request without tools holds no place, and starts no server while one answers or
        loads for you: a session's first request and the one for its title, at once, start one server between them.
        Aborted when `gone` says the client hung up while a server loads.
        """
        with conversation.lock:  # no other thread touches it meanwhile: it is asking, the sweep leaves it alone
            server = conversation.server
            if conversation.held and server is not None and server.host.name in {known.name for known in hosts}:
                try:
                    server.ensure(abort=gone)
                    return self.move(model, hosts, conversation, server)
                except HostUnavailable as e:
                    logger.info(f"The endpoint's {model.name} on {server.host.name} is gone, another is chosen: {e}")
            if conversation.held:  # placed anew, its record comes again with its new pc
                self.store.remove(conversation.run)
                conversation.held = False
            conversation.server = None
            try:
                conversation.server = choose_server(hosts, model, conversation.run, self.store, gone, join=not tools)
            except Aborted:  # its server loads on: the place it was given stays, for the client's next try
                if tools:
                    for known in hosts:
                        if known.name == conversation.run.host:
                            conversation.server = known.servers[model.name]
                            conversation.held = True
                            conversation.looks = time.monotonic() + MOVE_SECONDS
                raise
            except Exception:
                self.store.remove(conversation.run)  # placed on a pc whose server then failed
                raise
            if not tools:
                return conversation.server
            conversation.held = True
            conversation.looks = time.monotonic() + MOVE_SECONDS  # placed anew: it may take turns there
            return conversation.server

    def slot(self, key: str, server: Server) -> int | None:
        """Return the slot of `server` that the next request of conversation `key` asks for, the one that caches its
        transcript while it is idle; None for llama.cpp to choose, see Server.slot_for.
        """
        with self.lock:
            conversation = self.conversations.get(key)
            last = conversation.slot if conversation is not None else None
        if last is None or last[0] != server.host.name:
            return None
        return server.slot_for((last[1], last[2]))

    def served(self, key: str, server: Server, usage: dict[str, int], calls: bool) -> None:
        """Keep what the request of conversation `key` that just ended on `server` tells: whether its answer `calls`
        tools, which holds the conversation's place while its client runs them, and the slot that served it, which
        `usage`, the tokens it used, tells, see Server.slot_served.
        """
        with self.lock:
            conversation = self.conversations.get(key)
        if conversation is None:
            return
        conversation.calls = calls
        read = sum(usage.get(name, 0) for name in ("input_tokens", "cache_read_input_tokens"))
        found = server.slot_served(read + usage.get("cache_creation_input_tokens", 0), usage.get("output_tokens", 0))
        conversation.slot = None if found is None else (server.host.name, *found)

    def move(self, model: LocalModel, hosts: list[Host], conversation: Conversation, server: Server) -> Server:
        """Return the server `conversation` goes on: `server`, or one with a free slot on another pc when the other
        conversations crowd its slots, see free_slot; looked for a minute after it was placed, then every minute
        until it has a slot of its own, as an agent's run does.
        """
        if time.monotonic() < conversation.looks:
            return server
        conversation.looks = time.monotonic() + MOVE_SECONDS  # a look that fails is tried again in a minute
        try:
            found, turns = free_slot(hosts, model, conversation.run, self.store, server)
        except Exception as e:  # noqa: BLE001  it goes on where it is
            logger.info(f"The endpoint's conversation stays on {server.host.name}: {e}")
            return server
        if not turns:
            conversation.looks = math.inf
        conversation.server = found
        return found


class Metered:
    """What an answer used and why it ended, found as it passes: the lines of a stream that say it, or the start of
    a whole answer.
    """

    def __init__(self) -> None:
        self.found: list[bytes] = []
        self.stream = False

    def watch(self, chunks: Iterable[bytes], kind: str) -> Iterator[bytes]:
        """Yield `chunks`, an answer of `kind`, keeping what says what it used and why it ended."""
        self.stream = "event-stream" in kind
        tail, kept = b"", 0
        for chunk in chunks:
            if self.stream:
                lines = (tail + chunk).split(b"\n")
                tail = lines.pop()
                self.found.extend(line for line in lines if b'"usage"' in line or ENDED.search(line))
            elif kept < WHOLE_BYTES:
                self.found.append(chunk)
                kept += len(chunk)
            yield chunk
        if self.stream and (b'"usage"' in tail or ENDED.search(tail)):
            self.found.append(tail)

    def usage(self) -> dict[str, int]:
        """Return the tokens the answer used, as Anthropic's API names them; none it does not say."""
        return usage_of((b"\n" if self.stream else b"").join(self.found))

    def stop(self) -> str:
        """Return why the answer ended, as Anthropic's API names it, such as tool_use; empty when it does not say."""
        return stop_of((b"\n" if self.stream else b"").join(self.found))


class Leases(Protocol):
    """Your runner, which asks the daemon's pool for the slots of local models, and for the pledges of the others,
    in your fair share, relays the answers they make, and tells the daemon what your requests used.
    """

    def lease(self, model: str) -> dict[str, Any]: ...

    def release(self, key: str) -> None: ...

    def route(self, model: str) -> dict[str, Any]: ...

    def relay(
        self, lease: str, model: str, path: str, request: dict[str, Any], client: str, metered: bool = False
    ) -> AbstractContextManager[tuple[int, str, Iterator[bytes]]]: ...

    def used(self, model: str, client: str, usage: dict[str, int], seconds: float, tools: dict[str, int]) -> None: ...

    def out(self) -> dict[str, Any]: ...


class Endpoint(ThreadingHTTPServer):
    """The endpoint: on 127.0.0.1 of your machine, for your key alone; its requests to local models in your fair
    share, by the leases of `leases`, your runner, when it has one.
    """

    daemon_threads = True

    def __init__(self, config: Config, key: str, port: int, leases: Leases | None = None) -> None:
        super().__init__(("127.0.0.1", port), EndpointHandler)
        self.config = config
        self.key = key
        self.places = Places(config)
        self.leases = leases

    def take(self, model: str, gone: Callable[[], bool]) -> str | None:
        """Return a lease of a slot of local `model` from the daemon's pool, waiting for your turn in your fair share;
        None without leases. HostUnavailable when your turn does not come in PATIENCE seconds, Aborted when `gone`
        says the client hung up meanwhile.
        """
        if self.leases is None:
            return None
        deadline = time.monotonic() + PATIENCE
        while True:
            try:
                answer = self.leases.lease(model)
            except HubError as e:  # such as the daemon's restart: a moment later
                logger.info(f"The daemon gives no lease of {model} now: {e}")
                answer = {"wait": 5.0}
            if answer.get("lease"):
                return str(answer["lease"])
            if time.monotonic() >= deadline:
                raise HostUnavailable(f"your turn at {model} did not come in {PATIENCE / 60:.0f} minutes: it is busy")
            if gone():
                raise Aborted(f"Stopped waiting for a turn at {model}: the client hung up.")
            time.sleep(float(answer.get("wait") or 3.0))

    def out(self) -> dict[str, Any]:
        """Return the pcs out of models now, as your runner last heard from the daemon; none without a runner."""
        return self.leases.out() if self.leases is not None else {}

    def route(self, model: str) -> str | None:
        """Return the lease of a pledger's runner that answers a request to CERN `model` for you, waiting for your
        turn in your fair share; None when your own key does, as without leases.
        """
        if self.leases is None:
            return None
        deadline = time.monotonic() + PATIENCE
        while True:
            try:
                found = self.leases.route(model)
            except HubError as e:  # such as the daemon's restart: a moment later
                logger.info(f"The daemon routes no request to {model} now: {e}")
                found = {"wait": 5.0}
            if found.get("runner") == "self":
                return None
            if found.get("lease"):
                return str(found["lease"])
            if time.monotonic() >= deadline:
                raise HostUnavailable(f"no pledge of {model} had room in {PATIENCE / 60:.0f} minutes")
            time.sleep(float(found.get("wait") or 3.0))

    def relay(
        self, lease: str, model: str, path: str, request: dict[str, Any], client: str, metered: bool = False
    ) -> AbstractContextManager[tuple[int, str, Iterator[bytes]]]:
        """Return the answer that a pledger's runner makes on lease `lease`, for `client`, relayed by the daemon,
        which records what it used, unless the asker is `metered`, such as an Admin's session, which records it itself.
        """
        assert self.leases is not None  # noqa: S101  route gave a lease: there are leases
        return self.leases.relay(lease, model, path, request, client, metered)

    def used(self, model: Model, client: str, usage: dict[str, int], seconds: float, tools: dict[str, int]) -> None:
        """Tell the daemon, by your runner, what a request of `client` used of `model`, made here in `seconds`, and the
        tool calls whose results it brought back, `tools`: in a thread of its own, which the answer does not wait for.
        """
        if self.leases is None or not usage:
            return
        leases = self.leases

        def tell() -> None:
            try:
                leases.used(model.name, client, usage, seconds, tools)
            except HubError as e:  # such as the daemon's restart: these tokens go unrecorded
                logger.info(f"The daemon did not hear what a request to {model.name} used: {e}")

        threading.Thread(target=tell, daemon=True, name="used").start()

    def give_back(self, key: str | None) -> None:
        """Give lease `key` back, when there is one."""
        if key is None or self.leases is None:
            return
        try:
            self.leases.release(key)
        except HubError as e:  # the pool lets it go by itself, later
            logger.info(f"The lease {key} was not given back: {e}")


def open_endpoint(config: Config, leases: Leases | None = None) -> Endpoint | None:
    """Open your endpoint on the configured port, or on one of the next ones when another user's runner on this
    machine has it, but none of a model's, and write its port and key in your private folder; None when the config
    has none.
    """
    port = config.daemon.endpoint_port
    if not port:
        return None
    path = endpoint_file(config)
    try:
        key = str(json.loads(path.read_text())["key"])
    except (OSError, ValueError, KeyError):
        key = secrets.token_urlsafe(32)
    servers = {model.port for model in config.local_models()}  # a server of F9 AI's may need it on this pc
    for tried in range(port, port + TRIES):
        if tried in servers:
            continue
        try:
            endpoint = Endpoint(config, key, tried, leases)
        except OSError:
            continue
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as file:
            file.write(json.dumps({"port": tried, "key": key, "pid": os.getpid()}))
        logger.info(f"Your endpoint serves F9 AI's models at http://127.0.0.1:{tried}")
        return endpoint
    logger.warning(f"No port from {port} to {port + TRIES - 1} is free: your runner serves no endpoint.")
    return None


class EndpointHandler(BaseHTTPRequestHandler):
    """Answer one request of the endpoint: the models, or a request to one of them, passed on to it."""

    server: Endpoint
    timeout = READ_SECONDS

    def allowed(self) -> bool:
        """Return whether the request is yours: from your own user on this machine, whatever key it gives, such as
        VS Code's, which asks for one; or with your key.
        """
        given = self.headers.get("x-api-key") or ""
        bearer = self.headers.get("Authorization") or ""
        if bearer.startswith("Bearer "):
            given = given or bearer[7:]
        if given and hmac.compare_digest(given.encode(), self.server.key.encode()):
            return True
        return peer_uid(tcp_tables(), self.client_address[1], self.server.server_address[1]) == os.getuid()

    def reply(self, status: int, answer: Any) -> None:
        """Send a whole JSON answer."""
        body = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def error(self, status: int, message: str) -> None:
        """Send an error, in the shape of the API that was called."""
        if self.path.split("?")[0] in ANTHROPIC:
            kind = (
                "authentication_error"
                if status == 401
                else "overloaded_error"
                if status == 503
                else "invalid_request_error"
            )
            self.reply(status, {"type": "error", "error": {"type": kind, "message": message}})
        else:
            self.reply(
                status,
                {"error": {"message": message, "type": "server_error" if status >= 500 else "invalid_request_error"}},
            )

    def do_GET(self) -> None:
        if not self.allowed():
            self.error(401, "This endpoint is another user's: it answers its user alone, or their key.")
            return
        if self.path.split("?")[0] != "/v1/models":
            self.error(404, f"No page {self.path}.")
            return
        listed = []
        for model in chat_models(self.server.config):
            where = "local" if isinstance(model, LocalModel) else "CERN AI Gateway"
            listed.append({"id": model.name, "object": "model", "type": "model", "owned_by": "f9-ai",
                           "display_name": f"{model.name} ({where})", "created": 0})  # fmt: skip
        self.reply(200, {"object": "list", "data": listed, "has_more": False})

    def do_POST(self) -> None:
        path = self.path.split("?")[0]
        if not self.allowed():
            self.error(401, "This endpoint is another user's: it answers its user alone, or their key.")
            return
        if path not in ANTHROPIC and path not in OPENAI:
            self.error(404, f"No page {path}: the endpoint answers {', '.join([*ANTHROPIC, *OPENAI])} and /v1/models.")
            return
        try:
            request = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            self.error(400, "The request is not JSON.")
            return
        config = self.server.config
        named = str(request.get("model") or "")
        model = model_named(config, named)
        if model is None:
            if named.startswith("claude"):  # Claude Code's own small model, unless it was set to one of F9 AI's
                logger.info(f"The endpoint answers {named} with the default model.")
            model = default_model(config)
            if model is None:
                self.error(400, f"No model {named} here, and F9 AI serves none.")
                return
        try:
            if isinstance(model, LocalModel):
                self.local(model, path, request)
            else:
                self.pooled(model, path, request)
        except Aborted as e:  # no one to answer: its lease went back
            logger.info(f"The endpoint's request to {model.name} stopped: {e}")
        except (HostUnavailable, GatewayError) as e:  # such as no CERN key of yours
            self.error(503, f"{model.name} cannot answer now: {e}")
        except ValueError as e:
            self.error(400, str(e))
        except (httpx.HTTPError, HubError, OSError) as e:
            logger.warning(f"The endpoint's request to {model.name} failed: {e}")
            if not self.wfile.closed:
                try:
                    self.error(502, f"{model.name} did not answer: {e}")
                except OSError:
                    pass

    def gone(self) -> bool:
        """Return whether the client hung up, such as one that stopped waiting for a model to load: it sent its whole
        request, so its connection has nothing more to read until it closes.
        """
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            return bool(readable) and not self.connection.recv(1, socket.MSG_PEEK)
        except OSError:
            return True

    def client(self) -> str:
        """Return the name of the client that asks, by its User-Agent: Claude Code, VS Code or f9-ai run."""
        return client_name(self.headers.get("User-Agent") or "")

    def metered(self) -> bool:
        """Return whether the asker records what it uses itself, as an Admin's session does: F9 AI's books take it once."""
        return bool(self.headers.get(ADMIN_HEADER))

    def local(self, model: LocalModel, path: str, request: dict[str, Any]) -> None:
        """Pass `request` on to a server of local `model`, which speaks both APIs, and its answer back as it comes:
        after a lease of a slot of the GPU pcs, in your fair share, unless it only counts tokens.
        """
        found, host = self.server.out(), self.headers.get(HOST_HEADER) or ""
        places = self.server.places
        places.hosts(model, found, host)  # a pc out of the model now, before a turn is waited for
        lease = None if path == COUNT else self.server.take(model.name, self.gone)
        started, meter, status = time.monotonic(), Metered(), 0
        key, tools = conversation_key(model, request), bool(request.get("tools"))
        kept = tools and path != COUNT  # a conversation's turn, on the slot that caches its transcript
        try:
            with places.place(model, found, key, tools, host, self.gone) as server:
                slot = places.slot(key, server) if kept else None
                with answer(self.server.config, model, path, request, server.root, slot) as (status, kind, chunks):
                    if status == 400 and path in ANTHROPIC:  # such as a request longer than the server's slot
                        body = b"".join(chunks)
                        self.write(status, "application/json", [too_long(body) or body])
                        return
                    self.write(status, kind, meter.watch(chunks, kind))
                if kept and status == 200:
                    places.served(key, server, meter.usage(), meter.stop() == "tool_use")
        finally:
            self.server.give_back(lease)
        if status == 200 and path != COUNT and not self.metered():
            self.server.used(model, self.client(), meter.usage(), time.monotonic() - started, called_tools(request))

    def pooled(self, model: Model, path: str, request: dict[str, Any]) -> None:
        """Answer `request` to a CERN model from the whole pool: on your own key when your runner has one, else on that
        of a pledger whose pledge has room, in your fair share, its answer relayed by the daemon.
        """
        own = isinstance(model, CernModel) and path == COUNT  # an estimate, made here
        route = None if own else self.server.route(model.name)
        if route is None:  # your own
            started, meter = time.monotonic(), Metered()
            with answer(self.server.config, model, path, request) as (status, kind, chunks):
                self.write(status, kind, meter.watch(chunks, kind))
            if status == 200 and path != COUNT and not self.metered():
                elapsed = time.monotonic() - started
                self.server.used(model, self.client(), meter.usage(), elapsed, called_tools(request))
            return
        relay = self.server.relay(route, model.name, path, request, self.client(), self.metered())
        with relay as (status, kind, chunks):
            self.write(status, kind, chunks)

    def write(self, status: int, kind: str, chunks: Iterable[bytes]) -> None:
        """Send an answer as it comes: its body ends when the connection closes, as HTTP/1.0 has it."""
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        for chunk in chunks:
            self.wfile.write(chunk)
            self.wfile.flush()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  the signature of the base class
        logger.debug(f"endpoint: {format % args}")
