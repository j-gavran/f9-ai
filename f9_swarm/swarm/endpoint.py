"""Your runner's endpoint: the swarm's models behind OpenAI's and Anthropic's APIs on 127.0.0.1 of your machine, for
`f9-swarm chat`, Claude Code, and the assistants of VS Code, used the classical way, without a board.

A request names a model of the swarm. A local one starts on a free GPU of the pcs when it is not up, as for
`f9-swarm run`, and the request goes to its server through the ssh tunnel: llama.cpp speaks both APIs. One of the
CERN AI Gateway gets the request through the eduVPN tunnel, as OpenAI's, which Anthropic's become on the way. A
Claude model is not served here: `f9-swarm chat` runs it on your own Claude login.

Only you reach it: it answers a request with your key, from the file that `endpoint_file` names, in your private
folder, as a bearer token or Anthropic's x-api-key.
"""

import hmac
import json
import os
import secrets
import socket
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol

import httpx
import openai

from f9_swarm.agents.claude import ClaudeModel
from f9_swarm.agents.model import Reply, stream_reply
from f9_swarm.agents.runs import Run, RunStore
from f9_swarm.cern.gateway import CernModel, GatewayError, api_key, proxy_url
from f9_swarm.compute.hosts import HostUnavailable, LocalModel, Server, choose_server
from f9_swarm.config import Config, Model
from f9_swarm.log import logger
from f9_swarm.swarm.client import HubError
from f9_swarm.swarm.roles import slots
from f9_swarm.swarm.translate import count_tokens, from_openai, normalized, stream_events, to_openai

ENDPOINT_FILE = "endpoint.json"  # the port and key of your endpoint, in your private folder
TRIES = 20  # ports tried from the configured one, when another user's runner on the machine has it
READ_SECONDS = 1800.0  # a long answer of a slow model
PATIENCE = 900.0  # seconds a request waits for its turn at a local model, in its user's fair share
ANTHROPIC = ("/v1/messages", "/v1/messages/count_tokens")
OPENAI = ("/v1/chat/completions", "/v1/completions")
API_KEY = "ANTHROPIC_API_KEY"  # your own Anthropic API key, in your environment, which Claude Code would use first
CLAUDE_KEY_FILE = "anthropic-api-key"  # the Anthropic API key you give the swarm, in your private folder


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


def claude_key(config: Config) -> str | None:
    """Return the Anthropic API key you gave the swarm, with `f9-swarm claude-key`: your runner answers Claude with
    it, for your sessions and, on your pledge, for those of others. Never from the environment, which your runner's
    processes inherit, sandboxed tasks of others' subforums among them.
    """
    try:
        key = (config.cern.private() / CLAUDE_KEY_FILE).read_text().strip()
    except OSError:
        return None
    return key or None


def endpoint_env(found: dict[str, Any]) -> dict[str, str]:
    """Return the environment of Claude Code on your runner's endpoint `found`, as `endpoint_of` gives it, in place of
    Anthropic's API; your own ANTHROPIC_API_KEY, which would win, goes.
    """
    return {
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{found['port']}", "ANTHROPIC_AUTH_TOKEN": str(found["key"]),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",  # nothing else goes to Anthropic
    }  # fmt: skip


def use_endpoint(found: dict[str, Any]) -> None:
    """Point the Claude Code that this process starts at your runner's endpoint `found`."""
    os.environ.pop(API_KEY, None)
    os.environ.update(endpoint_env(found))


def chat_models(config: Config) -> list[Model]:
    """Return the models the endpoint serves: the local chat models, those of the CERN AI Gateway and Claude's."""
    found: list[Model] = []
    for model in config.models.values():
        if (isinstance(model, LocalModel) and model.kind == "chat") or isinstance(model, CernModel | ClaudeModel):
            found.append(model)
    return found


def default_model(config: Config) -> Model | None:
    """Return the model a request gets that names none the endpoint knows: the first of `agent.models` it serves."""
    served = {model.name: model for model in chat_models(config)}
    for name in config.agent.models:
        if name in served:
            return served[name]
    return next(iter(served.values()), None)


PASSED = ("anthropic-version", "anthropic-beta")  # the headers of a request that Anthropic's API reads
ANTHROPIC_API = "https://api.anthropic.com"


def model_named(config: Config, name: str) -> Model | None:
    """Return the model of the swarm a request names: by its name, or a Claude model by its id, as Claude Code names
    it; None for one the swarm has not.
    """
    found = config.models.get(name)
    if found is None:
        found = next(
            (model for model in config.models.values() if isinstance(model, ClaudeModel) and model.id == name), None
        )
    return found if found is not None and found in chat_models(config) else None


@contextmanager
def answer(
    config: Config,
    model: Model,
    path: str,
    request: dict[str, Any],
    root: str = "",
    headers: dict[str, str] | None = None,
) -> Iterator[tuple[int, str, Iterator[bytes]]]:
    """Yield the answer of `model` to `request` at `path`, made here: its status, its kind and its body as it comes.
    A local model's from its server at `root`, which speaks both APIs; a CERN one's from the gateway on this user's
    key, Anthropic's API translated to OpenAI's; a Claude one's from Anthropic's API on this user's API key, with
    the request's `headers` of that API.
    """
    timeout = httpx.Timeout(READ_SECONDS, connect=30.0)
    if isinstance(model, LocalModel):
        body = {**(normalized(request) if path in ANTHROPIC else request), "model": model.name}
        with httpx.Client(timeout=timeout) as http, http.stream("POST", f"{root}{path}", json=body) as found:
            yield found.status_code, found.headers.get("Content-Type", "application/json"), found.iter_bytes()
        return
    if isinstance(model, ClaudeModel):
        key = claude_key(config)
        if key is None:
            raise HostUnavailable("no Anthropic API key stored here, with f9-swarm claude-key")
        if path not in ANTHROPIC:
            raise ValueError(f"{model.name} answers Anthropic's API, {', '.join(ANTHROPIC)}, alone.")
        sent = {"x-api-key": key, "anthropic-version": "2023-06-01", **(headers or {})}
        with httpx.Client(timeout=timeout) as http:
            with http.stream(
                "POST", f"{ANTHROPIC_API}{path}", json={**request, "model": model.id}, headers=sent
            ) as found:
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
            effort = str(request.get("reasoning_effort") or "") or model.effort
            body = {**request, **model.extra_body(effort), "model": model.id}
            body["max_tokens"] = min(int(body.get("max_tokens") or model.max_tokens), model.max_tokens)
            url = f"{settings.url.rstrip('/')}{path.removeprefix('/v1')}"
            with http.stream("POST", url, json=body, headers=sent) as found:
                yield found.status_code, found.headers.get("Content-Type", "application/json"), found.iter_bytes()
            return
        body = {**to_openai(request, model.id, model.max_tokens), **model.extra_body(model.effort)}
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


def window(model: Model) -> int | None:
    """Return the context of one request of `model`: of a CERN model, as its config says; of a local one, the
    smallest its server may start with, by the free GPU, shared by its slots unless they share their memory; None
    when its args set none.
    """
    if isinstance(model, CernModel):
        return model.context
    if not isinstance(model, LocalModel) or model.context is None:
        return None
    least = min([model.context, *(context for context, _ in model.fallbacks)])
    return least if "--kv-unified" in model.args or "-kvu" in model.args else least // slots(model.args)


class EndpointClient:
    """Chat with a local or CERN model of the swarm through your runner's endpoint, `found` as `endpoint_of` gives
    it, as `ModelClient` does with a server: its slots leased in your fair share, the pledges of others when yours
    has no room or none.
    """

    def __init__(
        self, found: dict[str, Any], model: Model, max_tokens: int, effort: str | None, timeout: float
    ) -> None:
        self.spec = model
        self.model = model.name
        self.n_ctx = window(model) or 32768
        self.max_tokens = min(max_tokens, model.max_tokens) if isinstance(model, CernModel) else max_tokens
        self.effort = effort
        self._client = openai.OpenAI(
            base_url=f"http://127.0.0.1:{found['port']}/v1", api_key=str(found["key"]), timeout=timeout, max_retries=0
        )

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        think: bool = True,
        max_tokens: int | None = None,
    ) -> Reply:
        """Send `messages` and return the assembled reply, without thinking if not `think`."""
        extra: dict[str, Any] = {}
        if isinstance(self.spec, LocalModel):
            kwargs = dict(self.spec.chat_template_kwargs(self.effort))
            if not think:
                kwargs["enable_thinking"] = False
            if kwargs:
                extra["chat_template_kwargs"] = kwargs
        elif isinstance(self.spec, CernModel) and self.effort:
            extra["reasoning_effort"] = self.effort if think or not self.spec.efforts else self.spec.efforts[0]
        return stream_reply(self._client, self.model, messages, tools, max_tokens or self.max_tokens, extra or None)


class Places:
    """The servers of the local models that the endpoint's requests went to, kept while they answer: a request
    to a model that has none starts one, as a run does.
    """

    def __init__(self, config: Config) -> None:
        self.config = config
        self.store = RunStore(config.state_dir / "endpoint")
        self.servers: dict[str, Server] = {}
        self.runs: dict[str, Run] = {}
        self.locks: dict[str, threading.Lock] = {}
        self.lock = threading.Lock()

    def server(self, model: LocalModel) -> Server:
        """Return a server of `model` that answers, starting one on a free GPU when it has none."""
        with self.lock:
            lock = self.locks.setdefault(model.name, threading.Lock())
        with lock:
            server = self.servers.get(model.name)
            if server is not None:
                try:
                    server.ensure()
                    return server
                except HostUnavailable as e:
                    logger.info(f"The endpoint's {model.name} on {server.host.name} is gone, another is chosen: {e}")
            run = self.runs.get(model.name)
            if run is None:
                run = Run.new(f"The endpoint's requests to {model.name}", "none", Path.home(), "")
                run.client = socket.gethostname()
                run.pid = os.getpid()
                self.runs[model.name] = run
            hosts = [host for host in self.config.make_hosts() if host.name not in self.config.swarm.skip_hosts]
            server = choose_server(hosts, model, run, self.store)
            self.servers[model.name] = server
            return server


class Leases(Protocol):
    """Your runner, which asks the daemon's pool for the slots of local models, and for the pledges of the others,
    in your fair share, and relays the answers they make.
    """

    def lease(self, model: str) -> dict[str, Any]: ...

    def release(self, key: str) -> None: ...

    def route(self, model: str) -> dict[str, Any]: ...

    def relay(
        self, lease: str, model: str, path: str, request: dict[str, Any], headers: dict[str, str]
    ) -> AbstractContextManager[tuple[int, str, Iterator[bytes]]]: ...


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

    def take(self, model: str) -> str | None:
        """Return a lease of a slot of local `model` from the daemon's pool, waiting for your turn in your fair share;
        None without leases. HostUnavailable when your turn does not come in PATIENCE seconds.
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
            time.sleep(float(answer.get("wait") or 3.0))

    def route(self, model: str) -> str | None:
        """Return the lease of a pledger's runner that answers a request to CERN or Claude `model` for you, waiting
        for your turn in your fair share; None when your own account does, as without leases.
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
        self, lease: str, model: str, path: str, request: dict[str, Any], headers: dict[str, str]
    ) -> AbstractContextManager[tuple[int, str, Iterator[bytes]]]:
        """Return the answer that a pledger's runner makes on lease `lease`, relayed by the daemon."""
        assert self.leases is not None  # noqa: S101  route gave a lease: there are leases
        return self.leases.relay(lease, model, path, request, headers)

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
    machine has it, and write its port and key in your private folder; None when the config has none.
    """
    port = config.daemon.endpoint_port
    if not port:
        return None
    path = endpoint_file(config)
    try:
        key = str(json.loads(path.read_text())["key"])
    except (OSError, ValueError, KeyError):
        key = secrets.token_urlsafe(32)
    for tried in range(port, port + TRIES):
        try:
            endpoint = Endpoint(config, key, tried, leases)
        except OSError:
            continue
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as file:
            file.write(json.dumps({"port": tried, "key": key, "pid": os.getpid()}))
        logger.info(f"Your endpoint serves the swarm's models at http://127.0.0.1:{tried}")
        return endpoint
    logger.warning(f"No port from {port} to {port + TRIES - 1} is free: your runner serves no endpoint.")
    return None


class EndpointHandler(BaseHTTPRequestHandler):
    """Answer one request of the endpoint: the models, or a request to one of them, passed on to it."""

    server: Endpoint
    timeout = READ_SECONDS

    def allowed(self) -> bool:
        """Return whether the request has your key."""
        given = self.headers.get("x-api-key") or ""
        bearer = self.headers.get("Authorization") or ""
        if bearer.startswith("Bearer "):
            given = given or bearer[7:]
        return bool(given) and hmac.compare_digest(given.encode(), self.server.key.encode())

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
            self.error(401, "Your endpoint needs your key: f9-swarm endpoint shows how to use it.")
            return
        if self.path.split("?")[0] != "/v1/models":
            self.error(404, f"No page {self.path}.")
            return
        listed = []
        for model in chat_models(self.server.config):
            where = (
                "local"
                if isinstance(model, LocalModel)
                else "CERN AI Gateway"
                if isinstance(model, CernModel)
                else "Claude"
            )
            listed.append({"id": model.name, "object": "model", "type": "model", "owned_by": "f9-swarm",
                           "display_name": f"{model.name} ({where})", "created": 0})  # fmt: skip
        self.reply(200, {"object": "list", "data": listed, "has_more": False})

    def do_POST(self) -> None:
        path = self.path.split("?")[0]
        if not self.allowed():
            self.error(401, "Your endpoint needs your key: f9-swarm endpoint shows how to use it.")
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
            if named.startswith("claude"):  # Claude Code's own small model, unless it was set to one of the swarm's
                logger.info(f"The endpoint answers {named} with the default model.")
            model = default_model(config)
            if model is None:
                self.error(400, f"No model {named} here, and the swarm serves none.")
                return
        headers = {name: str(self.headers[name]) for name in PASSED if self.headers.get(name)}
        try:
            if isinstance(model, LocalModel):
                self.local(model, path, request)
            else:
                self.pooled(model, path, request, headers)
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

    def local(self, model: LocalModel, path: str, request: dict[str, Any]) -> None:
        """Pass `request` on to a server of local `model`, which speaks both APIs, and its answer back as it comes:
        after a lease of a slot of the GPU pcs, in your fair share, unless it only counts tokens.
        """
        lease = None if path == "/v1/messages/count_tokens" else self.server.take(model.name)
        try:
            server = self.server.places.server(model)
            with answer(self.server.config, model, path, request, root=server.root) as (status, kind, chunks):
                self.write(status, kind, chunks)
        finally:
            self.server.give_back(lease)

    def pooled(self, model: Model, path: str, request: dict[str, Any], headers: dict[str, str]) -> None:
        """Answer `request` to a CERN or Claude model from the whole pool: on your own account when your runner is
        ready for it, else on that of a pledger whose pledge has room, in your fair share, its answer relayed by the
        daemon.
        """
        own = isinstance(model, CernModel) and path == "/v1/messages/count_tokens"  # an estimate, made here
        route = None if own else self.server.route(model.name)
        if route is None:  # your own
            with answer(self.server.config, model, path, request, headers=headers) as (status, kind, chunks):
                self.write(status, kind, chunks)
            return
        with self.server.relay(route, model.name, path, request, headers) as (status, kind, chunks):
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
