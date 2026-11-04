"""Streaming chat client for an OpenAI-compatible model server."""

import time
from dataclasses import dataclass, field
from typing import Any, cast

import openai
from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

from local_agents.endpoint import Endpoint
from local_agents.log import logger, stream

ATTEMPTS = 4  # connection attempts per request
REQUEST_TIMEOUT = 1800.0  # seconds, a request can queue behind others on a busy server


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
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tokens_per_second: float | None = None


class ModelClient:
    """Chat with the served model and reconnect through `endpoint` when the connection drops."""

    def __init__(
        self, endpoint: Endpoint, max_tokens: int, effort: str | None = None, temperature: float | None = None
    ) -> None:
        endpoint.ensure()
        self.endpoint = endpoint
        self.model, self.n_ctx = endpoint.model_info()
        self.client = openai.OpenAI(
            base_url=f"{endpoint.root}/v1", api_key="local", timeout=REQUEST_TIMEOUT, max_retries=0
        )
        self.max_tokens = max_tokens
        self.temperature = temperature
        # The chat template reads `reasoning_effort`, llama.cpp passes these kwargs through to it.
        self.extra_body = {"chat_template_kwargs": {"reasoning_effort": effort}} if effort else None

    def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Reply:
        """Send `messages` and return the assembled reply."""
        for attempt in range(1, ATTEMPTS):
            try:
                return self._stream(messages, tools)
            except openai.APIConnectionError as e:
                logger.info(f"Connection to the model failed ({type(e).__name__}), retry {attempt}/{ATTEMPTS - 1}")
                time.sleep(3 * attempt)
                self.endpoint.ensure()
        return self._stream(messages, tools)

    def _stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> Reply:
        # Messages carry `reasoning_content`, which the OpenAI types do not know about.
        chunks = self.client.chat.completions.create(
            model=self.model,
            messages=cast("list[ChatCompletionMessageParam]", messages),
            tools=cast("list[ChatCompletionToolParam]", tools) if tools else openai.omit,
            max_tokens=self.max_tokens,
            temperature=self.temperature if self.temperature is not None else openai.omit,
            extra_body=self.extra_body,
            stream=True,
            stream_options={"include_usage": True},
        )
        reply = Reply()
        content = []
        reasoning = []
        calls: dict[int, ToolCall] = {}
        for chunk in chunks:
            if chunk.usage is not None:
                reply.prompt_tokens = chunk.usage.prompt_tokens
                reply.completion_tokens = chunk.usage.completion_tokens
            timings = (chunk.model_extra or {}).get("timings")  # llama.cpp only
            if timings:
                reply.tokens_per_second = timings.get("predicted_per_second")
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            thought = (choice.delta.model_extra or {}).get("reasoning_content")
            if thought:
                reasoning.append(thought)
                stream(thought)
            if choice.delta.content:
                content.append(choice.delta.content)
                stream(choice.delta.content)
            for part in choice.delta.tool_calls or []:
                call = calls.setdefault(part.index, ToolCall(id=""))
                if part.id:
                    call.id = part.id
                if part.function is not None:
                    call.name += part.function.name or ""
                    call.arguments += part.function.arguments or ""
            if choice.finish_reason:
                reply.finish_reason = choice.finish_reason
        stream("\n")
        reply.content = "".join(content)
        reply.reasoning = "".join(reasoning)
        for index in sorted(calls):
            reply.tool_calls.append(calls[index])
        return reply
