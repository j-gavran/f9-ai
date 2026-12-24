"""Embeddings of texts by F9 AI's embedding model, a llama.cpp server on the GPU pcs: the board's posts and tasks
by meaning, for its search and its news. And the scores of passages for a search, by its
reranking model, which orders what the knowledge base finds.

A runner embeds for the daemon, as it runs the agents: it reaches the pcs with its user's Kerberos ticket, and starts
the servers, as for a model of the agents. Each pc of the model serves one: a batch is shared among those that
answer, each its part at once, and a search goes to the least busy, so that it waits for no batch where it need not.
A server that fails gives its part to another.
"""

import dataclasses
import math
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

import httpx

from f9_ai.compute.hosts import Host, HostUnavailable, LocalModel, Server
from f9_ai.swarm.allocations import leaving_out

if TYPE_CHECKING:
    from f9_ai.config import Config

# A search is a question, a post or a task the text that answers it: the model, Qwen3-Embedding, embeds a question
# with an instruction of what to find.
QUERY = "Instruct: Given a search of a team's work board, find the posts that answer or concern it\nQuery: "
TEXT_CHARS = 24_000  # of a text: a post's whole body is at most 10000, and its title
REQUEST_SECONDS = 300.0  # an embedding of a few texts takes a second; its server may start first
FIT_SHARE = 0.9  # a text too long for the context is cut to this share of what the context holds
FIT_TRIES = 3  # times a text is cut, each to what its server says, before the last try
SERVERS_SECONDS = 60.0  # how often the pcs of the model whose servers do not answer are looked over again
PART_TEXTS = 16  # texts a server embeds at once of a batch shared among several, each part as one is free
BULK_IDLE = 300.0  # seconds after its last batch that a server on a bulk pc of the model stops, giving its GPU back
RERANK_CHARS = 1800  # of a search and of a passage the reranking model reads: a pair fits its slot of 2048 tokens

_servers: dict[str, list[Server]] = {}  # the servers of each model that answered, the first pcs first
_looked: dict[str, float] = {}  # when the pcs of each model were last looked over
_looking: set[str] = set()  # the models whose pcs are being looked over now, besides the work
_busy: dict[str, int] = {}  # the requests under way, by the address of their server
_reasons: dict[str, str] = {}  # why the pcs of each model served none, at the last look
_ensuring: dict[str, threading.Lock] = {}  # one check of a server at a time, by its pc and model
_lock = threading.Lock()


def embedding_model(models: dict[str, Any]) -> LocalModel | None:
    """Return F9 AI's embedding model, the first of the config, or None without one."""
    return next(
        (model for model in models.values() if isinstance(model, LocalModel) and model.kind == "embedding"), None
    )


def reranking_model(models: dict[str, Any]) -> LocalModel | None:
    """Return F9 AI's reranking model, the first of the config, or None without one."""
    return next((model for model in models.values() if isinstance(model, LocalModel) and model.kind == "rerank"), None)


def rerank(config: "Config", query: str, texts: list[str], out: dict[str, list[str]] | None = None) -> list[float]:
    """Return the score of each of `texts`, in their order, for search `query`, the higher the better, from the least
    busy server of the reranking model, or from another once, when that one fails; none on the pcs `out` of it now.
    A search waits for no server to start (see `_servers_of`). Raises RuntimeError without a reranking model,
    HostUnavailable without a server that answers now.
    """
    model = reranking_model(config.models)
    if model is None:
        raise RuntimeError("The config has no reranking model.")
    config = leaving_out(config, model.name, out or {})
    body = {"model": model.name, "query": query[:RERANK_CHARS], "documents": [text[:RERANK_CHARS] for text in texts]}
    for attempt in (1, 2):
        chosen = _least_busy(_servers_of(config, model, wait=False))
        with _lock:
            _busy[chosen.root] = _busy.get(chosen.root, 0) + 1
        try:
            response = httpx.post(f"{chosen.root}/v1/rerank", json=body, timeout=REQUEST_SECONDS)
            response.raise_for_status()
            break
        except httpx.HTTPError:
            _forget(model, chosen)  # its pc or its tunnel went away: another pc, or the same anew
            if attempt == 2:
                raise
        finally:
            with _lock:
                _busy[chosen.root] -= 1
    scores = [0.0] * len(texts)
    for item in response.json()["results"]:
        scores[int(item["index"])] = float(item["relevance_score"])
    return scores


def pack(vector: list[float]) -> bytes:
    """Return `vector` as the float32 bytes the board keeps."""
    return struct.pack(f"{len(vector)}f", *vector)


def embed(
    config: "Config",
    texts: list[str],
    query: bool = False,
    out: dict[str, list[str]] | None = None,
    bulk: bool = False,
) -> list[bytes]:
    """Return the vectors of `texts`, in their order, from the servers of the embedding model; of searches if
    `query`. A batch is shared among the servers that answer, in parts of PART_TEXTS at most that each takes as it
    is free, so that a fast one takes more; a single text goes to the least busy; none on the pcs `out` of it now,
    as the daemon says. A `bulk` batch, such as the knowledge base embedded anew, is shared with the servers of the
    model's bulk pcs too. Raises RuntimeError without an embedding model, HostUnavailable without a pc to serve it.
    """
    model = embedding_model(config.models)
    if model is None:
        raise RuntimeError("The config has no embedding model.")
    config = leaving_out(config, model.name, out or {})
    inputs = [((QUERY + text) if query else text)[:TEXT_CHARS] for text in texts]
    servers = _servers_of(config, model)
    if bulk and model.bulk_hosts:
        servers = [*servers, *_bulk_servers(config, model)]
    parts = _parts(inputs, len(servers))
    if len(parts) == 1:
        return _part(config, model, None, inputs)
    found: list[list[bytes]] = [[] for _ in parts]
    waiting = list(range(len(parts)))

    def work(server: Server) -> None:
        while True:
            with _lock:
                if not waiting:
                    return
                index = waiting.pop(0)
            found[index] = _part(config, model, server, parts[index])

    with ThreadPoolExecutor(len(servers)) as pool:
        for future in [pool.submit(work, server) for server in servers]:
            future.result()
    return [vector for part in found for vector in part]


def _parts(inputs: list[str], count: int) -> list[list[str]]:
    """Return `inputs` in parts, in their order: `count` at least, as many as `inputs` allow, each of PART_TEXTS at
    most and as large as can be.
    """
    if not inputs:
        return [[]]
    size = min(PART_TEXTS, -(-len(inputs) // max(1, count)))
    return [inputs[start : start + size] for start in range(0, len(inputs), size)]


def _bulk_servers(config: "Config", model: LocalModel) -> list[Server]:
    """Return the servers of `model` on its bulk pcs that answered, and look them over beside the work every
    SERVERS_SECONDS: each started where its GPU has room, to stop BULK_IDLE seconds after the last batch.
    """
    key = bulk_key(model)
    with _lock:
        found = list(_servers.get(key, []))
        due = time.monotonic() - _looked.get(key, 0.0) > SERVERS_SECONDS and key not in _looking
        if due:
            _looking.add(key)
    if due:
        bulk = dataclasses.replace(model, hosts=model.bulk_hosts, bulk_hosts=[], idle_timeout=BULK_IDLE)
        threading.Thread(target=_look, args=(config, bulk, key), daemon=True, name=f"servers-{key}").start()
    return found


def bulk_key(model: LocalModel) -> str:
    """Return the key of the servers of `model` on its bulk pcs, among those known."""
    return f"{model.name} in bulk"


def _part(config: "Config", model: LocalModel, server: Server | None, inputs: list[str]) -> list[bytes]:
    """Return the vectors of `inputs` from `server`, or from the least busy without one: one by one, the one too long
    cut to fit, when one of them is longer than the context.
    """
    try:
        return _vectors(config, model, inputs, server)
    except TooLong:
        return [_fitted(config, model, text, server) for text in inputs]


class TooLong(Exception):
    """A text has more tokens than the server's context holds: `tokens` of `context`."""

    def __init__(self, tokens: int, context: int) -> None:
        super().__init__(f"{tokens} tokens, more than the {context} of the context")
        self.tokens = tokens
        self.context = context


def _fitted(config: "Config", model: LocalModel, text: str, server: Server | None = None) -> bytes:
    """Return the vector of `text`, cut to the context of the server when it is too long: by the share of its
    tokens the context holds, and a little more, as code, numbers and other scripts make more tokens of a
    character than prose does. The start of a text tells what it is about.
    """
    for _ in range(FIT_TRIES):
        try:
            return _vectors(config, model, [text], server)[0]
        except TooLong as e:
            text = text[: int(len(text) * e.context / e.tokens * FIT_SHARE)]
    return _vectors(config, model, [text], server)[0]


def _vectors(config: "Config", model: LocalModel, inputs: list[str], server: Server | None = None) -> list[bytes]:
    """Return the vectors of `inputs` from `server`, or from the least busy server of `model` without one, in their
    order; from another once, when that one fails. Raises TooLong when one of them is longer than the context.
    """
    for attempt in (1, 2):
        chosen = server if server is not None and attempt == 1 else _least_busy(_servers_of(config, model))
        with _lock:
            _busy[chosen.root] = _busy.get(chosen.root, 0) + 1
        try:
            response = httpx.post(
                f"{chosen.root}/v1/embeddings", json={"model": model.name, "input": inputs}, timeout=REQUEST_SECONDS
            )
            if response.status_code == 400:  # llama.cpp: {"error": {"type": "exceed_context_size_error", ...}}
                error = _error(response)
                if error.get("type") == "exceed_context_size_error":
                    raise TooLong(int(error.get("n_prompt_tokens") or 1), int(error.get("n_ctx") or 1))
            response.raise_for_status()
            break
        except httpx.HTTPError:
            _forget(model, chosen)  # its pc or its tunnel went away: another pc, or the same anew
            if attempt == 2:
                raise
        finally:
            with _lock:
                _busy[chosen.root] -= 1
    data = sorted(response.json()["data"], key=lambda item: int(item["index"]))
    return [pack(cut([float(value) for value in item["embedding"]], model.dims)) for item in data]


def cut(vector: list[float], dims: int) -> list[float]:
    """Return the first `dims` numbers of `vector`, of length 1 again, or `vector` itself for 0: a model trained so
    keeps most of what it means in them.
    """
    if not dims or len(vector) <= dims:
        return vector
    kept = vector[:dims]
    length = math.sqrt(sum(value * value for value in kept)) or 1.0
    return [value / length for value in kept]


def _error(response: httpx.Response) -> dict[str, Any]:
    """Return the error that `response` holds, as llama.cpp answers it, or nothing."""
    try:
        found = response.json().get("error")
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _least_busy(servers: list[Server]) -> Server:
    """Return the server of `servers` with the fewest requests under way, the first of them when they are even."""
    with _lock:
        return min(servers, key=lambda server: _busy.get(server.root, 0))


def _forget(model: LocalModel, server: Server) -> None:
    """Drop `server` from the servers of `model` that answer, on its pcs or its bulk pcs: the pcs are looked over
    again when none is left.
    """
    with _lock:
        for key in (model.name, bulk_key(model)):
            if key in _servers:
                _servers[key] = [known for known in _servers[key] if known is not server]


def _servers_of(config: "Config", model: LocalModel, wait: bool = True) -> list[Server]:
    """Return the servers of `model` that answer through their tunnels, the first pcs of the model first: those that
    answered before; and those of its other pcs, started where their GPU has room, looked over at once when none
    answers, else every SERVERS_SECONDS beside the work, so that no search waits for a server to start. Unless `wait`,
    for a search that has an order without them, none is started or waited for here: when none answers, the pcs are
    looked over beside the work too, and HostUnavailable says so at once.
    """
    with _lock:  # those that answered, but on a pc out of the model now
        known = [server for server in _servers.get(model.name, []) if server.host.name not in config.swarm.skip_hosts]
        due = time.monotonic() - _looked.get(model.name, 0.0) > SERVERS_SECONDS and model.name not in _looking
    up = []
    for server in known:
        try:
            if wait:
                _ensure(model, server)
            else:
                server.ensure(start=False)
        except HostUnavailable:
            _forget(model, server)
            continue
        up.append(server)
    if up or not wait:
        if due:
            with _lock:
                _looking.add(model.name)
            threading.Thread(target=_look, args=(config, model), daemon=True, name=f"servers-{model.name}").start()
        if not up:
            why = _reasons.get(model.name) or "its pcs are looked over beside the work"
            raise HostUnavailable(f"No server of {model.name} answers now: {why}.")
        return up
    _look(config, model)
    with _lock:
        up = list(_servers.get(model.name, []))
    if not up:
        raise HostUnavailable(f"No pc serves {model.name} now: {_reasons.get(model.name) or 'none has it'}.")
    return up


def find_servers(config: "Config", out: dict[str, list[str]]) -> None:
    """Look over the pcs of the embedding and the reranking model for their servers beside the work, none on the
    pcs `out` of them now: a runner that just started knows none, and a search would wait for the look.
    """
    for model in (embedding_model(config.models), reranking_model(config.models)):
        if model is None:
            continue
        with _lock:
            if model.name in _looking:
                continue
            _looking.add(model.name)
        args = (leaving_out(config, model.name, out), model)
        threading.Thread(target=_look, args=args, daemon=True, name=f"servers-{model.name}").start()


def _ensure(model: LocalModel, server: Server) -> None:
    """Make `server` answer through its tunnel, as `Server.ensure` does: one check of a server at a time."""
    with _lock:
        lock = _ensuring.setdefault(f"{model.name}@{server.host.name}", threading.Lock())
    with lock:
        server.ensure()


def _look(config: "Config", model: LocalModel, key: str = "") -> None:
    """Look over the pcs of `model`, all at once, for servers that answer, or start where their GPU has room, and keep
    each as it answers, so that none waits for the slowest pc: under `key`, the model's name without one, the first
    pcs of the model first.
    """
    key = key or model.name
    try:
        with _lock:
            known = {server.host.name: server for server in _servers.get(key, [])}
            _looked[key] = time.monotonic()
        hosts = _hosts_of(config, model, key != model.name)
        places = {host.name: place for place, host in enumerate(hosts)}
        reasons: dict[str, str] = {}

        def look(host: Host) -> None:
            server = known.get(host.name) or host.servers[model.name]
            up = [server]
            try:
                _ensure(model, server)
            except HostUnavailable as e:
                reasons[host.name] = str(e)
                up = []
            with _lock:
                others = [other for other in _servers.get(key, []) if other.host.name != host.name]
                others = [other for other in others if other.host.name in places]  # not on a pc out of the model now
                _servers[key] = sorted([*others, *up], key=lambda found: places[found.host.name])

        with ThreadPoolExecutor(max(1, len(hosts))) as pool:
            for future in [pool.submit(look, host) for host in hosts]:
                future.result()
        with _lock:
            _servers[key] = [server for server in _servers.get(key, []) if server.host.name in places]
            _reasons[key] = "; ".join(reasons[name] for name in places if name in reasons)
    finally:
        with _lock:
            _looking.discard(key)


def _hosts_of(config: "Config", model: LocalModel, bulk: bool) -> list[Host]:
    """Return the hosts of the config that serve `model`, but those it skips. Of the model on its `bulk` pcs, which
    the config does not give it, a host of each with the models it serves besides, so that their servers count as
    F9 AI's own on its GPU and no one else's job.
    """
    if not bulk:
        hosts = []
        for host in config.make_hosts():
            if model.name in host.servers and host.name not in config.swarm.skip_hosts:
                hosts.append(host)
        return hosts
    hosts = []
    for settings in config.hosts:
        if settings.name in model.hosts and settings.name not in config.swarm.skip_hosts:
            served = [other for other in config.local_models() if settings.name in other.hosts]
            hosts.append(Host(settings, [*served, model], config.ssh_options, config.state_dir))
    return hosts
