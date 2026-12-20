"""The Admin's session as a process of its own: one Claude Code session for the whole run of a subforum, with a shell
and the Admin's tools.

The hub starts it through its executor, on the runner of the swarm's owner, whose Claude login it uses, or else on
a runner whose pledge gives the model; on a local or CERN model, on the owner's runner alone, whose endpoint serves
it. With the Admin's token in `$F9_AI_TOKEN`:

    python -m f9_ai.swarm.wake SWARM_DIR STAMP

It reads its order from SWARM_DIR/logs/wake-STAMP.json, which the hub wrote: the briefing, the model, its effort,
the dollars it may spend, the context at which it compacts and the config file. It writes how it went to
SWARM_DIR/logs/wake-STAMP-result.json, which the hub reads once the process is over. It runs confined on another
user's runner, as their agents of others' subforums are, and reports its usage to the hub as it goes. The hub ends it
with SIGTERM as the swarm stops.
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

from f9_ai.agents.agent import Directive
from f9_ai.agents.claude import EFFORTS, ClaudeModel, ClaudeSession, SessionOptions, UsageLimit
from f9_ai.agents.runs import Run, RunStore
from f9_ai.agents.sandbox import sandbox_dirs, write_settings
from f9_ai.config import Config, Model, can_be_admin, load_config
from f9_ai.log import logger
from f9_ai.swarm.admin import PROMPT, SHARED, TOOLS, order_file, result_file, write_private
from f9_ai.swarm.board import ADMIN_SERVER
from f9_ai.swarm.client import HubClient, HubError, api_client, api_env
from f9_ai.swarm.endpoint import ADMIN_HEADER, NO_ENDPOINT, endpoint_of, on_endpoint, window
from f9_ai.swarm.forums import SHARED_DIR
from f9_ai.swarm.lifecycle import files_of
from f9_ai.swarm.quota import LIMIT_EXIT, allowance, tell

USAGE_EVERY = 60.0  # seconds between the reports of a session's usage to the hub
COMPACT_VARIABLE = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"  # the tokens of context at which Claude Code compacts


class Stopped(BaseException):
    """The hub stopped the session, as its swarm stops: past every handler of a failure, as an interrupt."""


def stop(signum: int, frame: FrameType | None) -> None:
    """End the session on SIGTERM: what it used so far still goes to the hub."""
    raise Stopped("The hub stopped the session.")


def wake(directory: Path, stamp: str) -> dict[str, Any]:
    """Run the session of `stamp` for the swarm in `directory`, and return how it went: what it used too."""
    order = json.loads(order_file(directory, stamp).read_text())
    config = load_config(Path(order["config"]), files_of(directory))
    model = config.models.get(order["model"])
    if model is None or not can_be_admin(model):
        raise ValueError(f"The Admin runs on a Claude, local chat or CERN model of F9 AI, not {order['model']}.")
    # Its own folder of the subforum, where it works, shared with the runners of the others who run it.
    workdir = directory / "admin"
    if not workdir.is_dir():
        workdir.mkdir(mode=SHARED_DIR)
        workdir.chmod(SHARED_DIR)
    run = Run.new(order["briefing"], "full", workdir, PROMPT)
    run.model = model.name
    run.client = socket.gethostname()
    run.pid = os.getpid()
    limited = False
    try:
        session(config, model, order, directory, run, RunStore(directory / "runs"), stamp)
    except UsageLimit as e:  # the login met its usage limit: its runner tells the daemon, and the next round starts
        run.status, run.error, limited = "error", str(e), tell(e) or True  # the Admin on a pledge, if need be
    except Stopped as e:
        run.status, run.error = "stopped", str(e)
    except Exception as e:  # noqa: BLE001  the hub hears of a failed session, and tries again
        run.status = "error"
        run.error = str(e)
    return {
        "run": run.id, "model": model.name, "status": run.status, "final": run.final or run.error, "error": run.error,
        "seconds": run.elapsed_s, "tools": run.tool_counts(), "limited": limited, **usage(run),
    }  # fmt: skip


def session(
    config: Config,
    model: Model,
    order: dict[str, Any],
    directory: Path,
    run: Run,
    store: RunStore,
    stamp: str,
) -> None:
    """Run the Admin's session on `model`: with a shell and the Admin's tools, in its folder, confined on another
    user's runner, compacted at the context the order gives, its usage reported to the hub as it goes. On a local or
    CERN model, Claude Code asks this runner's endpoint for it, at no price.
    """
    token = os.environ["F9_AI_TOKEN"]
    server = {
        "command": sys.executable,
        "args": ["-m", "f9_ai.swarm.mcp", str(directory), ADMIN_SERVER],
        "env": {"F9_AI_TOKEN": token, **api_env()},
    }
    # In a file only its owner reads: on the command line, the token would show in everyone's `ps`.
    config_file = directory / "logs" / "mcp-admin.json"
    config_file.unlink(missing_ok=True)
    write_private(config_file, json.dumps({"mcpServers": {ADMIN_SERVER: server}}))
    writable = sandbox_dirs()  # on a pledge of another user: confined, as their agents of others' subforums are
    settings = None
    if writable is not None:
        settings = write_settings(directory / "logs" / "settings-admin.json", Path(run.workdir), writable)
    compact, effort, extra, leave = int(order["compact_tokens"]), order["effort"], allowance(), []
    if isinstance(model, ClaudeModel):
        named = model
    else:
        found = endpoint_of(config)
        if found is None:
            raise RuntimeError(f"The Admin on {model.name} asks the endpoint of its owner's runner, which serves none.")
        tokens = window(model)
        on_endpoint(os.environ, found, model, model, tokens)
        os.environ["ANTHROPIC_CUSTOM_HEADERS"] = f"{ADMIN_HEADER}: {directory.name}"  # it meters itself, see reporter
        compact = min(compact, tokens) if tokens is not None else compact
        effort = effort if effort in EFFORTS else None  # Claude Code asks on Claude's scale, the endpoint maps it
        extra, leave = None, list(NO_ENDPOINT)
        named = ClaudeModel(model.name, "f9-ai", model.name)  # by its name, which the endpoint knows, at no price
    os.environ[COMPACT_VARIABLE] = str(compact)
    tools = [f"mcp__{ADMIN_SERVER}__{name}" for name in TOOLS]
    options = SessionOptions(
        PROMPT, config_file, tools, settings=settings, sandbox=writable, extra_usd=extra, leave=leave
    )
    capped = dataclasses.replace(config.claude, run_usd=float(order["budget"]))
    report = reporter(api_client(directory, token), stamp, model.name)
    try:
        ClaudeSession(capped, named, effort, options, before_turn=report).execute(run, store)
    finally:
        config_file.unlink(missing_ok=True)  # it holds the Admin's token, which outlives no session
        if named is not model:  # Claude Code prices a model it does not know as one of its own: F9 AI's cost none
            run.cost_usd = run.extra_usd = 0.0
            store.save(run)


def reporter(client: HubClient, stamp: str, model: str) -> Callable[[Run], Directive]:
    """Return the before-turn hook that reports the usage of session `stamp` on `model` to the hub, at most every
    USAGE_EVERY seconds: the caps hold while a long session runs.
    """
    last = [time.monotonic()]

    def report(run: Run) -> Directive:
        if time.monotonic() - last[0] >= USAGE_EVERY:
            last[0] = time.monotonic()
            try:
                client.post("/api/admin/usage", {"stamp": stamp, "model": model, **usage(run)})
            except HubError as e:  # the next report has it all, as each has the whole usage so far
                logger.warning(f"The usage of session {stamp} did not reach the hub: {e}")
        return Directive()

    return report


def usage(run: Run) -> dict[str, Any]:
    """Return what `run` used so far, as the hub meters a session."""
    return {
        "input_tokens": run.prompt_tokens, "cached_tokens": run.cached_tokens, "output_tokens": run.completion_tokens,
        "usd": run.cost_usd, "extra_usd": run.extra_usd, "turns": run.turns,
    }  # fmt: skip


def main(argv: list[str]) -> int:
    """Run the session of stamp `argv[1]` for the swarm in directory `argv[0]`."""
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
