"""Embeddings of texts by the swarm's embedding model, a llama.cpp server on the GPU pcs: the board's posts and tasks
by meaning, for its search, its news and the planners' duplicates.

A runner embeds for the daemon, as it runs the hub's checks: it reaches the pcs with its user's Kerberos ticket, and
starts the server when none answers, as for a model of the agents.
"""

import struct
import threading
from typing import TYPE_CHECKING, Any

import httpx

from f9_swarm.compute.hosts import HostUnavailable, LocalModel, Server

if TYPE_CHECKING:
    from f9_swarm.config import Config

# A search is a question, a post or a task the text that answers it: the model, Qwen3-Embedding, embeds a question
# with an instruction of what to find.
QUERY = "Instruct: Given a search of a team's work board, find the posts that answer or concern it\nQuery: "
TEXT_CHARS = 24_000  # of a text: a post's whole body is at most 10000, and its title
REQUEST_SECONDS = 300.0  # an embedding of a few texts takes a second; its server may start first
FIT_SHARE = 0.9  # a text too long for the context is cut to this share of what the context holds
FIT_TRIES = 3  # times a text is cut, each to what its server says, before the last try

_servers: dict[str, Server] = {}
_lock = threading.Lock()


def embedding_model(models: dict[str, Any]) -> LocalModel | None:
    """Return the swarm's embedding model, the first of the config, or None without one."""
    return next(
        (model for model in models.values() if isinstance(model, LocalModel) and model.kind == "embedding"), None
    )


def pack(vector: list[float]) -> bytes:
    """Return `vector` as the float32 bytes the board keeps."""
    return struct.pack(f"{len(vector)}f", *vector)


def embed(config: "Config", texts: list[str], query: bool = False) -> list[bytes]:
    """Return the vectors of `texts`, in their order, from the server of the embedding model; of searches if `query`.
    Raises RuntimeError without an embedding model, HostUnavailable without a pc to serve it.
    """
    model = embedding_model(config.models)
    if model is None:
        raise RuntimeError("The config has no embedding model.")
    inputs = [((QUERY + text) if query else text)[:TEXT_CHARS] for text in texts]
    try:
        return _vectors(config, model, inputs)
    except TooLong:
        return [_fitted(config, model, text) for text in inputs]  # one by one, the one too long cut to fit


class TooLong(Exception):
    """A text has more tokens than the server's context holds: `tokens` of `context`."""

    def __init__(self, tokens: int, context: int) -> None:
        super().__init__(f"{tokens} tokens, more than the {context} of the context")
        self.tokens = tokens
        self.context = context


def _fitted(config: "Config", model: LocalModel, text: str) -> bytes:
    """Return the vector of `text`, cut to the context of the server when it is too long: by the share of its
    tokens the context holds, and a little more, as code, numbers and other scripts make more tokens of a
    character than prose does. The start of a text tells what it is about.
    """
    for _ in range(FIT_TRIES):
        try:
            return _vectors(config, model, [text])[0]
        except TooLong as e:
            text = text[: int(len(text) * e.context / e.tokens * FIT_SHARE)]
    return _vectors(config, model, [text])[0]


def _vectors(config: "Config", model: LocalModel, inputs: list[str]) -> list[bytes]:
    """Return the vectors of `inputs` from a server of `model`, in their order. Raises TooLong when one of them is
    longer than the server's context.
    """
    for attempt in (1, 2):
        server = _server(config, model)
        try:
            response = httpx.post(
                f"{server.root}/v1/embeddings", json={"model": model.name, "input": inputs}, timeout=REQUEST_SECONDS
            )
            if response.status_code == 400:  # llama.cpp: {"error": {"type": "exceed_context_size_error", ...}}
                error = _error(response)
                if error.get("type") == "exceed_context_size_error":
                    raise TooLong(int(error.get("n_prompt_tokens") or 1), int(error.get("n_ctx") or 1))
            response.raise_for_status()
            break
        except httpx.HTTPError:
            with _lock:
                _servers.pop(model.name, None)  # its pc or its tunnel went away: another pc, or the same anew
            if attempt == 2:
                raise
    data = sorted(response.json()["data"], key=lambda item: int(item["index"]))
    return [pack([float(value) for value in item["embedding"]]) for item in data]


def _error(response: httpx.Response) -> dict[str, Any]:
    """Return the error that `response` holds, as llama.cpp answers it, or nothing."""
    try:
        found = response.json().get("error")
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _server(config: "Config", model: LocalModel) -> Server:
    """Return a server of `model` that answers through its tunnel: the one used last, else the first pc of the model
    that serves it or has room to start it.
    """
    with _lock:
        known = _servers.get(model.name)
    if known is not None:
        try:
            known.ensure()
            return known
        except HostUnavailable:
            with _lock:
                _servers.pop(model.name, None)
    reasons = []
    for host in config.make_hosts():
        if model.name not in host.servers or host.name in config.swarm.skip_hosts:
            continue
        server = host.servers[model.name]
        try:
            server.ensure()
        except HostUnavailable as e:
            reasons.append(str(e))
            continue
        with _lock:
            _servers[model.name] = server
        return server
    raise HostUnavailable(f"No pc serves {model.name} now: {'; '.join(reasons) or 'none has it'}.")
