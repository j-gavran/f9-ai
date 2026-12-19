"""Anthropic's Messages API in terms of OpenAI's Chat Completions, and back: so that Claude Code, which speaks the
first, runs on a model that speaks only the second, such as one of the CERN AI Gateway.

A request goes over whole; an answer comes back whole, or as the events of a stream, built from the chunks of
OpenAI's. Thinking goes both ways, as llama.cpp's own Anthropic API has it: a model's reasoning comes back as a
thinking block, of an empty signature, and goes to it again with the turns after, as its reasoning_content.
"""

import json
import re
import secrets
from collections.abc import Iterable, Iterator
from typing import Any

# `f9-ai mcp` in a client, as its tools' names begin, its punctuation aside: mcp__f9-ai__knowledge_search.
SWARM_SERVER = ("mcpf9ai", "f9ai")
STOP_REASONS = {"stop": "end_turn", "length": "max_tokens", "tool_calls": "tool_use", "function_call": "tool_use"}


def text_of(content: Any) -> str:
    """Return the text of `content`: a string, or blocks of which the text ones count."""
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return "\n".join(parts)


def image_part(block: dict[str, Any]) -> dict[str, Any] | None:
    """Return an Anthropic image block as an OpenAI image part, None for a source of another kind."""
    source = block.get("source") or {}
    if source.get("type") == "base64":
        return {
            "type": "image_url",
            "image_url": {"url": f"data:{source.get('media_type')};base64,{source.get('data')}"},
        }
    if source.get("type") == "url":
        return {"type": "image_url", "image_url": {"url": source.get("url")}}
    return None


def user_messages(content: Any) -> list[dict[str, Any]]:
    """Return a user turn of Anthropic as OpenAI messages: the results of tools first, a message each, then what
    the user says, in one message.
    """
    if isinstance(content, str):
        return [{"role": "user", "content": content}]
    results: list[dict[str, Any]] = []
    parts: list[dict[str, Any]] = []
    for block in content or []:
        kind = block.get("type")
        if kind == "tool_result":
            text = text_of(block.get("content"))
            if block.get("is_error"):
                text = f"Error: {text}"
            results.append({"role": "tool", "tool_call_id": block.get("tool_use_id"), "content": text})
        elif kind == "text":
            parts.append({"type": "text", "text": block.get("text", "")})
        elif kind == "image":
            image = image_part(block)
            if image is not None:
                parts.append(image)
    if not parts:
        return results
    if all(part["type"] == "text" for part in parts):
        return [*results, {"role": "user", "content": "\n".join(part["text"] for part in parts)}]
    return [*results, {"role": "user", "content": parts}]


def assistant_message(content: Any) -> dict[str, Any]:
    """Return an assistant turn of Anthropic as an OpenAI message: its text, its tool uses as tool calls, and its
    thinking as its reasoning_content.
    """
    if isinstance(content, str):
        return {"role": "assistant", "content": content}
    texts: list[str] = []
    thoughts: list[str] = []
    calls: list[dict[str, Any]] = []
    for block in content or []:
        if block.get("type") == "text":
            texts.append(str(block.get("text", "")))
        elif block.get("type") == "thinking" and block.get("thinking"):
            thoughts.append(str(block["thinking"]))
        elif block.get("type") == "tool_use":
            arguments = json.dumps(block.get("input") or {})
            calls.append(
                {
                    "id": block.get("id"),
                    "type": "function",
                    "function": {"name": block.get("name"), "arguments": arguments},
                }
            )
    message: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts) or None}
    if thoughts:
        message["reasoning_content"] = "\n".join(thoughts)
    if calls:
        message["tool_calls"] = calls
    return message


def blocks(content: Any) -> list[dict[str, Any]]:
    """Return the content of a message as blocks: a string as one text block."""
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    return [block for block in content or [] if isinstance(block, dict)]


def called_tools(request: dict[str, Any]) -> dict[str, int]:
    """Return the tool calls whose results `request`, of Anthropic's API or OpenAI's, brings back to the model: how
    many of each tool the client ran of the model's last answer. A request with no results, such as the first of a
    session, has none. The calls of F9 AI's own MCP server are left out: that server tells of them itself.
    """
    messages = [message for message in request.get("messages") or [] if isinstance(message, dict)]
    results: set[str] = set()
    index = len(messages) - 1
    while index >= 0 and messages[index].get("role") == "tool":  # OpenAI's: a message for each result
        results.add(str(messages[index].get("tool_call_id") or ""))
        index -= 1
    if not results and index >= 0 and messages[index].get("role") == "user":  # Anthropic's: blocks of the last
        content = blocks(messages[index].get("content"))
        results = {str(block.get("tool_use_id") or "") for block in content if block.get("type") == "tool_result"}
        index -= 1
    if not results or index < 0:
        return {}
    answer = messages[index]  # whose calls they are: the model's answer, just before them
    names = [
        str(block.get("name") or "")
        for block in blocks(answer.get("content"))
        if block.get("type") == "tool_use" and str(block.get("id") or "") in results
    ]
    for call in answer.get("tool_calls") or []:
        function = call.get("function") if isinstance(call, dict) else None
        if isinstance(function, dict) and str(call.get("id") or "") in results:
            names.append(str(function.get("name") or ""))
    counts: dict[str, int] = {}
    for name in names:
        if name and not re.sub(r"[^a-z0-9]", "", name.lower()).startswith(SWARM_SERVER):
            counts[name] = counts.get(name, 0) + 1
    return counts


def plain(block: dict[str, Any]) -> dict[str, Any]:
    """Return a block of a turn as a chat template takes it: a reference to a tool, which only Anthropic's API
    expands, as a line that names the tool, also within the result of a tool.
    """
    if block.get("type") == "tool_reference":
        return {"type": "text", "text": f"The tool {block.get('tool_name')} is loaded: call it."}
    if block.get("type") == "tool_result" and isinstance(block.get("content"), list):
        return {**block, "content": [plain(part) for part in block["content"] if isinstance(part, dict)]}
    return block


def normalized(request: dict[str, Any]) -> dict[str, Any]:
    """Return Anthropic `request` as every chat template takes it: the system messages that Claude Code puts among
    the turns, such as its context of the session, in the system prompt, in their order, as one text; the turns of
    one role that then follow each other joined, so that the roles alternate; references to tools as text; and
    every tool given at once, as no server here loads them later.
    """
    system = [text_of(request.get("system"))]
    turns: list[dict[str, Any]] = []
    for message in request.get("messages") or []:
        if message.get("role") == "system":
            system.append(text_of(message.get("content")))
            continue
        if isinstance(message.get("content"), list):
            message = {**message, "content": [plain(block) for block in blocks(message["content"])]}
        if turns and turns[-1]["role"] == message.get("role"):
            turns[-1] = {**turns[-1], "content": [*blocks(turns[-1]["content"]), *blocks(message.get("content"))]}
        else:
            turns.append(dict(message))
    found = {**request, "messages": turns}
    if request.get("tools"):
        found["tools"] = [
            {key: value for key, value in tool.items() if key != "defer_loading"} for tool in request["tools"]
        ]
    joined = "\n\n".join(text for text in system if text.strip())
    if joined:
        found["system"] = joined
    else:
        found.pop("system", None)
    return found


def tool_choice(choice: dict[str, Any] | None) -> Any:
    """Return Anthropic's tool choice as OpenAI's, None for the default."""
    kind = (choice or {}).get("type")
    if kind == "any":
        return "required"
    if kind == "tool":
        return {"type": "function", "function": {"name": (choice or {}).get("name")}}
    if kind in ("auto", "none"):
        return kind
    return None


def to_openai(request: dict[str, Any], model: str, max_tokens: int | None = None) -> dict[str, Any]:
    """Return Anthropic `request` as an OpenAI chat request of `model`, its output at most `max_tokens`."""
    request = normalized(request)
    messages: list[dict[str, Any]] = []
    system = text_of(request.get("system"))
    if system:
        messages.append({"role": "system", "content": system})
    for message in request.get("messages") or []:
        if message.get("role") == "assistant":
            messages.append(assistant_message(message.get("content")))
        else:
            messages.extend(user_messages(message.get("content")))
    body: dict[str, Any] = {"model": model, "messages": messages}
    limit = request.get("max_tokens")
    if limit is not None:
        body["max_tokens"] = min(int(limit), max_tokens) if max_tokens else int(limit)
    for name in ("temperature", "top_p"):
        if request.get(name) is not None:
            body[name] = request[name]
    if request.get("stop_sequences"):
        body["stop"] = request["stop_sequences"]
    tools = []
    for tool in request.get("tools") or []:
        if "input_schema" not in tool:  # a server tool of Anthropic's, such as web search: not here
            continue
        function = {
            "name": tool["name"],
            "description": tool.get("description", ""),
            "parameters": tool["input_schema"],
        }
        tools.append({"type": "function", "function": function})
    if tools:
        body["tools"] = tools
        choice = tool_choice(request.get("tool_choice"))
        if choice is not None:
            body["tool_choice"] = choice
    if request.get("stream"):
        body["stream"] = True
        body["stream_options"] = {"include_usage": True}
    return body


def message_id() -> str:
    """Return a new id of a message, as Anthropic's look."""
    return f"msg_{secrets.token_hex(12)}"


def parsed(arguments: str) -> dict[str, Any]:
    """Return the arguments of a tool call as an object, empty when they are not JSON."""
    try:
        found = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return {}
    return found if isinstance(found, dict) else {}


def from_openai(answer: dict[str, Any], model: str) -> dict[str, Any]:
    """Return OpenAI's whole `answer` as an Anthropic message of `model`."""
    choice = (answer.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    content: list[dict[str, Any]] = []
    thought = message.get("reasoning_content") or message.get("reasoning")  # vLLM's, older and newer
    if thought:
        content.append({"type": "thinking", "thinking": thought, "signature": ""})
    if message.get("content"):
        content.append({"type": "text", "text": message["content"]})
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        content.append(
            {
                "type": "tool_use",
                "id": call.get("id") or f"toolu_{secrets.token_hex(12)}",
                "name": function.get("name"),
                "input": parsed(function.get("arguments", "")),
            }
        )
    usage = answer.get("usage") or {}
    return {
        "id": message_id(), "type": "message", "role": "assistant", "model": model, "content": content,
        "stop_reason": STOP_REASONS.get(choice.get("finish_reason") or "stop", "end_turn"), "stop_sequence": None,
        "usage": {"input_tokens": usage.get("prompt_tokens", 0), "output_tokens": usage.get("completion_tokens", 0)},
    }  # fmt: skip


def event(kind: str, data: dict[str, Any]) -> bytes:
    """Return an event of Anthropic's stream."""
    return f"event: {kind}\ndata: {json.dumps({'type': kind, **data})}\n\n".encode()


def chunks_of(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Return the chunks of an OpenAI stream, from its lines, until [DONE]."""
    for line in lines:
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            return
        try:
            yield json.loads(data)
        except json.JSONDecodeError:
            continue


def closed(index: int, kind: str) -> Iterator[bytes]:
    """Return the events that close the open block `index` of `kind`, if any: a thinking block's empty signature
    first, as Anthropic's API wants one before it closes, and as llama.cpp sends it.
    """
    if index < 0:
        return
    if kind == "thinking":
        yield event("content_block_delta", {"index": index, "delta": {"type": "signature_delta", "signature": ""}})
    yield event("content_block_stop", {"index": index})


def stream_events(lines: Iterable[str], model: str) -> Iterator[bytes]:
    """Return the events of an Anthropic stream of `model`, from the lines of an OpenAI stream: a block of thinking
    and one of text as they come, a block for each tool call with its arguments as they come, and the end with the
    stop reason and the usage, once the stream is over.
    """
    yield event("message_start", {"message": {
        "id": message_id(), "type": "message", "role": "assistant", "model": model, "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 0, "output_tokens": 0},
    }})  # fmt: skip
    index = -1  # of the open block
    open_kind = ""  # thinking, text, or the index of the tool call of OpenAI's that the open block is
    stop = "end_turn"
    usage: dict[str, Any] = {}
    for chunk in chunks_of(lines):
        usage = chunk.get("usage") or usage
        for choice in chunk.get("choices") or []:
            delta = choice.get("delta") or {}
            thought = delta.get("reasoning_content") or delta.get("reasoning")
            if thought:
                if open_kind != "thinking":
                    yield from closed(index, open_kind)
                    index += 1
                    open_kind = "thinking"
                    started = {"type": "thinking", "thinking": "", "signature": ""}
                    yield event("content_block_start", {"index": index, "content_block": started})
                yield event(
                    "content_block_delta", {"index": index, "delta": {"type": "thinking_delta", "thinking": thought}}
                )
            if delta.get("content"):
                if open_kind != "text":
                    yield from closed(index, open_kind)
                    index += 1
                    open_kind = "text"
                    yield event("content_block_start", {"index": index, "content_block": {"type": "text", "text": ""}})
                yield event(
                    "content_block_delta", {"index": index, "delta": {"type": "text_delta", "text": delta["content"]}}
                )
            for call in delta.get("tool_calls") or []:
                key = f"tool {call.get('index', 0)}"
                function = call.get("function") or {}
                if open_kind != key:
                    yield from closed(index, open_kind)
                    index += 1
                    open_kind = key
                    tool = call.get("id") or f"toolu_{secrets.token_hex(12)}"
                    block: dict[str, Any] = {
                        "type": "tool_use",
                        "id": tool,
                        "name": function.get("name") or "",
                        "input": {},
                    }
                    yield event("content_block_start", {"index": index, "content_block": block})
                if function.get("arguments"):
                    partial = {"type": "input_json_delta", "partial_json": function["arguments"]}
                    yield event("content_block_delta", {"index": index, "delta": partial})
            if choice.get("finish_reason"):
                stop = STOP_REASONS.get(choice["finish_reason"], "end_turn")
    yield from closed(index, open_kind)
    tokens = {"input_tokens": usage.get("prompt_tokens", 0), "output_tokens": usage.get("completion_tokens", 0)}
    yield event("message_delta", {"delta": {"stop_reason": stop, "stop_sequence": None}, "usage": tokens})
    yield event("message_stop", {})


def count_tokens(request: dict[str, Any]) -> int:
    """Return about how many tokens Anthropic `request` takes: a quarter of its characters."""
    text = json.dumps([request.get("system") or "", request.get("messages") or [], request.get("tools") or []])
    return max(1, len(text) // 4)


def items_of(answer: bytes) -> Iterator[dict[str, Any]]:
    """Return the JSON objects of an answer of Anthropic's API or OpenAI's: the events of a stream, or the whole."""
    text = answer.decode(errors="replace")
    datas = [line[5:].strip() for line in text.splitlines() if line.startswith("data:")] or [text]
    for data in datas:
        try:
            item = json.loads(data)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            yield item


def stop_of(answer: bytes) -> str:
    """Return why an answer of Anthropic's API or OpenAI's ended, a stream or whole, as Anthropic's API names it,
    such as tool_use for one that calls tools; empty when it does not say.
    """
    found = ""
    for item in items_of(answer):
        delta = item.get("delta")
        if isinstance(delta, dict) and delta.get("stop_reason"):  # Anthropic's, at the end of a stream
            found = str(delta["stop_reason"])
        elif item.get("stop_reason"):  # Anthropic's, whole
            found = str(item["stop_reason"])
        for choice in item.get("choices") or []:  # OpenAI's, whole or at the end of a stream
            if isinstance(choice, dict) and choice.get("finish_reason"):
                found = STOP_REASONS.get(str(choice["finish_reason"]), "end_turn")
    return found


def usage_of(answer: bytes) -> dict[str, int]:
    """Return the tokens that an answer of Anthropic's API or OpenAI's used, a stream or whole, as Anthropic's API
    names them: in, read from the cache, written to it, and out; none it does not say.
    """
    found: dict[str, int] = {}
    for item in items_of(answer):
        usage = item.get("usage") or (item.get("message") or {}).get("usage") or {}
        if not isinstance(usage, dict):
            continue
        if "prompt_tokens" in usage or "completion_tokens" in usage:  # OpenAI's API, as Anthropic's names it
            cached = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
            usage = {
                "input_tokens": max(int(usage.get("prompt_tokens") or 0) - cached, 0),
                "cache_read_input_tokens": cached, "output_tokens": int(usage.get("completion_tokens") or 0),
            }  # fmt: skip
        for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"):
            if usage.get(key) is not None:
                found[key] = max(found.get(key, 0), int(usage[key]))
    return found
