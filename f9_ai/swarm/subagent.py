"""The process of a user's subagent, on the runner the daemon's pool picked for it, by its whole pledge:

    python -m f9_ai.swarm.subagent AGENT MODEL MODE COPY EFFORT SUBDIR

with its token and the URL of the API in its environment, as every process of a runner has them, and its task
there too, which other users do not see, as they would its arguments. A dash stands for no copy, or no effort.

It runs the agent as `f9-ai run` does, whole, on the runner's resources, as a board's agent runs: a local model on
the GPU pcs, a CERN one on the runner's key, Claude on the runner's login. On another user's runner it is sandboxed,
as a task of another user's subforum is. Its tools are those of its mode in its folder, in the copy of its user's
folder that COPY names, at SUBDIR from its top; and the shared sources with its own token: the knowledge base and
arXiv, and ATLAS Search, Indico, GitLab and CDS when its user added a token, or their CERN login for CDS, through
its user's runner. Its report goes to the daemon, where its user reads it, with the patch of what it changed in the
copy. An agent of a review also tells the daemon what it does as it works, see f9_ai.review.watch, makes its
environments on local disk, see f9_ai.review.packages, and leaves no transcript.
"""

import atexit
import dataclasses
import functools
import json
import logging
import os
import shlex
import signal
import socket
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from f9_ai.agents.agent import Agent, Directive, system_prompt
from f9_ai.agents.claude import (
    COMPACT_ROOM,
    COMPACT_VARIABLE,
    ClaudeModel,
    ClaudeSession,
    SessionOptions,
    UsageLimit,
    note_hook,
)
from f9_ai.agents.model import ChatModel
from f9_ai.agents.runs import Run, RunStore
from f9_ai.agents.sandbox import run_env, sandbox_dirs, write_settings
from f9_ai.agents.tools import MODE_TOOLS
from f9_ai.cern.gateway import CernClient, CernModel
from f9_ai.compute.hosts import LocalModel
from f9_ai.config import Config, config_path, load_config
from f9_ai.log import logger, setup_logging
from f9_ai.review import packages, share
from f9_ai.review.talk import TalkTools, gate, gate_file, tools_here
from f9_ai.review.watch import WatchedStore
from f9_ai.swarm.client import API_VARIABLE, HubClient, HubError
from f9_ai.swarm.copies import REPO, TRANSCRIPT, CopyError, write_changes
from f9_ai.swarm.member import local_client
from f9_ai.swarm.quota import LIMIT_EXIT, allowance, tell
from f9_ai.swarm.resources import SOURCE_SPECS
from f9_ai.swarm.services import relayed
from f9_ai.swarm.subagents import (
    FORUM_VARIABLE,
    KEEP_VARIABLE,
    LEAD_VARIABLE,
    LIMITS_VARIABLE,
    REVIEW_VARIABLE,
    TASK_VARIABLE,
    WOKEN_VARIABLE,
)

# For a Claude session in full mode in the sandbox, with its instructions: it would take its own Bash else.
BASH_GUIDE = (
    "Your shell\nRun every command with the tool mcp__f9-ai__bash: it changes your files, reaches the network, and runs "
    "builds, tests, environments, containers and the GPU. What must last between two calls goes to your working "
    "directory or $TMPDIR. Your Bash tool runs single read-only git commands alone, and refuses all others."
)
# What a Claude session of a review runs as it is about to end. -P: never the f9_ai of the folder under review.
HOLD = shlex.join([sys.executable, "-P", "-c", "from f9_ai.swarm.subagent import hold; hold()"])
PROGRESS_SECONDS = 30.0  # the daemon hears what a subagent used at most this often, and at its end


def sources_config(config: Config, folder: Path, checks: Path | None = None, bash_seconds: int = 0) -> Path:
    """Write the MCP config of a Claude subagent in `folder`, its scratch, its owner's alone: the shared sources with
    its token, ATLAS Search, Indico, GitLab and CDS as its user sees them when they added them, and run from `checks`,
    its working directory, in read and write mode, or bash with `bash_seconds`, in full mode in the sandbox; return
    its file.
    """
    passed = ("F9_AI_TOKEN", API_VARIABLE, FORUM_VARIABLE, LEAD_VARIABLE)
    env = {name: os.environ[name] for name in passed if name in os.environ}
    if checks is not None:
        env.update(run_env(checks, folder, bash_seconds))
    if bash_seconds and REVIEW_VARIABLE in os.environ:  # Claude Code gives a server little of its own environment
        env.update({name: os.environ[name] for name in packages.VARIABLES})
        env.update({name: os.environ[name] for name in share.VARIABLES if name in os.environ})
    # -P: never the f9_ai of the folder it starts in, such as that of a merge request of F9 AI under review.
    server = {"command": sys.executable, "args": ["-P", "-m", "f9_ai.swarm.mcp", "sources"], "env": env}
    servers = {"f9-ai": server}
    path = folder / "subagent-mcp.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(json.dumps({"mcpServers": servers}))
    return path


def used(run: Run) -> dict[str, Any]:
    """Return what `run` used so far, as the daemon records it: tokens, dollars, requests and tool calls."""
    return {
        "prompt_tokens": run.prompt_tokens, "cached_tokens": run.cached_tokens, "cache_told": run.cache_told,
        "completion_tokens": run.completion_tokens, "usd": run.cost_usd, "extra_usd": run.extra_usd,
        "turns": run.turns, "tools": run.tool_counts(), "compactions": run.compactions,
        "read_s": round(run.read_s, 1), "write_s": round(run.write_s, 1),
    }  # fmt: skip


def progress(client: HubClient) -> Callable[[Run], Directive]:
    """Return the before-turn hook that tells the daemon what the subagent used so far, at most every
    PROGRESS_SECONDS, and passes on whether to stop, and what the others in its review wrote, if they talk, or have
    its tools say until it answers them.
    """
    last = [time.monotonic()]

    def beat(run: Run) -> Directive:
        if time.monotonic() - last[0] < PROGRESS_SECONDS:
            return Directive()
        last[0] = time.monotonic()
        try:
            answer = client.post("/api/subagents/progress", used(run))
        except HubError as e:  # such as the daemon's restart: it hears all at the next beat, or at the end
            logger.info(f"The daemon did not hear what the subagent used: {e}")
            return Directive()
        gate(answer.get("gate") or "")
        return Directive(messages=answer.get("messages") or [], stop=answer.get("stop"))

    return beat


def before_end(client: HubClient) -> list[str]:
    """Return what the daemon has an agent of a review do before its report counts, nothing when it may end."""
    try:
        return list(client.post("/api/subagents/crew", {"leave": True})["first"])
    except HubError as e:
        logger.info(f"The daemon did not say whether something comes before the report: {e}")
        return []


def hold() -> None:
    """Have a Claude session that is about to end go on when something comes before its report: its Stop hook."""
    first = before_end(HubClient(0, os.environ["F9_AI_TOKEN"], base=os.environ[API_VARIABLE]))
    if first:
        sys.stdout.write(json.dumps({"decision": "block", "reason": "\n\n".join(first)}))


def work(
    config: Config, client: HubClient, model_name: str, mode: str, folder: Path, effort: str | None, task: str,
    before: Path | None, store: RunStore,
) -> tuple[Run, str, UsageLimit | None]:  # fmt: skip
    """Run the agent, with its transcript in `store`, and return its run and its report, and the limit of its Claude
    login it met, if any: then its report says so, and its run has what it used up to there. It goes on from the
    transcript in the file `before`, if given.
    """
    run = Run.new(task, mode, folder, system_prompt(folder, mode))
    if before is not None:
        run = going_on(before, run)
        if isinstance(store, WatchedStore):
            store.go_on(run)
    run.client = socket.gethostname()
    run.pid = os.getpid()
    model = config.model(model_name)
    scratch = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    given = json.loads(os.environ.get(LIMITS_VARIABLE) or "{}")  # its hirer's limits
    seconds = int(given.pop("command_seconds", None) or config.tools.max_bash_timeout)
    compact = given.pop("compact_tokens", None)
    kind = tools_here()  # with the forum of its review, when its agents talk
    if isinstance(model, ClaudeModel):
        run.host, run.model = "claude", model.name
        store.save(run)
        writable = sandbox_dirs()  # on another user's runner: confined, as a task of another user's subforum
        # In full mode there, its commands go through our bash: Claude Code's own sandbox takes the network and
        # containers from its Bash. Without bash, they check in run's sandbox.
        shell = "bash" if mode == "full" and writable is not None else "run" if "run" in MODE_TOOLS[mode] else ""
        checks = folder if shell else None
        services = [name for found in relayed(client) if found is not None for name in found.specs]  # its user's
        sources = [*SOURCE_SPECS, *(kind.forum if issubclass(kind, TalkTools) else {})]
        allowed = [f"mcp__f9-ai__{name}" for name in [*sources, *([shell] if shell else []), *services]]
        settings = None
        if writable is not None:
            writable = [*writable, str(scratch)]
        notes = scratch / f"note-{run.id}.json" if issubclass(kind, TalkTools) else None
        if writable is not None or notes is not None:
            hooks = note_hook(notes, HOLD, gate_file()) if notes is not None else None
            settings = write_settings(scratch / "settings.json", folder, writable, hooks)
        said = SessionOptions().instructions
        options = SessionOptions(
            instructions=f"{said}\n\n{BASH_GUIDE}" if shell == "bash" else said,
            mcp_config=sources_config(config, scratch, checks, seconds if shell == "bash" else 0),
            mcp_tools=allowed,
            write_dirs=[str(scratch)],
            settings=settings,
            sandbox=writable,
            extra_usd=allowance(),
            leave=["Bash"] if shell == "bash" else [],
            notes=notes,
        )
        if compact is not None:
            os.environ[COMPACT_VARIABLE] = str(compact + COMPACT_ROOM)
        session = ClaudeSession(config.claude, model, effort or model.effort, options, before_turn=progress(client))
        try:
            return run, session.execute(run, store), None
        except UsageLimit as e:  # its user hears of it; its runner tells the daemon, which keeps the login off a while
            return run, f"{type(e).__name__}: {e}", e
    chat: ChatModel
    if isinstance(model, CernModel):
        run.host, run.model = "cern", model.name
        chat = CernClient(config.cern, model, config.agent.max_tokens, effort or model.effort)
    elif isinstance(model, LocalModel):  # not on a pc out of the model now, as the daemon says

        def out() -> dict[str, list[str]]:
            try:
                return dict(client.get("/api/out").get("out") or {})
            except HubError:
                return {}  # the daemon does not answer, such as while it restarts: none is known out

        chat = local_client(config, model, effort or model.effort, run, store, out)
    else:
        raise ValueError(f"{model_name} is no chat model.")
    reads, indico, gitlab, cds = relayed(client)  # as its user sees them, on their runner, with their token
    tools = kind(folder, mode, dataclasses.replace(config.tools, max_bash_timeout=seconds), client, reads)
    tools.indico = indico
    tools.gitlab = gitlab
    tools.cds = cds
    limits = dataclasses.replace(config.agent, **given)
    limits.max_compactions += run.compactions  # one that goes on may write as many anew, as it takes as many turns
    if compact is not None:
        limits.compact_at = min(limits.compact_at, compact / chat.n_ctx)
    if LEAD_VARIABLE in os.environ:
        limits.max_turns = sys.maxsize  # the daemon ends it: its limit starts once no other agent works
    end = functools.partial(before_end, client) if issubclass(kind, TalkTools) else None
    return run, Agent(run, chat, tools, store, limits, progress(client), end).execute(), None


def going_on(before: Path, new: Run) -> Run:
    """Return the run whose transcript is the file `before`, with the task of `new` as its next message. Its name and
    its place are those of `new`: what the agent ran could write that file too.
    """
    run = Run(**json.loads(before.read_text()))
    run.messages.append(new.messages[-1])
    return dataclasses.replace(run, id=new.id, mode=new.mode, workdir=new.workdir, status="running")


def keep(run: Run, copy: Path) -> None:
    """Write the transcript of `run` beside its work in `copy`, from which it may go on."""
    path = copy / TRANSCRIPT
    path.unlink(missing_ok=True)
    with path.open("x") as file:  # a new file, not one that a link there leads to
        json.dump(dataclasses.asdict(run), file)


def main(argv: list[str]) -> int:
    """Run the subagent of `argv`, and send its report to the daemon, with the patch of what it changed."""
    setup_logging(logging.INFO)
    agent, model_name, mode, copy_arg, effort, subdir = argv[:6]
    config = load_config(config_path(None))
    client = HubClient(0, os.environ["F9_AI_TOKEN"], base=os.environ[API_VARIABLE])
    copy = Path(copy_arg) if copy_arg != "-" else None
    folder = copy / REPO / subdir if copy is not None else Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    run: Run | None = None
    limit: UsageLimit | None = None
    store, watched = RunStore(config.state_dir / "runs"), None
    if REVIEW_VARIABLE in os.environ:
        store = watched = WatchedStore(store.directory, client)
        watched.watch()
        atexit.register(watched.forget)
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(128 + signal.SIGTERM))  # stopped: it forgets it then too
        if mode == "full" and copy is not None:
            packages.prepare(copy.name)
    task, given = os.environ[TASK_VARIABLE], None if effort == "-" else effort
    before = copy / TRANSCRIPT if copy is not None and WOKEN_VARIABLE in os.environ else None
    try:
        run, final, limit = work(config, client, model_name, mode, folder, given, task, before, store)
        status = run.status if limit is None else "error"
        if limit is not None:
            logger.error(f"Subagent {agent} met a limit of the Claude login: {limit}")
    except Exception as e:  # noqa: BLE001  its user hears of whatever failed
        logger.error(f"Subagent {agent} failed: {e}")
        status, final = "error", f"{type(e).__name__}: {e}"
    patch = None
    if copy is not None:
        try:
            if run is not None and KEEP_VARIABLE in os.environ:
                keep(run, copy)
            patch = write_changes(copy)  # what it changed, whatever its end
        except (CopyError, OSError) as e:
            final = f"{final}\n\nIts changes could not be collected: {e}"
    report = {
        "id": run.id if run is not None else "", "status": status, "model": model_name,
        "host": run.host if run is not None else "", "files_changed": run.files_changed if run is not None else [],
        "cost_usd": run.cost_usd if run is not None else 0.0, "final": final,
        "patch": str(patch) if patch is not None else "", **(used(run) if run is not None else {}),
    }  # fmt: skip
    if watched is not None:
        watched.tell()  # before its report, which ends it for the daemon
    try:
        client.post("/api/subagents/report", report)
    except HubError as e:
        logger.error(f"The report of subagent {agent} did not reach the daemon: {e}")
        return 1
    if limit is not None:
        tell(limit)
        return LIMIT_EXIT
    return 0 if status == "done" else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
