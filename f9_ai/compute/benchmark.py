"""Measure a chat model on its server: how fast it reads and writes at a short and a long context, alone and with two
requests at once, the GPU memory and the RAM it takes, whether its tool calls work and, on request, whether it finds
what a nearly full context holds.

`f9-ai benchmark` starts the server; `Bench` sends it the same requests for every model and keeps what it measured in
a `Result`. Speeds come from llama.cpp's timings when the server gives them, else from the clock. Every request thinks
at the model's default effort, as agents' requests do: a template may put the effort first in the prompt, where a
change would have the server read a whole conversation again.
"""

import json
import os
import time
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from f9_ai.agents.model import ChatModel, Reply
from f9_ai.log import logger

SHORT = 2000  # tokens of source files before the tasks at a short context
LONG = 30000  # and at a long one, at most half the context of a slot
TASK_TOKENS = 800  # what a task may write, its thinking included
ANSWER_TOKENS = 4000  # what a turn of the tool check, or the answer of the full-context check, may write
FULL = 0.9  # the share of a slot's context that the full-context check fills
ANSWER_CHARS = 300  # of an answer of the full-context check that missed a code, what the table shows
CHARS_PER_TOKEN = 4.0  # of the source files, a first guess until the server counts samples of them
SAMPLES = 400  # pieces of a text whose tokens the server counts, spread over it, before it reads the text
SAMPLE_CHARS = 1000  # of each piece: a quarter of the text at most in all
INTRO = "Here are source files of the Python standard library.\n\n"
TASKS = (
    "Write a Python module that implements an LRU cache with a time to live per entry, with type hints and "
    "docstrings, then pytest tests for it. Write the code only.",
    "Explain in detail, step by step, what the last function in these files does and how it could fail.",
    "Plan, in prose, how you would split these files into smaller modules: the steps, the risks and how you would "
    "test each step.",
)
# Hidden in the full context at a tenth, a half and nine tenths of it.
HIDDEN = ((0.1, "AZURE-7341"), (0.5, "CRIMSON-2958"), (0.9, "VIOLET-8126"))
QUESTION = "Three codes of the form WORD-NUMBER are hidden in the files above. List the three codes, nothing else."
NOTES = "The group meeting moves to Thursday at 15:00, in room 2."
READ_FILE = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Return the text of a file.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "the path of the file"}},
            "required": ["path"],
        },
    },
}
COLUMNS = (
    "model", "pc", "slots x context", "load s", "GPU MiB", "RAM MiB", "read/s", "write/s", "write/s long",
    "drafts kept", "two at once/s", "re-read", "tools", "full context",
)  # fmt: skip


@dataclass
class Result:
    """What the benchmark of one model measured: None or empty where it measured nothing."""

    model: str
    pc: str = ""
    slots: int | None = None
    context: int | None = None  # tokens of one slot
    load_s: float | None = None  # from the start of its server until it answered
    gpu_mib: int | None = None  # the most GPU memory its server took, as seen after each step
    ram_mib: int | None = None  # the most RAM it took from the pc's available RAM, as seen after each step
    read: float | None = None  # tokens per second it read the long context at
    short: float | None = None  # tokens per second it wrote the tasks at, after the short context
    long: float | None = None  # and after the long one
    accepted: float | None = None  # the share of drafted tokens kept, with a draft model
    two: float | None = None  # tokens per second it wrote two tasks at, at once, together
    reread: int | None = None  # the most tokens a later turn of a conversation read again
    tools: str = ""  # "ok", or what went wrong with a tool call
    full: str = ""  # the full-context check: the codes found, at what depth, and the speeds there
    answer: str = ""  # what the model answered the full-context check, when it missed a code
    error: str = ""


def source_text(chars: int, hide: bool = False) -> str:
    """Return `chars` characters of the Python standard library's source files, the same each time, with the codes of
    HIDDEN on lines of their own if `hide`.
    """
    library = Path(os.__file__).parent
    paths = []
    for path in library.rglob("*.py"):
        if "site-packages" not in path.parts:
            paths.append(path)
    # In an order fixed but unlike the alphabet's, which puts the dense tables of encodings/ together: any part of the
    # text has about as many tokens a character as the whole, which the count of samples of it then gives.
    paths.sort(key=lambda path: zlib.crc32(str(path.relative_to(library)).encode()))
    parts = []
    size = 0
    for path in paths:
        if size >= chars:
            break
        part = f"# File {path.relative_to(library)}\n{path.read_text(errors='replace')}\n"
        parts.append(part)
        size += len(part)
    text = "".join(parts)[:chars]
    if hide:
        for share, code in reversed(HIDDEN):  # the last first, so that the earlier places stay where they were
            cut = text.rfind("\n", 0, int(len(text) * share)) + 1
            text = f"{text[:cut]}# The code to remember is {code}.\n{text[cut:]}"
    return text


def timed_chat(
    client: ChatModel, messages: list[dict[str, Any]], tools: list[dict[str, Any]], max_tokens: int
) -> tuple[Reply, float]:
    """Send `messages` to `client` and return its reply with the seconds it took."""
    start = time.monotonic()
    reply = client.chat(messages, tools, max_tokens=max_tokens)
    return reply, time.monotonic() - start


def answered(reply: Reply) -> dict[str, Any]:
    """Return `reply` as the assistant's message of the conversation, its thinking kept, as agents keep it: the next
    request then begins as the server's cache ends.
    """
    return {"role": "assistant", "content": reply.content, "reasoning_content": reply.reasoning}


def writing(timed: list[tuple[Reply, float]]) -> float | None:
    """Return the tokens per second the server wrote the replies of `timed` at: by its timings, else by the clock,
    which counts the reading of each prompt too. None when it wrote nothing.
    """
    tokens = 0
    seconds = 0.0
    for reply, elapsed in timed:
        if reply.timings.get("predicted_ms"):
            tokens += int(reply.timings["predicted_n"])
            seconds += float(reply.timings["predicted_ms"]) / 1000
        else:
            tokens += reply.completion_tokens
            seconds += elapsed
    return tokens / seconds if tokens and seconds else None


class Bench:
    """The requests of the benchmark of one model to its server, for `result`: `connect` returns a new client of the
    server, `memory` the GPU memory and the RAM the server takes now, each None when it cannot tell.
    """

    def __init__(
        self,
        result: Result,
        connect: Callable[[], ChatModel],
        memory: Callable[[], tuple[int | None, int | None]],
    ) -> None:
        self.result = result
        self.connect = connect
        self.memory = memory
        self.client = connect()
        self.chars_per_token = CHARS_PER_TOKEN
        self.drafted = 0
        self.kept = 0

    def run(self, full: bool) -> None:
        """Measure the model step by step, with the full-context check if `full`: what a step measured stays in the
        result when a later one fails.
        """
        result = self.result
        result.context = self.client.n_ctx
        self.measured()
        result.tools = self.check_tools()
        logger.info(f"{result.model}: tool call {result.tools}")
        self.chars_per_token = self.chars_of(source_text(int(LONG * self.chars_per_token)))
        result.short, _ = self.speed(SHORT)
        self.measured()
        result.long, result.read = self.speed(min(LONG, self.client.n_ctx // 2))
        self.measured()
        logger.info(f"{result.model}: writes {number(result.short)}/s, {number(result.long)}/s at the long context")
        if (result.slots or 1) > 1:
            result.two = self.two_at_once()
            self.measured()
            logger.info(f"{result.model}: writes {number(result.two)}/s with two requests at once")
        if full:
            result.full = self.full_context()
            self.measured()
            logger.info(f"{result.model}: full context: {result.full}")

    def measured(self) -> None:
        """Keep the GPU memory and the RAM the server takes now, each when it is the most seen yet."""
        gpu, ram = self.memory()
        if gpu is not None:
            self.result.gpu_mib = max(self.result.gpu_mib or 0, gpu)
        if ram is not None:
            self.result.ram_mib = max(self.result.ram_mib or 0, ram)

    def counted(self, timed: tuple[Reply, float]) -> tuple[Reply, float]:
        """Count the drafted tokens of the reply of `timed` and those kept, and return `timed`."""
        timings = timed[0].timings
        self.drafted += int(timings.get("draft_n") or 0)
        self.kept += int(timings.get("draft_n_accepted") or 0)
        if self.drafted:
            self.result.accepted = self.kept / self.drafted
        return timed

    def ask(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, max_tokens: int = TASK_TOKENS
    ) -> tuple[Reply, float]:
        """Send `messages` to the model and return its reply with the seconds it took."""
        return self.counted(timed_chat(self.client, messages, tools or [], max_tokens))

    def check_tools(self) -> str:
        """Return "ok" when the model calls a tool as asked and answers from what it returned, else what went wrong."""
        messages: list[dict[str, Any]] = [
            {"role": "user", "content": "What does the file notes.txt say? Read it with the read_file tool."}
        ]
        reply, _ = self.ask(messages, [READ_FILE], ANSWER_TOKENS)
        if not reply.tool_calls:
            return "no tool call"
        call = reply.tool_calls[0]
        try:
            arguments = json.loads(call.arguments)
        except ValueError:
            return f"arguments not JSON: {call.arguments[:80]}"
        if call.name != "read_file" or not isinstance(arguments, dict) or arguments.get("path") != "notes.txt":
            return f"called {call.name} with {call.arguments[:80]}"
        function = {"name": call.name, "arguments": call.arguments}
        messages.append(
            {
                "role": "assistant",
                "content": reply.content,
                "reasoning_content": reply.reasoning,
                "tool_calls": [{"id": call.id, "type": "function", "function": function}],
            }
        )
        messages.append({"role": "tool", "tool_call_id": call.id, "content": NOTES})
        answer, _ = self.ask(messages, [READ_FILE], ANSWER_TOKENS)
        return "ok" if "Thursday" in answer.content else "did not answer from the result"

    def speed(self, tokens: int) -> tuple[float | None, float | None]:
        """Run TASKS after `tokens` of source files, one after another in one conversation, as an agent's turns: return
        the tokens per second the server wrote them at, and those it read the files at before the first; keep the most
        tokens a later turn read again of what the server had cached.
        """
        files = source_text(int(tokens * self.chars_per_token))
        messages: list[dict[str, Any]] = [{"role": "user", "content": f"{INTRO}{files}\n\n{TASKS[0]}"}]
        timed = [self.ask(messages)]
        for task in TASKS[1:]:
            messages.append(answered(timed[-1][0]))
            messages.append({"role": "user", "content": task})
            timed.append(self.ask(messages))
        for reply, _ in timed[1:]:
            self.result.reread = max(self.result.reread or 0, reply.prompt_tokens - reply.cached_tokens)
        return writing(timed), timed[0][0].timings.get("prompt_per_second")

    def two_at_once(self) -> float | None:
        """Return the tokens per second the server writes two tasks at, sent at once, together."""
        files = source_text(int(SHORT * self.chars_per_token))
        start = time.monotonic()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = []
            for task in TASKS[:2]:
                messages = [{"role": "user", "content": f"{INTRO}{files}\n\n{task}"}]
                futures.append(pool.submit(timed_chat, self.connect(), messages, [], TASK_TOKENS))
            replies = []
            for future in futures:
                replies.append(self.counted(future.result()))
        elapsed = time.monotonic() - start
        tokens = 0
        for reply, _ in replies:
            tokens += reply.completion_tokens
        return tokens / elapsed if tokens else None

    def full_context(self) -> str:
        """Fill FULL of a slot's context with source files that hide the codes of HIDDEN, ask for them, then for a
        task: return how many codes the model found, at what depth, the tokens per second the server read the files
        and wrote the task at, and what the task read again.
        """
        tokens = int(self.client.n_ctx * FULL)
        self.chars_per_token = self.chars_of(source_text(int(tokens * self.chars_per_token)))
        files = source_text(int(tokens * self.chars_per_token), hide=True)
        messages: list[dict[str, Any]] = [{"role": "user", "content": f"{INTRO}{files}\n\n{QUESTION}"}]
        answer, _ = self.ask(messages, max_tokens=ANSWER_TOKENS)
        found = 0
        for _, code in HIDDEN:
            if code in answer.content:
                found += 1
        if found < len(HIDDEN):
            self.result.answer = missed(answer)
        messages.append(answered(answer))
        messages.append({"role": "user", "content": TASKS[1]})
        task = self.ask(messages)
        reread = task[0].prompt_tokens - task[0].cached_tokens
        return (
            f"{found}/{len(HIDDEN)} codes at {answer.prompt_tokens} tokens, read "
            f"{number(answer.timings.get('prompt_per_second'))}/s, write {number(writing([task]))}/s, re-read {reread}"
        )

    def chars_of(self, files: str) -> float:
        """Return the characters per token of `files`, as the server counts them in up to SAMPLES pieces spread over
        them.
        """
        count = max(1, min(SAMPLES, len(files) // (4 * SAMPLE_CHARS)))
        step = len(files) // count
        pieces = []
        for index in range(count):
            pieces.append(files[index * step : index * step + SAMPLE_CHARS])
        sample = "".join(pieces)
        reply, _ = self.ask([{"role": "user", "content": sample}], max_tokens=1)
        return len(sample) / reply.prompt_tokens if reply.prompt_tokens else self.chars_per_token


def missed(reply: Reply) -> str:
    """Return what `reply` answered, on one line and at most ANSWER_CHARS long, or why it answered nothing."""
    content = " ".join(reply.content.split())
    if not content:
        if reply.finish_reason == "length":
            return f"nothing: it was still thinking when its {ANSWER_TOKENS} tokens ran out"
        return "nothing"
    if len(content) > ANSWER_CHARS:
        content = content[: ANSWER_CHARS - 3] + "..."
    return repr(content)


def number(value: float | None) -> str:
    """Return `value` rounded to a whole number, "-" when it is None."""
    return "-" if value is None else f"{value:.0f}"


def cells(result: Result) -> list[str]:
    """Return the cells of the row of `result`, in the order of COLUMNS."""
    context = f"{result.slots or 1} x {result.context}" if result.context else "-"
    accepted = "-" if result.accepted is None else f"{result.accepted:.0%}"
    return [
        result.model, result.pc or "-", context, number(result.load_s), number(result.gpu_mib), number(result.ram_mib),
        number(result.read), number(result.short), number(result.long), accepted, number(result.two),
        number(result.reread), result.tools or "-", result.full or "-",
    ]  # fmt: skip


def table(results: list[Result]) -> str:
    """Return `results` as a table, a row per model, with the answers of full-context checks that missed a code and
    the errors below it.
    """
    rows = [list(COLUMNS)]
    for result in results:
        rows.append(cells(result))
    widths = []
    for column in range(len(COLUMNS)):
        widths.append(max(len(row[column]) for row in rows))
    lines = []
    for row in rows:
        padded = []
        for cell, width in zip(row, widths, strict=True):
            padded.append(cell.ljust(width))
        lines.append("  ".join(padded).rstrip())
    for result in results:
        if result.answer:
            lines.append(f"{result.model}: answered the full-context check with {result.answer}")
        if result.error:
            lines.append(f"{result.model}: {result.error}")
    return "\n".join(lines) + "\n"
