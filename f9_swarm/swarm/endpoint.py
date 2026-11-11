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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol

import httpx

from f9_swarm.agents.runs import Run, RunStore
from f9_swarm.cern.gateway import CernModel, api_key, proxy_url
from f9_swarm.compute.hosts import HostUnavailable, LocalModel, Server, choose_server
from f9_swarm.config import Config, Model
from f9_swarm.log import logger
from f9_swarm.swarm.client import HubError
from f9_swarm.swarm.translate import count_tokens, from_openai, normalized, stream_events, to_openai

ENDPOINT_FILE = "endpoint.json"  # the port and key of your endpoint, in your private folder
TRIES = 20  # ports tried from the configured one, when another user's runner on the machine has it
READ_SECONDS = 1800.0  # a long answer of a slow model
PATIENCE = 900.0  # seconds a request waits for its turn at a local model, in its user's fair share
ANTHROPIC = ("/v1/messages", "/v1/messages/count_tokens")
OPENAI = ("/v1/chat/completions", "/v1/completions")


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
    """Your runner's leases of the slots of local models, from the daemon's pool, in your fair share."""

    def lease(self, model: str) -> dict[str, Any]: ...

    def release(self, key: str) -> None: ...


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
            where = "local" if isinstance(model, LocalModel) else "CERN AI Gateway"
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
        model = config.models.get(named)
        if model is None or model not in chat_models(config):
            if named.startswith("claude"):  # Claude Code's own small model, unless it was set to one of the swarm's
                logger.info(f"The endpoint answers {named} with the default model.")
            model = default_model(config)
            if model is None:
                self.error(400, f"No model {named} here, and the swarm serves none.")
                return
        try:
            if isinstance(model, LocalModel):
                self.local(model, path, request)
            elif isinstance(model, CernModel):
                self.cern(model, path, request)
        except HostUnavailable as e:
            self.error(503, f"{model.name} cannot start now: {e}")
        except (httpx.HTTPError, OSError) as e:
            logger.warning(f"The endpoint's request to {model.name} failed: {e}")
            if not self.wfile.closed:
                try:
                    self.error(502, f"{model.name} did not answer: {e}")
                except OSError:
                    pass

    def local(self, model: LocalModel, path: str, request: dict[str, Any]) -> None:
        """Pass `request` on to a server of local `model`, which speaks both APIs, and its answer back as it comes."""
        if path in ANTHROPIC:  # such as Claude Code's, whose system messages among the turns a template refuses
            request = normalized(request)
        request["model"] = model.name
        if path == "/v1/messages/count_tokens":  # no generation: no slot
            self.forward(f"{self.server.places.server(model).root}{path}", request, {}, None)
            return
        lease = self.server.take(model.name)  # a slot of the GPU pcs, in your fair share
        try:
            server = self.server.places.server(model)
            self.forward(f"{server.root}{path}", request, {}, None)
        finally:
            self.server.give_back(lease)

    def cern(self, model: CernModel, path: str, request: dict[str, Any]) -> None:
        """Pass `request` on to the CERN AI Gateway as OpenAI's, translated from Anthropic's, and its answer back."""
        settings = self.server.config.cern
        headers = {"Authorization": f"Bearer {api_key(settings, model)}"}
        proxy = proxy_url(settings)
        if path == "/v1/messages/count_tokens":
            self.reply(200, {"input_tokens": count_tokens(request)})
            return
        if path in OPENAI:
            body = {
                **request,
                **model.extra_body(str(request.get("reasoning_effort") or "") or model.effort),
                "model": model.id,
            }
            body["max_tokens"] = min(int(body.get("max_tokens") or model.max_tokens), model.max_tokens)
            self.forward(f"{settings.url.rstrip('/')}{path.removeprefix('/v1')}", body, headers, proxy)
            return
        body = {**to_openai(request, model.id, model.max_tokens), **model.extra_body(model.effort)}
        url = f"{settings.url.rstrip('/')}/chat/completions"
        timeout = httpx.Timeout(READ_SECONDS, connect=30.0)
        with httpx.Client(proxy=proxy, timeout=timeout) as http:
            if not request.get("stream"):
                answer = http.post(url, json=body, headers=headers)
                if answer.status_code != 200:
                    self.error(answer.status_code, answer.text[:2000])
                    return
                self.reply(200, from_openai(answer.json(), model.name))
                return
            with http.stream("POST", url, json=body, headers=headers) as answer:
                if answer.status_code != 200:
                    self.error(answer.status_code, answer.read().decode(errors="replace")[:2000])
                    return
                self.start_stream(200, "text/event-stream")
                for chunk in stream_events(answer.iter_lines(), model.name):
                    self.wfile.write(chunk)
                    self.wfile.flush()

    def start_stream(self, status: int, kind: str) -> None:
        """Start an answer whose body ends when the connection closes, as HTTP/1.0 has it."""
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

    def forward(self, url: str, body: dict[str, Any], headers: dict[str, str], proxy: str | None) -> None:
        """Send `body` to `url` and its answer back as it comes, a stream or whole."""
        timeout = httpx.Timeout(READ_SECONDS, connect=30.0)
        with httpx.Client(proxy=proxy, timeout=timeout) as http:
            with http.stream("POST", url, json=body, headers=headers) as answer:
                self.start_stream(answer.status_code, answer.headers.get("Content-Type", "application/json"))
                for chunk in answer.iter_raw():
                    self.wfile.write(chunk)
                    self.wfile.flush()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  the signature of the base class
        logger.debug(f"endpoint: {format % args}")
