"""Streaming chat client for an OpenAI-compatible model server."""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

import httpx
import openai
from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

from f9_ai.compute.hosts import Server
from f9_ai.log import logger, stream

ATTEMPTS = 4  # connection attempts per request
DEFAULT_CONTEXT = 32768  # tokens, when the server does not report its context size


def model_info(root: str) -> tuple[str, int]:
    """Return the id of the model served at `root` and the context size of one request, in tokens."""
    response = httpx.get(f"{root}/v1/models", timeout=10)
    response.raise_for_status()
    model = response.json()["data"][0]
    # llama.cpp reports the context of one slot in /props. With several slots it can be smaller than the
    # n_ctx of /v1/models, which is that of the whole server.
    props = httpx.get(f"{root}/props", timeout=10)
    n_ctx = None
    if props.status_code == 200:
        n_ctx = (props.json().get("default_generation_settings") or {}).get("n_ctx")
    if n_ctx is None:
        n_ctx = (model.get("meta") or {}).get("n_ctx")
    if n_ctx is None:
        logger.warning(f"Server does not report its context size, assuming {DEFAULT_CONTEXT} tokens")
        return model["id"], DEFAULT_CONTEXT
    return model["id"], int(n_ctx)


@dataclass
class ToolCall:
    """One tool call requested by the model."""

    id: str
    name: str = ""
    arguments: str = ""  # JSON text


@dataclass
class Reply:
    """One assembled model turn."""

    content: str = ""
    reasoning: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str | None = None
    prompt_tokens: int = 0  # the whole prompt, cached part included
    cached_tokens: int = 0  # the part of the prompt the server had cached
    cache_told: bool = False  # whether the server said so
    completion_tokens: int = 0
    tokens_per_second: float | None = None
    timings: dict[str, Any] = field(default_factory=dict)  # llama.cpp's own measures of the request, if it gives them
    seconds: float = 0.0  # from the request to the end of the reply


class ChatModel(Protocol):
    """What an agent chats with: a model server of the GPU pcs, or a model of the CERN AI Gateway."""

    n_ctx: int  # tokens of one request, its prompt and its output together

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        think: bool = True,
        max_tokens: int | None = None,
        calls: bool = True,
    ) -> Reply:
        """Send `messages` and return the assembled reply; without `calls`, the model may call none of `tools`."""
        ...


def overflowed(error: openai.APIError) -> bool:
    """Return whether `error` says that a request did not fit the context of the model's server: llama.cpp's,
    before or while it streams, or vLLM's.
    """
    return "context" in str(error).lower()


def dropped(error: openai.APIError) -> bool:
    """Return whether the request that failed with `error` can go again as it is: its connection dropped, or its
    answer broke off. A server whose answer has begun reports what fails then in its stream, as a plain `APIError`:
    the gateway a connection it lost to its model, llama.cpp a reply of the model that it could not parse.
    """
    if isinstance(error, openai.APIConnectionError):
        return True
    return type(error) is openai.APIError and not overflowed(error)


def again(server: Server) -> Server:
    """Return `server`, started again if it stopped: where a run goes on when its connection drops, by default."""
    server.ensure()
    return server


class ModelClient:
    """Chat with the model on `server`, and go on when the connection drops or an answer breaks off: on the server
    `place` gives, by default the same one, started again.

    The server may have stopped while idle, during a long tool call for example. `Server.ensure` starts it
    again, and opens a new tunnel when the old one broke. It may have stopped as its pc was reserved, too: `place`
    gives a server on another pc then. Before each request, `move` may give another server too, such as one with a
    slot free where the run took turns on one.
    """

    def __init__(
        self,
        server: Server,
        max_tokens: int,
        effort: str | None = None,
        request_timeout: float = 1800.0,
        place: Callable[[Server], Server] = again,
        move: Callable[[Server], Server] | None = None,
    ) -> None:
        self.server = server
        self.place = place
        self.move = move
        self.model, self.n_ctx = model_info(server.root)
        self.request_timeout = request_timeout
        self._client: openai.OpenAI | None = None
        self.max_tokens = max_tokens
        self.effort = effort
        self.slot: tuple[int, int] | None = None  # the slot of the server that caches its transcript, see slot_for

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        think: bool = True,
        max_tokens: int | None = None,
        calls: bool = True,
    ) -> Reply:
        """Send `messages` and return the assembled reply, without thinking if not `think`, with `max_tokens`
        output tokens at most instead of the client's, and, without `calls`, with `tools` the model may not call.
        """
        if self.move is not None:
            self._go_on(self.move(self.server))
        for attempt in range(1, ATTEMPTS):
            try:
                return self._stream(messages, tools, think, max_tokens, calls)
            except openai.APIError as e:
                if not dropped(e):
                    raise
                logger.info(f"The model gave no whole answer ({str(e)[:200]}), retry {attempt}/{ATTEMPTS - 1}")
                time.sleep(3 * attempt)
                self._go_on(self.place(self.server))
        return self._stream(messages, tools, think, max_tokens, calls)

    def _go_on(self, server: Server) -> None:
        """Send the requests to `server` from now on: on another pc, its context may be smaller, at a fallback."""
        if server is not self.server:
            self.server = server
            self.slot = None
            self.model, self.n_ctx = model_info(server.root)

    def _stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        think: bool,
        max_tokens: int | None,
        calls: bool,
    ) -> Reply:
        base_url = f"{self.server.root}/v1"
        # A reopened tunnel gets a new local port, and so a new client.
        if self._client is None or str(self._client.base_url).rstrip("/") != base_url:
            self._client = openai.OpenAI(
                base_url=base_url, api_key="local", timeout=self.request_timeout, max_retries=0
            )
        # llama.cpp passes these through to the chat template, which may read the effort or a thinking switch.
        kwargs = self.server.model.chat_template_kwargs(self.effort, think)
        extra: dict[str, Any] = {"chat_template_kwargs": kwargs} if kwargs else {}
        asked = self.server.slot_for(self.slot)
        if asked is not None:
            extra["id_slot"] = asked
        reply = stream_reply(
            self._client, self.model, messages, tools, max_tokens or self.max_tokens, extra or None, calls=calls
        )
        self.slot = self.server.slot_served(reply.prompt_tokens, reply.completion_tokens)
        return reply


def stream_reply(
    client: openai.OpenAI,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    max_tokens: int,
    extra_body: dict[str, Any] | None,
    calls: bool = True,
) -> Reply:
    """Ask `model` of the OpenAI-compatible `client` for its next turn, streamed, and return it assembled, with
    `extra_body` added to the request, such as the kwargs of a chat template. Without `calls`, `tools` stay in the
    request but the model may call none of them: a chat template may write the tools first in the prompt, which
    without them would change, and the server would read the whole conversation again.
    """
    start = time.monotonic()
    # Messages carry `reasoning_content`, which the OpenAI types do not know about.
    chunks = client.chat.completions.create(
        model=model,
        messages=cast("list[ChatCompletionMessageParam]", messages),
        tools=cast("list[ChatCompletionToolParam]", tools) if tools else openai.omit,
        tool_choice="none" if tools and not calls else openai.omit,
        max_tokens=max_tokens,
        extra_body=extra_body,
        stream=True,
        stream_options={"include_usage": True},
    )
    reply = Reply()
    content = []
    reasoning = []
    called: dict[int, ToolCall] = {}
    for chunk in chunks:
        if chunk.usage is not None:
            reply.prompt_tokens = chunk.usage.prompt_tokens
            reply.completion_tokens = chunk.usage.completion_tokens
            details = chunk.usage.prompt_tokens_details
            if details is not None and details.cached_tokens is not None:
                reply.cached_tokens, reply.cache_told = details.cached_tokens, True
        timings = (chunk.model_extra or {}).get("timings")  # llama.cpp only
        if timings:
            reply.timings = timings
            reply.tokens_per_second = timings.get("predicted_per_second")
            if timings.get("cache_n") is not None:
                reply.cached_tokens, reply.cache_told = int(timings["cache_n"]), True
        if not chunk.choices:
            continue
        choice = chunk.choices[0]
        extra = choice.delta.model_extra or {}
        thought = extra.get("reasoning_content") or extra.get("reasoning")  # llama.cpp's, or newer vLLM's
        if thought:
            reasoning.append(thought)
            stream(thought)
        if choice.delta.content:
            content.append(choice.delta.content)
            stream(choice.delta.content)
        for part in choice.delta.tool_calls or []:
            call = called.setdefault(part.index, ToolCall(id=""))
            if part.id:
                call.id = part.id
            if part.function is not None:
                call.name += part.function.name or ""
                call.arguments += part.function.arguments or ""
        if choice.finish_reason:
            reply.finish_reason = choice.finish_reason
    stream("\n")
    reply.seconds = time.monotonic() - start
    reply.content = "".join(content)
    reply.reasoning = "".join(reasoning)
    for index in sorted(called):
        reply.tool_calls.append(called[index])
    return reply
