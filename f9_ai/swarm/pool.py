"""The pool of the F9 AI daemon: the runners of the users, what each pledged, and the work handed to them.

Every user pledges what their account brings, with `f9-ai login` or on the website: a share of the week of their Claude
subscription, see `quota`, and their CERN models, on their key and tunnel; never dollars beyond the subscription. Their
runner gives it while it runs. F9 AI's masters give its budget: how many agents at once of each Claude and CERN model
the whole swarm runs, for everyone; an agent on Claude goes to the login F9 AI used the least of its week, so that every
pledge drains at the same rate, whatever its size, until it is used up. F9 pledges the GPU pcs: any runner reaches them,
and a local model is free while its servers have a free slot. The pool hands the processes of every subforum to the
runners, as fairly as it can between the users: a subforum takes a slot of a model that another user waits for only
while its owner holds fewer of that model, in all their subforums, than the other user does; between the subforums of
one user, the same by subforum.
"""

import base64
import dataclasses
import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from f9_ai.cern.gateway import CernModel
from f9_ai.compute.hosts import GpuInfo, GpuProcess, Host, HostState, LocalModel, ServerState, SlotState
from f9_ai.compute.speeds import Speeds
from f9_ai.log import logger
from f9_ai.swarm import reservations
from f9_ai.swarm.admin import WAKE
from f9_ai.swarm.allocations import ALL, SETTING, Allocations, taken_out, who_of
from f9_ai.swarm.board import YOURS, Board, BoardError
from f9_ai.swarm.codebase import CODE
from f9_ai.swarm.executor import Executor
from f9_ai.swarm.knowledge import MAX_BYTES
from f9_ai.swarm.quota import EXTRA_VARIABLE, LIMIT_EXIT, QUOTA_SECONDS, WEEK, attribute, blocked, clock, hold
from f9_ai.swarm.reservations import Reservation
from f9_ai.swarm.roles import seats

SILENT_SECONDS = 90.0  # a runner that has not polled for this long is gone, and the processes it ran with it
DEMAND_SECONDS = 30.0  # a subforum refused a model this recently waits for it
GONE = -1  # the exit code of a process whose runner left
LOCAL = "local"  # the readiness of the GPU pcs, for a runner: Kerberos to reach them
ATLAS = "atlas-search"  # the readiness of ATLAS Search, for a runner: its user's token
INDICO = "indico"  # the readiness of Indico as its user, for a runner: their Indico API token
GITLAB = "gitlab"  # the readiness of GitLab as its user, read only, for a runner: their GitLab token
CDS = "cds"  # the readiness of CDS as its user, for a runner: the ticket of their CERN account, and a way to CERN
# The services whose tools an agent calls with the token of the user whose work it does, on that user's runner: by
# the name the agents' calls give, the readiness that says a runner has the token, and the service's name.
SERVICES = {
    "atlas": (ATLAS, "ATLAS Search"),
    "indico": (INDICO, "Indico"),
    "gitlab": (GITLAB, "GitLab"),
    "cds": (CDS, "CDS"),
}
SWARM_USE = "claude_swarm_use"  # on a user's own board: what F9 AI used of their Claude week, see quota.attribute
# A runner back this soon after its last reading, as after a restart of the daemon, counts the agents of F9 AI seen
# since then; one back later was off, and the rise since is mostly its user's own.
RAN_KEPT = 2 * QUOTA_SECONDS
DOCLING = "docling"  # the readiness of Docling, for a runner: of a version that reads PDFs, with Docling installed
RERANK = "rerank"  # the readiness of reranking, for a runner: of a version that reranks, with a reranking model
TUNNEL = "cern-tunnel"  # the readiness of the way to CERN, for a runner: its tunnel runs, or it is at CERN
PART_BYTES = 2_000_000  # of a file a runner sends back in parts, such as a PDF of CDS: each fits a request's limit
FILE_BYTES = MAX_BYTES  # of such a file, at most: the knowledge base's
UNLIMITED = 1_000_000
BUDGET = "budget"  # the setting of the whole board that holds the masters' budget: agents at once by model; of a local
# model, at most that many, as many as its servers take when it is left out: their slots, each for agents_per_slot
MAX_BUDGET = 100  # agents at once of one model the masters' budget gives at most
NO_EXTRA = "F9 AI pays nothing beyond a subscription"  # why a spent login takes no agent
NO_BUDGET = "the masters' budget gives it no agent"  # why no runner takes one on a Claude or CERN model, until they do
GPU_OWNER = "F9"  # who pledges the GPU pcs to every subforum: they are the department's
PROBE_SECONDS = 600.0  # a server keeps the state that a runner's probe saw this long, while no later probe knows it
PROBE_EVERY = 60.0  # seconds between two probes of the GPU pcs, each by one runner, for every user
PROBE_WAIT = 90.0  # how long the runner asked for a probe has to bring it, before another is asked
EMBED_SECONDS = 60.0  # how long the board waits for a runner's embeddings, its server's start included
RERANK_SECONDS = 20.0  # how long a search waits for a runner's scores of its passages in all, then keeps its order
GPU_TRIES = 2  # runners asked at most for one piece of work on the GPU pcs: when the pcs fail, all of them would
GPU_FAILED_SECONDS = 600.0  # a runner whose work on the GPU pcs failed is asked last this long, see on_gpus
LEASE_SECONDS = 1800.0  # a lease that is not given back for this long is over: a request takes no longer
ROUTE_WAIT = 3.0  # seconds a session waits to ask again for a pledge of a model, its turn not come yet
KEEP_OFF_SECONDS = 120.0  # how often a server the probes still see on a reserved pc is asked again to stop


def state_to_json(state: HostState) -> dict[str, Any]:
    """Return a probe as JSON, for the daemon."""
    return dataclasses.asdict(state)


def state_from_json(data: dict[str, Any]) -> HostState:
    """Return the probe that `state_to_json` gave."""
    servers = {}
    for name, server in data["servers"].items():
        slots = None if server["slots"] is None else [SlotState(**slot) for slot in server["slots"]]
        servers[name] = ServerState(**{**server, "slots": slots})
    return HostState(
        servers=servers, gpus=[GpuInfo(**gpu) for gpu in data["gpus"]],
        processes=[GpuProcess(**process) for process in data["processes"]], logged_in=list(data["logged_in"]),
        gpu_error=data["gpu_error"], error=data["error"], others_max_mib=int(data["others_max_mib"]),
        ram_available_mib=data["ram_available_mib"],
    )  # fmt: skip


def check_pledge(quota_pct: Any, cern: Any) -> tuple[float, bool]:
    """Return `quota_pct`, the share of the week of a Claude subscription F9 AI may use, 0 to 100 percent, 0 for
    none; and `cern`, whether it may use the CERN models on the user's key and tunnel; checked. The GPU pcs need no
    pledge, and the masters' budget says how many agents of each model run.
    """
    try:
        share = float(quota_pct)
    except (TypeError, ValueError):
        raise ValueError(f"The share of your Claude week is a percent, not {quota_pct!r}.") from None
    if isinstance(quota_pct, bool) or not 0 <= share <= 100:
        raise ValueError(f"The share of your Claude week is 0 to 100 percent, 0 for none, not {quota_pct}.")
    if not isinstance(cern, bool):
        raise ValueError(f"Whether you pledge your CERN models is true or false, not {cern!r}.")
    return share, cern


def pledge_text(pledge: dict[str, Any]) -> str:
    """Return what `pledge` gives F9 AI, in a line: a share of the week of a Claude subscription, and the CERN
    models.
    """
    parts = [f"{pledge['quota_pct']:g}% of the week of the Claude subscription"] if pledge["quota_pct"] else []
    parts += ["the CERN models"] if pledge["cern"] else []
    return " and ".join(parts) or "nothing but the GPU pcs"


def check_budget(models: dict[str, Any], budget: Any) -> dict[str, int]:
    """Return the masters' `budget`, agents at once by model for the whole swarm, checked: models agents run on, 0 to
    MAX_BUDGET agents each. A Claude or CERN model it leaves out runs no agent; a local model it leaves out runs as many
    as its servers take, its slots times its agents_per_slot, and one at 0 none.
    """
    if not isinstance(budget, dict):
        raise ValueError("A budget maps each model agents run on to the agents F9 AI runs of it at once.")
    found = {}
    for name, count in budget.items():
        model = models.get(name)
        local = isinstance(model, LocalModel)
        if model is None or (local and model.kind != "chat"):
            raise ValueError(f"{name or 'No model'} is no model of F9 AI that agents run on.")
        if isinstance(count, bool) or not isinstance(count, int | str):
            raise ValueError(f"The budget of {name} is a number of agents, not {count!r}.")
        try:
            agents = int(count)
        except ValueError:
            raise ValueError(f"The budget of {name} is a number of agents, not {count!r}.") from None
        if not 0 <= agents <= MAX_BUDGET:
            raise ValueError(f"The budget of {name} is 0 to {MAX_BUDGET} agents at once, not {agents}.")
        if agents or local:  # a local model at 0 runs none, unlike one left out
            found[str(name)] = agents
    return found


def load_budget(models: dict[str, Any], text: str) -> dict[str, int]:
    """Return the masters' budget as the board keeps it, `text`, without what no longer holds, such as a model that
    left the config since.
    """
    try:
        kept = json.loads(text or "{}")
    except ValueError:
        return {}
    found: dict[str, int] = {}
    for name, count in kept.items() if isinstance(kept, dict) else []:
        try:
            found.update(check_budget(models, {name: count}))
        except ValueError:
            continue
    return found


@dataclass
class Process:
    """A process the pool handed to a runner."""

    forum: str
    key: str
    model: str
    runner: str  # the token of its runner
    user: str  # whose runner, whose pledge pays
    code: int | None = None  # its exit code, once over
    delivered: bool = False  # its runner fetched the job that starts it
    own: bool = False  # on its owner's own account, such as the Admin's wake: no pledge pays for it
    owner: str = ""  # the owner of its subforum, in whose fair share it counts
    started: float = field(default_factory=time.time)  # when the pool handed it to its runner
    lease: bool = False  # a slot leased to a request of its user's own session, which their runner makes itself
    metered: float = 0.0  # until when its GPU time is counted, of a slot of a local model outside the boards


@dataclass
class Job:
    """A shell command for a runner, and its result once there; or another job, such as a file it fetches, which
    comes in parts before its result.
    """

    id: str
    forum: str
    runner: str
    done: threading.Event = field(default_factory=threading.Event)
    result: tuple[str, int | None, str] | None = None
    parts: list[bytes] = field(default_factory=list)


@dataclass
class Runner:
    """A runner of a user, and what it pledged."""

    user: str
    host: str
    ready: dict[str, str | None]  # by model, or LOCAL: why it cannot be used now, None when it can
    cern_ends: float | None  # when the eduVPN session to CERN of its user ends, None before their first sign-in
    token: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    seen: float = field(default_factory=time.time)
    started: float = field(default_factory=time.time)
    jobs: list[dict[str, Any]] = field(default_factory=list)  # waiting for its next poll
    stop: bool = False  # it was replaced, or disconnected, and stops
    why: str = ""  # why it stops, when a master disconnected it, or restarts
    draining: bool = False  # a master drains it: it takes no new process, and those it runs finish
    restarts: bool = False  # of a version that restarts itself when a master asks
    restart: bool = False  # a master asked it to restart, once it runs nothing: it takes no new work meanwhile
    quota_pct: float = 0.0  # the share of the week of its user's Claude subscription F9 AI may use, in percent
    cern: bool = False  # whether F9 AI may use its user's CERN models
    quota: dict[str, Any] | None = None  # what its user's Claude login used of its quota, as the runner last read it
    limit: dict[str, Any] | None = None  # a limit an agent on the login met: its subscription spent until it resets
    swarm: dict[str, Any] = field(default_factory=dict)  # what F9 AI used of the week of the login, see SWARM_USE
    claude_seen: float = 0.0  # when an agent of F9 AI last ran on the login, as the pool saw it


class Pool:
    """The runners of the users, the processes and commands handed to them, and the latest probe of the hosts."""

    def __init__(self, models: dict[str, Any], board: Board, poll_seconds: float = 20.0) -> None:
        self.models = models
        self.board = board
        self.poll_seconds = poll_seconds
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self.runners: dict[str, Runner] = {}  # by token
        self.processes: dict[str, Process] = {}  # by forum/key
        self.jobs: dict[str, Job] = {}  # shell commands waiting for their result, by id
        self.background: set[str] = set()  # the subforums that take only what no other waits for, as the daemon says
        self.demand: dict[tuple[str, str], tuple[float, str]] = {}  # (forum, model): when it was last refused, whose
        self.probe: tuple[float, list[dict[str, Any]], list[str]] = (0.0, [], [])  # when, states, host names
        # The latest probe of each runner's user: a runner of an older config knows fewer servers than another.
        self.probes: dict[str, tuple[float, list[dict[str, Any]], list[str]]] = {}
        self._asked: tuple[float, str] = (0.0, "")  # when a runner was last asked to probe the pcs, and which
        self._gpu_failed: dict[str, float] = {}  # when work on the GPU pcs last failed, by the runner's user
        self.speeds = Speeds()  # how fast each server worked, from the counters the probes read
        self._unmetered: dict[tuple[str, str], float] = {}  # GPU-seconds outside the boards, by (forum, model)
        self.allocations = Allocations.load(board.swarm_setting(SETTING))  # what the masters allocate
        # The masters' budget, agents at once by model: from the agents the pledges gave in all, as they were turned
        # into shares, when the masters gave none yet.
        claude = [name for name, model in models.items() if getattr(model, "backend", "") == "claude"]
        totals = board.migrate_pledges(claude, [name for name, model in models.items() if isinstance(model, CernModel)])
        if totals and not board.swarm_setting(BUDGET):
            board.set_swarm_setting(BUDGET, json.dumps(totals))
        self.budget = load_budget(models, board.swarm_setting(BUDGET))
        self.reserved = reservations.load(board.swarm_setting(reservations.SETTING))  # the pcs the users reserve
        self._reserving = threading.Lock()  # one change of the reservations at a time, with the board's copy
        self._kept_off: dict[tuple[str, str], float] = {}  # (pc, model) of a reserved pc: when asked to stop last

    def allocate(self, allocations: Allocations) -> None:
        """Keep what the masters allocate, on the board too: it holds from the next process on."""
        with self._changed:
            self.allocations = allocations
            self._changed.notify_all()
        self.board.set_swarm_setting(SETTING, allocations.dump())

    # The pcs the users reserve.

    def reserve(self, pc: str, user: str, since: float, until: float) -> Reservation:
        """Reserve pc `pc` for `user` from `since` until `until`, on the board too, and return the reservation, with
        those of `user` of `pc` it overlaps or meets: whatever starts a server leaves the pc out while it holds.
        """
        with self._reserving:
            with self._changed:
                self.reserved, made = reservations.reserve(self.reserved, pc, user, since, until, time.time())
                text = reservations.dump(self.reserved)
                self._changed.notify_all()
            self.board.set_swarm_setting(reservations.SETTING, text)
        return made

    def unreserve(self, ident: str) -> Reservation | None:
        """Release reservation `ident`, or cancel it when it is to come, on the board too; return it, None when it is
        over or released already.
        """
        with self._reserving:
            with self._changed:
                left = reservations.release(self.reserved, ident, time.time())
                if left is None:
                    return None
                self.reserved, found = left
                text = reservations.dump(self.reserved)
                self._changed.notify_all()
            self.board.set_swarm_setting(reservations.SETTING, text)
        return found

    def reservation(self, ident: str) -> Reservation | None:
        """Return reservation `ident` while it holds or is to come; else None."""
        with self._lock:
            return next((found for found in reservations.ahead(self.reserved, time.time()) if found.id == ident), None)

    def next_reservation(self, pc: str, user: str) -> Reservation | None:
        """Return the reservation of pc `pc` by `user` that holds now, else their next one; None without one."""
        with self._lock:
            return reservations.next_of(self.reserved, pc, user, time.time())

    def reservations_now(self) -> list[Reservation]:
        """Return the reservations of pcs that hold now, the earliest end first."""
        with self._lock:
            return reservations.current(self.reserved, time.time())

    def reservations_ahead(self) -> list[Reservation]:
        """Return the reservations of pcs that hold now and those to come, the earliest start first."""
        with self._lock:
            return reservations.ahead(self.reserved, time.time())

    def out_now(self) -> dict[str, list[str]]:
        """Return the pcs out of models now, each with those models: as the masters took them out, or outside their
        hours; and the pcs the users reserve, out of every model.
        """
        with self._lock:
            out: dict[str, list[str]] = self._out()["out"]
            return out

    def out_answer(self) -> dict[str, Any]:
        """Return the pcs out of models now, for whatever starts a server: see `out_now`, with the hours of the pcs
        that have some and those outside them now, `closed`, and who reserved each pc reserved, until when,
        `reserved`, to say why.
        """
        with self._lock:
            return self._out()

    def _out(self) -> dict[str, Any]:
        """Return `out_answer`, under the lock."""
        now = time.time()
        answer = self.allocations.out_answer(now)
        held = reservations.current(self.reserved, now)  # the earliest end first: a pc's latest one is its own
        answer["reserved"] = {found.pc: {"user": found.user, "until": found.until} for found in held}
        for found in held:
            answer["out"][found.pc] = [ALL]
        return answer

    def clear(self, pc: str, models: list[str], why: str) -> list[str]:
        """Ask the runners to stop the servers of `models` on pc `pc` now, for `why`, as a user just reserved it: a
        runner without one running there stops nothing. Return the users asked.
        """
        users: list[str] = []
        for model in models:
            users = self.stop_server(pc, model, why)
        with self._lock:
            self._kept_off.update(dict.fromkeys(((pc, model) for model in models), time.time()))
        return users

    def keep_off(self, hosts: list[Host]) -> list[tuple[str, str]]:
        """Ask the runners again to stop each server on a reserved pc of `hosts` that the latest probes see up or
        loading: one that started all the same, such as one that was loading as the pc was reserved, or by a runner
        that had not heard yet; each at most every KEEP_OFF_SECONDS. Return the servers asked to stop, pc and model.
        """
        now = time.time()
        with self._lock:
            held = {found.pc: found for found in reservations.current(self.reserved, now)}
            self._kept_off = {key: when for key, when in self._kept_off.items() if key[0] in held}
        if not held:
            return []
        due = []
        for host, state in zip(hosts, self.states(hosts), strict=True):
            if host.name in held and state.error is None:
                due += [
                    (host.name, name) for name, server in state.servers.items() if server.healthy or server.supervised
                ]
        with self._lock:
            due = [key for key in due if now - self._kept_off.get(key, 0.0) >= KEEP_OFF_SECONDS]
            self._kept_off.update(dict.fromkeys(due, now))
        for pc, model in due:
            self.stop_server(pc, model, reservations.held_text(held[pc]))
        return due

    # The runners.

    def hello(
        self, user: str, host: str, ready: dict[str, str | None], cern_ends: float | None, restarts: bool = False
    ) -> Runner:
        """Register a runner of `user`, which gives F9 AI their pledge, and return it: one that `restarts` itself
        when a master asks. One runner per user: an earlier one is told to stop, and the processes it ran are over.
        """
        pledge = self.board.pledge_of(user)
        runner = Runner(
            user, host, ready, cern_ends, restarts=restarts, quota_pct=float(pledge["quota_pct"]),
            cern=bool(pledge["cern"]),
        )  # fmt: skip
        try:  # what F9 AI used of their week, over a restart of the daemon
            kept = json.loads(self.board.scope(f"{YOURS}{user}").get(SWARM_USE) or "{}")
        except ValueError:
            kept = {}
        runner.swarm = kept if isinstance(kept, dict) else {}
        if time.time() - float(runner.swarm.get("read") or 0) < RAN_KEPT:
            runner.claude_seen = float(runner.swarm.get("ran") or 0)  # an agent seen since its last reading, see _ran
        with self._changed:
            for old in list(self.runners.values()):
                if old.user == user:
                    self._drop(old, replaced=True)
            self.runners[runner.token] = runner
            self._changed.notify_all()
        return runner

    def runner(self, token: str) -> Runner | None:
        """Return the runner whose token is `token`."""
        with self._lock:
            return self.runners.get(token)

    def set_pledge(self, user: str, quota_pct: Any, cern: Any) -> dict[str, Any]:
        """Keep what `user` pledges, the share of the week of their Claude subscription and their CERN models or not,
        and return it: their runner gives it from now on. Processes beyond a smaller pledge run to their end.
        """
        share, given = check_pledge(quota_pct, cern)
        self.board.set_pledge(user, share, given)
        with self._changed:
            for runner in self.runners.values():
                if runner.user == user:
                    runner.quota_pct, runner.cern = share, given
            self._changed.notify_all()
        return self.board.pledge_of(user)

    def set_budget(self, budget: Any) -> dict[str, int]:
        """Keep the masters' `budget`, agents at once by Claude and CERN model for the whole swarm, and return it: the
        pool starts no more than that from now on. Processes beyond a smaller budget run to their end.
        """
        found = check_budget(self.models, budget)
        self.board.set_swarm_setting(BUDGET, json.dumps(found))
        with self._changed:
            self.budget = found
            self._changed.notify_all()
        return dict(found)

    def supply(self) -> dict[str, dict[str, Any]]:
        """Return what F9 AI has of each model agents run on, for picking a crew: of a model of the GPU pcs, which
        {GPU_OWNER} pledges, the agents its pcs run at once, the pcs, and whether a runner reaches them now; of a Claude or
        CERN model, the agents at once the masters' budget gives it, the users who pledge it, those whose runner gives
        it now, whether a runner gives it now, and why not, such as a tunnel to CERN that does not run, or a login whose share of the week is used.
        Of each, too, how many agents of every subforum run on it now, and how many more could: free.
        """
        pledges = self.board.pledges()
        with self._lock:
            runners = list(self.runners.values())
            out = self._out()["out"]
            found: dict[str, dict[str, Any]] = {}
            for name, model in self.models.items():
                running = sum(1 for p in self.processes.values() if p.model == name and p.code is None and not p.own)
                if isinstance(model, LocalModel):
                    if model.kind == "chat":
                        reached = any(not runner.ready.get(LOCAL) for runner in runners)
                        hosts = [pc for pc in model.hosts if not taken_out(out, pc, name)]  # by masters, or reserved
                        cap = self.budget.get(name)  # the masters' cap, None for none
                        agents = seats(model) * len(hosts) if cap is None else min(cap, seats(model) * len(hosts))
                        found[name] = {
                            "backend": model.backend, "agents": agents, "hosts": hosts, "users": [GPU_OWNER],
                            "givers": [GPU_OWNER], "online": reached, "running": running,
                            "free": max(0, agents - running) if reached else 0, "budget": cap,
                            "why": NO_BUDGET if cap == 0 else None,
                        }  # fmt: skip
                    continue
                claude = self._claude(name)
                users = sorted(
                    user for user, given in pledges.items() if (given["quota_pct"] if claude else given["cern"])
                )
                givers = [runner for runner in runners if self._gives(runner, name)]
                barred = {runner.token: self._barred(runner, name) for runner in givers}
                agents = self.budget.get(name, 0)
                online = agents if any(r.ready.get(name) is None and not barred[r.token] for r in givers) else 0
                why = next((r.ready[name] for r in givers if r.ready.get(name)), None)
                spent = next(
                    (f"the Claude login of {r.user}: {barred[r.token]}" for r in givers if barred[r.token]), None
                )
                found[name] = {
                    "backend": model.backend, "agents": agents, "users": users,
                    "givers": sorted({runner.user for runner in givers}), "online": online, "running": running,
                    "free": max(0, online - running),
                    "why": NO_BUDGET if not agents else why or spent,
                }  # fmt: skip
            return found

    def poll(self, token: str, report: dict[str, Any], wait: float) -> dict[str, Any] | None:
        """Take in what runner `token` reports: the processes it runs, those that ended, the results of its commands
        and a probe of the hosts; and return its jobs, waiting up to `wait` seconds for one. None for an unknown
        runner, which says hello again.
        """
        deadline = time.monotonic() + wait
        with self._changed:
            runner = self.runners.get(token)
            if runner is None:
                return None
            runner.seen = time.time()
            limits = report.get("limits") or {}
            ran = False  # an agent that a pledge pays for, on the login: not the Admin's wake, on its owner's account
            for key, code in (report.get("exits") or {}).items():
                process = self.processes.get(key)
                if process is not None and process.runner == token and process.code is None:
                    ran = ran or (self._claude(process.model) and not process.own)  # it ran on the login until now
                    if int(code) == LIMIT_EXIT and self._claude(process.model):
                        self._hold(runner, limits.get(key))  # before its subforum hears the code, and starts another
                    self._count(process)
                    process.code = int(code)
            if ran or any(
                p.runner == token and p.code is None and not p.own and self._claude(p.model)
                for p in self.processes.values()
            ):
                self._ran(runner)
            if isinstance(report.get("quota"), dict):
                reading = dict(report["quota"])
                if reading.get("read") != (runner.quota or {}).get("read"):
                    self._attribute(runner, reading)
                runner.quota = reading
            running = set(report.get("running") or [])
            for key, process in self.processes.items():
                # A process it started, and neither runs nor reported over, died with an earlier run of the runner.
                if (
                    process.runner == token and process.delivered and process.code is None and key not in running
                    and not process.lease
                ):  # fmt: skip
                    self._count(process)
                    process.code = GONE
            for key in running:
                known = self.processes.get(key)
                if known is None or known.runner != token or known.code is not None:
                    runner.jobs.append({"kind": "kill", "key": key})  # a process the pool does not know of
            for job_id, result in (report.get("results") or {}).items():
                job = self.jobs.pop(job_id, None)
                if job is not None:
                    job.result = (str(result[0]), None if result[1] is None else int(result[1]), str(result[2]))
                    job.done.set()
            if report.get("probe") is not None:
                self.probe = (time.time(), list(report["probe"]), list(report.get("hosts") or []))
                self.probes[runner.user] = self.probe
                self._asked = (0.0, "")  # the next falls due PROBE_EVERY from now
                for name, seen in zip(self.probe[2], self.probe[1], strict=False):
                    for server, found in (seen.get("servers") or {}).items():
                        if found.get("metrics"):
                            self.speeds.observe(name, server, found["metrics"])
            if "ready" in report:
                runner.ready = dict(report["ready"])
                runner.cern_ends = report["cern_ends"]
            self._changed.notify_all()
            while not runner.jobs and not runner.stop and time.monotonic() < deadline:
                self._changed.wait(max(0.0, deadline - time.monotonic()))
                if self.runners.get(token) is not runner:
                    break
            jobs, runner.jobs = runner.jobs, []
            for entry in jobs:
                started = self.processes.get(entry["key"]) if entry["kind"] == "start" else None
                if started is not None:
                    started.delivered = True
            restart = runner.restart and not jobs and self.runners.get(token) is runner and self._idle(runner)
            if (runner.stop or restart) and self.runners.get(token) is runner:
                self._drop(runner)  # a master disconnected it, or restarts it: it hears so now, and stops
            probe = self._asks_probe(runner)
            answer = {"jobs": jobs, "probe": probe, "stop": runner.stop, "why": runner.why, "restart": restart}
            answer["quota"] = runner.quota_pct > 0  # it reads its user's Claude quota while they pledge Claude
            return {**answer, "out": self._out()}  # the pcs its servers leave out now

    def _asks_probe(self, runner: Runner) -> bool:
        """Return whether `runner` probes the GPU pcs now, under the lock: one runner at a time, once the latest probe
        is PROBE_EVERY old, so that each pc sees one probe a round, not one of every runner; another runner when the
        one asked brought none within PROBE_WAIT, or left.
        """
        now = time.time()
        when, asked = self._asked
        if now - self.probe[0] <= PROBE_EVERY or (now - when <= PROBE_WAIT and asked in self.runners):
            return False
        if runner.stop or self.runners.get(runner.token) is not runner or runner.ready.get(LOCAL):
            return False  # it stops, or does not reach the pcs, such as without a Kerberos ticket
        self._asked = (now, runner.token)
        return True

    def _hold(self, runner: Runner, told: Any) -> None:
        """Know the subscription of the Claude login of `runner` spent until the limit that one of its agents met,
        `told`, resets, under the lock, or for a while, when it does not say when: the login takes no agent meanwhile,
        as F9 AI pays nothing beyond a subscription.
        """
        limit = hold(told if isinstance(told, dict) else None, time.time())
        if runner.limit is None or float(runner.limit["until"]) < limit["until"]:
            runner.limit = limit
        now = time.time()
        why = blocked(None, runner.limit, 100.0, runner.limit["share"], now, 0.0, NO_EXTRA)
        until = clock(float(runner.limit["until"]), now)
        logger.info(f"The Claude login of {runner.user}: {why or f'its subscription is spent until {until}'}")

    def _idle(self, runner: Runner) -> bool:
        """Return whether `runner` runs nothing for F9 AI now, under the lock: no process, lease or job."""
        running = any(p.runner == runner.token and p.code is None for p in self.processes.values())
        return not running and not any(job.runner == runner.token for job in self.jobs.values())

    def bye(self, token: str) -> None:
        """Forget runner `token`, which stops: the processes it ran are over."""
        with self._changed:
            runner = self.runners.get(token)
            if runner is not None:
                self._drop(runner)
            self._changed.notify_all()

    def upkeep(self) -> None:
        """Forget the runners that went silent, with the processes they ran, and the old demand."""
        now = time.time()
        with self._changed:
            for runner in list(self.runners.values()):
                if now - runner.seen > SILENT_SECONDS:
                    self._drop(runner)
            for wanted, (when, _) in list(self.demand.items()):
                if now - when > DEMAND_SECONDS:
                    del self.demand[wanted]
            for name, process in list(self.processes.items()):
                if process.lease and now - process.started > LEASE_SECONDS:
                    del self.processes[name]  # never given back: its request is long over
            self._changed.notify_all()

    def _drop(self, runner: Runner, replaced: bool = False) -> None:
        """Forget `runner`, under the lock: its processes are over, and its commands without a result."""
        if replaced:
            runner.stop = True
        self.runners.pop(runner.token, None)
        for process in self.processes.values():
            if process.runner == runner.token and process.code is None:
                self._count(process)
                process.code = GONE
        for job_id, job in list(self.jobs.items()):
            if job.runner == runner.token:
                job.result = ("timeout", None, f"The runner of {runner.user} left while it ran the command.")
                job.done.set()
                del self.jobs[job_id]

    def listing(self) -> list[dict[str, Any]]:
        """Return the runners, for the website: whose, where, what they pledged and run, and whether a master drains
        them.
        """
        with self._lock:
            found = []
            for runner in self.runners.values():
                running = [p.key for p in self.processes.values() if p.runner == runner.token and p.code is None]
                claude = runner.quota_pct > 0
                why = None
                swarm = runner.swarm.get("windows") or {}
                if claude:
                    why = blocked(
                        runner.quota, runner.limit, runner.quota_pct, "", time.time(), 0.0, NO_EXTRA, swarm=swarm
                    )
                found.append({
                    "user": runner.user, "host": runner.host, "quota_pct": runner.quota_pct, "cern": runner.cern,
                    "ready": runner.ready, "cern_ends": runner.cern_ends, "running": len(running),
                    "since": runner.started, "draining": runner.draining, "restarts": runner.restarts,
                    "restarting": runner.restart, "quota": runner.quota if claude else None, "quota_why": why,
                    "swarm_use": {name: window["swarm"] for name, window in swarm.items()} if claude else {},
                })  # fmt: skip
            return found

    # What F9 AI's masters steer: the processes, the runners and the servers of every subforum.

    def running(self) -> list[dict[str, Any]]:
        """Return the processes that run, the oldest first: of which subforum, its key there, on what model, on whose
        runner where, since when, and whether the runner has it yet.
        """
        with self._lock:
            hosts = {runner.token: runner.host for runner in self.runners.values()}
            found = [
                {"key": name, "forum": process.forum, "process": process.key, "model": process.model,
                 "user": process.user, "host": hosts.get(process.runner, ""), "owner": process.owner,
                 "own": process.own, "delivered": process.delivered, "since": process.started}
                for name, process in self.processes.items()
                if process.code is None
            ]  # fmt: skip
        return sorted(found, key=lambda process: process["since"])

    def loads(self) -> dict[str, dict[str, int]]:
        """Return how busy each model is now: the processes that run on it, the leases of sessions too, and how many
        shares, of subforums or of users without a board, waited for it lately.
        """
        with self._lock:
            now = time.time()
            found: dict[str, dict[str, int]] = {}
            for process in self.processes.values():
                if process.code is None and process.model:
                    found.setdefault(process.model, {"running": 0, "waiting": 0})["running"] += 1
            for (_, model), (when, _) in self.demand.items():
                if now - when < DEMAND_SECONDS:
                    found.setdefault(model, {"running": 0, "waiting": 0})["waiting"] += 1
            return found

    def kill(self, kind: str = "kill", key: str = "", forum: str = "", user: str = "") -> list[str]:
        """Tell the runners to kill, or with `kind` terminate, the processes that run: process `key`, as
        "subforum/key", or every one of subforum `forum`, or of the runner of `user`; return their keys.
        """
        if not key and not forum and not user:
            raise ValueError("Name the processes: one by its key, or those of a subforum or of a user's runner.")
        found = []
        with self._changed:
            for name, process in self.processes.items():
                runner = self.runners.get(process.runner)
                if process.code is not None or runner is None:
                    continue
                if (key and name != key) or (forum and process.forum != forum) or (user and process.user != user):
                    continue
                runner.jobs.append({"kind": kind, "key": name})
                found.append(name)
            self._changed.notify_all()
        return found

    def drain(self, user: str, draining: bool = True) -> bool:
        """Drain the runner of `user`, or with `draining` false take it back: a drained runner takes no new process,
        and those it runs finish. Return whether it is connected.
        """
        with self._changed:
            for runner in self.runners.values():
                if runner.user == user:
                    runner.draining = draining
                    self._changed.notify_all()
                    return True
        return False

    def restart(self, user: str, why: str) -> bool:
        """Ask the runner of `user` to restart, for `why`, on F9 AI's code of now: it takes no new work, and
        restarts at its first poll once it runs nothing. Return whether it is connected; ValueError when it is of a
        version from before restarts.
        """
        with self._changed:
            for runner in self.runners.values():
                if runner.user == user:
                    if not runner.restarts:
                        raise ValueError(
                            f"The runner of {user} is of a version from before restarts: {user} restarts it once, "
                            "with `f9-ai runner stop` and `f9-ai runner start`, and a master can after."
                        )
                    runner.restart, runner.why = True, why
                    self._changed.notify_all()
                    return True
        return False

    def disconnect(self, user: str, why: str) -> bool:
        """Tell the runner of `user` to stop, for `why`: its next poll stops it, and the processes it runs are over
        then. Return whether it was connected.
        """
        with self._changed:
            for runner in self.runners.values():
                if runner.user == user:
                    runner.stop, runner.why = True, why
                    self._changed.notify_all()
                    return True
        return False

    def stop_server(self, host: str, model: str, why: str = "") -> list[str]:
        """Ask every runner that reaches the GPU pcs to stop its server of `model` on `host`, for `why`, which its log
        says: a server runs as the user whose agent started it, so only their runner has one there to stop. Return the
        users asked.
        """
        users = []
        with self._changed:
            for runner in self.runners.values():
                if not runner.ready.get(LOCAL):
                    runner.jobs.append({"kind": "stop_server", "host": host, "model": model, "why": why})
                    users.append(runner.user)
            self._changed.notify_all()
        return users

    # What a subforum may start, and where.

    def _takes(self, runner: Runner, model: str) -> int:
        """Return how many more processes on `model` `runner` takes now, under the lock: for a local model any, while
        it reaches the GPU pcs, since their servers' slots limit it, up to what is left of the masters' cap of the model
        when they gave one; else, while its user pledges what the model runs
        on, the model is ready there and, of a Claude model, its login may take one, what is left of the masters'
        budget for the model, for the whole swarm.
        """
        if runner.draining or runner.restart or model not in self.models:
            return 0
        if isinstance(self.models[model], LocalModel):
            cap = self.budget.get(model)  # the masters' cap of its agents, if any: else what its servers take bounds it
            if runner.ready.get(LOCAL):
                return 0
            return UNLIMITED if cap is None else max(0, cap - self._paid(model))
        if not self._gives(runner, model) or runner.ready.get(model) is not None:
            return 0
        if self._barred(runner, model) is not None:
            return 0  # its Claude login used the share of the week its user pledges, or its subscription is spent
        return max(0, self.budget.get(model, 0) - self._paid(model))

    def _claude(self, model: str) -> bool:
        """Return whether `model` runs on a Claude login, whose quota counts."""
        return getattr(self.models.get(model), "backend", "") == "claude"

    def _gives(self, runner: Runner, model: str) -> bool:
        """Return whether the user of `runner` pledges what `model` runs on: a share of the week of their Claude login
        for a Claude model, their CERN models for a CERN one.
        """
        if self._claude(model):
            return runner.quota_pct > 0
        return runner.cern and isinstance(self.models.get(model), CernModel)

    def _paid(self, model: str) -> int:
        """Return how many processes on `model` the masters' budget counts, under the lock: those that run but on an
        owner's own account, such as the Admin's wake; of a local model, the slots users lease for their own sessions
        neither, which what its servers take alone bounds.
        """
        local = isinstance(self.models.get(model), LocalModel)
        count = 0
        for process in self.processes.values():
            if process.model == model and process.code is None and not process.own and not (local and process.lease):
                count += 1
        return count

    def _used(self, runner: Runner) -> float:
        """Return what F9 AI itself used of the week of the Claude login of `runner`, in percent of that week (see
        quota.attribute).
        """
        week = (runner.swarm.get("windows") or {}).get(WEEK) or {}
        return float(week.get("swarm") or 0)

    def _pledged_agents(self, runner: Runner) -> int:
        """Return how many processes on a Claude model run on the pledge of `runner` now, under the lock: not those on
        its user's own account, such as their Admin's wake.
        """
        count = 0
        for process in self.processes.values():
            if (
                process.runner == runner.token
                and process.code is None
                and not process.own
                and self._claude(process.model)
            ):
                count += 1
        return count

    def _ran(self, runner: Runner) -> None:
        """Note that an agent of F9 AI runs on the Claude login of `runner` now, under the lock: on its user's board
        too, the first time since its last reading, so that a restart of the daemon or of the runner forgets none.
        """
        first = runner.claude_seen < float(runner.swarm.get("read") or 0)
        runner.claude_seen = time.time()
        if first:
            runner.swarm["ran"] = runner.claude_seen
            self.board.scope(f"{YOURS}{runner.user}").set(SWARM_USE, json.dumps(runner.swarm))

    def _attribute(self, runner: Runner, reading: dict[str, Any]) -> None:
        """Count what F9 AI used of the week of the Claude login of `runner` since its last reading, as `reading`,
        a new one, says the account used, under the lock (see quota.attribute); kept on its user's board. The first
        reading only says where the account is.
        """
        if not reading.get("windows") or reading.get("key"):
            return
        since = float(runner.swarm.get("read") or 0)
        ran = since > 0 and runner.claude_seen >= since
        windows = attribute(runner.swarm.get("windows") or {}, reading, ran)
        runner.swarm = {"read": float(reading.get("read") or time.time()), "windows": windows}
        self.board.scope(f"{YOURS}{runner.user}").set(SWARM_USE, json.dumps(runner.swarm))

    def _barred(self, runner: Runner, model: str, own: bool = False) -> str | None:
        """Return why the Claude login of `runner` takes no agent on `model` now, None when it does or when `model` is
        no Claude model: the share of the week its user pledges or more is used, or all of it for a process `own` of
        theirs, such as their Admin's wake; or its subscription is spent: F9 AI pays nothing beyond it.
        """
        if not self._claude(model):
            return None
        family = str(getattr(self.models[model], "family", ""))
        share = 100.0 if own else runner.quota_pct
        swarm = runner.swarm.get("windows")
        return blocked(runner.quota, runner.limit, share, family, time.time(), 0.0, NO_EXTRA, swarm=swarm)

    def _ready(self, runner: Runner, model: str) -> bool:
        """Return whether `runner` can run a process on `model` at all, under the lock: a local model while it reaches
        the GPU pcs, another while the model is ready there.
        """
        if isinstance(self.models.get(model), LocalModel):
            return not runner.ready.get(LOCAL)
        return runner.ready.get(model) is None

    def _running(self, model: str) -> int:
        """Return how many processes on `model` run, under the lock."""
        return sum(1 for process in self.processes.values() if process.model == model and process.code is None)

    def _share(self, model: str, forum: str | None = None, owner: str | None = None) -> int:
        """Return how many processes on `model` count in a fair share, under the lock: those of subforum `forum`, or of
        every subforum of `owner`; none on an owner's own account, such as the Admin's wake, which is outside the shares.
        """
        count = 0
        for process in self.processes.values():
            if process.model != model or process.code is not None or process.own:
                continue
            if (forum is None or process.forum == forum) and (owner is None or process.owner == owner):
                count += 1
        return count

    def admits(self, forum: str, owner: str, model: str, slots: int | None, owner_only: bool = False) -> bool:
        """Return whether subforum `forum`, of `owner`, may start a process on `model` now: a runner takes it, the
        servers of a local model have one of their `slots` free, and no other user waits for the model while they
        hold less of it than `owner` does, in all their subforums, for their weights; nor another subforum of
        `owner` while it holds less than `forum`. A background subforum waits for every other that waits, and none
        waits for it. The masters' allocations hold first: a subforum kept off the GPU
        pcs, or at a cap, may not; the free slots of a local model are kept for those below their reserve that want
        it, and one below its reserve goes first. A refusal for room counts as the subforum waiting for the model.
        """
        with self._lock:
            found = self.models.get(model)
            if found is None:
                return False
            rules, local = self.allocations, isinstance(found, LocalModel)
            if local and forum in rules.no_gpu:
                return False  # a master keeps it off the GPU pcs: it waits for nothing there
            for who, capped, agents in rules.caps_on(forum, owner, model):
                if self._held(who, capped) >= agents:
                    return False  # at a master's cap: it waits, and the others need not wait for it
            takes = sum(
                self._takes(runner, model) for runner in self.runners.values() if not owner_only or runner.user == owner
            )
            room = takes > 0
            now = time.time()
            short = False  # below a reserve of its own: it goes first
            if local:
                free = (slots or 0) - self._running(model)
                kept = 0  # the free slots kept for the reserves of others who want them
                for who, agents in rules.reserves_on(model):
                    held = self._held(who, model)
                    if who in (who_of("forum", forum), who_of("user", owner)):
                        short = short or held < agents
                    elif held < agents and self._wants(who, model, now):
                        kept += agents - held
                room = room and free > (0 if short else kept)
            if room and not short:
                mine = self._share(model, owner=owner) / rules.weight("user", owner)
                here = self._share(model, forum=forum) / rules.weight("forum", forum)
                behind = forum in self.background
                for (other, wanted), (when, theirs) in self.demand.items():
                    if wanted != model or other == forum or now - when >= DEMAND_SECONDS:
                        continue
                    if other in self.background and not behind:
                        continue  # a background subforum waits for this one, not this one for it
                    if behind and other not in self.background:
                        room = False  # it takes only what no other subforum waits for
                        break
                    if theirs != owner and self._share(model, owner=theirs) / rules.weight("user", theirs) < mine:
                        room = False  # another user waits with less, for their weight: their turn first
                        break
                    if theirs == owner and self._share(model, forum=other) / rules.weight("forum", other) < here:
                        room = False  # a subforum of the same user waits with less, for its weight: its turn first
                        break
            if room:
                self.demand.pop((forum, model), None)
            else:
                self.demand[(forum, model)] = (now, owner)
            return room

    def lease(self, token: str, model: str, slots: int | None) -> str | None:
        """Return a lease of a slot of local `model`, whose servers have `slots`, for a request of the session of the
        user of runner `token` without a board, such as their chat: in their fair share, as one more share of theirs
        beside their subforums, under the masters' allocations; None while it waits for its turn.
        """
        with self._lock:
            runner = self.runners.get(token)
            if runner is None:
                raise RuntimeError("Unknown runner: say hello again.")
            user = runner.user
        forum = f"{YOURS}{user}"
        if not self.admits(forum, user, model, slots, owner_only=True):
            return None
        with self._changed:
            key = f"lease-{secrets.token_hex(6)}"
            self.processes[f"{forum}/{key}"] = Process(
                forum, key, model, token, user, delivered=True, owner=user, lease=True
            )
            self._changed.notify_all()
            return key

    def route(self, token: str, model: str) -> dict[str, Any]:
        """Return where a request of the session of the user of runner `token` to CERN `model` runs: on their own
        runner when it is ready for the model, as their own use; else on the runner of a pledge with room, in their
        fair share, with a lease of that pledge, which the daemon relays; or how long to wait for their turn.
        """
        if not isinstance(self.models.get(model), CernModel):
            raise ValueError(f"{model} is no CERN model: no session's request to it is routed.")
        with self._lock:
            runner = self.runners.get(token)
            if runner is None:
                raise RuntimeError("Unknown runner: say hello again.")
            user = runner.user
            if self._serves(runner, model):
                return {"runner": "self"}
        forum = f"{YOURS}{user}"
        if not self.admits(forum, user, model, None):
            return {"wait": ROUTE_WAIT}
        with self._changed:
            candidates = [
                (-self._takes(other, model), other.started, other)
                for other in self.runners.values()
                if other.token != token and self._serves(other, model) and self._takes(other, model) > 0
            ]
            if not candidates:
                self.demand[(forum, model)] = (time.time(), user)
                return {"wait": ROUTE_WAIT}
            other = min(candidates, key=lambda candidate: candidate[:2])[2]
            key = f"lease-{secrets.token_hex(6)}"
            self.processes[f"{forum}/{key}"] = Process(
                forum, key, model, other.token, other.user, delivered=True, owner=user, lease=True
            )
            self._changed.notify_all()
            return {"lease": key, "runner": other.user}

    def _serves(self, runner: Runner, model: str) -> bool:
        """Return whether `runner` answers a session's request to `model` itself, under the lock: a CERN model ready
        there. Never Claude: a Claude login serves Claude Code alone, and an agent on Claude runs whole on a runner.
        """
        return isinstance(self.models.get(model), CernModel) and runner.ready.get(model) is None

    def send(self, token: str, job: dict[str, Any]) -> bool:
        """Give runner `token` `job` at its next poll, at once; False when it is gone."""
        with self._changed:
            runner = self.runners.get(token)
            if runner is None:
                return False
            runner.jobs.append(job)
            self._changed.notify_all()
            return True

    def end_lease(self, user: str, key: str) -> None:
        """End lease `key` of user `user`, whatever runner holds it: its request is over."""
        with self._changed:
            process = self.processes.pop(f"{YOURS}{user}/{key}", None)
            if process is not None:
                self._count(process)
            self._changed.notify_all()

    def release(self, token: str, key: str) -> None:
        """Give back lease `key` of the user of runner `token`: its request is over."""
        with self._changed:
            runner = self.runners.get(token)
            name = f"{YOURS}{runner.user}/{key}" if runner is not None else ""
            process = self.processes.get(name)
            if process is not None and process.lease and process.runner == token:
                self._count(process)
                del self.processes[name]
                self._changed.notify_all()

    def meter(self) -> dict[tuple[str, str], float]:
        """Return the GPU-seconds of the local models' slots, since the last meter, that no hub counts as its tasks', by
        (forum, model): of the work outside the boards, the users' subagents and their sessions' requests; and of the
        Admins' wakes. A process that holds a slot of a server with n slots for t seconds takes t/n of its GPU's time.
        """
        with self._lock:
            for process in self.processes.values():
                if process.code is None:
                    self._count(process)
            found, self._unmetered = self._unmetered, {}
            return found

    def _count(self, process: Process) -> None:
        """Count the GPU time of `process` up to now, under the lock, when it holds a slot of a local model that no hub
        counts: its last part as it ends, or gives its lease back.
        """
        model = self.models.get(process.model)
        if not (process.forum.startswith(YOURS) or process.key == WAKE) or not isinstance(model, LocalModel):
            return
        now = time.time()
        since = max(process.started, process.metered)
        process.metered = now
        if now > since:
            key = (process.forum, model.name)
            self._unmetered[key] = self._unmetered.get(key, 0.0) + (now - since) / seats(model)

    def atlas_user(self, user: str) -> bool:
        """Return whether `user` added ATLAS Search: their runner has their token."""
        with self._lock:
            return self._atlas_user(user)

    def _atlas_user(self, user: str) -> bool:
        """Return whether `user` added ATLAS Search, under the lock."""
        return any(runner.user == user and has_atlas(runner) for runner in self.runners.values())

    def serves(self, user: str, service: str) -> bool:
        """Return whether a runner of `user` calls `service`, one of SERVICES, with their token now."""
        key = SERVICES[service][0]
        with self._lock:
            return any(runner.user == user and runner.ready.get(key, "") is None for runner in self.runners.values())

    def through_tool(
        self, user: str, service: str, name: str, arguments: dict[str, Any], timeout: float
    ) -> tuple[str, str]:
        """Return what tool `name` of `service`, one of SERVICES, answered with `arguments` on the runner of `user`,
        with their token: "done" and its text, or "fail" and why; with no `name`, the service's tools, as JSON. Of
        their runner alone, for an agent or a subagent of their work, wherever it runs: a token serves its user alone.
        """
        key, title = SERVICES[service]
        with self._lock:
            runner = self._newest(
                [found for found in self.runners.values() if found.user == user and found.ready.get(key, "") is None]
            )
        if runner is None:
            return (
                "fail",
                f"{user or 'Its user'} has no runner with {title} now: their own runner calls it, with their token.",
            )
        job = {"kind": "tool", "service": service, "name": name, "arguments": arguments}
        found = self._ask("", runner, job, timeout)
        status, _, output = found.result or ("timeout", None, "The runner gave no result in time.")
        return status, str(output)

    def through_indico(self, url: str, user: str, timeout: float) -> tuple[str, str, bytes]:
        """Return how the runner of `user` fetched `url`, a page or a file that Indico protects, with their Indico API
        token: "done", what came (its address, media type and charset, as JSON) and its bytes; or "fail" and why. Of
        their runner alone: nobody's token serves someone else.
        """
        with self._lock:
            runner = self._newest(
                [found for found in self.runners.values() if found.user == user and has_indico(found)]
            )
        if runner is None:
            why = f"{user or 'Its user'} has no runner with an Indico API token now: `f9-ai login` adds one."
            return "fail", f"Indico protects {url}, and {why}", b""
        found = self._ask("", runner, {"kind": "indico_fetch", "url": url}, timeout)
        status, _, output = found.result or ("timeout", None, "The runner gave no result in time.")
        return status, output, b"".join(found.parts)

    def through_cds(self, url: str, user: str, timeout: float) -> tuple[str, str, bytes]:
        """Return how the runner of `user` fetched `url`, a page or a file of CDS, signed in to CDS with the ticket of
        their CERN account: "done", what came (its address, media type and charset, as JSON) and its bytes; or
        "fail" and why. Of their runner alone: nobody's ticket serves someone else.
        """
        key = SERVICES["cds"][0]
        with self._lock:
            runner = self._newest(
                [found for found in self.runners.values() if found.user == user and found.ready.get(key, "") is None]
            )
        if runner is None:
            why = f"{user or 'Its user'} has no runner signed in to CDS now: `f9-ai login` adds their CERN login."
            return "fail", f"CDS restricts {url}, and {why}", b""
        found = self._ask("", runner, {"kind": "cds_fetch", "url": url}, timeout)
        status, _, output = found.result or ("timeout", None, "The runner gave no result in time.")
        return status, output, b"".join(found.parts)

    def sharers(self, model: str, forum: str) -> int:
        """Return how many subforums share `model` now: those that run a process on it, or waited for it lately, and
        `forum` besides.
        """
        with self._lock:
            now = time.time()
            found = {forum}
            for process in self.processes.values():
                if process.model == model and process.code is None and not process.own:
                    found.add(process.forum)
            for (other, wanted), (when, _) in self.demand.items():
                if wanted == model and now - when < DEMAND_SECONDS:
                    found.add(other)
            return len(found)

    def _held(self, who: str, model: str) -> int:
        """Return how many processes user or subforum `who` runs on `model`, or on every model for ALL, under the
        lock; none on an owner's own account, such as the Admin's wake.
        """
        count = 0
        for process in self.processes.values():
            if process.code is not None or process.own or model not in (process.model, ALL):
                continue
            if who in (who_of("forum", process.forum), who_of("user", process.owner)):
                count += 1
        return count

    def _wants(self, who: str, model: str, now: float) -> bool:
        """Return whether user or subforum `who` waited for `model` lately, or holds some of it, under the lock."""
        for (forum, wanted), (when, owner) in self.demand.items():
            if (
                wanted == model
                and now - when < DEMAND_SECONDS
                and who in (who_of("forum", forum), who_of("user", owner))
            ):
                return True
        return self._held(who, model) > 0

    def start(
        self, forum: str, owner: str, key: str, module: str, args: list[str], env: dict[str, str], log: Path,
        model: str, owner_only: bool, own: bool = False, sandbox: str = "", confine: bool = False,
    ) -> str:  # fmt: skip
        """Hand process `key` of subforum `forum` to a runner, and return the runner's user: on a Claude model, to the
        login of a pledge that F9 AI used the least of its week, then to the one that runs the fewest Claude agents now,
        so that every pledge drains at the same rate; else to the owner's first, then the one with the most room. A
        process `own` runs on the owner's runner and account, such as the Admin's wake: it needs the model ready there,
        and no pledge. On another user's runner it is sandboxed, and writes the subforum's folder alone, or the folder
        `sandbox` when given, such as the copy of a subagent; on the owner's too when `confine`.
        """
        name = f"{forum}/{key}"
        with self._changed:
            known = self.processes.get(name)
            if known is not None and known.code is None:
                raise RuntimeError(f"Process {name} runs already.")
            found = self.models.get(model)
            candidates = []
            spent = []  # why the Claude logins that would take it take nothing now
            for runner in self.runners.values():
                if ((owner_only or own) and runner.user != owner) or runner.draining:
                    continue
                # Its own, such as the Admin's wake: on its owner's login while any of the week is left.
                barred = self._barred(runner, model, own)
                if barred is not None and (own or self._gives(runner, model)):
                    spent.append(f"the Claude login of {runner.user}: {barred}")
                if own:
                    room = 1 if self._ready(runner, model) and barred is None else 0
                else:
                    room = self._takes(runner, model) if found is not None else (1 if runner.user == owner else 0)
                if room > 0:
                    # Of a Claude model: what its readings, which lag, do not show yet, the agents that run now do.
                    shared = self._claude(model) and not own
                    used = self._used(runner) if shared else 0.0
                    busy = self._pledged_agents(runner) if shared else 0
                    candidates.append((used, busy, runner.user != owner, -room, runner.started, runner))
            if not candidates:
                why = f": {'; '.join(spent)}" if spent else ""
                raise RuntimeError(f"No runner can take a process on {model or 'its model'} for {forum} now{why}.")
            runner = min(candidates, key=lambda item: item[:5])[5]
            if self._claude(model):
                env = {**env, EXTRA_VARIABLE: "0"}  # nothing on top of the subscription: its session stops at a limit
            self.processes[name] = Process(forum, key, model, runner.token, runner.user, own=own, owner=owner)
            runner.jobs.append({
                "kind": "start", "key": name, "forum": forum, "owner": owner, "module": module, "args": args,
                "env": env, "log": str(log), "model": model, "sandbox": sandbox, "confine": confine,
            })  # fmt: skip
            self._changed.notify_all()
            return runner.user

    def code(self, forum: str, key: str) -> int | None:
        """Return the exit code of process `key` of `forum`, None while it runs; KeyError if the pool has none."""
        with self._lock:
            return self.processes[f"{forum}/{key}"].code

    def keys(self, forum: str) -> list[str]:
        """Return the keys of the processes of `forum` that the pool keeps."""
        with self._lock:
            return [process.key for process in self.processes.values() if process.forum == forum]

    def signal(self, forum: str, key: str, kind: str) -> None:
        """Tell the runner of process `key` of `forum` to kill or terminate it."""
        with self._changed:
            process = self.processes.get(f"{forum}/{key}")
            runner = self.runners.get(process.runner) if process is not None else None
            if runner is not None and process is not None and process.code is None:
                runner.jobs.append({"kind": kind, "key": f"{forum}/{key}"})
                self._changed.notify_all()

    def wait(self, forum: str, key: str, timeout: float) -> int | None:
        """Wait at most `timeout` seconds for process `key` of `forum` to end, and return its exit code."""
        deadline = time.monotonic() + timeout
        with self._changed:
            while True:
                process = self.processes.get(f"{forum}/{key}")
                if process is None or process.code is not None:
                    return None if process is None else process.code
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self._changed.wait(left)

    def forget(self, forum: str, key: str) -> None:
        """Forget process `key` of `forum`."""
        with self._lock:
            process = self.processes.pop(f"{forum}/{key}", None)
            if process is not None and process.code is None:
                self._count(process)

    def where(self, forum: str, key: str) -> str:
        """Return the user whose runner runs process `key` of `forum`, or ""."""
        with self._lock:
            process = self.processes.get(f"{forum}/{key}")
            return process.user if process is not None else ""

    def owner_runs(self, owner: str) -> bool:
        """Return whether a runner of `owner` is connected."""
        with self._lock:
            return any(runner.user == owner for runner in self.runners.values())

    def run(self, forum: str, owner: str, command: str, cwd: Path, timeout: float) -> tuple[str, int | None, str]:
        """Run shell `command` in `cwd` on the runner of `owner`, and return how it ended."""
        job = {"kind": "run", "command": command, "cwd": str(cwd), "timeout": timeout}
        return self.ask(forum, owner, job, timeout, f"No runner of {owner} runs: the check waits for it.")

    def embed(self, texts: list[str], query: bool = False, timeout: float = EMBED_SECONDS) -> list[bytes] | None:
        """Return the vectors of `texts` from F9 AI's embedding model, of searches if `query`, as a runner that
        reaches the GPU pcs makes them (see `on_gpus`). None without one, or when they all fail.
        """
        if not texts:
            return None
        output = self.on_gpus({"kind": "embed", "texts": texts, "query": query}, timeout)
        if output is None:
            return None
        vectors = [base64.b64decode(vector) for vector in json.loads(output)]
        return vectors if len(vectors) == len(texts) else None

    def rerank(self, query: str, texts: list[str], timeout: float = RERANK_SECONDS) -> list[float] | None:
        """Return how well each of `texts` answers search `query`, the higher the better, by F9 AI's reranking model,
        as a runner that reaches the GPU pcs scores them (see `on_gpus`). None without one, or when they all fail.
        """
        if not texts:
            return None
        output = self.on_gpus({"kind": "rerank", "query": query, "texts": texts}, timeout, RERANK, slack=False)
        if output is None:
            return None
        scores = [float(score) for score in json.loads(output)]
        return scores if len(scores) == len(texts) else None

    def on_gpus(self, job: dict[str, Any], timeout: float, needs: str | None = None, slack: bool = True) -> str | None:
        """Return the output of `job` on the GPU pcs, which are everyone's, from a runner that reaches them, and is
        ready for what it `needs`, of a version that does the job: the newest first, whose config knows the servers
        there are now, and another when one fails, GPU_TRIES in all, within about `timeout` seconds, and as long as a
        job may take to reach a runner at its poll and come back if `slack`; one that failed in the last
        GPU_FAILED_SECONDS last. None without one, or when they fail.
        """
        with self._lock:
            runners = [
                found
                for found in self.runners.values()
                if not found.ready.get(LOCAL)
                and not found.restart
                and (needs is None or (needs in found.ready and found.ready[needs] is None))
            ]
            failed = dict(self._gpu_failed)
        now = time.time()
        runners.sort(key=lambda runner: (failed.get(runner.user, 0.0) > now - GPU_FAILED_SECONDS, -runner.started))
        deadline = time.monotonic() + timeout
        for runner in runners[:GPU_TRIES]:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            status, _, output = self.ask("", runner.user, job, left, "No runner reaches the GPU pcs.", slack)
            with self._lock:
                if status == "done":
                    self._gpu_failed.pop(runner.user, None)
                    return output
                self._gpu_failed[runner.user] = time.time()
            logger.warning(f"The runner of {runner.user} did no {job['kind']} on the GPU pcs: {output[:300]}")
        return None

    def git(self, user: str, job: dict[str, Any], timeout: float) -> tuple[str, int | None, str]:
        """Return how the runner of `user` did job `job` of the code base, with git and their ssh key: clone or update
        a repository, or remove its folder; waiting about `timeout` seconds. Fail, and why, without a runner of theirs,
        or of one of a version from before the code base.
        """
        with self._lock:
            runner = next((found for found in self.runners.values() if found.user == user), None)
        if runner is None:
            return (
                "fail",
                None,
                f"No runner of {user} runs: start it with `f9-ai runner start`, and it clones with your ssh key.",
            )
        if CODE not in runner.ready:
            return (
                "fail",
                None,
                (
                    f"The runner of {user} is of a version from before the code base: restart it, with `f9-ai runner "
                    "stop` and `f9-ai runner start`."
                ),
            )
        if runner.ready[CODE] is not None:
            return "fail", None, f"The runner of {user} cannot: {runner.ready[CODE]}."
        return self._ask("", runner, job, timeout).result or ("timeout", None, "The runner gave no result in time.")

    def convert(self, path: Path, timeout: float) -> tuple[str, str]:
        """Return how a runner that reaches the GPU pcs read PDF or image `path` with Docling, whoever's it is: "done" and its
        Markdown, which comes in parts; "wait" and why, when no runner with Docling reaches the pcs or no pc serves the
        model now; or "fail" and why, when it could not read it or gave no answer within `timeout` seconds. A runner of
        a version from before, which would not answer, is not asked.
        """
        with self._lock:
            runner = self._newest(
                [
                    found
                    for found in self.runners.values()
                    if not found.ready.get(LOCAL) and DOCLING in found.ready and found.ready[DOCLING] is None
                ]
            )
        if runner is None:
            return "wait", "No runner with Docling reaches the GPU pcs."
        found = self._ask("", runner, {"kind": "convert", "path": str(path)}, timeout)
        status, _, output = found.result or ("timeout", None, "The runner gave no result in time.")
        if status == "done" and found.parts:  # a runner from before sends the Markdown in its result
            output = b"".join(found.parts).decode()
        return (status if status in ("done", "wait") else "fail"), output

    def through_cern(self, url: str, timeout: float) -> tuple[str, str, bytes]:
        """Return how a runner fetched `url`, a file of CDS, through its tunnel to CERN, as CDS lets CERN's network in
        without its bot check: "done", what came (its address, media type and charset, as JSON) and its bytes; or
        "fail" and why. Of a runner whose user pledges their CERN models, and so gives F9 AI their way to CERN, and
        whose tunnel runs now: the newest such.
        """
        with self._lock:
            runner = self._newest(
                [
                    found
                    for found in self.runners.values()
                    if found.cern and TUNNEL in found.ready and found.ready[TUNNEL] is None
                ]
            )
        if runner is None:
            return "fail", "No runner of a pledge of CERN models has its tunnel to CERN running now.", b""
        found = self._ask("", runner, {"kind": "cern_fetch", "url": url}, timeout)
        status, _, output = found.result or ("timeout", None, "The runner gave no result in time.")
        return status, output, b"".join(found.parts)

    def part(self, token: str, job_id: str, data: bytes) -> None:
        """Take in a part of the file that runner `token` sends for job `job_id`, before its result."""
        with self._lock:
            job = self.jobs.get(job_id)
            if job is None or job.runner != token:
                raise BoardError("No such job of this runner.")
            if sum(len(part) for part in job.parts) + len(data) > FILE_BYTES:
                raise BoardError(f"The file is larger than {FILE_BYTES // 1_000_000} MB.")
            job.parts.append(data)

    def result(self, token: str, job_id: str, result: list[Any]) -> None:
        """Take in the result of job `job_id` that runner `token` sends at once, as its embeddings, before its poll."""
        with self._changed:
            job = self.jobs.get(job_id)
            if job is None or job.runner != token:
                return
            del self.jobs[job_id]
            job.result = (str(result[0]), None if result[1] is None else int(result[1]), str(result[2]))
            job.done.set()

    @staticmethod
    def _newest(runners: list[Runner]) -> Runner | None:
        """Return the runner of `runners` that signed in last, None without one: its code is the newest, and its
        config knows the servers there are now. Never one that restarts once idle: it takes no new work.
        """
        return max(
            (runner for runner in runners if not runner.restart), key=lambda runner: runner.started, default=None
        )

    def ask(
        self, forum: str, owner: str, job: dict[str, Any], timeout: float, missing: str, slack: bool = True
    ) -> tuple[str, int | None, str]:
        """Hand `job` of subforum `forum` to the runner of `owner`, and return how it went: a status, a code and an
        output, waiting about `timeout` seconds, and as long as a job may take to reach a runner at its poll and come
        back if `slack`; `missing` says why there is no result when no runner of theirs runs.
        """
        with self._lock:
            runner = next((runner for runner in self.runners.values() if runner.user == owner), None)
        if runner is None:
            return "timeout", None, missing
        found = self._ask(forum, runner, job, timeout, slack)
        return found.result or ("timeout", None, "The runner gave no result in time.")

    def _ask(self, forum: str, runner: Runner, job: dict[str, Any], timeout: float, slack: bool = True) -> Job:
        """Hand `job` of subforum `forum` to `runner`, and return it once it has its result, or after about `timeout`
        seconds without one, and as long as a job may take to reach a runner at its poll and come back if `slack`.
        """
        found = Job(secrets.token_hex(8), forum, runner.token)
        with self._changed:
            self.jobs[found.id] = found
            runner.jobs.append({**job, "id": found.id})
            self._changed.notify_all()
        if not found.done.wait(timeout + (2 * self.poll_seconds + 30 if slack else 0)):
            with self._lock:
                self.jobs.pop(found.id, None)
        return found

    def stop_runs(self, forum: str) -> None:
        """Tell the runners to kill the shell commands they run for `forum`."""
        with self._changed:
            for job in list(self.jobs.values()):
                runner = self.runners.get(job.runner)
                if job.forum == forum and runner is not None:
                    runner.jobs.append({"kind": "stop_runs"})
            self._changed.notify_all()

    def states(self, hosts: list[Host]) -> list[HostState]:
        """Return the latest probe of each of `hosts`, by the runners: its pc as the latest probe saw it, and each of
        its servers as the latest probe that knows it saw it, within PROBE_SECONDS, as a runner of an older config
        knows fewer; an error for a host no runner probed. Each server has the `speed` it worked at last.
        """
        with self._lock:
            probes = sorted(self.probes.values() or [self.probe], key=lambda probe: probe[0])  # the latest last
            speeds = dict(self.speeds.latest)
        found: dict[str, dict[str, Any]] = {}
        latest = probes[-1][0] if probes else 0.0
        for when, states, names in probes:
            if latest - when > PROBE_SECONDS:
                continue
            for name, seen in zip(names, states, strict=False):
                before = found.get(name)
                if before is None or seen.get("error") is None:  # a pc no runner reached keeps what one saw
                    servers = {**(before or {}).get("servers", {}), **seen.get("servers", {})}
                    found[name] = {**seen, "servers": servers}
        result = []
        for host in hosts:
            data = found.get(host.name)
            if data is None:
                result.append(HostState(error="no runner probed it yet"))
                continue
            state = state_from_json(data)
            for name, server in state.servers.items():
                server.speed = speeds.get((host.name, name))
            result.append(state)
        return result


def has_atlas(runner: Runner) -> bool:
    """Return whether `runner` has its user's token of ATLAS Search."""
    return ATLAS in runner.ready and runner.ready[ATLAS] is None


def has_indico(runner: Runner) -> bool:
    """Return whether `runner` has its user's Indico API token."""
    return INDICO in runner.ready and runner.ready[INDICO] is None


class PoolExecutor(Executor):
    """Run the work of subforum `forum`, of `owner`, on the runners of the pool: anywhere, or on the owner's runner
    alone for what needs the owner's account, such as the Admin's wake, or for every process when the subforum's
    `run_on` setting says owner.
    """

    shared = True

    def __init__(self, pool: Pool, forum: str, owner: str, board: Board) -> None:
        self.pool = pool
        self.forum = forum
        self.owner = owner
        self.board = board

    def owner_only(self, owner: bool = False) -> bool:
        """Return whether a process must run on the owner's runner."""
        return owner or self.board.get("run_on") == "owner"

    def start(
        self, key: str, module: str, args: list[str], env: dict[str, str], log: Path, model: str = "",
        owner: bool = False,
    ) -> None:  # fmt: skip
        confine = not owner and self.board.get("confined") == "1"  # all but the Admin's wake, on its owner's account
        self.pool.start(
            self.forum, self.owner, key, module, args, env, log, model, self.owner_only(owner), own=owner,
            confine=confine,
        )  # fmt: skip

    def poll(self, key: str) -> int | None:
        return self.pool.code(self.forum, key)

    def keys(self) -> list[str]:
        return self.pool.keys(self.forum)

    def kill(self, key: str) -> None:
        self.pool.signal(self.forum, key, "kill")

    def terminate(self, key: str) -> None:
        self.pool.signal(self.forum, key, "terminate")

    def wait(self, key: str, timeout: float) -> int | None:
        return self.pool.wait(self.forum, key, timeout)

    def forget(self, key: str) -> None:
        self.pool.forget(self.forum, key)

    def run(self, command: str, cwd: Path, timeout: float) -> tuple[str, int | None, str]:
        return self.pool.run(self.forum, self.owner, command, cwd, timeout)

    def stop_runs(self) -> None:
        self.pool.stop_runs(self.forum)

    def probe(self, hosts: list[Host]) -> list[HostState]:
        return self.pool.states(hosts)

    def admits(self, model: str, slots: int | None) -> bool | None:
        return self.pool.admits(self.forum, self.owner, model, slots, self.owner_only())

    def where(self, key: str) -> str:
        return self.pool.where(self.forum, key)

    def can_run(self) -> bool:
        return self.pool.owner_runs(self.owner)

    def supply(self) -> dict[str, dict[str, Any]] | None:
        return self.pool.supply()

    def taken_out(self) -> dict[str, list[str]]:
        return self.pool.out_now()

    def sharers(self, model: str) -> int:
        return self.pool.sharers(model, self.forum)

    def atlas(self) -> bool | None:
        return self.pool.atlas_user(self.owner)

    def embed(self, texts: list[str], query: bool = False) -> list[bytes] | None:
        return self.pool.embed(texts, query)
