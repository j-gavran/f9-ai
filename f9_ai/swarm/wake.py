"""The Admin's wake as a process of its own, on its briefing, with the Admin's tools: one fresh Claude Code session
on a Claude model, or the agent loop of the swarm's agents on a CERN or local one.

The hub starts it through its executor, on the runner of the swarm's owner, whose Claude login it uses, or else on
a runner whose pledge gives the model, with the Admin's token in `$F9_AI_TOKEN`:

    python -m f9_ai.swarm.wake SWARM_DIR STAMP

It reads its order from SWARM_DIR/logs/wake-STAMP.json, which the hub wrote: the briefing, the model, its effort,
the dollars it may spend and the config file. It writes how it went to SWARM_DIR/logs/wake-STAMP-result.json,
which the hub reads once the process is over.

The session of a freehand subforum's Admin runs the whole run: with a shell, confined on another user's runner as
their agents of others' subforums are, and its usage reported to the hub as it goes. The hub ends it with SIGTERM as
the swarm stops.
"""

import dataclasses
import json
import os
import signal
import socket
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import FrameType
from typing import Any

from f9_ai.agents.agent import Agent, Directive
from f9_ai.agents.claude import ClaudeModel, ClaudeSession, SessionOptions, UsageLimit
from f9_ai.agents.runs import Run, RunStore
from f9_ai.agents.sandbox import sandbox_dirs, write_settings
from f9_ai.config import Config, load_config
from f9_ai.log import logger
from f9_ai.swarm import freehand
from f9_ai.swarm.admin import SHARED, SPECS, AdminTools, manual_of, order_file, result_file, write_private
from f9_ai.swarm.board import ADMIN_SERVER
from f9_ai.swarm.client import HubClient, HubError, api_client, api_env
from f9_ai.swarm.forums import SHARED_DIR
from f9_ai.swarm.lifecycle import files_of
from f9_ai.swarm.member import connect, taken
from f9_ai.swarm.quota import LIMIT_EXIT, allowance, tell

USAGE_EVERY = 60.0  # seconds between the reports of a freehand session's usage to the hub
COMPACT_VARIABLE = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"  # the tokens of context at which Claude Code compacts


class Stopped(BaseException):
    """The hub stopped the wake, as its swarm stops: past every handler of a failure, as an interrupt."""


def stop(signum: int, frame: FrameType | None) -> None:
    """End the wake on SIGTERM, its session first: what it used so far still goes to the hub."""
    raise Stopped("The hub stopped the session.")


def instructions(config: Config) -> str:
    """Return the Admin's instructions: its manual, with its skills."""
    return manual_of(config)


def wake(directory: Path, stamp: str) -> dict[str, Any]:
    """Run the wake of `stamp` for the swarm in `directory`, and return how it went: what it used too."""
    order = json.loads(order_file(directory, stamp).read_text())
    config = load_config(Path(order["config"]), files_of(directory))
    model = config.models.get(order["model"])
    if model is None:
        raise ValueError(f"The Admin's model {order['model']} is not a model of F9 AI.")
    store = RunStore(directory / "runs")
    if order.get("freehand"):
        # Its own folder of the subforum, where it works, shared with the runners of the others who run it.
        workdir = directory / "admin"
        if not workdir.is_dir():
            workdir.mkdir(mode=SHARED_DIR)
            workdir.chmod(SHARED_DIR)
        run = Run.new(order["briefing"], "full", workdir, freehand.PROMPT)
    else:
        # The swarm's directory has no project instructions for Claude Code to load.
        run = Run.new(f"Your briefing:\n\n{order['briefing']}", "none", directory, manual_of(config))
    run.model = model.name
    run.client = socket.gethostname()
    run.pid = os.getpid()
    limited = False
    try:
        if order.get("freehand") and isinstance(model, ClaudeModel):
            freehand_session(config, model, order, directory, run, store, stamp)
        elif isinstance(model, ClaudeModel):
            session(config, model, order, directory, run, store)
        else:
            loop(config, model.name, order["effort"], directory, run, store)
    except UsageLimit as e:  # the login met its usage limit: its runner tells the daemon, and the next round wakes
        run.status, run.error, limited = "error", str(e), tell(e) or True  # the Admin on a pledge, if need be
    except Stopped as e:
        run.status, run.error = "stopped", str(e)
    except Exception as e:  # noqa: BLE001  the hub hears of a failed wake, and tries again
        run.status = "error"
        run.error = str(e)
    return {
        "run": run.id, "model": model.name, "status": run.status, "final": run.final or run.error, "error": run.error,
        "seconds": run.elapsed_s, "tools": run.tool_counts(), "limited": limited, **usage(run),
    }  # fmt: skip


def loop(config: Config, model: str, effort: str | None, directory: Path, run: Run, store: RunStore) -> None:
    """Run the wake on a CERN or local `model` at `effort`: the agent loop of the swarm's agents, with the Admin's
    tools, until the Admin's last reply, or its turns are up.
    """
    client = api_client(directory, os.environ["F9_AI_TOKEN"])
    tools = AdminTools(client)
    chat = connect(config, model, effort, run, store, out=lambda: taken(client))
    Agent(run, chat, tools, store, dataclasses.replace(config.agent, mode="none")).execute()


def session(
    config: Config, model: ClaudeModel, order: dict[str, Any], directory: Path, run: Run, store: RunStore
) -> None:
    """Run the wake on Claude `model`: a fresh Claude Code session, with the Admin's tools served by MCP."""
    server = {
        "command": sys.executable,
        "args": ["-m", "f9_ai.swarm.mcp", str(directory), "admin"],
        "env": {"F9_AI_TOKEN": os.environ["F9_AI_TOKEN"], **api_env()},
    }
    # In a file only its owner reads: on the command line, the token would show in everyone's `ps`.
    config_file = directory / "logs" / "mcp-admin.json"
    config_file.unlink(missing_ok=True)
    write_private(config_file, json.dumps({"mcpServers": {ADMIN_SERVER: server}}))
    tools = [f"mcp__{ADMIN_SERVER}__{name}" for name in SPECS]
    options = SessionOptions(instructions(config), config_file, tools, extra_usd=allowance())
    claude = dataclasses.replace(config.claude, run_usd=float(order["budget"]))
    ClaudeSession(claude, model, order["effort"], options).execute(run, store)


def freehand_session(
    config: Config, model: ClaudeModel, order: dict[str, Any], directory: Path, run: Run, store: RunStore, stamp: str
) -> None:
    """Run the session of a freehand Admin on Claude `model`: with a shell and the freehand tools, in its folder,
    confined on another user's runner, compacted at the context the order gives, its usage reported to the hub as it
    goes.
    """
    token = os.environ["F9_AI_TOKEN"]
    server = {
        "command": sys.executable,
        "args": ["-m", "f9_ai.swarm.mcp", str(directory), freehand.SERVER],
        "env": {"F9_AI_TOKEN": token, **api_env()},
    }
    config_file = directory / "logs" / "mcp-admin.json"
    config_file.unlink(missing_ok=True)
    write_private(config_file, json.dumps({"mcpServers": {ADMIN_SERVER: server}}))
    writable = sandbox_dirs()  # on a pledge of another user: confined, as their agents of others' subforums are
    settings = None
    if writable is not None:
        settings = write_settings(directory / "logs" / "settings-admin.json", Path(run.workdir), writable)
    os.environ[COMPACT_VARIABLE] = str(int(order["compact_tokens"]))
    tools = [f"mcp__{ADMIN_SERVER}__{name}" for name in freehand.TOOLS]
    options = SessionOptions(
        freehand.PROMPT, config_file, tools, settings=settings, sandbox=writable, extra_usd=allowance()
    )
    claude = dataclasses.replace(config.claude, run_usd=float(order["budget"]))
    report = reporter(api_client(directory, token), stamp, model.name)
    try:
        ClaudeSession(claude, model, order["effort"], options, before_turn=report).execute(run, store)
    finally:
        config_file.unlink(missing_ok=True)  # it holds the Admin's token, which outlives no session


def reporter(client: HubClient, stamp: str, model: str) -> Callable[[Run], Directive]:
    """Return the before-turn hook that reports the usage of wake `stamp` on `model` to the hub, at most every
    USAGE_EVERY seconds: the caps hold while a long session runs.
    """
    last = [time.monotonic()]

    def report(run: Run) -> Directive:
        if time.monotonic() - last[0] >= USAGE_EVERY:
            last[0] = time.monotonic()
            try:
                client.post("/api/admin/usage", {"stamp": stamp, "model": model, **usage(run)})
            except HubError as e:  # the next report has it all, as each has the whole usage so far
                logger.warning(f"The usage of wake {stamp} did not reach the hub: {e}")
        return Directive()

    return report


def usage(run: Run) -> dict[str, Any]:
    """Return what `run` used so far, as the hub meters a wake."""
    return {
        "input_tokens": run.prompt_tokens, "cached_tokens": run.cached_tokens, "output_tokens": run.completion_tokens,
        "usd": run.cost_usd, "extra_usd": run.extra_usd, "turns": run.turns,
    }  # fmt: skip


def main(argv: list[str]) -> int:
    """Run the wake of stamp `argv[1]` for the swarm in directory `argv[0]`."""
    directory, stamp = Path(argv[0]), argv[1]
    signal.signal(signal.SIGTERM, stop)
    try:
        result = wake(directory, stamp)
    except Stopped as e:  # before its session started
        result = {"status": "stopped", "error": str(e)}
    except Exception as e:  # noqa: BLE001  told to the hub, which logs it
        result = {"status": "error", "error": f"{type(e).__name__}: {e}"}
    write_private(result_file(directory, stamp), json.dumps(result), SHARED)
    return LIMIT_EXIT if result.get("limited") else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
