"""The agent loop: ask the model, run the tools it calls, repeat until it reports back."""

import datetime as dt
import json
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import openai

from f9_swarm.agents.model import ModelClient, Reply
from f9_swarm.agents.runs import Run, RunStore
from f9_swarm.agents.tools import MODE_DESCRIPTIONS, MODE_TOOLS, Tools
from f9_swarm.log import logger

KEEP_RECENT = 6  # trailing messages that compaction leaves alone
MAX_NUDGES = 2  # follow-ups when a reply is cut off or empty
ELIDED = "[... older tool output elided to save context, re-run the tool if you need it again]"

CUT_OFF = "Your reply was cut off by the output token limit. Continue, and be more concise."
ASK_REPORT = "Please give your final report now."
TURN_LIMIT = "Turn limit reached. Do not call any more tools. Give your final report now, including what is unfinished."
STOP_REPORT = "Do not call any more tools. Give your final report now, including what is unfinished."
REPORT = """When you are done, reply WITHOUT calling any tool. That reply is your final report. Claude sees only it, not your tool calls or reasoning, so make it self-contained and concise:
- the answer or what you did, and the result
- files created or modified (paths)
- how you verified it and the outcome (say plainly if you did not verify, or if something failed)
- assumptions and open issues
Be factual: never claim you ran, tested or checked something you did not."""
DELEGATED = "You are a coding agent working as a sub-agent for Claude, another AI assistant, which delegated the task below to you. Work autonomously, you cannot ask questions. If something is ambiguous, make a reasonable choice and state it in your report."


@dataclass
class Directive:
    """What the swarm tells a running agent before a turn: messages to read, or to stop and report."""

    messages: list[str] = field(default_factory=list)
    stop: str | None = None  # why the run must end now, such as a spent budget


@dataclass
class AgentConfig:
    """Defaults of a run, from the `agent` section of the config. Command line flags override them."""

    model: str = ""  # the model of a run, a name from the `models` section
    mode: str = "read"
    max_turns: int = 40
    max_tokens: int = 32768
    effort: str | None = None  # passed to the chat template as `reasoning_effort`
    temperature: float | None = None  # None leaves it to the server
    compact_at: float = 0.75  # fraction of the context window that triggers compaction
    request_timeout: float = 1800.0  # seconds, a request can queue behind others on a busy server

    def __post_init__(self) -> None:
        if self.mode not in MODE_TOOLS:
            raise ValueError(f"agent.mode '{self.mode}' is not one of {', '.join(MODE_TOOLS)}.")
        self.model = str(self.model)
        self.max_turns = int(self.max_turns)
        self.max_tokens = int(self.max_tokens)
        self.effort = None if self.effort is None else str(self.effort)
        self.temperature = None if self.temperature is None else float(self.temperature)
        self.compact_at = float(self.compact_at)
        self.request_timeout = float(self.request_timeout)
        if self.max_turns < 1 or self.max_tokens < 1 or self.request_timeout <= 0:
            raise ValueError("agent.max_turns, agent.max_tokens and agent.request_timeout must be positive.")
        if not 0 < self.compact_at <= 1:
            raise ValueError(f"agent.compact_at must be in (0, 1], got {self.compact_at}.")


def system_prompt(workdir: Path, mode: str, preamble: str = DELEGATED, finishing: str = REPORT) -> str:
    """Return the system prompt for a run in `workdir` with permission `mode`.

    `preamble` says who the agent works for, and `finishing` how it ends its work.
    """
    tools = MODE_TOOLS[mode]
    tools_line = f"Tools available: {', '.join(tools)}." if tools else "No tools."
    return f"""{preamble}

Environment
- Machine: {socket.gethostname()} (Linux). Date: {dt.datetime.now().astimezone():%Y-%m-%d}.
- Working directory: {workdir}. Relative paths in tool calls resolve against it.
- Permission mode "{mode}": {MODE_DESCRIPTIONS[mode]}
- {tools_line}

How to work
- Ground everything in the real files: read before you claim or edit. Never guess file contents.
- Keep tool output small: locate things with grep or glob, see a big file's structure with outline, then read only the lines you need with read_file offset and limit.
- Keep searches focused: search the working directory or one specific directory with a specific pattern. Never search the whole filesystem. Find an installed Python package with find_module.
- Use git for history and changes, such as git diff, log, show and blame.
- Prefer edit_file for targeted changes, write_file for new files or full rewrites.
- If you can run commands, verify your work (run the code or the tests) before finishing.

Finishing
{finishing}"""


def compact(messages: list[dict[str, Any]], keep_recent: int = KEEP_RECENT) -> int:
    """Shorten old tool outputs and drop old reasoning in place, and return how many messages changed."""
    changed = 0
    # The system prompt and the task (first two messages) are never touched.
    for message in messages[2 : max(2, len(messages) - keep_recent)]:
        content = message.get("content") or ""
        if message["role"] == "tool" and len(content) > 400 and ELIDED not in content:
            message["content"] = f"{content[:300]}\n{ELIDED}"
            changed += 1
        elif message["role"] == "assistant" and "reasoning_content" in message:
            del message["reasoning_content"]
            changed += 1
    return changed


def preview(arguments: str) -> str:
    """Return a one-line summary of tool call `arguments` for the progress log."""
    try:
        values = json.loads(arguments)
    except json.JSONDecodeError:
        return arguments[:120]
    if not isinstance(values, dict):
        return arguments[:120]
    parts = []
    for key, value in values.items():
        if isinstance(value, str) and key in ("content", "old_string", "new_string"):
            parts.append(f"{key}=<{len(value)} chars>")
        elif isinstance(value, str) and (len(value) > 100 or "\n" in value):
            parts.append(f"{key}={value.splitlines()[0][:100]!r}...")
        else:
            parts.append(f"{key}={value!r}")
    return ", ".join(parts)


class Agent:
    """Drive one run: alternate model turns and tool calls until the model reports back."""

    def __init__(
        self,
        run: Run,
        model: ModelClient,
        tools: Tools,
        store: RunStore,
        config: AgentConfig,
        before_turn: Callable[[Run], Directive] | None = None,
    ) -> None:
        self.run = run
        self.model = model
        self.tools = tools
        self.store = store
        self.max_turns = config.max_turns
        self.budget = int(model.n_ctx * config.compact_at)
        self.before_turn = before_turn  # asked before every turn, by the swarm

    def execute(self) -> str:
        """Run the loop and return the final report."""
        start = time.monotonic()
        nudges = 0
        # A resumed run gets max_turns more turns, counted from where it is.
        self.run.max_turns = self.run.turns + self.max_turns
        for _ in range(self.max_turns):
            directive = self.before_turn(self.run) if self.before_turn is not None else Directive()
            if directive.messages:
                self._tell("\n\n".join(directive.messages))
            if directive.stop is not None:
                logger.info(f"Stopping: {directive.stop}")
                self._tell(f"{directive.stop} {STOP_REPORT}")
                self._ask([])
                self.run.status = "stopped"
                break
            reply = self._ask(self.tools.schemas())
            if reply.tool_calls:
                self._run_tools(reply)
                continue
            cut_off = reply.finish_reason == "length"
            if nudges < MAX_NUDGES and (cut_off or not reply.content.strip()):
                nudges += 1
                self.run.messages.append({"role": "user", "content": CUT_OFF if cut_off else ASK_REPORT})
                continue
            self.run.status = "done"
            break
        else:
            logger.info(f"Turn limit ({self.max_turns}) reached, asking for a final report")
            self.run.messages.append({"role": "user", "content": TURN_LIMIT})
            self._ask([])
            self.run.status = "max_turns"
        final = str(self.run.messages[-1]["content"])
        self.run.final = final
        self.run.elapsed_s = round(self.run.elapsed_s + time.monotonic() - start, 1)
        self.store.save(self.run)
        return final

    def _tell(self, text: str) -> None:
        """Add `text` for the model, to the last user message when there is one, since some chat templates refuse two in a row."""
        last = self.run.messages[-1]
        if last["role"] == "user":
            last["content"] = f"{last['content']}\n\n{text}"
        else:
            self.run.messages.append({"role": "user", "content": text})

    def _ask(self, tools: list[dict[str, Any]]) -> Reply:
        """Get one model turn, append it to the transcript and save."""
        self.run.turns += 1
        start = time.monotonic()
        try:
            reply = self.model.chat(self.run.messages, tools)
        except openai.BadRequestError as e:
            # Several large tool outputs in one turn can overflow the window before compaction kicks in.
            if "context" not in str(e).lower() or compact(self.run.messages, keep_recent=2) == 0:
                raise
            logger.info("Context overflow, compacted the history and retrying")
            reply = self.model.chat(self.run.messages, tools)
        message: dict[str, Any] = {"role": "assistant", "content": reply.content}
        if reply.reasoning:
            message["reasoning_content"] = reply.reasoning  # chat templates may keep reasoning across turns
        if reply.tool_calls:
            message["tool_calls"] = []
            for call in reply.tool_calls:
                function = {"name": call.name, "arguments": call.arguments}
                message["tool_calls"].append({"id": call.id, "type": "function", "function": function})
        self.run.messages.append(message)
        self.run.prompt_tokens += reply.prompt_tokens - reply.cached_tokens
        self.run.cached_tokens += reply.cached_tokens
        self.run.completion_tokens += reply.completion_tokens

        context = reply.prompt_tokens + reply.completion_tokens
        speed = f", {reply.tokens_per_second:.0f} tok/s" if reply.tokens_per_second else ""
        action = f"{len(reply.tool_calls)} tool call(s)" if reply.tool_calls else "final reply"
        elapsed = time.monotonic() - start
        logger.info(f"turn {self.run.turns}: {elapsed:.0f}s, ctx {context / 1000:.1f}k{speed}, {action}")
        if context > self.budget:
            changed = compact(self.run.messages)
            logger.info(
                f"Context {context / 1000:.0f}k is over the {self.budget / 1000:.0f}k budget, compacted {changed}"
            )
        self.store.save(self.run)
        return reply

    def _run_tools(self, reply: Reply) -> None:
        """Run the tool calls of `reply`, append their outputs and save."""
        for call in reply.tool_calls:
            logger.info(f"  -> {call.name}({preview(call.arguments)})")
            output = self.tools.call(call.name, call.arguments)
            if output.startswith(("Error", "[exit code", "[timed out")):
                logger.info(f"     {output.splitlines()[0][:160]}")
            self.run.messages.append({"role": "tool", "tool_call_id": call.id, "content": output})
        self.run.tool_calls += len(reply.tool_calls)
        self.run.files_changed = sorted(set(self.run.files_changed) | self.tools.changed)
        self.store.save(self.run)
