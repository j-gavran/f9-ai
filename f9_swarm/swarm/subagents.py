"""The agents that users start without a board, from their chat, their own Claude Code or `f9-swarm run`:
subagents, which the daemon's pool places as it places a board's agents, on the whole pledge of the swarm, in the fair
share of their user and under the masters' allocations.

A subagent runs whole on a runner whose pledge gives its model: on a pledger's Claude login or CERN key, or, for a
local model, on any runner, which reaches the GPU pcs; sandboxed on another user's runner, where it writes its copy
alone. One that reads or changes files works on a copy of its user's folder in the swarm's shared folder of copies,
which every runner reaches, as a subforum's repository is; what it changes comes back to its user as a patch. Each one sends its report to the daemon, with a
token of its own, never its user's, and its user reads it there.
"""

import secrets
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from f9_swarm.agents.tools import MODE_TOOLS
from f9_swarm.compute.hosts import LocalModel
from f9_swarm.config import Config
from f9_swarm.log import logger
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.copies import NAME, is_copy
from f9_swarm.swarm.hub import NotFound
from f9_swarm.swarm.pool import GONE, YOURS, Pool
from f9_swarm.swarm.powers import Forbidden

MODULE = "f9_swarm.swarm.subagent"  # the process of a subagent, on the runner the pool picks
TASK_VARIABLE = "F9_SWARM_SUBAGENT_TASK"  # its task: in its environment, which other users do not see, unlike its args
KEEP_SECONDS = 24 * 3600.0  # an agent that ended is kept this long, for its report
TASK_CHARS = 100_000  # the longest task
SWEEP_SECONDS = 3600.0  # how often the daemon removes the copies that no subagent works on any more


@dataclass
class Subagent:
    """An agent of a user without a board: what it does, where it runs, and its report once it is over."""

    id: str
    user: str
    model: str
    mode: str
    workdir: str  # its user's folder, which its changes are for
    effort: str
    task: str
    copy: str = ""  # the copy of that folder it works on, in the shared folder
    subdir: str = ""  # where the folder is in the copy, from its top
    token: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    status: str = "waiting"  # waiting for its turn, running, done, failed or stopped
    created: float = field(default_factory=time.time)
    started: float = 0.0
    ended: float = 0.0
    runner: str = ""  # whose runner runs it, whose pledge gives its model
    result: dict[str, Any] = field(default_factory=dict)  # as `f9-swarm run --json` has it

    def shown(self) -> dict[str, Any]:
        """Return it as its user sees it: without its token, its task in short."""
        found = {key: value for key, value in asdict(self).items() if key != "token"}
        found["task"] = self.task[:300]
        return found


class Subagents:
    """The subagents of every user: started when the pool admits them, and their reports."""

    def __init__(self, pool: Pool, config: Config, capacity: Callable[[LocalModel], int]) -> None:
        self.pool = pool
        self.config = config
        self.capacity = capacity  # the slots of a local model on the pcs, from the latest probe
        self.agents: dict[str, Subagent] = {}
        self._lock = threading.Lock()
        self._swept = time.time()

    def start(self, user: str, data: dict[str, Any]) -> dict[str, Any]:
        """Take subagent of `user` that `data` describes: its task, model, mode, folder and effort; start it at once
        when the pool admits it, else at a later round; and return it.
        """
        task = str(data.get("task") or "").strip()
        if not task or len(task) > TASK_CHARS:
            raise BoardError(f"A subagent needs its task, of at most {TASK_CHARS} characters.")
        name = str(data.get("model") or "") or (self.config.agent.models[0] if self.config.agent.models else "")
        model = self.config.models.get(name)
        if model is None or (isinstance(model, LocalModel) and model.kind != "chat"):
            raise BoardError(f"There is no chat model {name or '(none given)'} in the swarm.")
        mode = str(data.get("mode") or "read")
        if mode not in MODE_TOOLS:
            raise BoardError(f"The mode is one of {', '.join(MODE_TOOLS)}, not {mode}.")
        workdir = str(data.get("workdir") or "")
        copy, subdir = str(data.get("copy") or ""), str(data.get("subdir") or "")
        shared = Path(self.config.daemon.subagents) if self.config.daemon.subagents else None
        if mode != "none" and (shared is None or not copy or not is_copy(shared, user, Path(copy))):
            raise BoardError(
                "A subagent with file tools works on a copy of its folder in the shared folder, as f9-swarm makes it."
            )
        if subdir and (subdir.startswith("/") or ".." in Path(subdir).parts):
            raise BoardError(f"The folder {subdir} is not inside its copy.")
        if mode == "none":
            copy, subdir = "", ""
        agent = Subagent(
            secrets.token_hex(4), user, name, mode, workdir, str(data.get("effort") or ""), task, copy=copy,
            subdir=subdir,
        )  # fmt: skip
        with self._lock:
            self.agents[agent.id] = agent
        self.place(agent)
        return agent.shown()

    def place(self, agent: Subagent) -> None:
        """Start waiting `agent` on a runner, when the pool admits it: in the fair share of its user, on any runner
        whose pledge gives its model, as a board's agent.
        """
        model = self.config.models[agent.model]
        slots = self.capacity(model) if isinstance(model, LocalModel) else None
        forum = f"{YOURS}{agent.user}"
        if not self.pool.admits(forum, agent.user, agent.model, slots):
            return
        args = [agent.id, agent.model, agent.mode, agent.copy or "-", agent.effort or "-", agent.subdir or "."]
        env = {"F9_SWARM_TOKEN": agent.token, TASK_VARIABLE: agent.task}
        log = Path(f"/tmp/f9-swarm-{{user}}/subagents/{agent.id}.log")  # noqa: S108  on its runner's machine, as its user
        try:
            agent.runner = self.pool.start(
                forum, agent.user, agent.id, MODULE, args, env, log, agent.model, False, sandbox=agent.copy
            )
        except RuntimeError:
            return  # no runner takes it now: at a later round
        agent.status, agent.started = "running", time.time()

    def step(self) -> None:
        """Start the subagents that wait, when the pool admits them; mark those whose process ended without a report;
        forget those over for long.
        """
        now = time.time()
        if now - self._swept > SWEEP_SECONDS:
            self._swept = now
            threading.Thread(target=self.sweep, daemon=True, name="sweep-copies").start()
        with self._lock:
            agents = list(self.agents.values())
        for agent in agents:
            if agent.status == "waiting":
                self.place(agent)
                continue
            if not agent.started:  # stopped before it started: the pool never had it
                code = None
            else:
                try:
                    code = self.pool.code(f"{YOURS}{agent.user}", agent.id)
                except KeyError:
                    code = GONE
            if code is not None:
                if agent.status == "running":  # its process ended, and sent no report
                    agent.status, agent.ended = "failed", now
                    agent.result = {"final": f"Its process ended with code {code} and sent no report."}
                self.pool.forget(f"{YOURS}{agent.user}", agent.id)
                agent.started = 0.0 if agent.status != "running" else agent.started
            if agent.status != "running" and now - agent.ended > KEEP_SECONDS:
                with self._lock:
                    self.agents.pop(agent.id, None)
                if agent.copy:  # its patch went to its user long ago
                    threading.Thread(target=shutil.rmtree, args=(agent.copy, True), daemon=True).start()

    def sweep(self) -> None:
        """Remove the copies in the shared folder that no subagent works on, a day after they last changed: such as
        those of the agents that a restart of the daemon forgot.
        """
        if not self.config.daemon.subagents or not Path(self.config.daemon.subagents).is_dir():
            return
        with self._lock:
            known = {agent.copy for agent in self.agents.values() if agent.copy}
        stale = time.time() - KEEP_SECONDS
        for folder in Path(self.config.daemon.subagents).iterdir():
            try:
                found = [path for path in folder.iterdir() if NAME.fullmatch(path.name) and str(path) not in known]
                for copy in found:
                    if copy.stat().st_mtime < stale:
                        shutil.rmtree(copy, ignore_errors=True)
            except OSError as e:
                logger.info(f"The copies in {folder} were not swept: {e}")

    def report(self, token: str, data: dict[str, Any]) -> dict[str, Any]:
        """Take the report of the subagent whose token is `token`, as `f9-swarm run --json` has it."""
        agent = self.of_token(token)
        if agent is None:
            raise Forbidden("No subagent has this token.")
        if agent.status not in ("running", "waiting"):
            return {"taken": False}
        agent.result = {
            key: data.get(key)
            for key in ("id", "status", "model", "host", "files_changed", "cost_usd", "final", "patch")
        }
        agent.status = "done" if data.get("status") == "done" else "failed"
        agent.ended = time.time()
        return {"taken": True}

    def listing(self, user: str) -> list[dict[str, Any]]:
        """Return the subagents of `user`, the oldest first."""
        with self._lock:
            return [agent.shown() for agent in self.agents.values() if agent.user == user]

    def stop(self, user: str, agent_id: str) -> dict[str, Any]:
        """Stop subagent `agent_id` of `user`: its process ends, and its transcript stays where it ran."""
        agent = self.agents.get(agent_id)
        if agent is None or agent.user != user:
            raise NotFound(f"You have no subagent {agent_id}.")
        if agent.status == "running":
            self.pool.signal(f"{YOURS}{user}", agent.id, "terminate")
        if agent.status in ("waiting", "running"):
            agent.status, agent.ended = "stopped", time.time()
        return agent.shown()

    def of_token(self, token: str) -> Subagent | None:
        """Return the subagent whose token is `token`, if one is running."""
        with self._lock:
            for agent in self.agents.values():
                if agent.status in ("running", "waiting") and secrets.compare_digest(agent.token, token):
                    return agent
        return None
