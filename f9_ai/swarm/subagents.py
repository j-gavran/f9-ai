"""The agents that users start without a board, from their chat, their own Claude Code or `f9-ai run`:
subagents, which the daemon's pool places as it places a board's agents, on the whole pledge of F9 AI, in the fair
share of their user and under the masters' allocations.

A subagent runs whole on a runner whose pledge gives its model: on a pledger's Claude login or CERN key, or, for a
local model, on any runner, which reaches the GPU pcs; sandboxed on another user's runner, where it writes its copy
alone. One that reads or changes files works on a copy of its user's folder in F9 AI's shared folder of copies,
which every runner reaches, as a subforum's repository is; what it changes comes back to its user as a patch. Each one sends its report to the daemon, with a
token of its own, never its user's, and its user reads it there.
"""

import dataclasses
import json
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from f9_ai.agents.claude import ClaudeModel
from f9_ai.agents.tools import MODE_TOOLS
from f9_ai.cern.gateway import CernModel
from f9_ai.compute.hosts import LocalModel
from f9_ai.config import Config, check_effort
from f9_ai.log import logger
from f9_ai.swarm.board import CLIENT_CHARS, Board, BoardError, tool_counts
from f9_ai.swarm.copies import NAME, discard, is_copy
from f9_ai.swarm.executor import NOT_STARTED
from f9_ai.swarm.hub import NotFound
from f9_ai.swarm.pool import GONE, NO_BUDGET, YOURS, Pool
from f9_ai.swarm.powers import Forbidden

MODULE = "f9_ai.swarm.subagent"  # the process of a subagent, on the runner the pool picks
TASK_VARIABLE = "F9_AI_SUBAGENT_TASK"  # its task: in its environment, which other users do not see, unlike its args
LIMITS_VARIABLE = "F9_AI_SUBAGENT_LIMITS"  # the limits of its run its hirer gave, as JSON: those of the agent section
FORUM_VARIABLE = "F9_AI_REVIEW_FORUM"  # its name in the subforum of its review, whose tools it then has
LEAD_VARIABLE = "F9_AI_REVIEW_LEAD"  # set for the lead there, who has the tools to start and stop the others too
# That a hirer may give a local or CERN agent; and the longest one of its commands may take, for any agent.
GPU_VARIABLE = "F9_AI_REVIEW_GPU"  # set for one that may use the GPU of its user's own pc
REVIEW_VARIABLE = "F9_AI_REVIEW"  # set for an agent of a review: its user watches it, and its files go as it ends
KEEP_VARIABLE = "F9_AI_REVIEW_KEEP"  # set for one that may go on after its report: its copy stays for that
WOKEN_VARIABLE = "F9_AI_REVIEW_WOKEN"  # set for one that goes on, from the transcript in its copy
LOGS = "/tmp/f9-ai-{user}/subagents"  # noqa: S108  on its runner's machine, as its user
LIMITS = {
    "max_turns": int, "max_compactions": int, "compact_at": float, "max_tokens": int, "command_seconds": int,
    "compact_tokens": int,  # of context at which it compacts, when compact_at does not have it do so before
}  # fmt: skip
KEEP_SECONDS = 24 * 3600.0  # an agent that ended is kept this long, for its report
TASK_CHARS = 100_000  # the longest task
SWEEP_SECONDS = 3600.0  # how often the daemon removes the copies that no subagent works on any more
NOBODY = "nobody pledges it"  # why no runner takes an agent on a Claude or CERN model, until someone pledges it
NO_PC = "no pc serves it"  # why none takes one on a model of the GPU pcs, until a master puts a pc back
LASTING = (NOBODY, NO_PC, NO_BUDGET)  # what no runner coming back mends: started on such a model, it waits for good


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
    began: float = 0.0  # when its model had answered it: a server may take minutes to load
    ended: float = 0.0
    runner: str = ""  # whose runner runs it, whose pledge gives its model
    result: dict[str, Any] = field(default_factory=dict)  # as `f9-ai run --json` has it
    client: str = ""  # what started it: Claude Code, VS Code, f9-ai run
    # Tokens in, cached and out, dollars, requests, and the dollars paid on top of a Claude subscription: as told.
    used: tuple[int, int, int, float, int, float] = (0, 0, 0, 0.0, 0, 0.0)
    cache_told: bool = True  # whether its model's server says how much of a prompt came from its cache
    tools: dict[str, int] = field(default_factory=dict)  # its tool calls, as it last told them
    limits: dict[str, Any] = field(default_factory=dict)  # of its run, of LIMITS, those its hirer gave
    confine: bool = False  # sandboxed on its user's own runner too, as a review of others' code may ask
    forum: str = ""  # the subforum of its review, where its token stands for `actor`: see f9_ai.review.forum
    actor: str = ""
    leads: bool = False  # the lead there, who starts and stops the others
    review: bool = False  # of a review: it tells what it does, and its copy goes as it ends
    gpu: bool = False  # of a review that may use the GPU of its user's own pc
    forgotten: bool = False  # by the pool, which had its process, once that ended
    woken: bool = False  # whether it goes on after a report, for the lead of its review
    spent: float = 0.0  # the seconds it ran before that
    waited: float = 0.0  # when it last looked there for news with nothing else to do
    warned: bool = False  # whether it heard that the time of its review runs out
    ending: str = ""  # who asked for its report and why, once the lead of its review stopped it
    reminded: int = 0  # its turns when it was last reminded of the forum of its review
    part: str = ""  # its role there, from the lead of its review or claimed by itself
    partner: tuple[str, str] = ("", "")  # an agent there, and what it settles with that one, both from the lead
    checks: list[int] = field(default_factory=list)  # the findings of others that it was given to check
    owed: list[str] = field(default_factory=list)  # what the others waited for from it when it was last held up
    held: int = 0  # times it was held up for just that
    offers: int = 0  # times it was offered the files that nobody has before it reports
    leaving: bool = False  # whether it wanted to report
    rested: list[str] = field(default_factory=list)  # who reported and can go on, as the lead of its review was told
    free: int = 0  # of the lead: its turns while another agent of its review worked, which are none of its limit
    asked: dict[int, int] = field(default_factory=dict)  # how often it was reminded of each message it owes an answer
    said: int = 0  # its posts and messages when it was last reminded
    now: dict[str, Any] = field(default_factory=dict)  # what an agent of a review does now, as it last told

    def shown(self) -> dict[str, Any]:
        """Return it as its user sees it: without its token, its task in short."""
        found = {
            key: value
            for key, value in asdict(self).items()
            if key not in ("token", "used", "tools", "now", "cache_told", "forgotten", "woken", "spent")
        }
        found["usd"] = self.used[3]
        found["task"] = self.task[:300]
        return found

    def kept(self) -> dict[str, Any]:
        """Return what the board keeps of it, for the history of the front page."""
        files = self.result.get("files_changed") or []
        return {
            "id": self.id, "user": self.user, "model": self.model, "mode": self.mode, "client": self.client,
            "runner": self.runner, "status": self.status, "created": self.created, "started": self.started or None,
            "ended": self.ended or None, "files": len(files) if isinstance(files, list) else 0,
        }  # fmt: skip


def tier_of(config: Config, model: str) -> str:
    """Return where `model` runs: on Claude, the CERN AI Gateway or the GPU pcs."""
    found = config.models.get(model)
    return "claude" if isinstance(found, ClaudeModel) else "cern" if isinstance(found, CernModel) else "local"


class Subagents:
    """The subagents of every user: started when the pool admits them, and their reports."""

    def __init__(self, pool: Pool, config: Config, capacity: Callable[[LocalModel], int], board: Board) -> None:
        self.pool = pool
        self.config = config
        self.board = board  # which keeps every subagent, and what each used, for the front page
        self.capacity = capacity  # the slots of a local model on the pcs, from the latest probe
        self.agents: dict[str, Subagent] = {}
        self._lock = threading.Lock()
        self._swept = time.time()

    def unusable(self, model: str, supply: dict[str, dict[str, Any]] | None = None) -> str | None:
        """Return why no runner takes an agent on `model` now, as the pool sees it, None when one does: nobody pledges
        it, no pc serves it, or no runner of those who give it runs now and why.
        """
        found = (self.pool.supply() if supply is None else supply).get(model)
        if found is None:
            return "no agent runs on it"
        if "hosts" in found:
            if found.get("why"):
                return str(found["why"])  # the masters' budget gives it no agent
            if not found.get("agents"):
                return NO_PC
            return None if found.get("online") else "no runner reaches the GPU pcs now"
        if not found.get("users"):
            return NOBODY
        if not found.get("online"):
            return str(found.get("why") or "no runner of those who pledge it runs now")  # such as no budget for it
        return None

    def start(
        self, user: str, data: dict[str, Any], forum: str = "", actor: str = "", leads: bool = False,
        review: bool = False, gpu: bool = False,
    ) -> dict[str, Any]:  # fmt: skip
        """Take subagent of `user` that `data` describes: its task, model, mode, folder and effort; start it at once
        when the pool admits it, else at a later round; and return it. An agent of a `review` whose agents talk is
        `actor` on `forum`, and `leads` the others or not, and with `gpu` it may use its user's: never as `data` says,
        which a user writes.
        """
        task = str(data.get("task") or "").strip()
        if not task or len(task) > TASK_CHARS:
            raise BoardError(f"A subagent needs its task, of at most {TASK_CHARS} characters.")
        supply = self.pool.supply()
        chat = [
            found.name
            for found in self.config.models.values()
            if not isinstance(found, LocalModel) or found.kind == "chat"
        ]
        runs = [found for found in chat if self.unusable(found, supply) is None]  # what the pool runs now
        name = str(data.get("model") or "")
        if not name:  # the first of the agent's models the pool runs now, else of the local ones
            local = [found for found in runs if isinstance(self.config.models[found], LocalModel)]
            given = [found for found in self.config.agent.models if found in runs] + local
            name = given[0] if given else (self.config.agent.models[0] if self.config.agent.models else "")
        model = self.config.models.get(name)
        if model is None or (isinstance(model, LocalModel) and model.kind != "chat"):
            raise BoardError(f"There is no chat model {name or '(none given)'} in F9 AI.")
        effort = str(data.get("effort") or "")
        try:
            check_effort(effort or None, [name], self.config.models, "hire_agent")
        except ValueError as e:
            raise BoardError(str(e)) from e
        why = self.unusable(name, supply)
        if why in LASTING:  # it would wait for good
            raise BoardError(
                f"No agent runs on {name}: {why}. Pick one the pool runs now: {', '.join(runs) or 'none'}."
            )
        mode = str(data.get("mode") or "read")
        if mode not in MODE_TOOLS:
            raise BoardError(f"The mode is one of {', '.join(MODE_TOOLS)}, not {mode}.")
        workdir = str(data.get("workdir") or "")
        copy, subdir = str(data.get("copy") or ""), str(data.get("subdir") or "")
        shared = Path(self.config.daemon.subagents) if self.config.daemon.subagents else None
        if mode != "none" and (shared is None or not copy or not is_copy(shared, user, Path(copy))):
            raise BoardError(
                "A subagent with file tools works on a copy of its folder in the shared folder, as f9-ai makes it."
            )
        if subdir and (subdir.startswith("/") or ".." in Path(subdir).parts):
            raise BoardError(f"The folder {subdir} is not inside its copy.")
        if mode == "none":
            copy, subdir = "", ""
        limits: dict[str, Any] = {}
        for key, kind in LIMITS.items():
            if data.get(key) is None:
                continue
            try:
                limits[key] = kind(data[key])
            except (TypeError, ValueError):
                raise BoardError(f"The {key} of a subagent is a number, not {data[key]!r}.") from None
        run = {key: value for key, value in limits.items() if key not in ("command_seconds", "compact_tokens")}
        try:
            dataclasses.replace(self.config.agent, **run)  # checked as the config's own
            if "command_seconds" in limits:
                dataclasses.replace(self.config.tools, max_bash_timeout=limits["command_seconds"])
        except ValueError as e:
            raise BoardError(str(e)) from e
        agent = Subagent(
            secrets.token_hex(4), user, name, mode, workdir, effort, task, copy=copy,
            subdir=subdir, client=str(data.get("client") or "")[:CLIENT_CHARS], limits=limits,
            confine=bool(data.get("confine")), forum=forum, actor=actor, leads=leads, review=review, gpu=gpu,
        )  # fmt: skip
        with self._lock:
            self.agents[agent.id] = agent
        self.board.keep_subagent(agent.kept())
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
        env = {"F9_AI_TOKEN": agent.token, TASK_VARIABLE: agent.task}
        if agent.limits:
            env[LIMITS_VARIABLE] = json.dumps(agent.limits)
        if agent.forum:
            env[FORUM_VARIABLE] = agent.actor
        if agent.leads:
            env[LEAD_VARIABLE] = "1"
        if agent.review:
            env[REVIEW_VARIABLE] = "1"
        if agent.gpu:
            env[GPU_VARIABLE] = "1"
        if self.lasts(agent):
            env[KEEP_VARIABLE] = "1"
        if agent.woken:
            env[WOKEN_VARIABLE] = "1"
        log = Path(f"{LOGS}/{agent.id}.log")
        try:
            agent.runner = self.pool.start(
                forum,
                agent.user,
                agent.id,
                MODULE,
                args,
                env,
                log,
                agent.model,
                False,
                sandbox=agent.copy,
                confine=agent.confine,
            )
        except RuntimeError:
            return  # no runner takes it now, or its process before still ends: at a later round
        agent.status, agent.started, agent.ended, agent.forgotten = "running", time.time(), 0.0, False
        self.board.keep_subagent(agent.kept())

    def lasts(self, agent: Subagent) -> bool:
        """Return whether `agent` can go on after its report: one of a review whose lead works with it, on a model whose
        transcript F9 AI keeps, not Claude Code.
        """
        return bool(agent.forum) and not agent.leads and tier_of(self.config, agent.model) != "claude"

    def wake(self, agent: Subagent, task: str) -> None:
        """Have `agent`, whose report is in, go on with `task` where it left off, once the pool admits it."""
        agent.spent += agent.ended - agent.started
        agent.task, agent.woken, agent.started = task, True, 0.0
        agent.result, agent.now = {}, {}
        agent.ending = ""
        agent.status = "waiting"
        self.board.keep_subagent(agent.kept())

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
            if not agent.started or agent.forgotten:  # stopped before it started: the pool never had it
                code = None
            else:
                try:
                    code = self.pool.code(f"{YOURS}{agent.user}", agent.id)
                except KeyError:
                    code = GONE
            if code is not None:
                if agent.status == "running":  # its process ended, and sent no report
                    agent.status, agent.ended = "failed", now
                    why = f"Its process ended with code {code} and sent no report."
                    if code == NOT_STARTED:
                        why = f"The runner of {agent.runner} could not start it: its log there says why."
                    agent.result = {"final": why}
                    self.board.keep_subagent(agent.kept())
                self.pool.forget(f"{YOURS}{agent.user}", agent.id)
                agent.forgotten = True
            if agent.status != "running" and now - agent.ended > KEEP_SECONDS:
                with self._lock:
                    self.agents.pop(agent.id, None)
                if agent.copy:  # its patch went to its user long ago
                    threading.Thread(target=discard, args=(Path(agent.copy),), daemon=True).start()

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
                        discard(copy)
            except OSError as e:
                logger.info(f"The copies in {folder} were not swept: {e}")

    def report(self, token: str, data: dict[str, Any]) -> dict[str, Any]:
        """Take the report of the subagent whose token is `token`, as `f9-ai run --json` has it."""
        agent = self.of_token(token)
        if agent is None:
            raise Forbidden("No subagent has this token.")
        if agent.status not in ("running", "waiting"):
            return {"taken": False}
        self.meter(agent, data)
        agent.result = {
            key: data.get(key)
            for key in (
                "id", "status", "model", "host", "files_changed", "cost_usd", "final", "patch", "compactions", "read_s",
                "write_s",
            )
        }  # fmt: skip
        agent.status = "done" if data.get("status") == "done" else "failed"
        agent.ended = time.time()
        self.board.keep_subagent(agent.kept())
        return {"taken": True}

    def progress(self, token: str, data: dict[str, Any]) -> dict[str, Any]:
        """Take what the subagent whose token is `token` used so far, and tell it whether to stop: once a Claude
        session, or the lead of a review, took the turns its hirer gave it. Those that a lead takes while another
        agent of its review works do not count.
        """
        agent = self.of_token(token)
        if agent is None:
            raise Forbidden("No subagent has this token.")
        self.meter(agent, data)
        turns, took = int(agent.limits.get("max_turns") or 0), int(data.get("turns") or 0)
        if agent.leads and any(other.forum == agent.forum and other is not agent for other in self.active()):
            agent.free = took
        counted = agent.leads or isinstance(self.config.models[agent.model], ClaudeModel)  # not by its own loop
        if turns and counted and took - agent.free >= turns:
            return {"stop": f"You took {turns} turns, as many as you were given: write what you have."}
        return {"stop": None}

    def meter(self, agent: Subagent, data: dict[str, Any]) -> None:
        """Record what `agent` used since it last told, as its user's own use without a board: its tokens, dollars
        and requests on its model, on the pledge of the runner that runs it, and its tool calls.
        """
        board = self.board.scope(f"{YOURS}{agent.user}")
        tools = tool_counts(data.get("tools"))
        board.record_tools(
            agent.id, {name: count - agent.tools.get(name, 0) for name, count in tools.items()}, "agent", agent.client
        )
        agent.tools = {**agent.tools, **tools}
        agent.cache_told = bool(data.get("cache_told", True))
        counts = (
            int(data.get("prompt_tokens") or 0), int(data.get("cached_tokens") or 0),
            int(data.get("completion_tokens") or 0), float(data.get("usd") or 0.0), int(data.get("turns") or 0),
            float(data.get("extra_usd") or 0.0),
        )  # fmt: skip
        last = agent.used
        if counts == last or any(now < before for now, before in zip(counts, last, strict=True)):
            return
        board.record_usage(
            agent.id, agent.model, tier_of(self.config, agent.model), input_tokens=counts[0] - last[0],
            cached_tokens=counts[1] - last[1], output_tokens=counts[2] - last[2], usd=counts[3] - last[3],
            role="subagent", runner=agent.runner, client=agent.client, requests=counts[4] - last[4],
            extra_usd=counts[5] - last[5],
        )  # fmt: skip
        agent.used, agent.began = counts, agent.began or time.time()

    def active(self) -> list[Subagent]:
        """Return the subagents of every user that wait for their turn or run, the oldest first."""
        with self._lock:
            return [agent for agent in self.agents.values() if agent.status in ("waiting", "running")]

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
            self.board.keep_subagent(agent.kept())
        return agent.shown()

    def of_token(self, token: str) -> Subagent | None:
        """Return the subagent whose token is `token`, if one is running."""
        with self._lock:
            for agent in self.agents.values():
                if agent.status in ("running", "waiting") and secrets.compare_digest(agent.token, token):
                    return agent
        return None
