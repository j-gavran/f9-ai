"""The hub of a swarm: the board of one subforum, every call checked against the caller's powers, the meters of
the GPUs and the spending, and the website.

Plain code, no model. In the F9 AI daemon, one hub runs each subforum, on its part of the one board, and the
runners of the users run its processes. On its own, a hub is a process that binds to 127.0.0.1 and knows its
callers by token: the Admin's is in a file only its owner can read, the viewer's is in the website's URL, and
agents get theirs when they start.
"""

import dataclasses
import getpass
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import FrameType
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from f9_ai.agents.claude import ClaudeModel
from f9_ai.agents.runs import RunStore
from f9_ai.agents.transcript import RUN_ID, run_events
from f9_ai.atlas.search import AtlasTools, McpError
from f9_ai.board_graph.planning import plan_nodes
from f9_ai.board_graph.reading import numbers_text
from f9_ai.compute.embed import embed, embedding_model
from f9_ai.compute.hosts import Host, HostState, HostUnavailable, LocalModel, host_report, model_power
from f9_ai.config import Config, check_effort, config_path, load_config, parse_crew
from f9_ai.gitlab import GitLabError, gitlab_tools
from f9_ai.log import logger, setup_logging
from f9_ai.swarm.admin import URGENT, AdminDesk, briefing
from f9_ai.swarm.board import (
    ADMIN_TYPES,
    MEMBER_TYPES,
    STAFF_TYPES,
    VOTED_TYPES,
    Board,
    BoardError,
    mentioned,
    planning_text,
    ref_of,
    task_number,
    task_ref,
    teamwork_text,
    topics_of,
)
from f9_ai.swarm.branches import (
    CONFLICT,
    accepted_tree,
    branch_of,
    integration_tree,
    merge,
    merged,
    remove_worktrees,
    start_integration,
    tidy,
)
from f9_ai.swarm.checks import Checker, before_of, check_text, command_of, current_base, facts, work_of
from f9_ai.swarm.closures import labels_of, register, status, table
from f9_ai.swarm.crew import PLANNING_KINDS, PROPOSING_KINDS, TASK_TOOLS, Crew, efforts_of
from f9_ai.swarm.executor import Executor
from f9_ai.swarm.freehand import FreehandDesk
from f9_ai.swarm.indico import IndicoError, indico_tools
from f9_ai.swarm.jobs import JOB_KINDS, Jobs, state_text
from f9_ai.swarm.library import Library
from f9_ai.swarm.lifecycle import OVER_GRACE, check_time, discard, files_of, time_left, time_text
from f9_ai.swarm.merges import Merges
from f9_ai.swarm.powers import Actor, Forbidden, PowersConfig
from f9_ai.swarm.reputation import Reputation
from f9_ai.swarm.roles import NAME, RESERVED, SKILL_TOOLS, CrewFile, seats, spec_of
from f9_ai.swarm.timeline import timeline
from f9_ai.swarm.tools import SPECS as EVERY_AGENTS
from f9_ai.web import page

TYPES_OF_RANK = {
    "admin": ADMIN_TYPES,
    "staff": STAFF_TYPES,
    "lead": STAFF_TYPES,
    "user": ("question", "finding", "guidance"),
}
READERS = ("admin", "viewer", "user")  # who reads the whole board: the Admin's inbox, every message
EVENT_OF_VERDICT = {"accepted": "accept", "rejected": "reject"}
PHASES = ("wide", "narrow")
FILES_MOST = 200  # entries of a folder that the Admin's files tool lists
TASK_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,39}")  # a name a planner gives a task, for the after of the next
WAKE_TIMEOUT = 120.0  # seconds a stopping hub waits for the Admin's wake to end
MERGE_WAIT = 20.0  # seconds a decision waits for the merges of the work it accepts before it answers
MERGE_DRAIN = 600.0  # seconds a stopping hub waits for the merges still to do
WORDS_SCORE = 0.25  # what matching the words of a search adds to a post's closeness in meaning, from 0 to 1
DUPLICATES = 6  # the tasks closest to a planner's new one that the hub compares it with
EXCERPT = 400  # characters of a message to the Admin in the item of its inbox
LIST_DETAIL = 10000  # characters of a task's detail in the list of tasks, which the website loads at every update
NAMED = re.compile(r"(?<![\w/])(?<!task )#(\d+)", re.IGNORECASE)  # a post named by its number, not a task
TASK_TO = re.compile(r"(?:t|task\s*)(\d+)", re.IGNORECASE)  # a message to a task, by its number
WORK_SO_FAR = re.compile(r"^Work so far: commit ([0-9a-f]+) on branch", re.MULTILINE)  # in a post
NAMED_MOST = 8  # posts named in a post whose titles come with it


OPEN_STATUSES = ("starting", "running", "paused")  # a swarm in one of these has its crew
OVER = ("done", "failed", "cancelled")  # the statuses of a task that is over
DONE_GRACE = 180.0  # seconds without a change of the work before the Admin hears that none is left, without a check
CREW_MODES = ("explicit", "quota")  # a crew picked agent by agent, or a quota the Admin hires within
MAX_PICKED = 20  # agents of one line of a crew picked agent by agent
# The events of a crew's history: its hires, its retirements, the changes of its crew and of its agents, and what
# F9 AI's masters did to the subforum; the latest so many.
CREW_EVENTS = ("hire", "retire", "crew", "promote", "master")
CREW_HISTORY = 200


def crew_options(config: Config, supply: dict[str, dict[str, Any]] | None) -> dict[str, Any]:
    """Return what a crew may be picked from, for the website: the roles and specialists, the models agents run on
    with their efforts and prices, what the swarm has of each, and the crew it suggests.
    """
    models = []
    for model in config.models.values():
        if isinstance(model, LocalModel) and model.kind != "chat":
            continue
        price = [model.input_usd, model.output_usd] if isinstance(model, ClaudeModel) else None
        models.append({"name": model.name, "backend": model.backend, "family": model.family,
                       "efforts": efforts_of(model), "effort": model.effort, "price": price})  # fmt: skip
    roles = []
    for name, role in config.roles.items():
        roles.append({"name": name, "kinds": role.kinds, "description": role.description})
    specialists = []
    for name, found in config.specialists.items():
        specialists.append({"name": name, "description": found.description, "models": found.models})
    return {
        "roles": roles, "specialists": specialists, "models": models, "supply": supply,
        "suggested": suggested_crew(config.models, supply), "max_picked": MAX_PICKED,
    }  # fmt: skip


def check_crew(data: dict[str, Any], config: Config) -> tuple[dict[str, Any], CrewFile]:
    """Return the crew settings `data`, checked, and the crew they make: agents picked one by one (explicit), or a
    quota of models the Admin hires within; and the Admin's models, of Claude, of CERN or local, which every crew has.
    """
    mode = str(data.get("mode") or "")
    if mode not in CREW_MODES:
        raise BoardError(f"A crew is picked agent by agent (explicit) or given as a quota, not {mode or 'nothing'}.")
    agents = []
    for index, entry in enumerate(data.get("agents") or [] if mode == "explicit" else []):
        if not isinstance(entry, dict):
            raise BoardError(f"agents[{index}] must say a role, a model and how many.")
        role, model = str(entry.get("role") or ""), str(entry.get("model") or "")
        if role not in config.roles and role not in config.specialists:
            raise BoardError(f"agents[{index}]: {role or 'no role'} is no role or specialist of the swarm.")
        found = config.models.get(model)
        if found is None or (isinstance(found, LocalModel) and found.kind != "chat"):
            raise BoardError(f"agents[{index}]: {model or 'no model'} is no model agents run on.")
        specialist = config.specialists.get(role)
        if specialist is not None and model not in specialist.models:
            raise BoardError(f"agents[{index}]: a {role} works on {', '.join(specialist.models)}, not on {model}.")
        count = _int(entry.get("count", 1), f"agents[{index}].count")
        if not 1 <= count <= MAX_PICKED:
            raise BoardError(f"agents[{index}]: between 1 and {MAX_PICKED} agents, not {count}.")
        effort = str(entry.get("effort") or "") or None
        try:
            check_effort(effort, [model], config.models, f"agents[{index}]")
        except ValueError as e:
            raise BoardError(str(e)) from e
        agents.append({"role": role, "model": model, "effort": effort, "count": count})
    if mode == "explicit" and not agents:
        raise BoardError("Pick at least one agent, or give a quota for the Admin to hire within.")
    admin = data.get("admin") or None
    if not isinstance(admin, dict) or not admin.get("models"):
        raise BoardError(
            "Pick the Admin's model: every crew has an Admin, on any model, which wakes when its inbox needs it."
        )
    settings = {"mode": mode, "admin": admin, "agents": agents,
                "models": data.get("models") or [] if mode == "quota" else []}  # fmt: skip
    try:
        crew = crew_of(settings, config.models)
    except ValueError as e:
        raise BoardError(str(e)) from e
    if mode == "quota" and not crew.models:
        raise BoardError("A quota needs at least one model the Admin may hire agents on.")
    return settings, crew


def check_freehand(settings: dict[str, Any], crew: CrewFile, config: Config) -> None:
    """Refuse the crew `settings` of a freehand subforum, `crew` as it reads, unless it is a quota with an Admin on a
    Claude model: its Admin is one Claude Code session, which starts agents on the models of the quota.
    """
    if settings["mode"] != "quota":
        raise BoardError("The crew of a freehand subforum is a quota: the models its Admin starts agents on.")
    last = crew.admin.models[-1] if crew.admin is not None else ""
    if not isinstance(config.models.get(last), ClaudeModel):
        raise BoardError(f"A freehand Admin is a Claude Code session: give it a Claude model, not {last or 'none'}.")


def stopped(name: str, supply: dict[str, dict[str, Any]] | None) -> str | None:
    """Return why no agent runs on model `name` until F9 AI's masters or users change something, as the pool's
    `supply` says, None when agents may: the masters' budget gives it none, nobody pledges it, or no pc serves it.
    Without `supply`, on a swarm of your own, your accounts give every model.
    """
    found = (supply or {}).get(name)
    if found is None or (found.get("agents") and found.get("users")):
        return None
    return str(found.get("why") or ("nobody pledges it" if not found.get("users") else "no pc serves it"))


def check_running(settings: dict[str, Any], supply: dict[str, dict[str, Any]] | None) -> None:
    """Refuse the crew `settings` when it picks agents on a model no agent runs on, as the pool's `supply` says, since
    they would wait for good. A quota may name one: its Admin hires only on the models that run, as they change.
    """
    for name in [str(agent["model"]) for agent in settings["agents"]]:
        why = stopped(name, supply)
        if why is not None:
            raise BoardError(f"No agent runs on {name}: {why}. Pick models the pool runs now, as the crew page shows.")


def crew_text(settings: dict[str, Any]) -> str:
    """Return the crew of `settings` in a line."""
    if settings["mode"] == "explicit":
        return "the agents " + ", ".join(f"{a['count']} {a['role']} on {a['model']}" for a in settings["agents"])
    entries = []
    for entry in settings["models"]:
        if isinstance(entry, str):
            entries.append({"local": "the local models", "all": "every model of F9 AI"}.get(entry, entry))
        else:
            cap = f" x{entry['agents']}" if entry.get("agents") else ""
            entries.append(f"{entry['model']}{cap}")
    return "a quota for the Admin to hire within: " + ", ".join(entries)


def suggested_crew(models: dict[str, Any], supply: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Return the crew the website offers a subforum that has none yet: a quota of the local models and two agents
    on the cheapest Claude model that agents run on, as the pool's `supply` says, for an Admin on the two dearest
    ones, which takes the high-stakes wakes on the dearer.
    """
    claude = sorted((model for model in models.values() if isinstance(model, ClaudeModel)), key=lambda m: m.input_usd)
    quota: list[Any] = ["local"]
    runs = [model for model in claude if stopped(model.name, supply) is None]
    if runs:
        quota.append({"model": runs[0].name, "agents": 2})
    admin = {"models": [model.name for model in claude[-2:]], "effort": None} if claude else None
    return {"mode": "quota", "admin": admin, "agents": [], "models": quota}


def crew_of(settings: dict[str, Any], models: dict[str, Any]) -> CrewFile:
    """Return the crew of a subforum's settings: its Admin's models, and the models the Admin may hire on, those of
    its quota, or for a crew picked agent by agent, the models of its agents, for as many as it picked.
    """
    data: dict[str, Any] = {"admin": settings.get("admin") or None, "models": settings.get("models") or []}
    if settings.get("mode") == "explicit":
        counts: dict[str, int] = {}
        for agent in settings.get("agents") or []:
            counts[str(agent["model"])] = counts.get(str(agent["model"]), 0) + int(agent.get("count", 1))
        data["models"] = [{"model": model, "agents": count} for model, count in counts.items()]
    return parse_crew(data, models)


def kept_crew(settings: dict[str, Any], models: dict[str, Any]) -> dict[str, Any]:
    """Return a subforum's crew settings, as stored, without the models that left the config since: no pc serves
    them any more. An Admin left with none has none.
    """
    admin = settings.get("admin") or None
    if isinstance(admin, dict):
        kept = [name for name in admin.get("models") or [] if name in models]
        efforts = {name: effort for name, effort in (admin.get("efforts") or {}).items() if name in models}
        admin = {**admin, "models": kept, **({"efforts": efforts} if "efforts" in admin else {})} if kept else None
    offers = [
        entry
        for entry in settings.get("models") or []
        if entry in ("local", "all") or (entry if isinstance(entry, str) else entry.get("model")) in models
    ]
    agents = [agent for agent in settings.get("agents") or [] if str(agent.get("model")) in models]
    return {**settings, "admin": admin, "models": offers, "agents": agents}


def _groups(agents: list[dict[str, Any]]) -> dict[tuple[str, str, str | None], list[dict[str, Any]]]:
    """Return `agents` by their role, model and effort."""
    found: dict[tuple[str, str, str | None], list[dict[str, Any]]] = {}
    for agent in agents:
        found.setdefault((str(agent["role"]), str(agent["model"]), agent["effort"] or None), []).append(agent)
    return found


def who(decider: str, start: bool = True) -> str:
    """Return how a text names `decider`: the Admin, or the deputy by name."""
    if decider == "admin":
        return "The Admin" if start else "the Admin"
    return decider


class NotFound(Exception):
    """No such page, post, task or agent."""


def _int(value: Any, name: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as e:
        raise BoardError(f"{name} must be a number, got {value!r}.") from e


def _ids(values: Any, name: str) -> list[int]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise BoardError(f"{name} must be a list of post ids.")
    return [_int(value, name) for value in values]


def name_key(actor: Actor, data: dict[str, Any], name: str) -> str:
    """Return the board's key of task name `name` that `actor` gives in the task `data` is created in, its parent,
    or without one, of its own: each planning task names its tasks afresh.
    """
    scope = data.get("parent") if data.get("parent") is not None else actor.name
    return f"task_name:{scope}:{name}"


def with_names(board: Board, posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return `posts` with the titles of the posts each names by number in its title or body, as `named`: a reader
    knows what #12 is without opening it.
    """
    found = []
    for post in posts:
        scope = board if post.get("forum", board.forum) == board.forum else board.scope(post["forum"])
        named: dict[str, str] = {}
        for match in NAMED.finditer(f"{post['title']} {post['body']}"):
            number = int(match.group(1))
            if number == post["id"] or str(number) in named or len(named) >= NAMED_MOST:
                continue
            other = scope.get_post(number)
            if other is not None and other["state"] == "visible":
                named[str(number)] = other["title"]
        found.append({**post, "named": named})
    return found


def _refs(values: Any) -> list[int | str]:
    """Return the posts a post cites: 12 of its subforum, "f/<subforum>/12" of another."""
    if values is None:
        return []
    if not isinstance(values, list):
        raise BoardError("refs must be a list of posts: 12 of your subforum, f/<subforum>/12 of another.")
    found: list[int | str] = []
    for value in values:
        forum, number = ref_of(value)
        found.append(number if forum is None else f"f/{forum}/{number}")
    return found


class Hub:
    """One swarm: its board, its powers, its lease and its meters."""

    def __init__(
        self,
        config: Config,
        directory: Path,
        config_file: Path,
        executor: Executor | None = None,
        board: Board | None = None,
        library: Library | None = None,
    ) -> None:
        self.config = config
        self._atlas: AtlasTools | None = None  # a session with ATLAS Search, on a swarm of your own, with your token
        self.settings = config.swarm
        self.directory = directory
        settings = self.settings
        if board is None:
            board = Board(directory / "swarm.db", settings.title_chars, settings.body_chars, settings.admin_body_chars)
        self.board = board
        self.powers: PowersConfig = config.powers
        self.swarm = directory.name
        self.hosts: list[Host] = []
        for host in config.make_hosts():
            if host.name not in self.settings.skip_hosts:
                self.hosts.append(host)
        self._hosts_report: list[dict[str, Any]] = []
        self._stopping = threading.Event()
        self._merging = threading.Lock()  # one merge into the integration branch at a time
        self._deciding = threading.Lock()  # one decision at a time: one made again sees the first
        self._base: str | None = None  # the commit of the integration branch after the hub's latest merge
        self._base_seen = False
        self._last_meter = time.time()
        self.reputation = Reputation(config, self.board)
        self.crew = Crew(config, self.board, directory, config_file, self.reputation, executor, library)
        self.config_file = config_file
        self._config_mtime = self._mtime()
        desk = FreehandDesk if self.board.get("freehand") == "1" else AdminDesk
        self.desk = desk(config, self.board, directory, self.crew)
        self.checker = Checker(config, self.board, directory, self.crew)
        self.jobs = Jobs(config, self.board, directory, self.crew)
        self.merges = Merges(self.board, self.merge_accepted)
        stored = self.board.get("crew")
        if stored or self.crew.executor.shared:
            # On the swarm, a subforum's crew is the one its owner picked on its website, and none until they do. A
            # swarm of your own starts with the crew file of its config, if it names one.
            try:
                self.crew.set_crew(crew_of(kept_crew(json.loads(stored or "{}"), config.models), config.models))
            except (ValueError, KeyError, TypeError) as e:
                logger.warning(f"The crew of {self.swarm} does not load, it has none: {e}")
                self.crew.set_crew(CrewFile(None, []))

    # Callers.

    def actor(self, token: str) -> Actor:
        """Return the caller whose token is `token`."""
        found = self.board.actor_by_token(token) if token else None
        if found is None:
            raise Forbidden("Unknown or expired token.")
        return Actor(found["name"], found["rank"])

    # The state of the swarm, for the website and `f9-ai status`.

    def own_service(self, service: str) -> Any:
        """Return the tools of `service`, atlas, indico or gitlab, with the token of the user this hub runs as, on a
        swarm of your own: None when they added none, and on the daemon's hubs, whose agents' calls the daemon passes
        to the runner of the subforum's owner itself.
        """
        if service not in ("atlas", "indico", "gitlab"):
            raise NotFound(f"No service {service}: atlas, indico or gitlab.")
        if self.crew.executor.atlas() is not None:  # the daemon's hub: the daemon answers, never here
            return None
        if service == "indico":
            return indico_tools(self.config.indico, self.config.cern.private())
        if service == "gitlab":
            return gitlab_tools(self.config.gitlab, self.config.cern.private())
        token = self.config.atlas.token(self.config.cern.private())
        if token is None:  # none, or removed since: no session of it stays
            self._atlas = None
            return None
        if self._atlas is None:
            try:
                self._atlas = AtlasTools.connect(self.config.atlas, token)
            except McpError as e:  # its agents go on without it
                logger.warning(f"ATLAS Search does not answer: {e}")
                return None
        return self._atlas

    def state(self) -> dict[str, Any]:
        """Return the goal, status, budgets, spend and counts of the swarm."""
        board = self.board
        goal = board.get("goal_post")
        spend = board.spend()
        tasks = board.task_counts()
        return {
            "swarm": self.swarm,
            "owner": board.get("owner"),
            "status": board.get("status"),
            "paused_by": board.get("paused_by"),  # a master who paused it, and why
            "created": float(board.get("created", "0")),
            "started": float(board.get("started") or board.get("created", "0")),  # its time limit counts from it
            "workdir": board.get("workdir"),
            "goal": board.get_post(int(goal)) if goal else None,
            "budget_usd": float(board.get("budget_usd", "0")),
            "budget_gpu_hours": float(board.get("budget_gpu_hours", "0")),
            "time_limit_minutes": float(board.get("time_limit_minutes") or 0),
            "wrap_up_percent": float(board.get("wrap_up_percent") or 0) or self.settings.wrap_up_percent,
            "spend": spend,
            "tasks": tasks,
            "agents": len(self.crew.agents()),
            "inbox": len(board.inbox("admin")),
            "messages_waiting": len(board.waiting_messages()),
            "phase": board.get("phase") or "wide",
            "finding_checks": board.get("finding_checks") != "off",  # another agent checks each new finding
            "external": board.get("external") == "1",  # anyone of the swarm may message its Admin, from outside
            "seat": self.desk.mode() == "manual",  # its owner's Claude Code plays the Admin: the hub wakes none
            "freehand": self.crew.freehand,  # its Admin is one session, and it has no areas, graph or leaderboard
            "hold": self.hold(),  # the tasks the Admin holds new work for, and why
            # The tasks that hold work up while agents that could take it have nothing to do, and the agent-minutes
            # the waits cost the subforum so far.
            "held": [{"task": gate, **entry} for gate, entry in sorted(self.crew.held().items())],
            "held_minutes": round(self.crew.held_minutes(), 2),
            "round": int(board.get("round") or 0),  # the board's last round of votes
            "crew_set": bool(board.get("crew") or self.config.crew.models or self.config.crew.admin),
            "subforums": self.crew.subforums(),
            "topics": board.topics(limit=15),
            "version": board.version,
            "refresh": self.settings.refresh,
            "voted_types": list(VOTED_TYPES),
            "integration": board.get("integration") or "",
            "check": command_of(board, self.config),
            "atlas": self.crew.owner_atlas(),  # whether its agents may read ATLAS Search, through the owner's runner
        }

    # Writes, each checked against the caller's powers.

    def post(self, actor: Actor, data: dict[str, Any]) -> int:
        """Add a post for `actor` and return its id."""
        self.powers.check(actor, "post")
        kind = str(data.get("type", ""))
        allowed = TYPES_OF_RANK.get(actor.rank, MEMBER_TYPES)
        if kind not in allowed:
            raise Forbidden(
                f"{actor.name} ({actor.rank}) may post {', '.join(allowed)}, not {kind or 'nothing'}. A reply is a "
                "post of one of these types with reply_to."
            )
        status = self.board.actor(actor.name)
        if status is not None and status["status"] in ("muted", "retired"):
            raise Forbidden(f"{actor.name} is {status['status']}.")
        if data.get("pin"):
            self.powers.check(actor, "pin")
        reply_to = data.get("reply_to")
        if reply_to is not None:
            forum, reply_to = ref_of(reply_to)
            if forum not in (None, self.board.forum):
                raise BoardError(
                    f"f/{forum}/{reply_to} is in another subforum: reply to the posts of your own, and cite this one "
                    "in refs."
                )
        title = str(data.get("title", ""))
        body = str(data.get("body", ""))
        refs = _refs(data.get("refs"))
        if actor.rank in ("member", "staff", "lead") and not data.get("checked") and not data.get("fallback"):
            self.crew.plain_title(actor.name, data.get("task"), title)
        post_id = self.board.post(
            actor.name,
            kind,
            title,
            body,
            reply_to=reply_to,
            refs=refs,
            disputes=_ids(data.get("disputes"), "disputes"),
            task=None if data.get("task") is None else _int(data["task"], "task"),
            subforum=str(data.get("subforum", "")),
            topics=data.get("topics"),
        )
        if data.get("pin"):
            self.board.update_post(post_id, pinned=1)
        self.crew.after_post(post_id)
        if actor.rank in ("member", "staff", "lead") and not data.get("checked") and not data.get("fallback"):
            self.crew.ask_check(self.board.get_post(post_id) or {"type": ""})
        for ref in sorted({ref for ref in refs if isinstance(ref, int)}):
            # Building on another agent's post is the best praise it gets, once per agent and post: of this subforum,
            # whose agents its reputation counts.
            cited = self.board.get_post(ref)
            if cited is None or cited["author"] == actor.name:
                continue
            if not self.board.has_event("cited", actor.name, cited["author"], ref):
                reason = f"{actor.name} built on #{ref} in #{post_id}."
                self.reputation.apply("cited", actor.name, cited["author"], reason, post=ref)
            asked = self.board.get_post(int(cited["thread"])) if cited["parent"] is not None else None
            if (
                asked is not None
                and asked["author"] == actor.name
                and not self.board.has_event("helped", actor.name, cited["author"], ref)
            ):
                reason = f"{actor.name} built on #{ref}, an answer in the thread of its #{asked['id']}, in #{post_id}."
                self.reputation.apply("helped", actor.name, cited["author"], reason, post=ref)
        # What needs the Admin waits in its inbox, the user's comments first of all.
        if actor.rank == "user":
            self.board.raise_item("admin", "user", f"{actor.name}, the user: {title}", stakes=3, post=post_id)
        elif kind == "blocker" and "admin" in mentioned(f"{title} {body}"):
            # What only the Admin gives, such as a decision or access, wakes it at once; the crew helps with the rest.
            self.board.raise_item("admin", "blocker", f"{actor.name}: {title}", stakes=3, post=post_id)
        elif kind == "conclusion" and actor.rank != "admin" and data.get("task") is None:
            # The conclusion of a task reaches the Admin with its review, see `Crew.report`.
            self.board.raise_item("admin", "conclusion", f"{actor.name}: {title}", stakes=2, post=post_id)
        elif "admin" in mentioned(f"{title} {body}") and actor.rank != "admin":
            self.board.raise_item("admin", "mention", f"{actor.name}: {title}", stakes=2, post=post_id)
        return post_id

    def set_goal(self, actor: Actor, text: str, title: str = "") -> int:
        """Pin `text` as the goal of the swarm, under `title` if given, and return the post: the Admin's at the start,
        or its owner's new goal, which the Admin reads at its next wake.
        """
        self.powers.check(actor, "goal")
        if not text.strip():
            raise BoardError("Describe the goal: what the subforum should achieve, and what done means.")
        title = " ".join(title.split())
        if len(title) > self.settings.title_chars:
            raise BoardError(f"The title has {len(title)} characters, the limit is {self.settings.title_chars}.")
        old = self.board.get("goal_post")
        post_id = self.board.post(actor.name, "goal", title or text[: self.settings.title_chars], body=text, whole=True)
        self.board.update_post(post_id, pinned=1)
        if old:
            self.board.update_post(int(old), pinned=0)
        self.board.set("goal_post", str(post_id))
        self.board.set("goal", f"{title}\n\n{text}" if title else text)
        if actor.rank == "user":
            self.board.raise_item(
                "admin", "goal",
                f"{actor.name}, the user, changed the goal in #{post_id}: your briefing's Goal is the new one. Plan "
                "the work it asks for that is not on the board yet, and cancel what it no longer needs.",
                stakes=2, post=post_id,
            )  # fmt: skip
        self.ask_for_crew()
        return post_id

    def ask_for_crew(self) -> None:
        """Ask the Admin, once, to hire the crew within what it may hire on, when the swarm has no agents yet. A
        subforum whose owner picked no crew yet, or picked its agents one by one, asks nothing; nor a freehand one,
        whose Admin starts an agent for each task it writes.
        """
        if not self.config.roles or self.board.get("crew_asked") or self.crew.agents() or not self.crew.offers():
            return
        if self.crew.freehand:
            return
        # A swarm starts without a crew: the Admin hires the agents its goal needs.
        self.board.set("crew_asked", "1")
        # A deputy accepts the routine conclusions as they come, not at the Admin's next wake.
        decides = [name for name, role in self.config.roles.items() if "decide" in role.kinds]
        deputy = f", a {decides[0]}, which accepts the routine conclusions for you," if decides else ""
        leads = [name for name, role in self.config.roles.items() if "lead" in role.kinds]
        areas = (
            f" Split the goal into areas wherever its work can go side by side: hire a {leads[0]} per area, and "
            "open a subforum for each: it leads the area and plans it at once, its team's conclusions are decided "
            "as they come, and its roll-up of the area, which you decide, closes it. Put every task in the subforum "
            "of its area, but the few that several areas wait for, which you add first and name."
            if leads
            else ""
        )
        subject = (
            "The swarm has no crew yet: hire the whole crew the goal needs now, in this wake, as your manual says "
            "under Your first wake. The agents that plan, check and decide, such as a planner, an "
            f"inspector{deputy} and a scribe, and workers on every model of the quota, up to all the room the "
            "briefing shows: your user gave you these models to get the work done. Hiring is free: an agent uses "
            f"its model only while it works on a task, and a task without an agent waits until you hire.{areas}"
        )
        self.board.raise_item("admin", "crew", subject, stakes=3)

    def crew_settings(self, actor: Actor) -> dict[str, Any]:
        """Return the crew of the swarm, for the website: what it may be picked from, how its owner picked it, the
        models the Admin may hire on now, and the agents it has.
        """
        admin = self.config.crew.admin
        offers = []
        for offer in self.crew.offers():
            offers.append({"model": offer.model, "effort": offer.effort, "agents": offer.agents})
        agents = []
        for agent in self.crew.agents():
            agents.append({key: agent[key] for key in ("name", "role", "model", "effort", "status", "task")})
        return {
            **crew_options(self.config, self.crew.executor.supply()),
            "settings": json.loads(self.board.get("crew") or "null"),
            "admin_mode": self.desk.mode(),
            "admin": {"models": admin.models, "effort": admin.effort, "efforts": admin.efforts} if admin else None,
            "offers": offers,
            "agents": agents,
            "owner": self.board.get("owner"),
            "editable": actor.rank == "user",
            "freehand": self.crew.freehand,
        }

    def set_crew(self, actor: Actor, data: dict[str, Any]) -> dict[str, Any]:
        """Set the crew of the swarm, as its owner: its agents one by one, which the hub hires and retires to match,
        or a quota of models the Admin hires within; and the Admin's models. Return it as `crew_settings`.
        """
        if actor.rank != "user":
            raise Forbidden("Only the owner of the subforum sets its crew, on its website.")
        settings, crew = check_crew(data, self.config)
        if self.crew.freehand:
            check_freehand(settings, crew, self.config)
        check_running(settings, self.crew.executor.supply())
        self.board.set("crew", json.dumps(settings))
        self.crew.set_crew(crew)
        self.staff()
        for item in self.board.inbox("admin"):
            if item["kind"] == "picked":
                self.board.resolve(item["id"], "The crew changed again.")
        explicit = settings["mode"] == "explicit"
        if (explicit or self.crew.agents()) and not self.crew.freehand:  # a freehand Admin's meter shows the models
            then = (
                "The hub hires those agents and keeps the crew so: get its work going, with the first tasks unless "
                "its planner plans them."
                if explicit
                else "Hire within it, and retire the agents it no longer allows."
            )
            subject = f"Your user set the crew: {crew_text(settings)}. {then}"
            self.board.raise_item("admin", "picked", subject, stakes=3 if explicit else 2)
        self.ask_for_crew()
        self.board.log("crew", actor.name, "swarm", f"The crew is set: {crew_text(settings)}.")
        return self.crew_settings(actor)

    def staff(self) -> None:
        """Hire and retire agents so that the crew is the one its owner picked agent by agent: so many of each role
        on each model, at each effort. A busy agent beyond them retires once its task is over, and the agent it makes
        room for is hired then.
        """
        settings = json.loads(self.board.get("crew") or "null")
        if not settings or settings.get("mode") != "explicit" or self.board.get("status") not in OPEN_STATUSES:
            return
        wanted: dict[tuple[str, str, str | None], int] = {}
        for entry in settings.get("agents") or []:
            if str(entry["model"]) not in self.config.models:
                continue  # it left the config: its agents retire, see `retire_gone`
            key = (str(entry["role"]), str(entry["model"]), entry.get("effort") or None)
            wanted[key] = wanted.get(key, 0) + int(entry.get("count", 1))
        for key, group in _groups(self.crew.agents()).items():
            extra = len(group) - wanted.get(key, 0)
            for agent in [agent for agent in group if agent["task"] is None][: max(0, extra)]:
                self.retire(Actor("admin", "admin"), str(agent["name"]), "Its owner changed the crew.")
        have = _groups(self.crew.agents())
        complete = True
        for (role, model, effort), count in wanted.items():
            missing = count - len(have.get((role, model, effort), []))
            for number in range(missing, 0, -1):  # as many as there is room for: the rest as busy agents end
                try:
                    self.crew.hire("admin", role, model, effort, number)
                except BoardError as e:
                    logger.debug(f"The crew of {self.swarm} waits to hire {number} {role} on {model}: {e}")
                    continue
                missing -= number
                break
            complete = complete and missing <= 0
        if complete:  # the crew is as its owner picked it: the item that said so is done, once a wake saw it
            handled = float(self.board.get("admin_handled") or 0)
            for item in self.board.inbox("admin"):
                if item["kind"] == "picked" and item["created"] <= handled:
                    self.board.resolve(item["id"], "The hub hired the crew its owner picked.")

    def message(self, actor: Actor, data: dict[str, Any]) -> int:
        """Send a direct message from `actor` and return its id. A message to an agent waits for its answer, which
        it sends before it reports, unless it answers one itself: one that names it with `reply_to`, or the next
        message back to an agent whose messages wait for the sender's answer. Staff may send an instruction instead,
        which needs no answer.
        """
        self.powers.check(actor, "message")
        recipient = str(data.get("to", ""))
        number = TASK_TO.fullmatch(recipient.strip())
        if number is not None and self.board.actor(recipient) is None:
            return self.message_task(actor, int(number.group(1)), data)
        if "@" in recipient:
            return self.message_across(actor, recipient, str(data.get("body", "")))
        found = None if recipient in ("all", "admin") else self.board.actor(recipient)
        if recipient not in ("all", "admin") and found is None:
            raise BoardError(f"There is no agent called {recipient or 'nobody'}.")
        if found is not None and found["status"] == "retired":  # it reads none: its sender hears so at once
            raise BoardError(f"{recipient} is retired and no longer exists: no message reaches it.")
        if recipient == actor.name:
            raise BoardError("A message goes to another agent.")
        kind = str(data.get("kind") or "message")
        if kind not in ("message", "instruction"):
            raise BoardError(f"A message is a message or an instruction, not {kind}.")
        if recipient == "all" or kind == "instruction":
            self.powers.check(actor, "nudge")  # a message to everyone is an instruction
        reply_to = None
        if data.get("reply_to"):
            reply_to = _int(data["reply_to"], "reply_to")
            answered = self.board.get_message(reply_to)
            if answered is None or answered["sender"] != recipient or answered["recipient"] != actor.name:
                raise BoardError(f"Message #{reply_to} is no message of {recipient} to you.")
        elif kind == "message":
            waiting = [found for found in self.board.waiting_messages(actor.name) if found["sender"] == recipient]
            if waiting:
                reply_to = int(waiting[-1]["id"])  # its answer to the latest of them
        sent = self.board.message(actor.name, recipient, str(data.get("body", "")), kind, reply_to)
        if recipient == "admin":
            # A message to the Admin is an item of its inbox, which its answer, or its next message back, resolves.
            answers = f", answering your #{reply_to}" if reply_to else ""
            text = " ".join(str(data.get("body", "")).split())
            subject = f"#{sent} from {actor.name}{answers}: {text}"[:EXCERPT]
            self.board.raise_item("admin", "message", subject, stakes=2, agent=actor.name)
        elif actor.rank == "admin":
            for item in self.board.inbox("admin"):
                if item["kind"] == "message" and item["agent"] == recipient:
                    self.board.resolve(item["id"], f"answered in message #{sent}")
        return sent

    def message_task(self, actor: Actor, number: int, data: dict[str, Any]) -> int:
        """Send a message from `actor` to task `number` and return its id: to the agent that works on it, or that did
        last. One to a task that no agent works on yet waits in the digest of whoever takes it, and needs no answer.
        """
        task = self.board.get_task(number)
        if task is None:
            raise BoardError(f"There is no task {task_ref(number)}.")
        if task["assignee"] and task["status"] != "open":
            if task["assignee"] == actor.name:
                raise BoardError(f"Task {task_ref(number)} is your own.")
            return self.message(actor, {**data, "to": task["assignee"]})
        return self.board.message(actor.name, task_ref(number), str(data.get("body", "")), "notice")

    def guest_name(self, user: str) -> str:
        """Return the name of user `user` on this board as a guest, who talks to its Admin from outside the website:
        their own, unless the hub, an agent or its owner has it.
        """
        found = self.board.actor(user)
        if user in RESERVED or (found is not None and found["rank"] != "guest"):
            return f"guest-{user}"
        return user

    def talk(self, actor: Actor, text: str) -> int:
        """Send the message of `actor`, from outside the website, to the Admin, and return its id: an urgent item of
        its inbox, which wakes it at once, and its answer goes back to `actor` as a message. A guest, a user of the
        swarm who does not own the subforum, joins its board to talk.
        """
        if not text.strip():
            raise BoardError("A message to the Admin needs a text.")
        if actor.rank == "guest" and self.board.actor(actor.name) is None:
            self.board.add_actor(actor.name, "guest")
        sent = self.board.message(actor.name, "admin", text)
        excerpt = " ".join(text.split())
        subject = f"#{sent} from {actor.name}, from outside the website: {excerpt}"[:EXCERPT]
        self.board.raise_item("admin", "message", subject, stakes=URGENT, agent=actor.name)
        return sent

    def coordinates(self, board: Board, name: str) -> bool:
        """Return whether actor `name` of `board`'s subforum coordinates it: its Admin, a planner, which may lead a
        subforum, or a deputy.
        """
        found = board.actor(name)
        if found is None:
            return False
        if found["rank"] in ("admin", "lead"):
            return True
        try:
            return bool({"decide", "lead"} & set(spec_of(self.config.roles, found).kinds))
        except ValueError:
            return False

    def message_across(self, actor: Actor, recipient: str, body: str) -> int:
        """Send a message from `actor` to `recipient`, name@forum of another subforum, and return its id here. The
        Admins, leads and deputies of the subforums talk to each other: the agents of the work read every subforum,
        and write in their own.
        """
        name, _, forum = recipient.partition("@")
        if not self.coordinates(self.board, actor.name):
            raise Forbidden(
                f"{actor.name} writes in its own subforum only: the Admins, leads and deputies of the subforums talk "
                "to each other."
            )
        if forum == self.board.forum or not forum:
            raise BoardError(f"{recipient} is no agent of another subforum: write name@subforum.")
        other = self.board.scope(forum)
        if not self.coordinates(other, name):
            raise BoardError(f"{recipient} is no Admin, lead or deputy of subforum {forum}.")
        sent = self.board.message(actor.name, recipient, body)
        if name == "admin":
            text = " ".join(body.split())
            subject = f"From {actor.name} of subforum {self.board.forum}: {text}"[:EXCERPT]
            other.raise_item("admin", "message", subject, stakes=2, agent=f"{actor.name}@{self.board.forum}")
        return sent

    def add_task(self, actor: Actor, data: dict[str, Any]) -> int:
        """Add a task for `actor` and return its id."""
        self.powers.check(actor, "create_task")
        assignee = data.get("to")
        if assignee:
            self.powers.check(actor, "assign")
            if self.board.actor(str(assignee)) is None:
                raise BoardError(f"There is no agent called {assignee}.")
        if actor.rank == "member":
            # A member splits the task it works on: a few subtasks of it, for others.
            found = self.board.actor(actor.name)
            working = found["task"] if found is not None else None
            if working is None or data.get("parent") != working:
                raise BoardError("Split only the task you work on, with it as the parent.")
            splits = 0
            for task in self.board.tasks():
                if task["parent"] == working and task["created_by"] == actor.name:
                    splits += 1
            if splits >= self.settings.max_splits:
                raise BoardError(
                    f"Your task has {splits} subtasks, as many as it may: do the rest yourself, or report."
                )
        fixed = None  # the conclusion it fixes, which its own replaces once accepted
        if data.get("fixes") not in (None, "", 0):
            fixed = self.board.get_post(_int(data["fixes"], "fixes"))
            if fixed is None or fixed["type"] != "conclusion":
                raise BoardError(f"#{data['fixes']} is no conclusion to fix.")
            if fixed["verdict"] in ("accepted", "rejected", "revised"):
                raise BoardError(f"#{fixed['id']} is {fixed['verdict']} already: there is nothing to fix.")
            if data.get("parent") is None and fixed["task"] is not None:
                data = {**data, "parent": fixed["task"]}  # the work it fixes ends with it
        closes = labels_of(data.get("closes"))
        parent = self.board.get_task(_int(data["parent"], "parent")) if data.get("parent") is not None else None
        if not closes and parent is not None and parent["kind"] in ("work", "revise"):
            closes = list(parent["closes"])  # a part of a task closes what the task closes
        register(self.board, closes)
        forum = str(data.get("subforum", ""))
        if forum:
            forums = self.crew.subforums()
            if forum not in forums:
                raise BoardError(f"There is no subforum {forum}: open it with its sub-goal first.")
            if forums[forum]["state"] == "closed":
                raise BoardError(f"Subforum {forum} is closed.")
        # A task for a planner plans: the hub counts it as planning, and its agent sees the tasks that wait.
        role = str(data.get("role", ""))
        if not role and assignee:
            role = str((self.board.actor(str(assignee)) or {}).get("role") or "")
        if not role and fixed is not None and parent is not None:
            role = str(parent["role"])  # the role of the work it fixes
        base = self.crew.base(role) if role else None
        planning = "dispatch" if base is not None and "dispatch" in base.kinds else "work"
        # A tool every agent has, such as knowledge_read, changes nothing: it goes, and the task with the rest.
        tools = [str(tool) for tool in data.get("tools") or [] if str(tool) not in EVERY_AGENTS]
        unknown = [tool for tool in tools if tool not in TASK_TOOLS]
        if unknown:
            raise BoardError(f"{', '.join(unknown)}: no tool a task may need; name tools of {', '.join(TASK_TOOLS)}.")
        text = f"{data.get('title', '')} {data.get('detail', '')}"
        for tool in SKILL_TOOLS:  # a task that names a tool by its exact name needs it
            if re.search(rf"\b{tool}\b", text) and tool not in tools:
                tools.append(tool)
        after = self.after_of(actor, data)
        name = str(data.get("name") or "").strip().lower()
        if name:
            if not TASK_NAME.fullmatch(name) or task_number(name) is not None:
                raise BoardError(f"Name a task with a short word, such as outline or style-file, not {name}.")
            named = self.board.get(name_key(actor, data, name))
            if named:
                raise BoardError(f"You named {task_ref(named)} {name} already: give this task another name.")
        vector = None
        if parent is not None and parent["kind"] in PLANNING_KINDS:
            vector = self.hold_duplicate(parent, str(data.get("title", "")), str(data.get("detail", "")))
        task_id = self.board.add_task(
            actor.name,
            str(data.get("title", "")),
            detail=str(data.get("detail", "")),
            role=role,
            kind="revise" if fixed is not None else planning,
            post=fixed["id"] if fixed is not None else None,
            priority=_int(data.get("priority", 2), "priority"),
            assignee=str(assignee) if assignee else None,
            parent=None if data.get("parent") is None else _int(data["parent"], "parent"),
            subforum=forum,
            after=after,
            closes=closes,
            tools=tools,
        )
        if name:
            self.board.set(name_key(actor, data, name), str(task_id))
        made = self.board.get_task(task_id) or {}
        self.crew.need_tools(made)
        model = embedding_model(self.config.models)
        if vector is not None and model is not None and made:  # by its key, which numbers the tasks of every subforum
            self.board.store_vectors("task", [(made["key"], self.board.forum, vector)], model.name)
        return task_id

    def plan(self, actor: Actor, data: dict[str, Any]) -> dict[str, Any]:
        """Create the tasks of a plan for `actor`, a planner or the Admin: nodes that wait for each other by name, and
        chains of steps for each of several items, see `plan_nodes`. Each node is created as with `add_task`, the
        near-duplicate hold and the checks of its area included; one held back or refused leaves the rest. Return the
        tasks created and the nodes not, by name.
        """
        self.powers.check(actor, "create_task")
        if actor.rank == "member":
            raise Forbidden("A member splits its own task with split_task: plans are for the planners and the Admin.")
        nodes = plan_nodes(data)
        for node in nodes:
            if not TASK_NAME.fullmatch(node["name"]) or task_number(node["name"]) is not None:
                raise BoardError(f"Name a node with a short word, such as outline or check-3, not {node['name']}.")
        created, held = [], []
        for node in nodes:
            try:
                created.append(
                    {"name": node["name"], "task": self.add_task(actor, {**node, "parent": data.get("parent")})}
                )
            except BoardError as e:
                held.append({"name": node["name"], "why": str(e)})
        return {"created": created, "held": held}

    def watch_job(self, actor: Actor, data: dict[str, Any]) -> dict[str, Any]:
        """Watch the long job that agent `actor` started in the task it works on, `data["task"]`, as `data` says, so
        that it ends its task instead of waiting for the job; return the job's task and the tasks that wait for it.
        """
        task = self.board.get_task(_int(data.get("task"), "task"))
        if task is None or task["assignee"] != actor.name or task["status"] != "working":
            raise BoardError("Hand over a job of the task you work on.")
        if task["kind"] not in JOB_KINDS:
            raise BoardError(f"A task of {task['kind']} starts no jobs: the work does.")
        return self.jobs.add(actor.name, task, data)

    def end_job(self, actor: Actor, number: int, data: dict[str, Any]) -> dict[str, Any]:
        """End job `number` as agent `actor` says, from a task of the work it works on: `data["outcome"]` done or
        failed, for `data["why"]`, such as a training it stopped as it converged; return the job's result.
        """
        found = self.board.actor(actor.name)
        working = self.board.get_task(int(found["task"])) if found is not None and found["task"] else None
        if working is None or working["kind"] not in JOB_KINDS:
            raise BoardError("End a job from a task of the work that you work on.")
        outcome, why = str(data.get("outcome") or ""), str(data.get("why") or "")
        return {"post": self.jobs.end_by(actor.name, number, outcome, why)}

    def release(self, actor: Actor, data: dict[str, Any]) -> dict[str, Any]:
        """Hand a part of the result of the task `actor` works on to open tasks that wait for it, `to`, by number, or
        all of them: post it as a handoff, with the work so far, and meet their waits on the task, so that they start
        on it now. Only to tasks that wait for nothing else: one that waits for other tasks too, such as a count
        after all of them, needs their whole results, and a part starts nothing there. Return the post and the tasks
        it went to.
        """
        task = self.crew.own_task(actor, data.get("task"))
        if task["kind"] != "work":
            raise BoardError("Only a task of work hands parts of its result on.")
        waiting = {other["id"]: other for other in self.board.tasks("open") if task["id"] in other["after"]}
        others: dict[int, list[int]] = {}  # of each, the other tasks it still waits for
        for number, other in waiting.items():
            states = self.crew.input_states(other)
            others[number] = [earlier for earlier, state in states.items() if state != "met" and earlier != task["id"]]
        to = data.get("to")
        values = to if isinstance(to, list) else [to]
        if [str(value).strip().lower() for value in values] == ["all"]:
            chosen = sorted(number for number in waiting if not others[number])
            if waiting and not chosen:
                raise BoardError(
                    f"The tasks that wait for {task_ref(task['id'])}, {numbers_text(sorted(waiting))}, wait for "
                    "other tasks too: they need their whole results, and a part of yours starts none of them. Report "
                    "your whole result instead."
                )
        else:
            chosen = []
            for value in values:
                number = task_number(value)
                if number is None:
                    raise BoardError(f"{value!r} is no task: name the tasks that wait for yours as t12, or all.")
                chosen.append(number)
            strangers = [number for number in chosen if number not in waiting]
            if strangers:
                waits = f": {numbers_text(sorted(waiting))} do" if waiting else ", and none does"
                raise BoardError(
                    f"{numbers_text(strangers)} {'is' if len(strangers) == 1 else 'are'} no open task that waits for "
                    f"{task_ref(task['id'])}{waits}."
                )
            for number in chosen:
                if others[number]:
                    raise BoardError(
                        f"{task_ref(number)} waits for {numbers_text(others[number])} too: it needs their whole "
                        "results, and a part of yours starts nothing there. Release goes to a task that waits for "
                        "nothing but yours."
                    )
        if not chosen:
            raise BoardError(f"No open task waits for {task_ref(task['id'])}.")
        if not str(data.get("title") or "").strip() or not str(data.get("body") or "").strip():
            raise BoardError("A part handed on needs a title and a body: what it is, for an agent that starts on it.")
        post = self.post(actor, {
            "type": "handoff", "title": data["title"], "body": data["body"], "task": task["id"],
            "subforum": task["subforum"],
        })  # fmt: skip
        self.board.release(task["id"], chosen, post)
        self.board.log("release", actor.name, task_ref(task["id"]), f"#{post} handed to {numbers_text(chosen)}.")
        return {"post": post, "to": chosen}

    def propose(self, actor: Actor, data: dict[str, Any]) -> dict[str, Any]:
        """Add a follow-up that agent `actor` found in the task it works on, `data["task"]`, and proposes: work that is
        not its task, which branches off it, as a task that starts once an agent that could take it has nothing to do,
        or the gardener or a planner takes it up; up to `max_proposals` from a task. Return the task, and the task of
        the subforum it reads like, which holds it for a look, 0 for none.
        """
        task = self.crew.own_task(actor, data.get("task"))
        if task["kind"] not in PROPOSING_KINDS:
            raise BoardError(f"A task of {task['kind']} proposes no work: the work does.")
        made = [
            other for other in self.board.tasks() if other["parent"] == task["id"] and other["created_by"] == actor.name
        ]
        if (
            len([other for other in made if self.crew.proposal(int(other["id"])) is not None])
            >= self.settings.max_proposals
        ):
            raise BoardError(
                f"Your task proposed {self.settings.max_proposals} follow-ups, as many as it may: post a finding for "
                "the rest, which the gardener reads."
            )
        title, detail = str(data.get("title") or "").strip(), str(data.get("detail") or "").strip()
        if not title or not detail:
            raise BoardError("A follow-up needs a title and a detail: what you found, and what done means.")
        role = str(data.get("role") or task["role"])
        if self.crew.base(role) is None and role not in self.crew.made_roles():
            raise BoardError(f"There is no role {role}: name one of the crew, such as {task['role']}.")
        after = self.after_of(actor, {"after": data.get("after") or [], "parent": task["id"]})
        number = self.board.add_task(
            actor.name, title, detail=detail, role=role, priority=int(task["priority"]), parent=task["id"],
            subforum=str(task["subforum"]), after=after, proposed=True,
        )  # fmt: skip
        like, similarity = 0, 0.0
        vectors = self.embed([f"{title}\n\n{detail}"])
        if vectors:
            for ref, close in self.board.nearest("task", vectors[0], DUPLICATES):
                if close < self.settings.duplicate_similarity:
                    break
                other = self.board.get_task(ref)
                if other is None or other["id"] == number or other["kind"] not in ("work", "revise"):
                    continue
                if other["status"] not in ("cancelled", "failed"):
                    like, similarity = int(other["id"]), round(float(close), 2)
                    break
            model = embedding_model(self.config.models)
            made_task = self.board.get_task(number) or {}
            if model is not None and made_task:  # by its key, which numbers the tasks of every subforum
                self.board.store_vectors("task", [(made_task["key"], self.board.forum, vectors[0])], model.name)
        self.crew.mark_proposal(number, by=actor.name, state="proposed", like=like, similarity=similarity)
        twin = f"; it reads like {task_ref(like)} ({similarity:.2f}), and waits for a look" if like else ""
        self.board.log("propose", actor.name, task_ref(number), f"Proposed from {task_ref(task['id'])}: {title}{twin}.")
        return {"id": number, "like": like}

    def take_up(self, actor: Actor, task_id: int, data: dict[str, Any]) -> int:
        """Take up follow-up `task_id`, which an agent proposed, for `actor`, the gardener, a planner or the Admin: it
        is open then, and starts as any task. Its proposer hears of it. Return the task.
        """
        self.powers.check(actor, "create_task")
        if actor.rank == "member":
            raise Forbidden("The gardener, the planners and the Admin take proposals up.")
        task = self.board.get_task(task_id)
        if task is None or task["status"] != "proposed":
            said = task["status"] if task is not None else "not there"
            raise BoardError(f"Task {task_ref(task_id)} is {said}: only a proposed task is taken up.")
        self.board.update_task(task_id, status="open")
        self.crew.mark_proposal(task_id, state="accepted", by_look=actor.name)
        note = str(data.get("note") or "").strip()
        self.board.log("accept_proposal", actor.name, task_ref(task_id), note or f"Took up {task['title']}.")
        if self.board.actor(str(task["created_by"])) is not None:
            said = f" {note}" if note else ""
            self.board.message(
                actor.name, str(task["created_by"]), f"Your proposal {task_ref(task_id)} is taken up.{said}", "notice"
            )
        return task_id

    def drop_task(self, actor: Actor, task_id: int, data: dict[str, Any]) -> int:
        """Drop task `task_id`, for `actor`, the gardener, a planner or the Admin, with `data["reason"]`: a follow-up an
        agent proposed, or an open task the goal no longer needs; it is cancelled. With `data["duplicate_of"]`, the task
        that does its work, what waited for it waits for that one. Its proposer hears of it. Return the task.
        """
        self.powers.check(actor, "create_task")
        if actor.rank == "member":
            raise Forbidden("The gardener, the planners and the Admin drop tasks.")
        task = self.board.get_task(task_id)
        if task is None or task["status"] not in ("proposed", "open"):
            said = task["status"] if task is not None else "not there"
            raise BoardError(
                f"Task {task_ref(task_id)} is {said}: only a proposed or open task that has not started is dropped."
            )
        reason = str(data.get("reason") or "").strip()
        if not reason:
            raise BoardError("Say why you drop it.")
        twin = None
        if data.get("duplicate_of") not in (None, "", 0):
            number = task_number(data["duplicate_of"])
            twin = self.board.get_task(number) if number is not None else None
            if twin is None or twin["id"] == task_id:
                raise BoardError(f"{data['duplicate_of']} is no other task: name the one that does its work, as t12.")
        self.board.update_task(task_id, status="cancelled")
        if self.crew.proposal(task_id) is not None:
            self.crew.mark_proposal(task_id, state="dropped", by_look=actor.name)
        moved = []
        if twin is not None:
            for other in self.board.tasks():
                if task_id in other["after"] and other["status"] in ("proposed", "open"):
                    self.board.set_after(other["id"], sorted((set(other["after"]) - {task_id}) | {twin["id"]}))
                    moved.append(int(other["id"]))
        instead = f" It repeats {task_ref(twin['id'])}" if twin is not None else ""
        follows = f"; {numbers_text(moved)} wait for it instead" if moved else ""
        self.board.log("drop", actor.name, task_ref(task_id), f"{reason}{instead}{follows}.")
        creator = self.board.actor(str(task["created_by"]))
        if creator is not None and creator["rank"] == "member":
            self.board.message(
                actor.name, str(task["created_by"]), f"Your proposal {task_ref(task_id)} is dropped: {reason}", "notice"
            )
        return task_id

    def released_to(self, task_id: int) -> dict[int, str]:
        """Return the tasks that task `task_id` handed a part of its result to, each with the commit of the work it
        handed, "" for none.
        """
        found = {}
        for (task, waiter), post in self.board.releases().items():
            if task != task_id:
                continue
            body = (self.board.get_post(post) or {}).get("body") or ""
            commit = WORK_SO_FAR.search(body)
            found[waiter] = commit.group(1) if commit else ""
        return found

    def rewire(self, actor: Actor, task_id: int, data: dict[str, Any]) -> list[int]:
        """Change what task `task_id` waits for, for `actor`, a planner or the Admin: add the tasks of `data["add"]`, by
        number or by name, and drop those of `data["remove"]`, with `data["reason"]`; return what it waits for now.
        Only a task that has not started, and never so that it waits for itself.
        """
        self.powers.check(actor, "create_task")
        if actor.rank == "member":
            raise Forbidden("Rewiring is for the planners and the Admin.")
        task = self.board.get_task(task_id)
        if task is None:
            raise BoardError(f"There is no task {task_ref(task_id)}.")
        if task["status"] not in ("open", "proposed"):
            raise BoardError(
                f"Task {task_ref(task_id)} is {task['status']}: only a task that has not started is rewired."
            )
        reason = str(data.get("reason", "")).strip()
        if not reason:
            raise BoardError("Say why you rewire it.")
        added = self.after_of(actor, {"after": data.get("add") or [], "parent": data.get("parent")})
        removed = set()
        for value in data.get("remove") or []:
            number = task_number(value)
            if number is None:
                raise BoardError(f"{value} is no task: name it as t12.")
            removed.add(number)
        after = sorted((set(task["after"]) - removed) | set(added))
        todo, seen = list(added), set()
        while todo:  # what the new inputs wait for, by any path: never the task itself
            number = todo.pop()
            if number == task_id:
                raise BoardError(f"Task {task_ref(task_id)} would then wait for itself: not rewired.")
            if number not in seen:
                seen.add(number)
                todo.extend((self.board.get_task(number) or {}).get("after") or [])
        self.board.set_after(task_id, after)
        now = ", ".join(task_ref(number) for number in after) or "nothing"
        self.board.log("rewire", actor.name, task_ref(task_id), f"{reason} It waits for {now}.")
        return after

    def after_of(self, actor: Actor, data: dict[str, Any]) -> list[int]:
        """Return the tasks a new task of `actor` waits for, from `data["after"]`: tasks by number, as t12, and by
        name, such as outline: the name of a task it created before in the same task, so that a planner chains
        the tasks it creates in one turn, whose numbers it does not know yet; else of a task the Admin named,
        which the work of several areas waits for.
        """
        values = data.get("after")
        if values is None:
            return []
        if not isinstance(values, list):
            raise BoardError("after is a list of tasks: t12, or the name of a task you created in this task.")
        found = []
        for value in values:
            number = task_number(value)
            if number is None:
                name = str(value).strip().lower()
                named = self.board.get(name_key(actor, data, name)) or self.board.get(f"task_name:admin:{name}")
                if not named:
                    raise BoardError(
                        f"No task you created in this task is named {value}, nor one of the Admin's: create it "
                        "first, with that name, or name a task by its number, as t12."
                    )
                number = int(named)
            found.append(number)
        return found

    def hold_duplicate(self, planning: dict[str, Any], title: str, detail: str) -> bytes | None:
        """Return the vector of a task that a planner creates in task `planning`, after holding it back once when it
        reads like a task of the subforum that is planned, under way or done: one said again, unchanged, is other
        work, and is created. None without vectors: the planner's own reading of the tasks is all.
        """
        text = f"{title}\n\n{detail}"
        vectors = self.embed([text])
        if not vectors:
            return None
        said = hashlib.sha256(text.encode()).hexdigest()[:16]
        key = f"held:{planning['id']}"
        held = [found for found in (self.board.get(key) or "").split(",") if found]
        if said in held:
            return vectors[0]  # said again, unchanged: other work
        for ref, similarity in self.board.nearest("task", vectors[0], DUPLICATES):
            if similarity < self.settings.duplicate_similarity:
                break
            other = self.board.get_task(ref)
            if other is None or other["kind"] not in ("work", "revise") or other["status"] in ("cancelled", "failed"):
                continue
            self.board.set(key, ",".join([*held, said]))
            raise BoardError(
                f"Not created yet: it reads like task {task_ref(ref)} [{other['status']}] {other['title']} (similarity "
                f"{similarity:.2f}). Plan only what no task does; if it is other work, create it again with the same "
                "title and detail, and it is created."
            )
        return vectors[0]

    def embed(self, texts: list[str], query: bool = False) -> list[bytes] | None:
        """Return the vectors of `texts` from F9 AI's embedding model, of searches if `query`: a runner makes them
        on the F9 AI daemon, the owner's machine in a swarm of its own. None without the model or when it fails:
        the board then searches and matches by words.
        """
        if not texts or not self.board.vectors or embedding_model(self.config.models) is None:
            return None
        if self.shared:
            return self.crew.executor.embed(texts, query)
        try:
            return embed(self.config, texts, query)
        except (HostUnavailable, RuntimeError, OSError, httpx.HTTPError) as e:
            logger.warning(f"The board embeds nothing now: {e}")
            return None

    def search(
        self, query: str, topic: str | None = None, everywhere: bool = False, limit: int = 20
    ) -> list[dict[str, Any]]:
        """Return the visible posts that match search `query`, the best first: those closest in meaning, by the
        board's vectors, and those with its words, which count for more when they are also close; of topic `topic`
        alone if given; of this subforum, or of every one if `everywhere`.
        """
        found = self.board.search(query, limit=limit, topic=topic, everywhere=everywhere)
        vectors = self.embed([query], query=True) if query.strip() else None
        if not vectors:
            return found
        posts = {(post["forum"], post["id"]): post for post in found}  # each subforum numbers its own posts
        score = dict.fromkeys(posts, WORDS_SCORE)
        for post, similarity in self.board.nearest_posts(vectors[0], 2 * limit, everywhere):
            if post["state"] != "visible" or (topic and topic not in post["topics"]):
                continue
            ref = (post["forum"], post["id"])
            posts.setdefault(ref, post)
            score[ref] = score.get(ref, 0.0) + similarity
        return sorted(posts.values(), key=lambda post: -score[(post["forum"], post["id"])])[:limit]

    def decide(self, actor: Actor, data: dict[str, Any]) -> list[int]:
        """Accept or reject conclusions, with a reason each, and return the decision posts."""
        self.powers.check(actor, "accept")
        verdict = str(data.get("verdict", ""))
        if verdict not in ("accepted", "rejected"):
            raise BoardError(f"A decision accepts or rejects, not {verdict or 'nothing'}.")
        reason = str(data.get("reason", "")).strip()
        if not reason:
            raise BoardError("Every decision needs a reason.")
        closes = labels_of(data["closes"]) if data.get("closes") is not None else None
        if closes:
            register(self.board, closes)
        return self.settle(actor.name, _ids(data.get("posts"), "posts"), verdict, reason, closes)

    def settle(
        self, decider: str, posts: list[int], verdict: str, reason: str, closes: list[str] | None = None
    ) -> list[int]:
        """Decide conclusions `posts` with `verdict` for `reason`, as `decider`: the Admin, or the deputy for a
        routine one; return the decision posts. A conclusion decided so already keeps its decision, as after a call
        that timed out but went in. The work of an accepted one merges after that of the decisions before it, and
        closes the review comments of `closes`, or when it is None, those of the tasks of its work: the answer waits
        MERGE_WAIT seconds at most for that, and the merge goes on after.
        """
        with self._deciding:
            decisions, accepted = self._settle(decider, posts, verdict, reason, closes)
        if accepted:
            self.merges.wait(MERGE_WAIT, accepted)
        return decisions

    def _settle(
        self, decider: str, posts: list[int], verdict: str, reason: str, closes: list[str] | None
    ) -> tuple[list[int], list[int]]:
        """Decide conclusions `posts` as `settle` does, and return the decision posts and the accepted conclusions
        whose work merges now.
        """
        decisions = []
        accepted = []
        for post_id in posts:
            post = self.board.get_post(post_id)
            if post is None or post["type"] != "conclusion":
                raise BoardError(f"Post {post_id} is not a conclusion.")
            if post["verdict"] == verdict:
                earlier = None
                for reply in self.board.thread(post["thread"]):
                    if reply["type"] == "decision" and reply["parent"] == post_id:
                        earlier = reply["id"]
                if earlier is not None:
                    decisions.append(earlier)
                    continue
            self.board.update_post(post_id, verdict=verdict)
            task = self.board.get_task(post["task"]) if post["task"] is not None else None
            if task is not None and task["kind"] in ("work", "rollup", "revise"):
                self.board.update_task(task["id"], status="done" if verdict == "accepted" else "failed")
                fixed = task
                while fixed["kind"] == "revise" and fixed["parent"]:  # the work it fixed ends with it, fix by fix
                    found = self.board.get_task(fixed["parent"])
                    if found is None or found["kind"] not in ("work", "revise"):
                        break
                    self.board.update_task(found["id"], status="done" if verdict == "accepted" else "failed")
                    fixed = found
            title = f"{verdict.capitalize()}: {post['title']}"[: self.settings.title_chars]
            decision = self.board.post(decider, "decision", title, body=reason, reply_to=post_id)
            self.crew.after_post(decision, every=1)  # the thread closes: its summary stands for it now
            self.reputation.apply(EVENT_OF_VERDICT[verdict], decider, post["author"], reason, post=post_id)
            self.judge_reviews(post_id, verdict, decider)
            # The reviews and decisions still to come would judge what is decided, but for the decider's own task;
            # an accepted conclusion needs no fix either.
            kinds = ("review", "opinion", "decide", *(("revise",) if verdict == "accepted" else ()))
            self.crew.drop_reviews(post_id, f"#{post_id} was {verdict} already.", kinds, keep=decider)
            if verdict == "accepted":
                self.credit(post, task)
                self.merges.add(post_id, decider, closes)
                accepted.append(post_id)
            if task is not None and task["kind"] == "rollup":
                self.close_subforum(task["subforum"], post, verdict, reason)
            if task is not None:
                if task["created_by"] not in ("hub", decider):  # the staff answer for their team's outcomes
                    sign = 1.0 if verdict == "accepted" else -1.0
                    why = f"Task {task_ref(task['id'])}, which it created, led to conclusion #{post_id}, {verdict}."
                    self.reputation.apply("team", "hub", task["created_by"], why, sign=sign, post=post_id)
            self.board.resolve_post(post_id, f"{verdict} by {decider}")
            decisions.append(decision)
        return decisions, accepted

    def merge_accepted(self, job: dict[str, Any]) -> None:
        """Merge the work of the conclusion that `job` names into the integration branch, and close the review
        comments it closes, as `Merges` does after its acceptance, in turn.
        """
        post = self.board.get_post(int(job["post"]))
        if post is None or post["verdict"] != "accepted":
            return  # decided otherwise since
        task = self.board.get_task(post["task"]) if post["task"] is not None else None
        before = current_base(self.board)
        self.integrate(post, task, str(job["decider"]))
        self.close_comments(post, task, str(job["decider"]), job["closes"], before)
        self._base = current_base(self.board)
        self._base_seen = True

    def base(self) -> str | None:
        """Return the commit of the integration branch as the hub saw it after its latest merge, for the reads of
        posts, which run no git for it: on a slow file system, git took minutes a read.
        """
        if not self._base_seen:
            self._base = current_base(self.board)
            self._base_seen = True
        return self._base

    def start_integration(self) -> None:
        """Make sure the integration branch of the swarm and its worktree exist, when it works on a git repository."""
        workdir = self.board.get("workdir")
        if not workdir:
            return
        try:
            branch = start_integration(Path(workdir), self.directory)
        except RuntimeError as e:
            logger.warning(f"The swarm works without an integration branch: {e}")
            return
        if branch is not None:
            self.board.set("integration", branch)
        self._base_seen = False

    def integrate(self, post: dict[str, Any], task: dict[str, Any] | None, decider: str = "admin") -> None:
        """Merge the work of accepted conclusion `post` into the integration branch: that of its task, or for a
        roll-up, that of the conclusions of its subforum it cites. Work that conflicts becomes a task that merges it.
        What changed the worktree of the integration branch itself, such as a script an agent that reads ran there,
        is kept as a patch and undone first: it would stop every merge.
        """
        if not self.board.get("integration") or task is None:
            return
        sources = work_of(self.board, post)
        workdir = Path(self.board.get("workdir"))
        integration = self.board.get("integration")
        tree = integration_tree(self.directory)
        with self._merging:
            changed, saved = tidy(tree, self.directory / "integration-changes")
            if changed:
                files = ", ".join(changed[:5]) + (f" and {len(changed) - 5} more" if len(changed) > 5 else "")
                self.board.log(
                    "merge", "hub", "swarm",
                    f"The worktree of {integration} had changes of its own, to {files}: kept in {saved} and undone, "
                    "so that the accepted work merges.",
                )  # fmt: skip
            for source in sources:
                branch = branch_of(workdir, self.directory, source)
                if branch is None or merged(workdir, branch, integration):
                    continue  # no work of its own, or merged already
                message = f"Accepted #{post['id']}: {post['title']}"
                failed = merge(tree, branch, message)
                if failed is None:
                    self.board.log("merge", "hub", "swarm", f"Merged {branch} into {integration}: {message}.")
                    continue
                if failed != CONFLICT:  # no conflict to resolve: a task would fail again for the same reason
                    self.board.log("merge", "hub", "swarm", f"Merging {branch} into {integration} failed: {failed}")
                    continue
                if self.crew.freehand:  # its Admin starts an agent to merge it, if it wants to
                    subject = (
                        f"The work of #{post['id']} on {branch} conflicts with the integration branch {integration}."
                    )
                    self.board.raise_item("admin", "conflict", subject, stakes=2, post=post["id"])
                    self.board.log("merge", "hub", "swarm", subject)
                    continue
                detail = (
                    f"{who(decider)} accepted conclusion #{post['id']}, whose work is on the branch {branch}, but it "
                    f"conflicts with the swarm's integration branch {integration}. Your working directory starts from "
                    f"the integration branch: merge the work with `git merge {branch}`, resolve every conflict so "
                    "that the work of both sides holds, run the tests, and report done with what you resolved. When "
                    "the Admin accepts it, the hub merges your branch into the integration branch."
                )
                merging = self.board.add_task(
                    "hub", f"Merge the work of #{post['id']} into the integration branch", detail,
                    role=source["role"], priority=1,
                )  # fmt: skip
                self.board.log(
                    "merge", "hub", "swarm", f"{branch} conflicts with {integration}: task {task_ref(merging)}."
                )

    def close_comments(
        self,
        post: dict[str, Any],
        task: dict[str, Any] | None,
        decider: str,
        closes: list[str] | None,
        before: str | None,
    ) -> None:
        """Record in the ledger the review comments that accepted conclusion `post` closes: `closes`, or those of
        its task and of the work it brings, with the commit that merged it when the integration branch moved from
        `before`.
        """
        if closes is None:
            closes = []
            for source in [task, *work_of(self.board, post)]:
                for label in source["closes"] if source is not None else []:
                    if label not in closes:
                        closes.append(label)
        after = current_base(self.board)
        merge = after if after is not None and after != before else ""
        for label in closes:
            self.board.add_closure(label, post["id"], task["id"] if task is not None else None, decider, merge)

    def credit(self, post: dict[str, Any], task: dict[str, Any] | None) -> None:
        """Credit those whose work accepted conclusion `post` built on, once each: the authors of the posts it
        cites, the agents whose task results its task waited for, and the reviewers whose challenge led to its fix.
        """
        helped: dict[str, str] = {}
        for ref in post["refs"]:
            cited = self.board.get_post(ref)
            if cited is not None:
                helped.setdefault(str(cited["author"]), f"Accepted #{post['id']} built on its #{ref}.")
        for earlier in task["after"] if task is not None else []:
            found = self.board.get_task(earlier)
            if found is not None and found["assignee"]:
                helped.setdefault(
                    str(found["assignee"]), f"Accepted #{post['id']} built on its task {task_ref(earlier)}."
                )
        for name, why in helped.items():
            if name != post["author"] and self.reputation.spec(name) is not None:  # the crew, not the Admin
                self.reputation.apply("contributed", "hub", name, why, post=post["id"])
        for ref in post["refs"]:
            for check in self.crew.checks_of(int(ref)):
                if check["author"] != post["author"] and self.reputation.spec(check["author"]) is not None:
                    why = f"Its check #{check['id']} of #{ref}, which accepted #{post['id']} built on, held."
                    self.reputation.apply("helped", "hub", check["author"], why, post=check["id"])
        original = self.board.get_post(int(task["post"])) if task is not None and task["kind"] == "revise" else None
        if original is None:
            return
        for reply in self.board.thread(original["thread"]):
            if reply["type"] == "review" and reply["parent"] == original["id"] and reply["review"] == "challenge":
                why = f"Its challenge #{reply['id']} of #{original['id']} led to the fix #{post['id']}, accepted."
                self.reputation.apply("review_right", "hub", reply["author"], why, post=reply["id"])

    def judge_reviews(self, post_id: int, verdict: str, decider: str = "admin") -> None:
        """Score the reviews of conclusion `post_id` against the Admin's verdict on it."""
        post = self.board.get_post(post_id)
        if post is None:
            return
        for reply in self.board.thread(post["thread"]):
            if (
                reply["type"] != "review"
                or reply["parent"] != post_id
                or reply["review"] not in ("endorse", "challenge")
            ):
                continue
            right = (reply["review"] == "endorse") == (verdict == "accepted")
            why = f"Its review #{reply['id']} {reply['review']}s #{post_id}, which {who(decider, False)} {verdict}."
            self.reputation.apply(
                "review_right" if right else "review_wrong", "hub", reply["author"], why, post=reply["id"]
            )

    def vote(self, actor: Actor, post_id: int, value: Any) -> dict[str, int]:
        """Record the vote of `actor`, up or down, on post `post_id`, count it in its author's reputation, and
        return the post's votes.
        """
        self.powers.check(actor, "vote")
        if value in ("up", 1):
            sign = 1
        elif value in ("down", -1):
            sign = -1
        else:
            raise BoardError(f"A vote is up or down, not {value!r}.")
        votes = self.board.vote(post_id, actor.name, sign)
        post = self.board.get_post(post_id)
        if post is not None:
            kind = "upvoted" if sign > 0 else "downvoted"
            self.reputation.apply(
                kind, actor.name, post["author"], f"{actor.name} voted #{post_id} {value}.", post=post_id
            )
        return votes

    def moderate_post(self, actor: Actor, post_id: int, action: str, reason: str) -> dict[str, Any]:
        """Hide a post, or lock its thread, with a reason that is logged and told to its author."""
        self.powers.check(actor, "reject_post" if action == "reject" else "lock_thread")
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        post = self.board.get_post(post_id)
        if post is None:
            raise NotFound(f"No post {post_id}.")
        if action == "reject":
            self.board.update_post(post_id, state="hidden")
            self.board.message(actor.name, post["author"], f"I hid your post #{post_id}: {reason}", "notice")
        else:
            self.board.update_post(post["thread"], locked=1)
        if action == "reject":
            self.reputation.apply("hidden", actor.name, post["author"], reason, post=post_id)
        else:
            self.board.log(action, actor.name, post["author"], reason, post=post_id)
        return {"post": post_id, "action": action}

    def mute(self, actor: Actor, name: str, minutes: int, reason: str) -> dict[str, Any]:
        """Mute agent `name` for at most an hour: it takes no tasks and cannot post."""
        self.powers.check(actor, "mute_temporarily")
        if self.board.actor(name) is None:
            raise NotFound(f"No agent {name}.")
        if not 1 <= minutes <= 60:
            raise BoardError(f"A mute lasts 1 to 60 minutes, not {minutes}.")
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        self.board.set_status(name, "muted", until=time.time() + minutes * 60)
        self.reputation.apply("mute", actor.name, name, f"{reason} ({minutes} min)")
        return {"agent": name, "minutes": minutes}

    def close_item(self, actor: Actor, item: int, note: str) -> bool:
        """Close an item of the Admin's inbox, with a note of what was done, and return whether it was open."""
        if actor.rank != "admin":
            raise Forbidden("Only the Admin closes the items of its inbox.")
        if not note.strip():
            raise BoardError("Closing an item needs a note.")
        found = self.board.inbox_item(item)
        if found is None:
            raise NotFound(f"No inbox item {item}.")
        if found["resolved"] is not None:
            return False  # closed already, such as by the decision on its post
        self.board.resolve(item, note.strip())
        return True

    def set_design(self, actor: Actor, text: str) -> None:
        """Record the Admin's design of the swarm, which every briefing of the Admin shows: before it hires the crew,
        and again whenever it changes it.
        """
        if actor.rank != "admin":
            raise Forbidden("Only the Admin designs the swarm.")
        if not text.strip():
            raise BoardError("The design needs its text: the parts of the goal, the areas, and the roles.")
        if len(text) > self.settings.admin_body_chars:
            raise BoardError(f"The design has {len(text)} characters, the limit is {self.settings.admin_body_chars}.")
        again = bool(self.board.get("design"))
        self.board.set("design", text.strip())
        self.board.log(
            "design", actor.name, "swarm", "Changed the design of the swarm." if again else "Designed the swarm."
        )

    def undesigned(self) -> bool:
        """Return whether the hub's own Admin must still design the swarm before it hires: it has neither a design
        nor a crew. A subforum opened with a manual Admin before keeps its design itself.
        """
        return self.desk.mode() == "headless" and not self.board.get("design") and not self.crew.agents()

    def set_notes(self, actor: Actor, text: str) -> None:
        """Replace the Admin's notes for its next wake."""
        if actor.rank != "admin":
            raise Forbidden("Only the Admin keeps notes.")
        if len(text) > self.settings.admin_body_chars:
            raise BoardError(f"The notes have {len(text)} characters, the limit is {self.settings.admin_body_chars}.")
        self.board.set("admin_notes", text.strip())

    def add_comments(self, actor: Actor, data: dict[str, Any]) -> list[dict[str, Any]]:
        """Register review comments, `comments` of `data`, each with a label and its text, and return the state of
        every comment. From then on, tasks and acceptances may name only the comments registered.
        """
        if actor.rank != "admin":
            raise Forbidden("Only the Admin registers the review comments.")
        found = [(str(item.get("label", "")), str(item.get("text", ""))) for item in data.get("comments") or []]
        known = {comment["label"]: comment["text"] for comment in self.board.comments()}
        for label, text in found:
            labels_of([label])
            if known.get(label) and text.strip() and text.strip() != known[label] and not data.get("replace"):
                raise BoardError(
                    f"{label} is registered already, as: {known[label][:200]}. Pass replace to change its text."
                )
        for label, text in found:
            self.board.add_comment(label, text.strip())
        if found:
            self.board.set("comments_strict", "1")
            self.board.log("comments", actor.name, "swarm", f"Registered {len(found)} review comment(s).")
        return status(self.board)

    def set_check(self, actor: Actor, command: str | None, before: str | None = None) -> None:
        """Set the swarm's check command, which the hub runs on the work of each conclusion, and its command that
        runs the tests of a piece of work on the code before it, `{tests}` in it; empty for none, None to keep.
        """
        if actor.rank != "admin":
            raise Forbidden("Only the Admin sets the swarm's check.")
        if before is not None and before.strip() and "{tests}" not in before:
            raise BoardError("The command that runs the tests before the work names them as {tests}.")
        if command is not None:
            self.board.set("check", command.strip())
            what = f"The check is now `{command.strip()}`." if command.strip() else "The swarm has no check now."
            self.board.log("check", actor.name, "swarm", what)
        if before is not None:
            self.board.set("check_before", before.strip())
            what = (
                f"The tests a piece of work changes now run before it with `{before.strip()}`."
                if before.strip()
                else "The tests of a piece of work no longer run before it."
            )
            self.board.log("check", actor.name, "swarm", what)

    def checks(self) -> dict[str, Any]:
        """Return the check command, the latest check of the integration branch, and what is known of the work of
        each conclusion that waits for a decision.
        """
        command = command_of(self.board, self.config)
        base = current_base(self.board)
        latest = self.board.baselines(command, limit=1) if command else []
        conclusions = []
        for post in self.board.undecided():
            found = facts(self.board, self.directory, post)
            conclusions.append({"post": post["id"], "title": post["title"], "author": post["author"],
                                "check": found["check"], "ready": found["ready"],
                                "text": check_text(self.board, post, base)})  # fmt: skip
        return {"command": command, "before": before_of(self.board, self.config), "base": base,
                "integration": latest[0] if latest else None, "conclusions": conclusions}  # fmt: skip

    def files(self, path: str) -> dict[str, Any]:
        """Return what is at `path` of the repository the crew works on, as accepted so far: the entries of a
        folder, folders first, or the one file. The Admin has no file tools: with this it sees whether what the
        goal builds on is there, and what the swarm made.
        """
        root = accepted_tree(self.board.get("workdir"), self.directory)
        if root is None:
            raise BoardError("The swarm works on no folder that the hub reads.")
        found = (root / path.strip().lstrip("/")).resolve()
        if found != root and root not in found.parents:
            raise BoardError(f"{path} is outside the repository the crew works on.")
        if not found.exists():
            raise BoardError(f"The repository has no {path}.")
        entries = []
        listed = (
            [found] if found.is_file() else sorted(found.iterdir(), key=lambda entry: (entry.is_file(), entry.name))
        )
        for entry in listed:
            if entry.name != ".git":
                folder = entry.is_dir()
                entries.append({"name": entry.name, "dir": folder, "bytes": 0 if folder else entry.stat().st_size})
        where = "" if found == root else str(found.relative_to(root))
        return {
            "path": where, "file": found.is_file(), "entries": entries[:FILES_MOST],
            "more": max(0, len(entries) - FILES_MOST),
        }  # fmt: skip

    def admin(self) -> dict[str, Any]:
        """Return who plays the Admin, whether it is awake, its last wake and the briefing it would get now, with
        the time it was made, until which an Admin played from Claude Code then marks its inbox read.
        """
        last = self.board.get("last_wake")
        made = time.time()
        return {
            "mode": self.desk.mode(),
            "awake": self.desk.awake,
            "last_wake": json.loads(last) if last else None,
            "briefing": briefing(self.crew),
            "as_of": made,
        }

    def retire(self, actor: Actor, name: str, reason: str) -> None:
        """Retire agent `name`: it stops its task and takes no more. The Admin hires another if the work needs one."""
        self.powers.check(actor, "retire")
        self._retire(actor.name, name, reason)

    def retire_gone(self) -> None:
        """Retire the agents on a model that left the config, each once its task is over: no pc serves the model any
        more. The Admin hears of it, to hire on the models its briefing shows.
        """
        gone = [
            actor
            for actor in self.crew.agents()
            if actor["model"] not in self.config.models and actor["task"] is None
        ]  # fmt: skip
        for actor in gone:
            self._retire("hub", str(actor["name"]), f"Its model, {actor['model']}, left F9 AI's config.")
        if gone and self.board.get("status") in OPEN_STATUSES:
            names = ", ".join(f"{actor['name']} on {actor['model']}" for actor in gone)
            subject = (
                f"Retired {names}: the model left F9 AI's config, and no pc serves it any more. Hire on the "
                "models your briefing shows, if the work needs more agents."
            )
            self.board.raise_item("admin", "crew", subject[: self.settings.title_chars * 3], stakes=2)

    def retire_done(self) -> None:
        """Retire each agent of a freehand subforum whose task is over: its Admin starts a new agent for a new task.
        One just started, whose task the Admin adds next, has none yet, and stays.
        """
        tasks = self.board.tasks()
        for actor in self.crew.agents():
            mine = [task for task in tasks if task["assignee"] == actor["name"] and task["kind"] == "work"]
            if actor["task"] is None and mine and all(task["status"] in OVER for task in mine):
                self._retire("hub", str(actor["name"]), f"Its task {task_ref(mine[-1]['id'])} is over.")

    def start_agent(self, actor: Actor, data: dict[str, Any]) -> dict[str, Any]:
        """Start an agent on a task of the Admin of a freehand subforum, on a model of the pool at an effort of its,
        and return the agent, the task and the agent's turns, tokens and minutes: a new agent for each task, under the
        name the Admin gives it, which retires once the task is over. Its limits are those of the crew's role, but
        those the Admin gives it.
        """
        if actor.rank != "admin":
            raise Forbidden("Only the Admin starts agents.")
        if not self.crew.freehand:
            raise BoardError("Only the Admin of a freehand subforum starts agents: hire them, and add tasks.")
        title = " ".join(str(data.get("title", "")).split())
        detail = str(data.get("task", "")).strip()
        named = str(data.get("name", "")).strip()
        if not title or not detail:
            raise BoardError("Give the task a title, and say what to do and what to report.")
        if not named:
            raise BoardError("Name the agent: a word or two for what it does, such as nan-hunter.")
        if len(title) > self.settings.title_chars:
            raise BoardError(f"The title has {len(title)} characters, the limit is {self.settings.title_chars}.")
        limits: dict[str, float] = {}  # those of its role's that the Admin changed
        for key, field in (("turns", "max_turns"), ("tokens", "task_tokens"), ("minutes", "task_minutes")):
            if data.get(key) in (None, ""):
                continue
            limits[field] = _int(data[key], key)
            if limits[field] < 1:
                raise BoardError(f"{key} must be at least 1, got {data[key]!r}.")
        role = self.crew.freehand_role().name
        effort = str(data.get("effort") or "").strip() or None
        model = str(data.get("model", "")).strip()
        name = self.crew.hire(actor.name, role, model, effort, name=named, limits=limits)[0]
        task = self.board.add_task(actor.name, title, detail, assignee=name)
        spec = self.crew.spec_of(name)
        return {
            "agent": name, "task": task, "turns": spec.max_turns, "tokens": spec.task_tokens,
            "minutes": spec.task_minutes,
        }  # fmt: skip

    def owner_retire(self, actor: Actor, name: str) -> dict[str, Any]:
        """Retire agent `name` for the owner of the subforum, from its website: with agents picked one by one, the
        crew has one fewer of its kind, or the hub would hire it again. Return the crew as `crew_settings` does.
        """
        if actor.rank != "user":
            raise Forbidden("Only the owner of the subforum retires its agents on its website.")
        found = self.board.actor(name)
        if found is None or self.reputation.spec(name) is None:
            raise NotFound(f"No agent {name} of the crew.")
        if found["status"] == "retired":
            raise BoardError(f"{name} is retired already.")
        settings = json.loads(self.board.get("crew") or "null")
        if settings and settings.get("mode") == "explicit":
            kind = (found["role"], found["model"], found["effort"] or None)
            for entry in settings.get("agents") or []:
                if (entry["role"], entry["model"], entry.get("effort") or None) == kind:
                    entry["count"] -= 1
                    break
            settings["agents"] = [entry for entry in settings.get("agents") or [] if entry["count"] > 0]
            self.board.set("crew", json.dumps(settings))
            self.crew.set_crew(crew_of(kept_crew(settings, self.config.models), self.config.models))
        self._retire(actor.name, name, f"Its owner, {actor.name}, retired it.")
        return self.crew_settings(actor)

    def _retire(self, by: str, name: str, reason: str) -> None:
        """Retire agent `name` for `by`: it stops its task and takes no more."""
        found = self.board.actor(name)
        if found is None or self.reputation.spec(name) is None:
            raise NotFound(f"No agent {name} of the crew.")
        if found["status"] == "retired":
            raise BoardError(f"{name} is retired already.")
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        task = self.board.get_task(int(found["task"])) if found["task"] is not None else None
        # Not one cancelled already, such as a briefing the Admin woke before: its agent's process winds down.
        if task is not None and task["status"] not in ("done", "failed", "cancelled"):
            self.crew.cancel(task["id"], by, f"{name} retires.")
        waiting = self.board.waiting_messages(name)  # which wait for nothing once it retires: their senders hear so
        self.board.set_status(name, "retired")
        self.board.log("retire", by, name, reason)
        for item in self.board.inbox():
            if item["kind"] == "retire" and item["agent"] == name:
                self.board.resolve(item["id"], f"retired by {by}")
        for message in waiting:
            sender = self.board.actor(str(message["sender"]))
            if sender is None or sender["status"] == "retired":
                continue
            text = f"{name} retired before it answered your message #{message['id']}: it no longer exists."
            self.board.message("hub", str(message["sender"]), text, "notice")
            if sender["rank"] == "admin" and by != "admin":  # which hears through its inbox what it did not do
                self.board.raise_item("admin", "crew", text, agent=name)

    def promote(
        self, actor: Actor, name: str, reason: str, rank: str | None, model: str | None, effort: str | None = None
    ) -> None:
        """Reward agent `name` with a higher rank, or a stronger model of the crew's models, at `effort` if given."""
        self.powers.check(actor, "promote")
        spec = self.reputation.spec(name)
        if spec is None:
            raise NotFound(f"No agent {name} of the crew.")
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        fields: dict[str, Any] = {}
        if rank:
            if rank not in ("member", "staff", "lead"):
                raise BoardError(f"An agent is promoted to member, staff or lead, not {rank}.")
            fields["rank"] = rank
        if model:
            if model not in self.config.models:
                raise BoardError(f"There is no model {model}.")
            specialist = self.config.specialists.get(spec.role)
            if specialist is not None and model not in specialist.models:
                raise BoardError(f"A {spec.role} works on {', '.join(specialist.models)}, not on {model}.")
            offer = self.crew.offer(model, effort)
            # An agent that has a place on that entry of the crew's models already keeps it.
            placed = spec.model == offer.model and offer.effort in (None, spec.effort)
            fields["effort"] = self.crew.seat(model, effort, 0 if placed else 1)
            fields["model"] = model
        if not fields:
            raise BoardError("A promotion gives a rank, a model or both.")
        self.board.update_actor(name, **fields)
        changes = []
        for key, value in fields.items():
            changes.append(f"{key} {value or 'its own'}")
        self.board.log("promote", actor.name, name, f"{reason} ({', '.join(changes)})")

    def open_subforum(self, actor: Actor, name: str, goal: str, topics: Any = None) -> int:
        """Open subforum `name` for sub-goal `goal`, with `topics` that help find it, give it a lead, and return the
        lead's task.
        """
        self.powers.check(actor, "approve_plan")
        forums = self.crew.subforums()
        if not NAME.match(name) or name in forums:
            raise BoardError(f"A subforum needs a new name of letters, digits, - and _, not {name!r}.")
        if not goal.strip():
            raise BoardError("A subforum needs its sub-goal.")
        free = self.crew.free_leads(forums)
        if not free:
            raise BoardError("No planner of the crew is free to lead a subforum: hire one, or wait.")
        lead = free[0]
        tagged = topics_of(topics)
        post = self.board.post(
            actor.name, "guidance", f"Sub-goal: {name}"[: self.settings.title_chars], goal, subforum=name, topics=tagged
        )
        self.board.update_post(post, pinned=1)
        forums[name] = {
            "goal": goal.strip(),
            "lead": lead["name"],
            "post": post,
            "state": "open",
            "opened": time.time(),
            "topics": tagged,
        }
        self.board.set("subforums", json.dumps(forums))
        self.board.log("subforum", actor.name, lead["name"], f"Leads subforum {name}: {goal.strip()}"[:300], post=post)
        detail = (
            f"Your sub-goal: {goal.strip()}\nBreak it into tasks for your team with create_task: small, each with one "
            "goal and a check that says when it is done, for the role that fits it: a specialist of the crew for "
            "work in its field, else worker. They start at once, side by side: let "
            "a task wait with after only for the result it needs. Each conclusion of your team is decided as it "
            "comes; when your team's work is over, you sum it up in a roll-up for the Admin."
        )
        return self.board.add_task(
            actor.name, f"Lead subforum {name}", detail, role=lead["role"], priority=1, assignee=lead["name"],
            kind="lead", subforum=name,
        )  # fmt: skip

    def close_subforum(self, name: str, rollup: dict[str, Any], verdict: str, reason: str = "") -> None:
        """Close subforum `name` on the Admin's verdict on its roll-up; its team shares the outcome. A rejected
        roll-up opens it again, and its lead plans the work that meets the sub-goal, with the Admin's reason.
        """
        forums = self.crew.subforums()
        if name not in forums:
            return
        sign = 1.0 if verdict == "accepted" else -1.0
        for ref in rollup["refs"]:
            cited = self.board.get_post(ref)
            if cited is not None and cited["subforum"] == name and cited["author"] != rollup["author"]:
                why = f"The roll-up #{rollup['id']} of subforum {name}, which builds on #{ref}, was {verdict}."
                self.reputation.apply("team", "hub", cited["author"], why, sign=sign, post=rollup["id"])
        forums[name]["state"] = "closed" if verdict == "accepted" else "open"
        if verdict == "rejected":
            forums[name]["asked"] = 1  # the plan below is its lead's one more
        self.board.set("subforums", json.dumps(forums))
        if verdict == "rejected":
            why = f"The Admin rejected your roll-up #{rollup['id']} of subforum {name}: {reason or 'no reason given'}"
            self.crew.plan_subforum(name, f"{why}\nPlan the tasks that meet the sub-goal now.")

    def sign_off(self, actor: Actor, post_id: int, reason: str) -> None:
        """Sign off the final report `post_id`, and write it next to the archived board."""
        self.powers.check(actor, "sign_off")
        post = self.board.get_post(post_id)
        if post is None or post["type"] != "report":
            raise BoardError(f"Post {post_id} is no final report.")
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        self.board.update_post(post_id, verdict="accepted", pinned=1)
        self.board.set("report_post", str(post_id))
        self.board.set("report_reason", reason.strip())
        self.board.log("sign_off", actor.name, "swarm", reason, post=post_id)
        self.board.resolve_post(post_id, f"signed off by {actor.name}")
        self.write_report()

    def write_final_report(self, actor: Actor, title: str, text: str, reason: str) -> dict[str, Any]:
        """Post the final report that `actor`, the Admin, wrote in Markdown, and sign it off: it is written to the
        report file in the subforum's folder, whose path this returns with the post.
        """
        self.powers.check(actor, "sign_off")
        if not text.strip():
            raise BoardError("A final report needs its text.")
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        title = " ".join(title.split())[: self.board.title_chars] or "Final report"
        post = self.board.post(actor.name, "report", title, text, whole=True)  # as long as the Admin wrote it
        self.sign_off(actor, post, reason)
        return {"post": post, "path": str(self.report_file())}

    def approve_checkpoint(self, actor: Actor, post_id: int, reason: str) -> None:
        """Approve checkpoint `post_id`: the swarm continues from it, and the threads quiet since close."""
        self.powers.check(actor, "approve_plan")
        post = self.board.get_post(post_id)
        if post is None or post["type"] != "checkpoint":
            raise BoardError(f"Post {post_id} is no checkpoint.")
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        earlier = self.board.get("checkpoint_post")
        if earlier:
            self.board.update_post(int(earlier), pinned=0)
        self.board.update_post(post_id, verdict="accepted", pinned=1)
        self.board.set("checkpoint_post", str(post_id))
        self.board.set("checkpoint_at", str(time.time()))
        self.board.set("epoch", str(int(self.board.get("epoch") or "0") + 1))
        self.board.log("checkpoint", actor.name, "swarm", reason, post=post_id)
        self.board.resolve_post(post_id, f"approved by {actor.name}")

    def check_checkpoint(self) -> None:
        """Ask the scribe for a checkpoint every `checkpoint_hours`, or every `checkpoint_posts` posts."""
        if self.board.get("status") != "running" or self.crew.role_of_kind("summary") is None:
            return
        since = max(float(self.board.get("created", "0")), float(self.board.get("checkpoint_asked", "0")))
        posts = 0
        for post in self.board.latest_posts(limit=self.settings.checkpoint_posts):
            if post["created"] > since:
                posts += 1
        if time.time() - since >= self.settings.checkpoint_hours * 3600 or posts >= self.settings.checkpoint_posts:
            self.board.set("checkpoint_asked", str(time.time()))
            self.crew.draft("checkpoint")

    def report(self) -> str:
        """Return the final report as Markdown: the one the Admin signed off, else the accepted conclusions."""
        board = self.board
        spend = board.spend()
        created = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(board.get("created", "0"))))
        lines = [
            f"# {board.get('goal')}",
            "",
            f"Swarm {self.swarm}, started {created} by {board.get('owner')}. Spent ${spend['usd']:g} and "
            f"{spend['gpu_hours']:g} GPU-hours.",
            "",
        ]
        if board.get("integration"):
            lines += [f"The accepted work is on the branch `{board.get('integration')}` of {board.get('workdir')}.", ""]
        measures = board.dashboard()
        signed = board.get_post(int(board.get("report_post") or 0))
        if signed is not None:
            lines += [signed["body"], "", f"Signed off by the Admin: {board.get('report_reason')}"]
        else:
            lines += ["No report was signed off. The conclusions the Admin accepted:", ""]
            for post in reversed(board.latest_posts("conclusion", limit=500)):
                if post["verdict"] == "accepted":
                    lines.append(f"- #{post['id']} {post['title']} ({post['author']})")
        closed = table(board)
        if closed:
            lines += ["", "## The review comments", "", closed]
        # The measures of the session: its baseline for the cost plan.
        lines += ["", "## What it cost", ""]
        lines.append(
            f"{measures['accepted']} conclusions accepted and {measures['rejected']} rejected; "
            + (f"${measures['usd_per_accepted']:g} and {measures['gpu_hours_per_accepted']:g} GPU-hours per accepted "
               "conclusion." if measures["accepted"] else "none accepted.")
            + f" Waste, on failed or cancelled tasks: ${measures['waste']['usd']:g} and {measures['waste']['tokens']} tokens."
        )  # fmt: skip
        lines += ["", f"Teamwork: {teamwork_text(measures['teamwork'])}"]
        lines += ["", f"Planning: {planning_text(measures['planning'])}"]
        lines += ["", "| Role | Tier | Dollars | Tokens | Tasks |", "|---|---|---|---|---|"]
        for row in measures["by_role"]:
            lines.append(
                f"| {row['role']} | {row['tier']} | {row['usd'] or 0:.4f} | {row['tokens'] or 0} | {row['tasks']} |"
            )
        return "\n".join(lines) + "\n"

    @property
    def shared(self) -> bool:
        """Return whether the hub runs a subforum of the F9 AI daemon, whose runners run its processes."""
        return self.crew.executor.shared

    def report_file(self) -> Path:
        """Return where the final report goes: in the subforum's folder, or next to the archive of the board."""
        if self.shared:
            return self.directory / "report.md"
        return self.config.state_dir / "swarms" / f"{self.swarm}-report.md"

    def write_report(self) -> None:
        """Write the final report."""
        path = self.report_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.report())

    def set_budget(self, actor: Actor, data: dict[str, Any]) -> None:
        """Change the caps of the session's spend: 0 lifts one. Its Admin may, and its owner, on its website."""
        self.powers.check(actor, "caps")
        for key in ("budget_usd", "budget_gpu_hours"):
            if data.get(key) is not None:
                value = float(data[key])
                if value < 0:
                    raise BoardError(f"{key} must not be negative, 0 for no cap, got {value:g}.")
                self.board.set(key, str(value))
                self.board.log("budget", actor.name, "swarm", f"{key} set to {value}")
        if self.board.get("status") == "paused" and not self.board.get("paused_by"):  # a master's pause holds
            self.board.set("status", "running")

    def set_time(self, by: str, minutes: float | None, percent: float | None) -> None:
        """Set the time limit of the subforum from its start, in minutes with 0 for none, and the share of it in
        percent from which its Admin wraps up, for `by`, its owner or a master of the swarm; None keeps one. The
        Admin hears of a new limit as of the old one, as what it was told goes by the limit.
        """
        found = time_left(self.board)
        try:
            minutes, percent = check_time(
                found["limit"] if minutes is None else minutes, found["wrap_percent"] if percent is None else percent
            )
        except ValueError as e:
            raise BoardError(str(e)) from e
        self.board.set("time_limit_minutes", str(minutes))
        self.board.set("wrap_up_percent", str(percent))
        limit = f"{minutes:g} minutes from its start" if minutes > 0 else "none"
        self.board.log("budget", by, "swarm", f"time limit {limit}, wrap up from {percent:g}% of it")

    def pause(self, by: str, reason: str) -> None:
        """Pause the swarm for `by`, a master of the swarm, and `reason`: the tasks that run finish, and nothing new
        starts until it resumes; a change of the budget does not resume it.
        """
        if self.board.get("status") not in ("running", "paused"):
            raise BoardError(f"The swarm is {self.board.get('status') or 'not started'}: only a running one pauses.")
        self.board.set("status", "paused")
        self.board.set("paused_by", f"{by}: {reason}")
        self.board.log("pause", by, "swarm", reason)

    def resume(self, by: str, reason: str) -> None:
        """Resume the swarm that `pause` or a cap paused, for `by` and `reason`: a cap still reached pauses it again."""
        if self.board.get("status") != "paused":
            raise BoardError(f"The swarm is {self.board.get('status') or 'not started'}, not paused.")
        self.board.set("status", "running")
        self.board.set("paused_by", "")
        self.board.log("resume", by, "swarm", reason)

    # The meters and the caps, checked by the background loop.

    def meter(self) -> None:
        """Probe the hosts: record the GPU time of F9 AI's servers, and keep the report for the website."""
        now = time.time()
        seconds = now - self._last_meter
        self._last_meter = now
        states = self.crew.executor.probe(self.hosts)
        self._hosts_report = host_report(self.hosts, states)
        self.crew.hosts_report = self._hosts_report
        if self.shared:
            self.meter_tasks(seconds, states)
            return
        for host, state in zip(self.hosts, states, strict=True):
            if state.error is not None:
                continue
            serving = any(server.supervised for server in state.servers.values())
            utilization = state.gpus[0].utilization if state.gpus else None
            power = state.gpus[0].power_w if state.gpus else None
            self.board.record_gpu(host.name, seconds, serving, utilization, power)

    def meter_tasks(self, seconds: float, states: list[HostState]) -> None:
        """Record the GPU time of the subforum's tasks on local models, since every subforum shares the servers: a task
        that holds one of a server's places for `seconds`, a slot or its share of one, takes that share of its GPU's
        time, and of what it draws.

        Its GPU draws what `model_power` says.
        """
        power = model_power(states)
        for task in self.board.tasks("working"):
            model = self.config.models.get(task["model"])
            if isinstance(model, LocalModel):
                self.board.record_gpu(model.name, seconds / seats(model), True, None, power.get(model.name))

    def check_caps(self) -> None:
        """Tell the Admin at `notify_at` of a cap, and pause the swarm at the cap itself."""
        spend = self.board.spend()
        for kind, used, cap, unit in (
            ("usd", spend["usd"], float(self.board.get("budget_usd", "0")), "$"),
            ("gpu_hours", spend["gpu_hours"], float(self.board.get("budget_gpu_hours", "0")), "GPU-hours"),
        ):
            if cap <= 0:
                continue
            if used >= cap and self.board.get("status") == "running":
                self.board.set("status", "paused")
                self.board.raise_item(
                    "admin", "budget", f"The swarm is paused: {used:g} of {cap:g} {unit} used.", stakes=3
                )
                self.board.log("pause", "hub", "swarm", f"{kind} cap of {cap:g} reached")
            elif used >= self.settings.notify_at * cap and self.board.get(f"notified_{kind}") != str(cap):
                self.board.set(f"notified_{kind}", str(cap))
                self.board.raise_item("admin", "budget", f"{used:g} of {cap:g} {unit} used.", stakes=2)

    def check_time(self) -> None:
        """Wake the Admin once when the subforum reaches the wrap-up share of its time limit, and once when the limit
        is over: it plans for the time. The hub closes the subforum OVER_GRACE minutes past its limit, if its Admin
        did not; one without a limit runs until its Admin, its owner or a master stops it.
        """
        if self.board.get("status") != "running":
            return
        found = time_left(self.board)
        if found["phase"] not in ("wrap", "over"):
            return
        told = f"{found['phase']} {found['limit']:g}"
        if self.board.get("time_told") == told:
            return
        self.board.set("time_told", told)
        if found["phase"] == "wrap" and self.crew.freehand:  # its Admin plans the end itself
            subject = (
                f"{found['wrap_percent']:g}% of the time limit is used: {found['left']:.0f} of {found['limit']:.0f} "
                "minutes left."
            )
        elif found["phase"] == "wrap":
            subject = (
                f"{found['wrap_percent']:g}% of the time limit is used: {found['left']:.0f} of {found['limit']:.0f} "
                "minutes left. Wrap up now: start no new part of the work, as the hub plans none for idle agents; "
                "finish what runs, have the areas rolled up, write the final report with write_report, and stop the "
                "swarm as soon as it is written."
            )
        else:
            subject = f"The time is up: {time_text(found)}"
        self.board.raise_item("admin", "time", subject, stakes=3)

    def check_limit(self) -> None:
        """Close the subforum OVER_GRACE minutes past its time limit, paused too, if its Admin did not stop it."""
        found = time_left(self.board)
        if found["phase"] == "over" and -found["left"] >= OVER_GRACE and not self.stopping:
            self.board.log(
                "stop", "hub", "swarm", f"{OVER_GRACE:g} minutes past its time limit of {found['limit']:g} minutes"
            )
            self.stop()

    def check_progress(self) -> None:
        """Ask the Admin to stop or continue when no conclusion was accepted for `stall_hours`."""
        if self.board.get("status") != "running":
            return
        since = max(
            float(self.board.get("created", "0")),
            self.board.event_time("accept"),
            float(self.board.get("stall_notified", "0")),
        )
        if time.time() - since < self.settings.stall_hours * 3600:
            return
        self.board.set("stall_notified", str(time.time()))
        spend = self.board.spend()
        self.board.raise_item(
            "admin",
            "progress",
            f"No conclusion accepted for {self.settings.stall_hours:g} hours, with ${spend['usd']:g} and "
            f"{spend['gpu_hours']:g} GPU-hours spent in all: stop the swarm, or change its course.",
            stakes=2,
        )

    def check_done(self) -> None:
        """Tell the Admin at once when no work is left, once some conclusion is accepted: no task of the work, its
        plans and roll-ups, or the reviews and decisions of its results waits, runs or is in review. The goal may be
        met, and the swarm only idles, however much of its time is left. With a check, when it passes on the
        integration branch, once for each commit of it; without, once for each conclusion accepted since, after
        DONE_GRACE without a change of the work, in which the planners plan for the agents idle by then.
        """
        if self.board.get("status") != "running" or self.crew.work_left():
            return
        if any(item["kind"] == "done" for item in self.board.inbox("admin")):
            return  # it says so already
        accepted = self.board.event_time("accept")
        if not accepted:
            return  # nothing is established: the start, or a swarm that the check of its progress watches
        command = command_of(self.board, self.config)
        if command:
            base = current_base(self.board)
            if base is None or self.board.get("done_told") == base or not self.checker.passes(base, command):
                return
            mark, found = base, f"The check `{command}` passes on the integration branch, and no work is left."
        else:
            mark = f"{accepted:.3f}"
            if self.board.get("done_told") == mark or time.time() - self.crew.last_work() < DONE_GRACE:
                return
            found = "No work is left: every task of the work is over, and every conclusion decided."
        self.board.set("done_told", mark)
        timing = time_left(self.board)
        left = (
            f" ({timing['left']:.0f} of {timing['limit']:.0f} minutes now)"
            if timing["phase"] in ("plan", "wrap")
            else ""
        )
        self.board.raise_item(
            "admin", "done",
            f"{found} If the goal is met, wrap up now, however much time is left{left}: write the final report with "
            "write_report and stop the swarm. Else add the tasks of what is missing.",
            stakes=URGENT,  # the swarm only idles until the Admin decides
        )  # fmt: skip

    def voting_round(self, actor: Actor) -> dict[str, Any]:
        """Call the next round on the board, for the Admin or the deputy: each idle agent of the work or the reviews
        votes on and answers the posts of others that are new since its last round. Return the number of the
        board's last round and the agents that got this one. The hub calls one by itself after `round_posts` new
        posts too, and one that no agent gets does not count.
        """
        deputy = actor.rank in ("member", "staff", "lead") and "decide" in self.crew.spec_of(actor.name).kinds
        if actor.rank != "admin" and not deputy:
            raise Forbidden(f"{actor.name} may not call a round: the Admin and the deputy call them.")
        number, given = self.crew.voting_round()
        if given:
            self.board.log("round", actor.name, "swarm", f"Round {number}: {', '.join(given)}")
        return {"round": number, "agents": given}

    def set_phase(self, actor: Actor, phase: str, reason: str) -> None:
        """Run the swarm wide, while it explores, or narrow, while it converges and reviews."""
        self.powers.check(actor, "reallocate")
        if phase not in PHASES:
            raise BoardError(f"The phase is {' or '.join(PHASES)}, not {phase or 'nothing'}.")
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        self.board.set("phase", phase)
        self.board.log("phase", actor.name, "swarm", f"{phase}: {reason}")

    def end_subforum(self, actor: Actor, name: str, reason: str) -> int:
        """Close subforum `name` for the Admin, which the goal no longer needs, or whose work is done without a roll-up: its
        tasks that are not over are cancelled, and its lead is free to lead another. Return how many it cancelled.
        A subforum whose roll-up the Admin accepts closes by itself.
        """
        self.powers.check(actor, "approve_plan")
        forums = self.crew.subforums()
        if name not in forums:
            raise BoardError(f"There is no subforum {name}.")
        if forums[name]["state"] == "closed":
            raise BoardError(f"Subforum {name} is closed already.")
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        cancelled = 0
        for task in self.board.tasks():
            if task["subforum"] == name and task["status"] in ("open", "assigned", "working"):
                self.crew.cancel(task["id"], actor.name, f"Subforum {name} is closed: {reason}")
                cancelled += 1
        forums[name]["state"] = "closed"
        self.board.set("subforums", json.dumps(forums))
        self.board.log("subforum", actor.name, forums[name]["lead"], f"Closed subforum {name}: {reason}"[:300])
        return cancelled

    def set_finding_checks(self, actor: Actor, on: bool, reason: str) -> None:
        """Have each new finding of the work checked by another agent, as by default, or not: for a goal whose
        findings need no second look, such as a text to write, whose conclusions the reviewers judge all the same. Off, the
        checks that wait end.
        """
        self.powers.check(actor, "reallocate")
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        self.board.set("finding_checks", "on" if on else "off")
        self.board.log("checks", actor.name, "swarm", f"Checks of findings {'on' if on else 'off'}: {reason}")
        if not on:
            for task in self.board.tasks():
                if task["kind"] == "check" and task["status"] in ("open", "assigned"):
                    self.crew.cancel(task["id"], actor.name, "Checks of findings are off.")

    def hold(self) -> dict[str, Any] | None:
        """Return the Admin's hold of new work: the tasks of it not over yet, why and by whom; None without one."""
        found = json.loads(self.board.get("hold") or "null")
        if not found:
            return None
        waiting = [number for number in found["tasks"] if not self.crew.settled(number)]
        return {**found, "tasks": waiting} if waiting else None

    def set_hold(self, actor: Actor, tasks: Any, reason: str) -> list[int]:
        """Hold new work until `tasks` are over and their results decided, when the rest of the work builds on
        them, such as a design that the rest follows: meanwhile the hub plans nothing for idle agents. It ends
        by itself once they are settled; no tasks ends it now. Return the tasks it holds for.
        """
        self.powers.check(actor, "reallocate")
        if not reason.strip():
            raise BoardError("Every decision needs a reason.")
        if not isinstance(tasks, list):
            raise BoardError('Give the tasks to hold for as a list, such as ["t3"]; an empty one ends the hold.')
        numbers = []
        for value in tasks:
            number = task_number(value)
            if number is None or self.board.get_task(number) is None:
                raise BoardError(f"There is no task {value} to hold for: name tasks as t12.")
            if not self.crew.settled(number):
                numbers.append(number)
        if tasks and not numbers:
            raise BoardError("Those tasks are over and decided already: there is nothing to hold for.")
        if numbers:
            self.board.set("hold", json.dumps({"tasks": numbers, "reason": reason.strip(), "by": actor.name}))
            held = ", ".join(task_ref(number) for number in numbers)
            self.board.log("hold", actor.name, "swarm", f"New work waits for {held}: {reason}")
        else:
            self.board.set("hold", "")
            self.board.log("hold", actor.name, "swarm", f"The hold is over: {reason}")
        return numbers

    def hosts_report(self) -> list[dict[str, Any]]:
        """Return the last host report of the meter."""
        return self._hosts_report

    def _mtime(self) -> float:
        try:
            return self.config_file.stat().st_mtime
        except OSError:
            return 0.0

    def reload_roles(self) -> None:
        """Take the roles of the config file again when it changed, so that a change of their budgets, turns or
        prompts holds for the hub's checks as for the tasks that start from now on, which read the file. A config
        that does not load leaves the roles as they were.
        """
        mtime = self._mtime()
        if mtime == self._config_mtime:
            return
        self._config_mtime = mtime
        try:
            fresh = load_config(self.config_file, files_of(self.directory))
        except Exception as e:  # noqa: BLE001  a config half written, or wrong, must not stop the hub
            logger.warning(f"The changed config does not load, the roles stay as they were: {e}")
            self.board.log("config", "hub", "swarm", f"The changed config does not load: {str(e)[:300]}")
            return
        self.config.roles.update(fresh.roles)
        self.board.log("config", "hub", "swarm", "The config changed: the roles, their budgets and prompts, hold now.")

    def tick(self) -> None:
        """Do one round of the hub: meter, check the caps and the time, and run the crew."""
        self.reload_roles()
        if self.shared or time.time() - self._last_meter >= self.settings.meter_every:  # the pool probes for it
            self.meter()
        self.check_caps()
        self.check_time()
        for name in self.board.expire_statuses():
            self.board.log("unmute", "hub", name, "The mute ran out.")
        if self.crew.freehand:  # its Admin plans, reviews and decides: the hub runs the agents it starts
            self.retire_gone()
            self.crew.check()
            self.crew.schedule()
            self.retire_done()
        else:
            self.check_progress()
            self.check_done()
            self.check_checkpoint()
            self.retire_gone()
            self.staff()
            self.crew.check_subforums()
            self.crew.check_blocked()
            self.crew.check_held()
            self.crew.check_proposals()
            self.crew.check_tend()
            self.crew.check_questions()
            self.crew.check_findings()
            self.crew.check_replies()
            self.crew.check()
            self.crew.auto_round()
            self.crew.schedule()
        self.desk.tick()
        self.check_limit()

    # Lifecycle.

    def stop(self) -> None:
        """Ask the hub to stop: the loop then stops F9 AI's servers, archives the board and exits."""
        self._stopping.set()

    @property
    def stopping(self) -> bool:
        """Return whether the hub was asked to stop."""
        return self._stopping.is_set()

    def shutdown(self) -> None:
        """Stop the swarm's tasks, and on its own its servers too, and archive the board; a subforum of the daemon
        keeps its part of the board, and the servers stay for the others, which stop when idle.
        """
        self.board.set("status", "stopped")
        self.board.set("closed", str(time.time()))
        self.crew.stop_all()
        self.desk.join(WAKE_TIMEOUT)  # their usage goes on the board before the board closes
        self.checker.stop(WAKE_TIMEOUT)
        self.jobs.stop(WAKE_TIMEOUT)
        left = self.merges.wait(MERGE_DRAIN)  # the accepted work, before the worktree of its branch goes
        if left:
            refs = ", ".join(f"#{post}" for post in left)
            said = f"The swarm stopped before the work of {refs} was merged: it stays on its branches."
            self.board.log("merge", "hub", "swarm", said)
            logger.warning(f"Subforum {self.swarm} stopped before the work of {refs} was merged")
        if self.board.get("workdir"):
            remove_worktrees(Path(self.board.get("workdir")), self.directory)  # the work stays on its branches
        scratch = self.directory / "scratch"
        for path in scratch.iterdir() if scratch.is_dir() else []:
            discard(path)  # in the background: a big tree on ceph would hold up the daemon's other subforums
        if self.shared:
            self.write_report()
            logger.info(f"Subforum {self.swarm} stopped, its report is in {self.report_file()}")
            return
        for host in self.hosts:
            state = host.probe()
            for name, server in host.servers.items():
                found = state.servers.get(name)
                if state.error is None and found is not None and found.supervisor == getpass.getuser():  # yours
                    logger.info(f"Stopping {name} on {host.name}: {server.stop()}")
        archive = self.config.state_dir / "swarms"
        self.write_report()  # every swarm leaves its report, signed off or not
        self.board.close()
        shutil.copy2(self.directory / "swarm.db", archive / f"{self.swarm}.db")
        current = self.directory.parent / "current"
        if current.is_symlink() and current.resolve() == self.directory.resolve():
            current.unlink()
        logger.info(f"Stopped, the board is archived in {archive / self.swarm}.db")

    def reopen(self, by: str, post: int) -> None:
        """Make the closed subforum ready to run again, for its owner `by`, who wrote post `post` in it: its time limit
        counts from now, and its Admin wakes at once to go on with what they ask.
        """
        self.board.set("started", str(time.time()))
        self.board.set("closed", "")
        self.board.set("time_told", "")  # the wrap-up and the end of the new time are told again
        self.board.set("given_back", "")  # its new accepted work goes into its owner's checkout as it ends again
        self.board.log("reopen", by, "swarm", f"{by} wrote #{post} in the closed subforum", post=post)
        self.board.raise_item(
            "admin", "reopened",
            f"{by}, the user, opened the subforum again with #{post}: it runs again, and its time limit, if it has "
            "one, counts from now. Do what they ask with your crew, then write a new final report with write_report "
            "and stop the swarm again.",
            stakes=URGENT, post=post,
        )  # fmt: skip

    def begin(self) -> None:
        """Set the swarm running: its integration branch and the merges into it that an earlier hub left to do, the
        tasks it left working, and its checks.
        """
        self.board.set("status", "running")
        self.start_integration()
        self.merges.resume()
        self.crew.recover()
        self.checker.start()
        self.jobs.start()

    def first_meter(self) -> None:
        """Probe the hosts for the free slots of the pcs, before the first task is given out."""
        try:
            self.meter()
        except Exception as e:  # noqa: BLE001  without a probe, the crew trusts the config
            logger.warning(f"The first probe failed: {type(e).__name__}: {e}")

    def run(self) -> None:
        """Serve the API and the website, and do the periodic work, until stopped."""
        self.begin()
        server = HubServer(("127.0.0.1", 0), self)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        (self.directory / "hub.json").write_text(json.dumps({"pid": os.getpid(), "port": server.server_address[1]}))
        logger.info(f"Hub of {self.swarm} on port {server.server_address[1]}")
        self.first_meter()
        try:
            while not self._stopping.wait(self.settings.refresh):
                try:
                    self.tick()
                except Exception as e:  # noqa: BLE001  one failed probe or write must not stop the hub
                    logger.warning(f"Periodic work failed: {type(e).__name__}: {e}")
        finally:
            server.shutdown()
            server.server_close()
            self.shutdown()
            (self.directory / "hub.json").unlink(missing_ok=True)


class HubServer(ThreadingHTTPServer):
    """HTTP server that hands requests to a `Hub`."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], hub: Hub) -> None:
        super().__init__(address, HubHandler)
        self.hub = hub


def route(hub: Hub, actor: Actor, method: str, path: str, query: dict[str, str], data: dict[str, Any]) -> Any:
    """Answer one API call."""
    board = hub.board
    parts = path.strip("/").split("/")[1:]  # after "api"
    if parts[:1] == ["relay"] and len(parts) == 2:  # ATLAS Search, Indico or GitLab, on a swarm of your own, as you
        service = hub.own_service(parts[1])
        if method == "GET":
            return {
                "tools": {name: list(spec) for name, spec in (service.specs if service is not None else {}).items()}
            }
        if service is None:
            raise BoardError(f"No {parts[1]} here: its user added no token.")
        found = data.get("arguments")
        try:
            return {"text": service.call(str(data.get("name") or ""), found if isinstance(found, dict) else {})}
        except (McpError, IndicoError, GitLabError) as e:
            raise BoardError(str(e)) from None
    if method == "GET":
        if parts == ["state"]:
            return hub.state()
        if parts == ["threads"]:  # the board's threads, of one type if asked, and how many threads have each type
            subforum, topic = query.get("subforum"), query.get("topic") or None
            return {
                "threads": board.threads(subforum, topic=topic, kind=query.get("type") or None),
                "types": board.thread_types(subforum, topic=topic),
            }
        if parts == ["topics"]:
            return board.topics(everywhere=bool(query.get("everywhere")))
        if len(parts) == 2 and parts[0] == "threads":
            posts = board.thread(_int(parts[1], "thread"))
            if not posts:
                raise NotFound(f"No thread {parts[1]}.")
            base = hub.base() if any(post["type"] == "conclusion" for post in posts) else None
            return with_names(board, [{**post, "check": check_text(board, post, base)} for post in posts])
        if parts[0] == "posts" and (len(parts) == 2 or (len(parts) == 4 and parts[1] == "f")):
            # A post of any subforum, which agents read and cite: 12 of this one, f/<subforum>/12 of another; the
            # hub's check of the work of this one alone.
            ref = "/".join(parts[1:])
            post = board.get_ref(ref)
            if post is None:
                raise NotFound(f"No post {ref}.")
            mine = post["forum"] == board.forum
            shown = {**post, "check": check_text(board, post, hub.base()) if mine else ""}
            return with_names(board, [shown])[0]
        if parts == ["posts"]:
            return board.latest_posts(query.get("type"), _int(query.get("limit", 50), "limit"))
        if parts == ["files"]:
            if actor.rank not in READERS:
                raise Forbidden("Only the Admin and the viewer list the files of the repository.")
            return hub.files(str(query.get("at", "")))
        if parts == ["search"]:
            # Agents read every subforum, with everywhere; they write in their own.
            return hub.search(
                query.get("q", ""), topic=query.get("topic") or None, everywhere=bool(query.get("everywhere"))
            )
        if parts == ["agents"]:
            return [{**found, "about": hub.crew.about(found) if found["spec"] else ""} for found in board.actors()]
        if len(parts) == 2 and parts[0] == "agents":
            found = board.actor(parts[1])
            if found is None:
                raise NotFound(f"No agent {parts[1]}.")
            said = hub.crew.about(found) if found["spec"] else ""
            return {**found, "about": said, "posts": board.posts_by(parts[1]), "events": board.events(parts[1])}
        if parts == ["profiles"]:
            return hub.crew.profiles(query.get("agent") or None)
        if parts == ["roles"]:  # the swarm's role library, by meaning and by words, for the Admin to hire from
            return hub.crew.library_search(query.get("q", ""), _int(query.get("k") or 8, "k"))
        if parts == ["skills"]:  # the swarm's skill library, by meaning and by words, for the Admin to give from
            return hub.crew.skill_search(query.get("q", ""), _int(query.get("k") or 8, "k"))
        if len(parts) == 2 and parts[0] == "skills":  # a skill of the subforum, for its agents' processes
            skill = hub.config.skills.get(parts[1])
            if skill is None:
                raise NotFound(f"The subforum has no skill {parts[1]}.")
            return dataclasses.asdict(skill)
        if parts == ["tasks"]:  # a job's with how it stands, as the hub last saw it
            now = time.time()
            listed = []
            for entry in board.tasks(query.get("status")):  # copies, each of its own
                if len(entry["detail"] or "") > LIST_DETAIL:  # such as a briefing for the scribe: its task has it whole
                    entry["detail"] = f"{entry['detail'][:LIST_DETAIL].rstrip()}\n\n(cut at {LIST_DETAIL} characters)"
                if entry["kind"] == "job":
                    entry["job"] = state_text(hub.jobs.record(entry["id"]), now)
                listed.append(entry)
            return listed
        if parts == ["graph"]:  # the work as a graph, which the Graph tab draws
            return hub.crew.graph().to_json(hub.crew.held())
        if parts == ["graph", "frontier"]:  # what is ready, blocked, waiting, under way and finished, by area
            return {"text": hub.crew.frontier(query.get("area"))}
        if parts == ["graph", "node"]:  # a piece of work with everything it connects to
            number = task_number(query["task"]) if query.get("task") else None
            if query.get("task") and number is None:
                raise BoardError(f"{query['task']} is no task: name one as t12.")
            return {"text": hub.crew.node(number, _int(query["post"], "post") if query.get("post") else None)}
        if len(parts) == 2 and parts[0] == "tasks":
            task = board.get_task(_int(parts[1], "task"))
            if task is None:
                raise NotFound(f"No task {parts[1]}.")
            task["released_to"] = hub.released_to(task["id"])  # the parts it handed on, with their commits
            worker = board.actor(task["assignee"]) if task["assignee"] else None
            if worker is None or not worker["spec"]:
                return task
            role_kinds = hub.crew.spec_of(task["assignee"]).kinds  # which may give its agent more tools
            return {
                **task, "budget": hub.crew.budget(task["assignee"], task["kind"]), "role_kinds": role_kinds,
                "skill_tools": hub.crew.skill_tools(task["assignee"]), "freehand": hub.crew.freehand,
                "hosts": {host.name: host.ssh for host in hub.config.hosts},  # the pcs its jobs may run on
            }  # fmt: skip
        if parts == ["me"]:
            return board.actor(actor.name) or {}
        if parts in (["meter"], ["admin", "news"]):  # of the Admin of a freehand subforum
            if actor.rank != "admin" or not isinstance(hub.desk, FreehandDesk):
                raise Forbidden("Only the Admin of a freehand subforum reads its meter and what came in for it.")
            return hub.desk.meter() if parts == ["meter"] else hub.desk.news()
        if len(parts) == 2 and parts[0] == "runs":
            file = hub.directory / "runs" / f"{parts[1]}.json"
            if not RUN_ID.match(parts[1]) or not file.is_file():
                raise NotFound(f"No run {parts[1]}.")
            run = RunStore(hub.directory / "runs").load(str(file))
            return {"id": run.id, "status": run.status, "model": run.model, "host": run.host, "turns": run.turns,
                    "events": run_events(run)}  # fmt: skip
        if parts == ["digest"]:
            return {"text": hub.crew.digest(actor, query.get("task"))}
        if parts == ["log"]:
            return board.events()
        if parts in (["messages"], ["conversations"]):
            # Readers see every conversation; an agent its own, and, with `and`, the one with that agent.
            reader = actor.rank in READERS or hub.powers.allows(actor, "read_messages")
            name = query.get("with") if reader else actor.name
            if parts == ["conversations"]:
                return board.conversations(name)
            return board.messages(name, limit=_int(query.get("limit", 200), "limit"), other=query.get("and"))
        if parts == ["inbox"]:
            if actor.rank not in READERS:
                raise Forbidden("Only the Admin reads its inbox.")
            items = board.inbox(query.get("tier"))
            if not query.get("facts"):
                return items
            # What the Admin decides on: whether a conclusion is ready, and what the hub's check found.
            described = []
            for entry in items:
                about = board.get_post(entry["post"]) if entry["post"] else None
                if about is None or about["type"] != "conclusion":
                    described.append(entry)
                    continue
                known = facts(board, hub.directory, about)
                described.append({**entry, "check": known["check"], "ready": known["ready"]})
            return described
        if parts == ["checks"]:
            if actor.rank not in READERS:
                raise Forbidden("Only the Admin and the viewer read the checks.")
            return hub.checks()
        if parts == ["closures"]:
            return {"comments": status(board), "table": table(board)}
        if parts == ["admin"]:
            if actor.rank not in READERS:
                raise Forbidden("Only the Admin and the viewer read the Admin's briefing.")
            return hub.admin()
        if parts == ["crew", "settings"]:
            return hub.crew_settings(actor)
        if parts == ["crew", "history"]:  # who hired, retired or changed whom, and why, for everyone who reads it
            return board.events_of(CREW_EVENTS, CREW_HISTORY)
        if parts == ["allocations"]:  # the pcs F9 AI's masters took out of models, which no agent starts on
            return {"out": hub.crew.executor.taken_out()}
        if parts == ["crew"]:
            if actor.rank not in READERS:
                raise Forbidden("Only the Admin and the viewer read what the Admin may hire.")
            return {"text": hub.crew.describe()}
        if parts == ["leaderboard"]:
            if actor.rank in ("member", "lead"):  # it informs the user, the staff and the Admin, not the work
                raise Forbidden("The leaderboard is for the staff, the Admin and the user.")
            return board.leaderboard()
        if parts[0] == "read" and (len(parts) == 2 or (len(parts) == 4 and parts[1] == "f")):
            # What an agent reads: a closed thread is its summary, and the post asked for, with the decisions. A post
            # of another subforum, f/<subforum>/12, comes with its whole thread: agents read every subforum.
            ref = "/".join(parts[1:])
            post = board.get_ref(ref)
            if post is None:
                raise NotFound(f"No post {ref}.")
            root = int(post["thread"])
            if post["forum"] != board.forum:
                return {
                    "closed": False,
                    "summary": "",
                    "posts": with_names(board, board.scope(post["forum"]).thread(root)),
                    "forum": post["forum"],
                }
            posts = board.thread(root)
            if not board.closed(root):
                return {"closed": False, "summary": "", "posts": with_names(board, posts)}
            kept = [item for item in posts if item["id"] in (root, post["id"]) or item["type"] == "decision"]
            return {"closed": True, "summary": posts[0]["summary"] if posts else "", "posts": with_names(board, kept)}
        if parts == ["report"]:  # the final report, and where its file is once signed off
            signed = bool(board.get("report_post"))
            return {"text": hub.report(), "signed": signed, "path": str(hub.report_file()) if signed else ""}
        if parts == ["ledger"]:  # where the swarm stands, for its agents and on its website
            return {"text": hub.crew.ledger()}
        if parts == ["subforums"]:
            return hub.crew.subforums()
        if parts == ["spend"]:
            return board.spend()
        if parts == ["dashboard"]:
            return board.dashboard()
        if parts == ["timeline"]:  # of a freehand subforum, for its Timeline tab
            return timeline(board, hub.config, hub.desk.awake)
        if parts == ["hosts"]:
            return hub.hosts_report()
    if method == "POST":
        if parts == ["posts"]:
            return {"id": hub.post(actor, data)}
        if parts == ["goal"]:
            return {"id": hub.set_goal(actor, str(data.get("text", "")), str(data.get("title") or ""))}
        if parts == ["messages"]:
            return {"id": hub.message(actor, data)}
        if parts == ["tasks"]:
            return {"id": hub.add_task(actor, data)}
        if parts == ["plan"]:  # tasks that wait for each other, laid out in one call
            return hub.plan(actor, data)
        if parts == ["releases"]:  # a part of a task's result, handed to the tasks that wait for it
            return hub.release(actor, data)
        if parts == ["proposals"]:  # a follow-up an agent found, which branches off its task
            return hub.propose(actor, data)
        if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "accept":  # a proposal taken up
            return {"id": hub.take_up(actor, _int(parts[1], "task"), data)}
        if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "drop":  # a proposal, or an open task, dropped
            return {"id": hub.drop_task(actor, _int(parts[1], "task"), data)}
        if parts == ["jobs"]:  # a long job an agent started, for the hub to watch
            return hub.watch_job(actor, data)
        if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "end":  # a job an agent ends, as it says
            return hub.end_job(actor, _int(parts[1], "job"), data)
        if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "after":  # what a task waits for, rewired
            return {"after": hub.rewire(actor, _int(parts[1], "task"), data)}
        if parts == ["decide"]:
            return {"decisions": hub.decide(actor, data)}
        if parts == ["heartbeat"]:
            return hub.crew.heartbeat(actor, data)
        if parts == ["report"]:
            hub.powers.check(actor, "report")
            return hub.crew.report(actor, data, hub.post, hub.settle)
        if parts == ["skills"]:  # the Admin makes a skill, which its subforum keeps
            hub.powers.check(actor, "hire")
            made = hub.crew.make_skill(
                actor.name, str(data.get("name") or ""), str(data.get("description") or ""),
                str(data.get("instructions") or ""),
            )  # fmt: skip
            return {"text": made}
        if parts == ["evidence"]:  # what the process of an agent measured as its attempt ended
            hub.powers.check(actor, "report")
            return {"post": hub.crew.evidence(actor, data)}
        if parts == ["agents"]:
            hub.powers.check(actor, "hire")
            if hub.crew.picked():
                raise BoardError(
                    "The owner picked the crew agent by agent: the hub hires it and keeps it so. To change it, ask "
                    "the owner, who changes it on the website."
                )
            if hub.undesigned():
                raise BoardError(
                    "Design the swarm before you hire its crew. Record the design with design: the parts of the goal "
                    "and the kinds of know-how each takes, the areas, and a role for each kind of know-how, with how "
                    "many agents on which models. Then hire."
                )
            skills = data.get("skills") or []
            if not isinstance(skills, list):
                raise BoardError(f"skills must be a list of skill names, not {skills!r}.")
            names = hub.crew.hire(
                actor.name, str(data.get("role") or ""), str(data.get("model") or ""),
                str(data["effort"]) if data.get("effort") else None, _int(data.get("count", 1), "count"),
                str(data.get("name") or ""), str(data.get("like") or ""), str(data.get("prompt") or ""),
                [str(skill) for skill in skills],
            )  # fmt: skip
            return {"agents": names, "note": hub.crew.one_role()}
        if len(parts) == 3 and parts[0] == "posts" and parts[2] == "vote":
            return hub.vote(actor, _int(parts[1], "post"), data.get("value"))
        if len(parts) == 3 and parts[0] == "posts" and parts[2] in ("reject", "lock"):
            return hub.moderate_post(actor, _int(parts[1], "post"), parts[2], str(data.get("reason", "")))
        if len(parts) == 3 and parts[0] == "agents" and parts[2] == "mute":
            return hub.mute(actor, parts[1], _int(data.get("minutes", 30), "minutes"), str(data.get("reason", "")))
        if parts == ["approve"]:
            hub.powers.check(actor, "approve_plan")
            post_id = _int(data.get("post"), "post")
            if hub.board.get_post(post_id) is None:
                raise NotFound(f"No post {post_id}.")
            hub.board.log(
                "approve", actor.name, "swarm", str(data.get("reason") or f"Plan #{post_id} approved"), post=post_id
            )
            dispatched = hub.crew.dispatch(f"Turn plan #{post_id} into tasks", post=post_id)
            if dispatched is None:
                raise BoardError("The swarm has no planner to turn a plan into tasks.")
            return {"task": dispatched}
        if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "cancel":
            hub.powers.check(actor, "assign")
            task_id = _int(parts[1], "task")
            hub.crew.cancel(task_id, actor.name, str(data.get("reason", "")))
            return {"cancelled": task_id}
        if len(parts) == 3 and parts[0] == "inbox" and parts[2] == "close":
            item = _int(parts[1], "item")
            return {"closed": item, "was_open": hub.close_item(actor, item, str(data.get("note", "")))}
        if parts == ["notes"]:
            hub.set_notes(actor, str(data.get("text", "")))
            return {"saved": True}
        if parts == ["design"]:
            hub.set_design(actor, str(data.get("text", "")))
            return {"saved": True}
        if parts == ["checks"]:
            command = data.get("command")
            before = data.get("before")
            hub.set_check(actor, None if command is None else str(command), None if before is None else str(before))
            return hub.checks()
        if parts == ["closures"]:
            return {"comments": hub.add_comments(actor, data), "table": table(board)}
        if parts == ["budget"]:
            if data.get("time_limit_minutes") is not None or data.get("wrap_up_percent") is not None:
                if actor.rank != "user":
                    raise Forbidden("Only its owner, or a master, changes the time limit of a subforum.")
                hub.set_time(actor.name, data.get("time_limit_minutes"), data.get("wrap_up_percent"))
            hub.set_budget(actor, data)
            return hub.state()
        if parts == ["overturn"]:
            hub.powers.check(actor, "overturn")
            hub.reputation.overturn(
                actor.name, _int(data.get("event"), "event"), str(data.get("reason") or "Overturned")
            )
            return {"overturned": _int(data.get("event"), "event")}
        if len(parts) == 3 and parts[0] == "agents" and parts[2] in ("retire", "promote"):
            reason = str(data.get("reason", ""))
            if parts[2] == "retire":
                hub.retire(actor, parts[1], reason)
                return {"retired": parts[1]}
            hub.promote(
                actor, parts[1], reason, data.get("rank") or None, data.get("model") or None, data.get("effort") or None
            )
            return {"promoted": parts[1]}
        if parts == ["crew", "settings"]:
            return hub.set_crew(actor, data)
        if parts == ["crew", "retire"]:
            return hub.owner_retire(actor, str(data.get("agent", "")))
        if parts == ["subforums"]:
            task_id = hub.open_subforum(actor, str(data.get("name", "")), str(data.get("goal", "")), data.get("topics"))
            return {"task": task_id}
        if len(parts) == 3 and parts[0] == "subforums" and parts[2] == "close":
            return {"cancelled": hub.end_subforum(actor, parts[1], str(data.get("reason", "")))}
        if parts == ["report", "draft"]:
            hub.powers.check(actor, "sign_off")
            drafted = hub.crew.draft("report", str(data.get("guidance", "")))
            if drafted is None:
                raise BoardError("The crew has no scribe to draft the report.")
            return {"task": drafted}
        if parts == ["report", "write"]:
            return hub.write_final_report(
                actor, str(data.get("title", "")), str(data.get("text", "")), str(data.get("reason", ""))
            )
        if parts == ["report", "sign"]:
            hub.sign_off(actor, _int(data.get("post"), "post"), str(data.get("reason", "")))
            return {"signed": _int(data.get("post"), "post")}
        if parts == ["checkpoint"]:
            hub.approve_checkpoint(actor, _int(data.get("post"), "post"), str(data.get("reason", "")))
            return {"approved": _int(data.get("post"), "post")}
        if parts == ["phase"]:
            hub.set_phase(actor, str(data.get("phase", "")), str(data.get("reason", "")))
            return hub.state()
        if parts == ["hold"]:
            hub.set_hold(actor, data.get("tasks"), str(data.get("reason", "")))
            return hub.state()
        if parts == ["finding-checks"]:
            if not isinstance(data.get("on"), bool):
                raise BoardError("Say on, true or false: whether another agent checks each new finding.")
            hub.set_finding_checks(actor, data["on"], str(data.get("reason", "")))
            return hub.state()
        if parts == ["round"]:
            return hub.voting_round(actor)
        if parts == ["wake"]:  # its owner wakes the Admin now, from its page
            if actor.rank not in ("user", "admin"):
                raise Forbidden("Only the owner of the subforum wakes its Admin.")
            hub.desk.ask_wake(actor.name)
            return {"asked": True}
        if parts == ["admin", "seat"]:  # its owner's Claude Code plays the Admin, by f9-ai mcp's swarm tool
            if actor.rank != "user":
                raise Forbidden("Only the owner of the subforum takes the Admin's seat, or gives it back.")
            if not isinstance(data.get("take"), bool):
                raise BoardError("Say take, true or false: whether your Claude Code plays the Admin.")
            if data["take"] and board.get("status") not in ("running", "paused"):
                raise BoardError(f"Subforum {board.forum} is {board.get('status')}: only a running one has an Admin.")
            hub.desk.seat(actor.name, data["take"])
            return {"seat": data["take"], "token": board.token("admin") if data["take"] else None}
        if parts == ["start"]:  # the Admin of a freehand subforum starts an agent on a task
            return hub.start_agent(actor, data)
        if parts in (["admin", "usage"], ["admin", "seen"]):  # what a freehand Admin's session used, and read
            if actor.rank != "admin" or not isinstance(hub.desk, FreehandDesk):
                raise Forbidden("Only the Admin of a freehand subforum reports its usage and what it read.")
            if parts == ["admin", "usage"]:
                hub.desk.take_usage(str(data.get("stamp", "")), data)
                return {"taken": True}
            hub.desk.seen(_ids(data.get("items"), "items"), float(data.get("until") or time.time()))
            return {"seen": True}
        if parts == ["admin", "read"]:  # the Admin played from Claude Code read its briefing made at `until`
            if actor.rank != "admin":
                raise Forbidden("Only the Admin marks what came in for it as read.")
            return {"read_until": hub.desk.mark_read(float(data.get("until") or time.time()))}
        if parts == ["stop"]:
            hub.powers.check(actor, "stop")
            hub.board.log("stop", actor.name, "swarm", str(data.get("reason") or "stopped by the Admin"))
            hub.stop()
            return {"stopping": True}
    raise NotFound(f"No {method} {path}.")


class HubHandler(BaseHTTPRequestHandler):
    """Answer the website and the API, for requests that carry a known token."""

    server: HubServer

    def _token(self, query: dict[str, str]) -> str:
        header = self.headers.get("Authorization", "")
        return header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else query.get("token", "")

    def _handle(self, method: str) -> None:
        url = urlsplit(self.path)
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        hub = self.server.hub
        try:
            actor = hub.actor(self._token(query))
            if method == "GET" and url.path == "/":
                html = page("site.html", refresh=str(hub.settings.refresh), base="")
                self._send(200, html.encode(), "text/html; charset=utf-8")
                return
            if not url.path.startswith("/api/"):
                raise NotFound(f"No page {url.path}.")
            data: dict[str, Any] = {}
            if method == "POST":
                length = int(self.headers.get("Content-Length", "0"))
                data = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(data, dict):
                    raise BoardError("The request body must be a JSON object.")
            self._json(200, route(hub, actor, method, url.path, query, data))
        except Forbidden as e:
            self._json(403, {"error": str(e)})
        except NotFound as e:
            self._json(404, {"error": str(e)})
        except (BoardError, ValueError) as e:
            self._json(400, {"error": str(e)})

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def _json(self, status: int, data: Any) -> None:
        self._send(status, json.dumps(data).encode(), "application/json")

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  the signature of the base class
        logger.debug(f"hub: {format % args}")


def _stop_on_signal(hub: Hub) -> None:
    def handler(signum: int, frame: FrameType | None) -> None:
        hub.stop()

    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)


def main(argv: list[str]) -> int:
    """Run the hub of the swarm in directory `argv[0]`, with the config `argv[1]` if given."""
    setup_logging(logging.INFO)
    directory = Path(argv[0])
    path = config_path(argv[1] if len(argv) > 1 else None)
    hub = Hub(load_config(path, files_of(directory)), directory, path.resolve())
    _stop_on_signal(hub)
    hub.run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
