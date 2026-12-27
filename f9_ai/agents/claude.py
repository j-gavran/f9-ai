"""Run a task as a headless Claude Code session, for work given to a Claude model.

The session runs with the user's Claude Code login, so no API key is needed. Its file tools read anywhere, as
those of an agent on a local model do, and change files only in its working directory; it loads no settings
files or MCP servers, and anything that would need a permission prompt is refused.
"""

import json
import os
import re
import shlex
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from f9_ai.agents.agent import DELEGATED, REPORT, Directive
from f9_ai.agents.runs import Run, RunStore
from f9_ai.agents.sandbox import claude_command
from f9_ai.log import logger

# The Claude Code tools of each permission mode, the counterparts of `tools.MODE_TOOLS`.
# WebFetch must be named in --tools, which --restricted otherwise strips; what it may fetch is claude.web_domains.
WEB_TOOLS = ["WebSearch", "WebFetch"]
CLAUDE_TOOLS = {
    "none": [],
    "read": ["Read", "Glob", "Grep", *WEB_TOOLS],
    "write": ["Read", "Glob", "Grep", "Edit", "Write", *WEB_TOOLS],
    "full": ["Read", "Glob", "Grep", "Edit", "Write", "Bash", *WEB_TOOLS],
}
REFUSED = ["Bash(git push *)", "Bash(sudo *)"]  # a speed bump, as the bash guard of the local tools
# The read-only git commands, which the modes without Bash may run: to see the work of others on its branch.
READ_GIT = [
    f"Bash(git {command}{rest})"
    for command in ("diff", "log", "show", "status", "blame", "grep", "ls-files", "ls-tree", "rev-parse",
                    "merge-base", "for-each-ref")
    for rest in ("", " *")
]  # fmt: skip
EFFORTS = ("low", "medium", "high", "xhigh", "max")  # what `claude --effort` takes
COMPACT_VARIABLE = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"  # the window of tokens within which Claude Code compacts
COMPACT_ROOM = 33000  # it does so this many tokens before the end of it, measured: room for a reply and the summary
# What Claude Code says of a usage limit its login met, in the result or the error of a session that ends at it.
LIMIT_WORDS = re.compile(r"hit your limit|usage limit|limit reached", re.IGNORECASE)
# Where the credential of a session comes from, as Claude Code's first event says, when it is a key of Anthropic's
# API, which pays every token: not the subscription of a login.
PAID_KEYS = ("ANTHROPIC_API_KEY", "apiKeyHelper", "/login managed key")
# The token counts of a response's usage, which grow while it streams: an event may give one as null or not at all.
TOKEN_COUNTS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
KEY = "key"  # what a session pays for, on such a key: every token


class UsageLimit(RuntimeError):
    """A session met a limit of its Claude login, as Anthropic counts it: of the 5 hours, of the week, or of a model's
    weekly share. `window` names it as Claude Code does, such as five_hour, and `resets` is when it resets, in seconds
    since the epoch; empty when the session did not say. `extra` when Anthropic would have gone on, on extra usage,
    and the session stopped itself, at what it may pay on top of the subscription; else Anthropic refused it.
    """

    def __init__(self, text: str, window: str = "", resets: float = 0.0, extra: bool = False) -> None:
        super().__init__(text)
        self.window = window
        self.resets = resets
        self.extra = extra


@dataclass
class ClaudeModel:
    """A Claude model, from the `models` section of the config. Prices are dollars per million tokens."""

    name: str
    family: str  # its line, which also names the weekly share of a Claude login that it counts against
    id: str  # the model id, such as the one `claude --model` takes
    input_usd: float = 0.0
    output_usd: float = 0.0
    cache_read_usd: float = 0.0
    effort: str | None = None  # its default effort, when the crew and the Admin set none
    backend: str = "claude"

    def __post_init__(self) -> None:
        self.name = str(self.name)
        self.family = str(self.family)
        self.id = str(self.id)
        self.input_usd = float(self.input_usd)
        self.output_usd = float(self.output_usd)
        self.cache_read_usd = float(self.cache_read_usd)
        if not self.family or not self.id:
            raise ValueError(f"models.{self.name}.family and id must be set.")
        self.effort = None if self.effort is None else str(self.effort)
        if self.effort is not None and self.effort not in EFFORTS:
            raise ValueError(f"models.{self.name}.effort '{self.effort}' is not one of {', '.join(EFFORTS)}.")


@dataclass
class ClaudeConfig:
    """How Claude Code sessions run, from the `claude` section of the config."""

    command: str = "claude"
    # The most one run of Claude Code may spend, where it stops; 0 for no cap of its own: a task stops at its budget of
    # tokens, and the Admin's session at what is left of its subforum's budget.
    run_usd: float = 0.0
    # The sites WebFetch may read: ["*"] every one, without opening the sandbox's network to them; a list of domains,
    # such as arxiv.org or *.cern.ch, only those, which the sandbox then opens to Bash too; [] no WebFetch.
    web_domains: list[str] = field(default_factory=lambda: ["*"])

    def __post_init__(self) -> None:
        self.command = str(self.command)
        self.run_usd = float(self.run_usd)
        if self.run_usd < 0:
            raise ValueError(f"claude.run_usd must be 0, for no cap, or more, got {self.run_usd}.")
        if not isinstance(self.web_domains, list):
            raise ValueError(f'claude.web_domains must be a list of domains, or ["*"], got {self.web_domains!r}.')
        self.web_domains = [str(domain).strip() for domain in self.web_domains if str(domain).strip()]


@dataclass
class SessionOptions:
    """What a session gets besides its mode: its instructions, and MCP tools such as the board's."""

    instructions: str = f"{DELEGATED}\n\nFinishing\n{REPORT}"  # appended to Claude Code's system prompt
    mcp_config: Path | None = None  # a JSON file of MCP servers, the only ones the session may use
    mcp_tools: list[str] = field(default_factory=list)  # the MCP tools it may call, such as mcp__swarm__post
    write_dirs: list[str] = field(default_factory=list)  # where it may write besides its working directory: its scratch
    settings: Path | None = None  # a settings file of Claude Code, such as the sandbox of another user's task
    # For a task of another user's subforum, the folders it writes in besides its working directory, its scratch among
    # them: the session then runs in the sandbox of that task's commands. None: unconfined, as its user's own.
    sandbox: list[str] | None = None
    # The dollars it may pay on top of its login's subscription: of extra usage once the subscription is spent, or on a
    # key of Anthropic's API, where every token is paid; it stops itself there. None for no cap: its user's own.
    extra_usd: float | None = None
    leave: list[str] = field(default_factory=list)  # Claude Code's tools of its mode it goes without, such as WebSearch
    notes: Path | None = None  # where it finds what it is told as it works, with the settings of `note_hook`


def note_hook(notes: Path, before_end: str, gate: Path) -> dict[str, Any]:
    """Return the settings with which a session reads the file `notes`, each time there is one, after its next tool,
    runs the command `before_end` each time it is about to end, which may have it go on, and uses no tool of Claude
    Code's own while there is a file `gate`, but reads that instead: the MCP tools see to it themselves.
    """
    taken = shlex.quote(f"{notes}.read")
    command = f"mv {shlex.quote(str(notes))} {taken} 2>/dev/null && cat {taken} || true"
    after = {"matcher": "*", "hooks": [{"type": "command", "command": command}]}
    refuse = f"if [ -s {shlex.quote(str(gate))} ]; then cat {shlex.quote(str(gate))} >&2; exit 2; fi"
    # ToolSearch finds the MCP tool that opens the gate, where Claude Code does not show it at once.
    before = {"matcher": "^(?!mcp__|ToolSearch).*", "hooks": [{"type": "command", "command": refuse}]}
    end = {"hooks": [{"type": "command", "command": before_end}]}
    return {"hooks": {"PreToolUse": [before], "PostToolUse": [after], "Stop": [end]}}


def leave_note(notes: Path, messages: list[str]) -> None:
    """Write `messages` to `notes` for a session, in place of what it has not read yet."""
    said = {"hookEventName": "PostToolUse", "additionalContext": "\n\n".join(messages)}
    new = notes.with_suffix(".new")
    new.write_text(json.dumps({"hookSpecificOutput": said}))
    new.replace(notes)


def price(model: ClaudeModel, usage: dict[str, Any]) -> float:
    """Return what `usage`, the tokens of a Claude response, costs at the prices of `model`, in dollars."""
    written = int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
    read = int(usage.get("cache_read_input_tokens") or 0)
    output = int(usage.get("output_tokens") or 0)
    return (written * model.input_usd + read * model.cache_read_usd + output * model.output_usd) / 1e6


def session_command(
    config: ClaudeConfig,
    model: ClaudeModel,
    mode: str,
    effort: str | None,
    options: SessionOptions | None = None,
    workdir: str | Path = ".",
) -> list[str]:
    """Return the `claude` command line of a headless session in permission `mode`, which works in `workdir`. Its
    file tools read anywhere, as those of an agent on a local model do, and change files only in `workdir` and
    the folders its options give it to write in; for a task of another user's subforum, anywhere its sandbox shows.
    """
    options = options or SessionOptions()
    names = []
    for name in CLAUDE_TOOLS[mode]:
        if name not in options.leave:
            names.append(name)
    if not config.web_domains and "WebFetch" in names:
        names.remove("WebFetch")
    # Edits by their folder: one elsewhere would need a prompt, which is refused. An Edit rule covers Write too.
    places = [str(Path(workdir).resolve())]
    places += [folder.rstrip("/") for folder in options.write_dirs if folder.rstrip("/")]
    permitted = []
    for name in names:
        if name in ("Edit", "Write"):
            continue
        if name != "WebFetch" or "*" in config.web_domains:
            permitted.append(name)
    if "Edit" in names:
        permitted += [f"Edit(/{place}/**)" for place in places]
    if "WebFetch" in names and "*" not in config.web_domains:
        permitted += [f"WebFetch(domain:{domain})" for domain in config.web_domains]
    permitted += options.mcp_tools
    if names and "Bash" not in names:
        # Bash for the read-only git commands alone: any other command would need a prompt, which is refused.
        names.append("Bash")
        permitted += READ_GIT
    tools = ",".join(names)
    allowed = ",".join(permitted)
    refused = list(REFUSED)
    # --restricted confines the file tools to the working directories: the whole filesystem is one, to read.
    dirs = ["/"] if CLAUDE_TOOLS[mode] else []
    command = [
        config.command, "-p",
        "--model", model.id,
        # Partial messages for the end of each response, which alone says how many tokens it wrote: its other
        # events give the count at its start.
        "--output-format", "stream-json", "--verbose", "--include-partial-messages",
        "--restricted", "--strict-mcp-config", "--no-session-persistence",
        *(["--add-dir", *dirs] if dirs else []),
        "--tools", tools,
        "--permission-prompts", "none",
        *(["--max-budget-usd", f"{config.run_usd:g}"] if config.run_usd > 0 else []),
        "--append-system-prompt", options.instructions,
    ]  # fmt: skip
    if options.mcp_config is not None:
        command += ["--mcp-config", str(options.mcp_config)]
    if options.settings is not None:
        command += ["--settings", str(options.settings)]
    if allowed:
        command += ["--allowedTools", allowed, "--disallowedTools", *refused]
    if effort:
        command += ["--effort", effort]
    if options.sandbox is not None:
        command = claude_command(command, [places[0], *options.sandbox])
    return command


def _text(content: Any) -> str:
    """Return the text of a tool result, which is a string or a list of text blocks."""
    if isinstance(content, str):
        return content
    parts = []
    for block in content or []:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text", "")))
    return "\n".join(parts)


class ClaudeSession:
    """Run one task as a headless Claude Code session and keep its transcript in the run record."""

    def __init__(
        self,
        config: ClaudeConfig,
        model: ClaudeModel,
        effort: str | None = None,
        options: SessionOptions | None = None,
        before_turn: Callable[[Run], Directive] | None = None,
    ) -> None:
        self.config = config
        self.model = model
        self.effort = effort
        self.options = options or SessionOptions()
        self._base = (0, 0, 0, 0.0)  # the run's tokens and dollars before this session
        self._base_extra = 0.0  # what the run paid on top of the subscription before this session
        self._usage: dict[str, dict[str, Any]] = {}  # the usage of each response of the session, by message id
        self._response = ""  # the message id of the response that streams now
        self.before_turn = before_turn  # asked at every new turn; it can stop the session, not talk to it
        self._limit: tuple[str, float] | None = None  # the limit Anthropic refused it past, as Claude Code said
        # While what it uses is paid on top of the subscription: the limit spent, window and reset, or KEY.
        self._paid: tuple[str, float] | None = None
        self._paid_ids: set[str] = set()  # the responses paid on top of the subscription

    def execute(self, run: Run, store: RunStore) -> str:
        """Run the session for the last user message of `run` and return its final report."""
        start = time.monotonic()
        self._base = (run.prompt_tokens, run.cached_tokens, run.completion_tokens, run.cost_usd)
        self._base_extra = run.extra_usd
        self._usage = {}
        self._response = ""
        self._limit = None
        self._paid = None
        self._paid_ids = set()
        command = session_command(self.config, self.model, run.mode, self.effort, self.options, run.workdir)
        task = str(run.messages[-1]["content"])
        logger.debug(f"Starting {self.model.name}: {' '.join(command[:4])} ...")
        # A new session lets an interrupt stop Claude Code and whatever it runs.
        process = subprocess.Popen(
            command,
            cwd=run.workdir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",  # whatever the locale, as an argument was
            start_new_session=True,
        )
        result: dict[str, Any] | None = None
        stopped: str | None = None
        paid_up = False  # it may pay no more on top of the subscription
        try:
            if process.stdin is None or process.stdout is None:
                raise RuntimeError("Claude Code has no input or output stream.")
            # The task on its input, not as an argument: Linux takes none longer than 128 KiB, and a briefing or a
            # digest grows past it. Claude Code reads it whole before it starts.
            try:
                process.stdin.write(task)
                process.stdin.close()
            except BrokenPipeError:
                pass  # it ended before it read it: its exit code and its errors say why
            for line in process.stdout:
                event = self._event(line)
                if event is None:
                    continue
                if event.get("type") == "result":
                    result = event
                    continue
                if event.get("type") == "stream_event":
                    self._stream(run, event.get("event") or {})
                elif event.get("type") == "rate_limit_event":
                    self._limited(event)
                elif event.get("type") == "system" and event.get("subtype") == "init":
                    if event.get("apiKeySource") in PAID_KEYS:
                        self._paid = (KEY, 0.0)
                elif event.get("type") == "system" and event.get("subtype") == "compact_boundary":
                    run.compactions += 1
                    logger.info("Context full: Claude Code went on from its summary of it")
                else:
                    turns = run.turns
                    self._record(run, event)
                    store.save(run)
                    if self.before_turn is not None and run.turns > turns:
                        directive = self.before_turn(run)
                        if directive.messages and self.options.notes is not None:
                            leave_note(self.options.notes, directive.messages)
                        stopped = directive.stop
                        if stopped is not None:
                            logger.info(f"Stopping: {stopped}")
                            os.killpg(process.pid, signal.SIGTERM)
                            break
                if self._paid_up(run):
                    paid_up = True
                    logger.info(f"Stopping: it may pay no more on top of its subscription, ${self.options.extra_usd:g}")
                    os.killpg(process.pid, signal.SIGTERM)
                    break
            process.wait()
        except BaseException:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait()
            raise
        run.elapsed_s = round(run.elapsed_s + time.monotonic() - start, 1)
        if paid_up:
            store.save(run)
            raise self._extra_spent()
        if stopped is not None:
            # A stopped session ends without its result: the last text it wrote is its report.
            run.status = "stopped"
            for message in reversed(run.messages):
                if message["role"] == "assistant" and message["content"]:
                    run.final = f"Stopped: {stopped}\n\n{message['content']}"
                    break
            else:
                run.final = f"Stopped: {stopped}"
            store.save(run)
            return run.final
        if result is None:
            stderr = process.stderr.read().strip() if process.stderr else ""
            text = f"Claude Code exited with code {process.returncode}: {stderr[-500:] or 'no result'}"
            if self._limit is not None or LIMIT_WORDS.search(stderr):
                raise self._usage_limit(text)
            raise RuntimeError(text)
        self._finish(run, result)
        store.save(run)
        if run.status == "error":
            # An error of Anthropic's API ends a session as a result that says it; another of its own ends as its kind.
            said = result.get("subtype") == "success" and LIMIT_WORDS.search(run.final or "")
            if self._limit is not None or said:
                raise self._usage_limit(run.error or "")
            raise RuntimeError(run.error)
        return run.final or ""

    def _limited(self, event: dict[str, Any]) -> None:
        """Keep what `event` says of the login's limits: Claude Code tells their state whenever it changes, as
        rejected once a request met one; and with extra usage on, as using it, while Anthropic bills the requests by
        the token, until the limit resets.
        """
        info = event.get("rate_limit_info")
        if not isinstance(info, dict) or (self._paid is not None and self._paid[0] == KEY):
            return
        resets = info.get("resetsAt")
        when = float(resets) if isinstance(resets, int | float) and not isinstance(resets, bool) else 0.0
        window = str(info.get("rateLimitType") or "")
        if info.get("isUsingOverage") is True:
            self._paid = (window, when)
            return
        self._paid = None  # on the subscription, which reset
        if info.get("status") == "rejected":
            self._limit = (window, when)

    def _paid_up(self, run: Run) -> bool:
        """Return whether the session may pay no more on top of its login's subscription: it pays now, and paid what
        its options allow, or more.
        """
        allowed = self.options.extra_usd
        return allowed is not None and self._paid is not None and run.extra_usd - self._base_extra >= allowed

    def _extra_spent(self) -> UsageLimit:
        """Return the error of a session that stopped itself at what it may pay on top of its login's subscription."""
        window, resets = self._paid or ("", 0.0)
        allowed = f"${self.options.extra_usd:g}"
        if window == KEY:
            text = f"Claude Code runs on a key of Anthropic's API, which pays every token: it may pay {allowed}."
            return UsageLimit(text, "", 0.0, extra=True)
        text = f"The subscription of the Claude login is spent, and the session may pay {allowed} of extra usage."
        return UsageLimit(text, window, resets, extra=True)

    def _usage_limit(self, text: str) -> UsageLimit:
        """Return the error of a session that ended at a usage limit of its login, `text` saying how it ended."""
        window, resets = self._limit or ("", 0.0)
        return UsageLimit(f"The Claude login met its usage limit. {text}", window, resets)

    @staticmethod
    def _event(line: str) -> dict[str, Any] | None:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return None
        return event if isinstance(event, dict) else None

    def _record(self, run: Run, event: dict[str, Any]) -> None:
        """Add a stream event to the transcript, in the shape the local agent loop writes."""
        message = event.get("message") or {}
        if event.get("type") == "assistant" and message.get("id") and message.get("usage"):
            self._use(run, message["id"], message["usage"])
        if event.get("type") == "assistant":
            text = []
            calls = []
            for block in message.get("content") or []:
                if block.get("type") == "text":
                    text.append(block.get("text", ""))
                elif block.get("type") == "tool_use":
                    arguments = json.dumps(block.get("input") or {}, ensure_ascii=False)
                    calls.append(
                        {
                            "id": block["id"],
                            "type": "function",
                            "function": {"name": block["name"], "arguments": arguments},
                        }
                    )
            last = run.messages[-1]
            # Claude Code streams one event per content block of a turn, all with the turn's message id.
            if last["role"] == "assistant" and last.get("id") == message.get("id"):
                last["content"] = "\n".join(filter(None, [last["content"], *text]))
                last.setdefault("tool_calls", []).extend(calls)
            else:
                entry: dict[str, Any] = {"role": "assistant", "id": message.get("id"), "content": "\n".join(text)}
                if calls:
                    entry["tool_calls"] = calls
                run.messages.append(entry)
                run.turns += 1
            run.tool_calls += len(calls)
            if calls:
                logger.info(f"turn {run.turns}: {', '.join(call['function']['name'] for call in calls)}")
        elif event.get("type") == "user":
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    output = _text(block.get("content"))
                    if block.get("is_error") and not output.startswith("Error"):
                        output = f"Error: {output}"
                    run.messages.append({"role": "tool", "tool_call_id": block.get("tool_use_id"), "content": output})

    def _stream(self, run: Run, event: dict[str, Any]) -> None:
        """Take in a partial-message event: the start of a response, or its end, which says how many tokens it wrote.
        Its text comes whole in the events of its blocks.
        """
        if event.get("type") == "message_start":
            self._response = str((event.get("message") or {}).get("id") or "")
        elif event.get("type") == "message_delta" and self._response and event.get("usage"):
            self._use(run, self._response, event["usage"])

    def _use(self, run: Run, message_id: str, usage: dict[str, Any]) -> None:
        """Meter `usage` of response `message_id` as it goes, so that a session stopped before its result counts too:
        each count is the most any of its events gave, as only its end gives the tokens it wrote.
        """
        if self._paid is not None and message_id not in self._usage:
            self._paid_ids.add(message_id)  # a response after Claude Code said that the requests are paid
        before = self._usage.get(message_id) or {}
        merged = {**before, **usage}
        for key in TOKEN_COUNTS:
            merged[key] = max(int(before.get(key) or 0), int(usage.get(key) or 0))
        self._usage[message_id] = merged
        self._meter(run, list(self._usage.values()), None)
        paid = sum(price(self.model, self._usage[found]) for found in self._paid_ids)
        run.extra_usd = round(self._base_extra + paid, 6)

    def _meter(self, run: Run, usages: list[dict[str, Any]], cost: float | None) -> None:
        """Set the run's tokens and dollars: those before this session, and those of `usages`, at `cost` dollars,
        or at the model's prices when the session did not say.
        """
        prompt, cached, completion, dollars = self._base
        spent = 0.0
        for usage in usages:
            prompt += int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
            cached += int(usage.get("cache_read_input_tokens") or 0)
            completion += int(usage.get("output_tokens") or 0)
            spent += price(self.model, usage)
        run.prompt_tokens, run.cached_tokens, run.completion_tokens = prompt, cached, completion
        run.cache_told = True
        run.cost_usd = round(dollars + (cost if cost else spent), 6)

    def _finish(self, run: Run, result: dict[str, Any]) -> None:
        # The result's totals stand for the session; its own dollars, where Claude Code reports them.
        self._meter(run, [result.get("usage") or {}], float(result.get("total_cost_usd") or 0.0))
        if self._paid is not None and self._paid[0] == KEY:
            run.extra_usd = round(self._base_extra + run.cost_usd - self._base[3], 6)  # every token of it
        run.write_s += float(result.get("duration_api_ms") or 0) / 1000
        final = str(result.get("result") or "")
        if result.get("is_error") or result.get("subtype") != "success":
            run.status = "error"
            run.error = f"Claude Code ended with {result.get('subtype')}: {final[:500]}"
        else:
            run.status = "done"
        run.final = final
        if not run.messages or run.messages[-1]["role"] != "assistant" or run.messages[-1]["content"] != final:
            run.messages.append({"role": "assistant", "content": final})
