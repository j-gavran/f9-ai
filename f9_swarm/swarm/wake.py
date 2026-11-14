"""The Admin's wake as a process of its own, on its briefing, with the Admin's tools: one fresh Claude Code session
on a Claude model, or the agent loop of the swarm's agents on a CERN or local one.

The hub starts it through its executor, on the runner of the swarm's owner, whose Claude login it uses, or else on
a runner whose pledge gives the model, with the Admin's token in `$F9_SWARM_TOKEN`:

    python -m f9_swarm.swarm.wake SWARM_DIR STAMP

It reads its order from SWARM_DIR/logs/wake-STAMP.json, which the hub wrote: the briefing, the model, its effort,
the dollars it may spend and the config file. It writes how it went to SWARM_DIR/logs/wake-STAMP-result.json,
which the hub reads once the process is over.
"""

import dataclasses
import json
import os
import socket
import sys
from pathlib import Path
from typing import Any

from f9_swarm.agents.agent import Agent
from f9_swarm.agents.claude import ClaudeModel, ClaudeSession, SessionOptions, UsageLimit
from f9_swarm.agents.runs import Run, RunStore
from f9_swarm.config import Config, load_config
from f9_swarm.swarm.admin import SHARED, SPECS, AdminTools, manual_of, order_file, result_file, write_private
from f9_swarm.swarm.board import ADMIN_SERVER
from f9_swarm.swarm.client import api_client, api_env
from f9_swarm.swarm.lifecycle import files_of
from f9_swarm.swarm.member import connect, taken
from f9_swarm.swarm.quota import LIMIT_EXIT, tell

GUIDE = Path(__file__).resolve().parents[2] / "instructions" / "f9_swarm.md"  # the group's guide for Claude sessions


def instructions(config: Config) -> str:
    """Return the Admin's instructions: its manual with its skills, and the F9 group's guide for Claude sessions, if
    the install has it, as a session that opens a subforum from the terminal has it.
    """
    manual = manual_of(config)
    try:
        guide = GUIDE.read_text()
    except OSError:
        return manual
    return (
        f"{manual}\n\nThe guide of the F9 group for Claude sessions that use the swarm follows, for what it tells of "
        "the swarm. Follow your manual above. You are the Admin of a subforum, in a wake: where the guide names an "
        "f9-swarm command of the Admin, use your tool for it; you have no shell, and your user picked the crew on "
        f"the website.\n\n{guide}"
    )


def wake(directory: Path, stamp: str) -> dict[str, Any]:
    """Run the wake of `stamp` for the swarm in `directory`, and return how it went."""
    order = json.loads(order_file(directory, stamp).read_text())
    config = load_config(Path(order["config"]), files_of(directory))
    model = config.models.get(order["model"])
    if model is None:
        raise ValueError(f"The Admin's model {order['model']} is not a model of the swarm.")
    # The swarm's directory has no project instructions for Claude Code to load.
    run = Run.new(f"Your briefing:\n\n{order['briefing']}", "none", directory, manual_of(config))
    run.model = model.name
    run.client = socket.gethostname()
    run.pid = os.getpid()
    store = RunStore(directory / "runs")
    limited = False
    try:
        if isinstance(model, ClaudeModel):
            session(config, model, order, directory, run, store)
        else:
            loop(config, model.name, order["effort"], directory, run, store)
    except UsageLimit as e:  # the login met its usage limit: its runner tells the daemon, and the next round wakes
        run.status, run.error, limited = "error", str(e), tell(e) or True  # the Admin on a pledge, if need be
    except Exception as e:  # noqa: BLE001  the hub hears of a failed wake, and tries again
        run.status = "error"
        run.error = str(e)
    return {
        "run": run.id, "model": model.name, "status": run.status, "usd": run.cost_usd, "turns": run.turns,
        "final": run.final or run.error, "error": run.error, "input_tokens": run.prompt_tokens,
        "cached_tokens": run.cached_tokens, "output_tokens": run.completion_tokens, "seconds": run.elapsed_s,
        "tools": run.tool_counts(), "limited": limited,
    }  # fmt: skip


def loop(config: Config, model: str, effort: str | None, directory: Path, run: Run, store: RunStore) -> None:
    """Run the wake on a CERN or local `model` at `effort`: the agent loop of the swarm's agents, with the Admin's
    tools, until the Admin's last reply, or its turns are up.
    """
    client = api_client(directory, os.environ["F9_SWARM_TOKEN"])
    tools = AdminTools(client)
    chat = connect(config, model, effort, run, store, out=lambda: taken(client))
    Agent(run, chat, tools, store, dataclasses.replace(config.agent, mode="none")).execute()


def session(
    config: Config, model: ClaudeModel, order: dict[str, Any], directory: Path, run: Run, store: RunStore
) -> None:
    """Run the wake on Claude `model`: a fresh Claude Code session, with the Admin's tools served by MCP."""
    server = {
        "command": sys.executable,
        "args": ["-m", "f9_swarm.swarm.mcp", str(directory), "admin"],
        "env": {"F9_SWARM_TOKEN": os.environ["F9_SWARM_TOKEN"], **api_env()},
    }
    # In a file only its owner reads: on the command line, the token would show in everyone's `ps`.
    config_file = directory / "logs" / "mcp-admin.json"
    config_file.unlink(missing_ok=True)
    write_private(config_file, json.dumps({"mcpServers": {ADMIN_SERVER: server}}))
    options = SessionOptions(instructions(config), config_file, [f"mcp__{ADMIN_SERVER}__{name}" for name in SPECS])
    claude = dataclasses.replace(config.claude, run_usd=float(order["budget"]))
    ClaudeSession(claude, model, order["effort"], options).execute(run, store)


def main(argv: list[str]) -> int:
    """Run the wake of stamp `argv[1]` for the swarm in directory `argv[0]`."""
    directory, stamp = Path(argv[0]), argv[1]
    try:
        result = wake(directory, stamp)
    except Exception as e:  # noqa: BLE001  told to the hub, which logs it
        result = {"status": "error", "error": f"{type(e).__name__}: {e}"}
    write_private(result_file(directory, stamp), json.dumps(result), SHARED)
    return LIMIT_EXIT if result.get("limited") else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
