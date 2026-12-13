"""The hub of a subforum: its board, every call checked against the caller's powers, the meters of the GPUs and the
spending, its Admin's session and the agents the Admin starts.

Plain code, no model. In the F9 AI daemon, one hub runs each subforum, on its part of the one board, and the
runners of the users run its processes. On its own, a hub is a process that binds to 127.0.0.1 and knows its
callers by token: the Admin's is in a file only its owner can read, the viewer's is in the website's URL, and
agents get theirs when they start.
"""

import getpass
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
from f9_ai.compute.embed import embed, embedding_model
from f9_ai.compute.hosts import Host, HostState, HostUnavailable, LocalModel, host_report, model_power
from f9_ai.config import CREW_KEYS, Config, config_path, load_config, parse_crew
from f9_ai.gitlab import GitLabError, gitlab_tools
from f9_ai.log import logger, setup_logging
from f9_ai.swarm.admin import Desk
from f9_ai.swarm.board import (
    ADMIN_TYPES,
    AGENT_TYPES,
    OVER,
    REPORT_TYPES,
    USER_TYPES,
    Board,
    BoardError,
    mentioned,
    ref_of,
    task_ref,
)
from f9_ai.swarm.branches import (
    CONFLICT,
    branch_of,
    integration_tree,
    merge,
    merged,
    remove_worktrees,
    start_integration,
    tidy,
)
from f9_ai.swarm.cds import CdsError, cds_tools
from f9_ai.swarm.crew import Crew, efforts_of
from f9_ai.swarm.executor import Executor
from f9_ai.swarm.indico import IndicoError, indico_tools
from f9_ai.swarm.lifecycle import OVER_GRACE, check_time, discard, files_of, time_left
from f9_ai.swarm.merges import Merges
from f9_ai.swarm.powers import READERS, Actor, Forbidden
from f9_ai.swarm.specs import RESERVED, CrewFile, seats
from f9_ai.swarm.timeline import timeline
from f9_ai.web import page

TYPES_OF_RANK = {"admin": ADMIN_TYPES, "agent": AGENT_TYPES, "user": USER_TYPES}
WAKE_TIMEOUT = 120.0  # seconds a stopping hub waits for the Admin's session to end
MERGE_WAIT = 20.0  # seconds a decision waits for the merges of the work it accepts before it answers
MERGE_DRAIN = 600.0  # seconds a stopping hub waits for the merges still to do
WORDS_SCORE = 0.25  # what matching the words of a search adds to a post's closeness in meaning, from 0 to 1
EXCERPT = 400  # characters of a message to the Admin in the item of its inbox
LIST_DETAIL = 10000  # characters of a task's detail in the list of tasks, which the website loads at every update
NAMED = re.compile(r"(?<![\w/])(?<!task )#(\d+)", re.IGNORECASE)  # a post named by its number, not a task
TASK_TO = re.compile(r"(?:t|task\s*)(\d+)", re.IGNORECASE)  # a message to a task, by its number
NAMED_MOST = 8  # posts named in a post whose titles come with it
# The events of a crew's history: its starts and retirements, the changes of its crew, and what F9 AI's masters did
# to the subforum; the latest so many.
CREW_EVENTS = ("hire", "retire", "crew", "master")
CREW_HISTORY = 200


def crew_options(config: Config, supply: dict[str, dict[str, Any]] | None) -> dict[str, Any]:
    """Return what a crew may be picked from, for the website: the models agents run on with their efforts and prices,
    what the pool has of each, and the crew it suggests.
    """
    models = []
    for model in config.models.values():
        if isinstance(model, LocalModel) and model.kind != "chat":
            continue
        price = [model.input_usd, model.output_usd] if isinstance(model, ClaudeModel) else None
        models.append({"name": model.name, "backend": model.backend, "family": model.family,
                       "efforts": efforts_of(model), "effort": model.effort, "price": price})  # fmt: skip
    return {"models": models, "supply": supply, "suggested": suggested_crew(config.models, supply)}


def check_crew(data: dict[str, Any], config: Config) -> tuple[dict[str, Any], CrewFile]:
    """Return the crew settings `data`, checked, and the crew they make: the Admin's model, a Claude one, as the Admin
    is a Claude Code session, and the models of the pool it starts agents on.
    """
    if not isinstance(data, dict):
        raise BoardError("A crew is an object with the Admin's model and the models of its pool.")
    unknown = sorted(set(data) - CREW_KEYS)
    if unknown:
        raise BoardError(f"A crew has admin and models, not {', '.join(unknown)}.")
    admin = data.get("admin") or None
    if not isinstance(admin, dict) or not admin.get("model"):
        raise BoardError("Pick the Admin's model: every crew has an Admin, a Claude Code session.")
    if not isinstance(config.models.get(str(admin["model"])), ClaudeModel):
        raise BoardError(f"The Admin is a Claude Code session: give it a Claude model, not {admin['model']}.")
    settings = {
        "admin": {"model": str(admin["model"]), "effort": str(admin.get("effort") or "") or None},
        "models": data.get("models") or [],
    }
    try:
        crew = crew_of(settings, config.models)
    except ValueError as e:
        raise BoardError(str(e)) from e
    if not crew.models:
        raise BoardError("Pick at least one model the Admin may start agents on.")
    return settings, crew


def stopped(name: str, supply: dict[str, dict[str, Any]] | None) -> str | None:
    """Return why no agent runs on model `name` until F9 AI's masters or users change something, as the pool's
    `supply` says, None when agents may: the masters' budget gives it none, nobody pledges it, or no pc serves it.
    Without `supply`, on a swarm of your own, your accounts give every model.
    """
    found = (supply or {}).get(name)
    if found is None or (found.get("agents") and found.get("users")):
        return None
    return str(found.get("why") or ("nobody pledges it" if not found.get("users") else "no pc serves it"))


def crew_text(settings: dict[str, Any]) -> str:
    """Return the crew of `settings` in a line: the Admin's model, and the models of the pool."""
    entries = []
    for entry in settings["models"]:
        if isinstance(entry, str):
            entries.append({"local": "the local models", "all": "every model of F9 AI"}.get(entry, entry))
        else:
            cap = f" x{entry['agents']}" if entry.get("agents") else ""
            entries.append(f"{entry['model']}{cap}")
    return f"the Admin on {settings['admin']['model']}, agents on " + ", ".join(entries)


def suggested_crew(models: dict[str, Any], supply: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Return the crew the website offers a subforum that has none yet: an Admin on the most expensive Claude model,
    and a pool of the local models and two agents on the cheapest Claude model that agents run on, as the pool's
    `supply` says.
    """
    claude = sorted((model for model in models.values() if isinstance(model, ClaudeModel)), key=lambda m: m.input_usd)
    pool: list[Any] = ["local"]
    runs = [model for model in claude if stopped(model.name, supply) is None]
    if runs:
        pool.append({"model": runs[0].name, "agents": 2})
    admin = {"model": claude[-1].name, "effort": None} if claude else None
    return {"admin": admin, "models": pool}


def crew_of(settings: dict[str, Any], models: dict[str, Any]) -> CrewFile:
    """Return the crew of a subforum's settings: its Admin's model, and the models the Admin may start agents on."""
    return parse_crew({"admin": settings.get("admin") or None, "models": settings.get("models") or []}, models)


def kept_crew(settings: dict[str, Any], models: dict[str, Any]) -> dict[str, Any]:
    """Return a subforum's crew settings, as stored, without the models that left the config since: no pc serves
    them any more. An Admin whose model left has none.
    """
    admin = settings.get("admin") or None
    if not isinstance(admin, dict) or admin.get("model") not in models:
        admin = None
    pool = [
        entry
        for entry in settings.get("models") or []
        if entry in ("local", "all") or (entry if isinstance(entry, str) else entry.get("model")) in models
    ]
    return {"admin": admin, "models": pool}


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


def with_names(board: Board, posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return `posts` with the titles of the posts each names by number in its title or body, as `named`: a reader
    knows what #12 is without opening it.
    """
    found = []
    for post in posts:
        named: dict[str, str] = {}
        for match in NAMED.finditer(f"{post['title']} {post['body']}"):
            number = int(match.group(1))
            if number == post["id"] or str(number) in named or len(named) >= NAMED_MOST:
                continue
            other = board.get_post(number)
            if other is not None:
                named[str(number)] = other["title"]
        found.append({**post, "named": named})
    return found


def _refs(values: Any) -> list[int]:
    """Return the posts a post cites, of its subforum, by their numbers."""
    if values is None:
        return []
    if not isinstance(values, list):
        raise BoardError("refs must be a list of the posts it builds on, such as [12, 15].")
    return [ref_of(value) for value in values]


class Hub:
    """One subforum: its board, its powers, its Admin, its agents and its meters."""

    def __init__(
        self,
        config: Config,
        directory: Path,
        config_file: Path,
        executor: Executor | None = None,
        board: Board | None = None,
    ) -> None:
        self.config = config
        self._atlas: AtlasTools | None = None  # a session with ATLAS Search, on a swarm of your own, with your token
        self.settings = config.swarm
        self.directory = directory
        settings = self.settings
        if board is None:
            board = Board(directory / "swarm.db", settings.title_chars, settings.body_chars, settings.admin_body_chars)
        self.board = board
        self.swarm = directory.name
        self.hosts: list[Host] = []
        for host in config.make_hosts():
            if host.name not in self.settings.skip_hosts:
                self.hosts.append(host)
        self._hosts_report: list[dict[str, Any]] = []
        self._stopping = threading.Event()
        self._merging = threading.Lock()  # one merge into the integration branch at a time
        self._deciding = threading.Lock()  # one decision at a time: one made again sees the first
        self._last_meter = time.time()
        self.crew = Crew(config, self.board, directory, config_file, executor)
        self.config_file = config_file
        self.desk = Desk(config, self.board, directory, self.crew)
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
        """Return the tools of `service`, atlas, indico, gitlab or cds, with the token of the user this hub runs as, on
        a swarm of your own: None when they added none, and on the daemon's hubs, whose agents' calls the daemon
        passes to the runner of the subforum's owner itself.
        """
        if service not in ("atlas", "indico", "gitlab", "cds"):
            raise NotFound(f"No service {service}: atlas, indico, gitlab or cds.")
        if self.crew.executor.atlas() is not None:  # the daemon's hub: the daemon answers, never here
            return None
        if service == "indico":
            return indico_tools(self.config.indico, self.config.cern.private())
        if service == "gitlab":
            return gitlab_tools(self.config.gitlab, self.config.cern.private())
        if service == "cds":
            return cds_tools(self.config.cds, self.config.cern)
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
        """Return the goal, status, caps, spend and counts of the swarm."""
        board = self.board
        goal = board.get("goal_post")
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
            "spend": board.spend(),
            "tasks": board.task_counts(),
            "agents": len(self.crew.agents()),
            "inbox": len(board.inbox()),
            "messages_waiting": len(board.waiting_messages()),
            "external": board.get("external") == "1",  # anyone of the swarm may message its Admin, from outside
            "crew_set": bool(board.get("crew") or self.config.crew.models or self.config.crew.admin),
            "topics": board.topics(limit=15),
            "version": board.version,
            "refresh": self.settings.refresh,
            "integration": board.get("integration") or "",
            "atlas": self.crew.owner_atlas(),  # whether its agents may read ATLAS Search, through the owner's runner
        }

    # Writes, each checked against the caller's powers.

    def post(self, actor: Actor, data: dict[str, Any], report: bool = False) -> int:
        """Add a post for `actor` and return its id: of the types of its rank, or of an agent's `report` of its task,
        which the crew posts.
        """
        actor.check("post")
        kind = str(data.get("type", ""))
        allowed = REPORT_TYPES if report else TYPES_OF_RANK.get(actor.rank, ())
        if kind not in allowed:
            raise Forbidden(
                f"{actor.name} ({actor.rank}) may post {', '.join(allowed)}, not {kind or 'nothing'}. A reply is a "
                "post of one of these types with reply_to."
            )
        status = self.board.actor(actor.name)
        if status is not None and status["status"] == "retired":
            raise Forbidden(f"{actor.name} is retired.")
        reply_to = None if data.get("reply_to") is None else ref_of(data["reply_to"])
        title = str(data.get("title", ""))
        body = str(data.get("body", ""))
        if actor.rank == "agent" and not report:
            self.crew.plain_title(actor.name, data.get("task"), title)
        post_id = self.board.post(
            actor.name,
            kind,
            title,
            body,
            reply_to=reply_to,
            refs=_refs(data.get("refs")),
            task=None if data.get("task") is None else _int(data["task"], "task"),
            topics=data.get("topics"),
        )
        # What needs the Admin comes in for it: its owner's comments first of all.
        if actor.rank == "user":
            self.board.raise_item("user", f"{actor.name}, the owner: {title}", post=post_id)
        elif actor.rank != "admin" and "admin" in mentioned(f"{title} {body}"):
            self.board.raise_item(kind if kind == "blocker" else "mention", f"{actor.name}: {title}", post=post_id)
        return post_id

    def set_goal(self, actor: Actor, text: str, title: str = "") -> int:
        """Post `text` as the goal of the swarm, under `title` if given, and return the post: the Admin's at the start,
        or its owner's new goal, which comes in for the Admin.
        """
        actor.check("goal")
        if not text.strip():
            raise BoardError("Describe the goal: what the subforum should achieve, and what done means.")
        title = " ".join(title.split())
        if len(title) > self.settings.title_chars:
            raise BoardError(f"The title has {len(title)} characters, the limit is {self.settings.title_chars}.")
        post_id = self.board.post(actor.name, "goal", title or text[: self.settings.title_chars], body=text, whole=True)
        self.board.set("goal_post", str(post_id))
        self.board.set("goal", f"{title}\n\n{text}" if title else text)
        if actor.rank == "user":
            self.board.raise_item(
                "goal",
                f"{actor.name}, the owner, changed the goal in #{post_id}: read it with read_post.",
                post=post_id,
            )
        return post_id

    def crew_settings(self, actor: Actor) -> dict[str, Any]:
        """Return the crew of the swarm, for the website: what it may be picked from, how its owner picked it, the
        models of the pool, and the agents it has.
        """
        admin = self.config.crew.admin
        offers = []
        for offer in self.crew.offers():
            offers.append({"model": offer.model, "effort": offer.effort, "agents": offer.agents})
        agents = []
        for agent in self.crew.agents():
            agents.append({key: agent[key] for key in ("name", "model", "effort", "status", "task")})
        return {
            **crew_options(self.config, self.crew.executor.supply()),
            "settings": json.loads(self.board.get("crew") or "null"),
            "admin": {"model": admin.model, "effort": admin.effort} if admin else None,
            "offers": offers,
            "agents": agents,
            "owner": self.board.get("owner"),
            "editable": actor.rank == "user",
        }

    def set_crew(self, actor: Actor, data: dict[str, Any]) -> dict[str, Any]:
        """Set the crew of the swarm, as its owner: the Admin's model, and the models of the pool its Admin starts
        agents on. Return it as `crew_settings`.
        """
        if actor.rank != "user":
            raise Forbidden("Only the owner of the subforum sets its crew, on its website.")
        settings, crew = check_crew(data, self.config)
        self.board.set("crew", json.dumps(settings))
        self.crew.set_crew(crew)
        self.board.log("crew", actor.name, "swarm", f"The crew is set: {crew_text(settings)}.")
        return self.crew_settings(actor)

    def message(self, actor: Actor, data: dict[str, Any]) -> int:
        """Send a direct message from `actor` and return its id: to an agent by its name or its task's number, to the
        Admin, or from the Admin to all. A message to an agent waits for its answer, which it sends before it reports,
        unless it answers one itself: one that names it with `reply_to`, or the next message back to an agent whose
        messages wait for the sender's answer.
        """
        actor.check("message")
        recipient = str(data.get("to", "")).strip()
        number = TASK_TO.fullmatch(recipient)
        if number is not None and self.board.actor(recipient) is None:
            task = self.board.get_task(int(number.group(1)))
            if task is None:
                raise BoardError(f"There is no task {task_ref(number.group(1))}.")
            recipient = str(task["assignee"])
        if recipient == "all" and actor.rank != "admin":
            raise Forbidden("Only the Admin writes to all the agents at once.")
        found = None if recipient in ("all", "admin") else self.board.actor(recipient)
        if recipient not in ("all", "admin") and found is None:
            raise BoardError(f"There is no agent called {recipient or 'nobody'}.")
        if found is not None and found["status"] == "retired":  # it reads none: its sender hears so at once
            raise BoardError(f"{recipient} is retired and no longer exists: no message reaches it.")
        if recipient == actor.name:
            raise BoardError("A message goes to another agent.")
        reply_to = None
        if data.get("reply_to"):
            reply_to = _int(data["reply_to"], "reply_to")
            answered = self.board.get_message(reply_to)
            if answered is None or answered["sender"] != recipient or answered["recipient"] != actor.name:
                raise BoardError(f"Message #{reply_to} is no message of {recipient} to you.")
        else:
            waiting = [found for found in self.board.waiting_messages(actor.name) if found["sender"] == recipient]
            if waiting:
                reply_to = int(waiting[-1]["id"])  # its answer to the latest of them
        sent = self.board.message(actor.name, recipient, str(data.get("body", "")), reply_to=reply_to)
        if recipient == "admin":
            # A message to the Admin comes in for it, and its answer, or its next message back, closes it.
            answers = f", answering your #{reply_to}" if reply_to else ""
            text = " ".join(str(data.get("body", "")).split())
            self.board.raise_item("message", f"#{sent} from {actor.name}{answers}: {text}"[:EXCERPT], agent=actor.name)
        elif actor.rank == "admin":
            for item in self.board.inbox():
                if item["kind"] == "message" and item["agent"] == recipient:
                    self.board.resolve(item["id"], f"answered in message #{sent}")
        return sent

    def guest_name(self, user: str) -> str:
        """Return the name of user `user` on this board as a guest, who talks to its Admin from outside the website:
        their own, unless the hub, an agent or its owner has it.
        """
        found = self.board.actor(user)
        if user in RESERVED or (found is not None and found["rank"] != "guest"):
            return f"guest-{user}"
        return user

    def talk(self, actor: Actor, text: str) -> int:
        """Send the message of `actor`, from outside the website, to the Admin, and return its id: it comes in for the
        Admin, and its answer goes back to `actor` as a message. A guest, a user of the swarm who does not own the
        subforum, joins its board to talk.
        """
        if not text.strip():
            raise BoardError("A message to the Admin needs a text.")
        if actor.rank == "guest" and self.board.actor(actor.name) is None:
            self.board.add_actor(actor.name, "guest")
        sent = self.board.message(actor.name, "admin", text)
        excerpt = " ".join(text.split())
        subject = f"#{sent} from {actor.name}, from outside the website: {excerpt}"[:EXCERPT]
        self.board.raise_item("message", subject, agent=actor.name)
        return sent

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

    def search(self, query: str, topic: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Return the posts of the swarm's board that match search `query`, the best first: those closest in meaning,
        by the board's vectors, and those with its words, which count for more when they are also close; of topic
        `topic` alone if given.
        """
        found = self.board.search(query, limit=limit, topic=topic)
        vectors = self.embed([query], query=True) if query.strip() else None
        if not vectors:
            return found
        posts = {int(post["id"]): post for post in found}
        score = dict.fromkeys(posts, WORDS_SCORE)
        for post, similarity in self.board.nearest_posts(vectors[0], 2 * limit):
            if topic and topic not in post["topics"]:
                continue
            posts.setdefault(int(post["id"]), post)
            score[int(post["id"])] = score.get(int(post["id"]), 0.0) + similarity
        return sorted(posts.values(), key=lambda post: -score[int(post["id"])])[:limit]

    # The Admin's decisions on the agents' results.

    def decide(self, actor: Actor, data: dict[str, Any]) -> list[int]:
        """Accept or reject results, with a reason, and return the decision posts."""
        if actor.rank != "admin":
            raise Forbidden("Only the Admin accepts or rejects results.")
        verdict = str(data.get("verdict", ""))
        if verdict not in ("accepted", "rejected"):
            raise BoardError(f"A decision accepts or rejects, not {verdict or 'nothing'}.")
        reason = str(data.get("reason", "")).strip()
        if not reason:
            raise BoardError("Every decision needs a reason.")
        posts = _ids(data.get("posts"), "posts")
        with self._deciding:
            decisions, accepted = self._settle(posts, verdict, reason)
        if accepted:
            self.merges.wait(MERGE_WAIT, accepted)
        return decisions

    def _settle(self, posts: list[int], verdict: str, reason: str) -> tuple[list[int], list[int]]:
        """Decide results `posts` with `verdict` for `reason`, and return the decision posts and the accepted results
        whose work merges now. A result decided so already keeps its decision, as after a call that timed out but
        went in. The work of an accepted one merges after that of the decisions before it.
        """
        decisions = []
        accepted = []
        for post_id in posts:
            post = self.board.get_post(post_id)
            if post is None or post["task"] is None or post["type"] not in REPORT_TYPES:
                raise BoardError(f"Post {post_id} is no result of an agent's task.")
            if post["verdict"] == verdict:
                earlier = None
                for reply in self.board.thread(post["thread"]):
                    if reply["type"] == "decision" and reply["parent"] == post_id:
                        earlier = reply["id"]
                if earlier is not None:
                    decisions.append(earlier)
                    continue
            self.board.set_verdict(post_id, verdict)
            title = f"{verdict.capitalize()}: {post['title']}"[: self.settings.title_chars]
            decisions.append(self.board.post("admin", "decision", title, body=reason, reply_to=post_id))
            if verdict == "accepted":
                self.merges.add(post_id, "admin")
                accepted.append(post_id)
            self.board.resolve_post(post_id, f"{verdict} by the Admin")
        return decisions, accepted

    def merge_accepted(self, job: dict[str, Any]) -> None:
        """Merge the work of the result that `job` names into the integration branch, as `Merges` does after its
        acceptance, in turn.
        """
        post = self.board.get_post(int(job["post"]))
        if post is None or post["verdict"] != "accepted":
            return  # decided otherwise since
        task = self.board.get_task(post["task"]) if post["task"] is not None else None
        if task is not None:
            self.integrate(post, task)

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

    def integrate(self, post: dict[str, Any], task: dict[str, Any]) -> None:
        """Merge the work of `task`, whose result `post` the Admin accepted, into the integration branch. Work that
        conflicts comes in for the Admin, which may start an agent to merge it. What changed the worktree of the
        integration branch itself, such as a script an agent that reads ran there, is kept as a patch and undone
        first: it would stop every merge.
        """
        if not self.board.get("integration"):
            return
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
            branch = branch_of(workdir, self.directory, task)
            if branch is None or merged(workdir, branch, integration):
                return  # no work of its own, or merged already
            message = f"Accepted #{post['id']}: {post['title']}"
            failed = merge(tree, branch, message)
            if failed is None:
                self.board.log("merge", "hub", "swarm", f"Merged {branch} into {integration}: {message}.")
            elif failed != CONFLICT:  # no conflict to resolve: nobody can do more about it
                self.board.log("merge", "hub", "swarm", f"Merging {branch} into {integration} failed: {failed}")
            else:
                subject = f"The work of #{post['id']} on {branch} conflicts with the integration branch {integration}."
                self.board.raise_item("conflict", subject, post=post["id"])
                self.board.log("merge", "hub", "swarm", subject)

    def set_notes(self, actor: Actor, text: str) -> None:
        """Replace the Admin's notes, which a session of its that starts again begins with."""
        if actor.rank != "admin":
            raise Forbidden("Only the Admin keeps notes.")
        if len(text) > self.settings.admin_body_chars:
            raise BoardError(f"The notes have {len(text)} characters, the limit is {self.settings.admin_body_chars}.")
        self.board.set("admin_notes", text.strip())

    def admin(self) -> dict[str, Any]:
        """Return whether the Admin's session runs now, and waits, how its last one went, and the first message of a
        session that would start now.
        """
        last = self.board.get("last_wake")
        return {
            "awake": self.desk.awake,
            "waits": self.desk.waits,
            "last_wake": json.loads(last) if last else None,
            "briefing": self.desk.briefing_now(),
        }

    # The agents.

    def start_agent(self, actor: Actor, data: dict[str, Any]) -> dict[str, Any]:
        """Start an agent on a task the Admin writes, on a model of the pool at an effort of its, and return the
        agent, the task and its turns, tokens and minutes: a new agent for each task, under the name the Admin gives
        it, which retires once the task is over. Its limits are the config's, but those the Admin gives it.
        """
        if actor.rank != "admin":
            raise Forbidden("Only the Admin starts agents.")
        title = " ".join(str(data.get("title", "")).split())
        detail = str(data.get("task", "")).strip()
        named = str(data.get("name", "")).strip()
        if not title or not detail:
            raise BoardError("Give the task a title, and say what to do and what to report.")
        if not named:
            raise BoardError("Name the agent: a word or two for what it does, such as nan-hunter.")
        if len(title) > self.settings.title_chars:
            raise BoardError(f"The title has {len(title)} characters, the limit is {self.settings.title_chars}.")
        limits: dict[str, float] = {}  # those of the config's that the Admin changed
        for key, field in (("turns", "max_turns"), ("tokens", "task_tokens"), ("minutes", "task_minutes")):
            if data.get(key) in (None, ""):
                continue
            limits[field] = _int(data[key], key)
            if limits[field] < 1:
                raise BoardError(f"{key} must be at least 1, got {data[key]!r}.")
        effort = str(data.get("effort") or "").strip() or None
        model = str(data.get("model", "")).strip()
        name = self.crew.hire(actor.name, named, model, effort, limits)
        task = self.board.add_task(title, detail, name)
        spec = self.crew.spec_of(name)
        return {
            "agent": name, "task": task, "turns": spec.max_turns, "tokens": spec.task_tokens,
            "minutes": spec.task_minutes,
        }  # fmt: skip

    def owner_retire(self, actor: Actor, name: str) -> dict[str, Any]:
        """Retire agent `name` for the owner of the subforum, from its website: it stops its task. Return the crew as
        `crew_settings` does.
        """
        if actor.rank != "user":
            raise Forbidden("Only the owner of the subforum retires its agents on its website.")
        self.retire(actor.name, name, f"Its owner, {actor.name}, retired it.")
        return self.crew_settings(actor)

    def retire(self, by: str, name: str, reason: str) -> None:
        """Retire agent `name` for `by`: it stops its task, and the senders of the messages that wait for its answer
        hear that it no longer exists.
        """
        found = self.board.actor(name)
        if found is None or found["rank"] != "agent":
            raise NotFound(f"No agent {name} of the crew.")
        if found["status"] == "retired":
            raise BoardError(f"{name} is retired already.")
        task = self.board.get_task(int(found["task"])) if found["task"] is not None else None
        if task is not None and task["status"] not in OVER:
            self.crew.cancel(task["id"], by, f"{name} retires.")
        waiting = self.board.waiting_messages(name)  # which wait for nothing once it retires: their senders hear so
        self.board.set_status(name, "retired")
        self.board.log("retire", by, name, reason)
        for message in waiting:
            sender = self.board.actor(str(message["sender"]))
            if sender is None or sender["status"] == "retired":
                continue
            text = f"{name} retired before it answered your message #{message['id']}: it no longer exists."
            self.board.message("hub", str(message["sender"]), text, "notice")
            if sender["rank"] == "admin":  # which hears through what comes in for it
                self.board.raise_item("retired", text, agent=name)

    def retire_gone(self) -> None:
        """Retire the agents on a model that left the config, each once its task is over: no pc serves the model any
        more.
        """
        for actor in self.crew.agents():
            if actor["model"] not in self.config.models and actor["task"] is None:
                self.retire("hub", str(actor["name"]), f"Its model, {actor['model']}, left F9 AI's config.")

    def retire_done(self) -> None:
        """Retire each agent whose task is over: the Admin starts a new agent for a new task. One just started, whose
        task the Admin adds next, has none yet, and stays.
        """
        tasks = self.board.tasks()
        for actor in self.crew.agents():
            mine = [task for task in tasks if task["assignee"] == actor["name"]]
            if actor["task"] is None and mine and all(task["status"] in OVER for task in mine):
                self.retire("hub", str(actor["name"]), f"Its task {task_ref(mine[-1]['id'])} is over.")

    # The final report.

    def write_final_report(self, actor: Actor, title: str, text: str, reason: str) -> dict[str, Any]:
        """Post the final report that `actor`, the Admin, wrote in Markdown, and sign it off: it is written to the
        report file in the subforum's folder, whose path this returns with the post.
        """
        if actor.rank != "admin":
            raise Forbidden("Only the Admin writes the final report.")
        if not text.strip():
            raise BoardError("A final report needs its text.")
        title = " ".join(title.split())[: self.board.title_chars] or "Final report"
        post = self.board.post(actor.name, "report", title, text, whole=True)  # as long as the Admin wrote it
        self.board.set_verdict(post, "accepted")
        self.board.set("report_post", str(post))
        self.board.set("report_reason", reason.strip())
        self.board.log("sign_off", actor.name, "swarm", reason.strip() or "The final report.", post=post)
        self.write_report()
        return {"post": post, "path": str(self.report_file())}

    def report(self) -> str:
        """Return the final report as Markdown: the one the Admin signed off, else the accepted results."""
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
            lines += ["No report was signed off. The results the Admin accepted:", ""]
            for post in reversed(board.latest_posts(limit=500)):
                if post["verdict"] == "accepted" and post["type"] in REPORT_TYPES:
                    lines.append(f"- #{post['id']} {post['title']} ({post['author']})")
        # The measures of the session: its baseline for the cost plan.
        lines += ["", "## What it cost", ""]
        lines.append(
            f"{measures['accepted']} results accepted and {measures['rejected']} rejected; "
            + (f"${measures['usd_per_accepted']:g} and {measures['gpu_hours_per_accepted']:g} GPU-hours per accepted "
               "result." if measures["accepted"] else "none accepted.")
            + f" Waste, on failed or cancelled tasks: ${measures['waste']['usd']:g} and {measures['waste']['tokens']} tokens."
        )  # fmt: skip
        lines += ["", "| Agent | Tier | Dollars | Tokens | Tasks |", "|---|---|---|---|---|"]
        for row in measures["by_agent"]:
            lines.append(
                f"| {row['actor']} | {row['tier']} | {row['usd'] or 0:.4f} | {row['tokens'] or 0} | {row['tasks']} |"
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

    # The caps and the time.

    def set_budget(self, actor: Actor, data: dict[str, Any]) -> None:
        """Change the caps of the session's spend: 0 lifts one. Its Admin may, and its owner, on its website."""
        actor.check("caps")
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
        percent from which its Admin hears that the end comes, for `by`, its owner or a master of the swarm; None
        keeps one.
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
                self.board.raise_item("budget", f"The swarm is paused: {used:g} of {cap:g} {unit} used.")
                self.board.log("pause", "hub", "swarm", f"{kind} cap of {cap:g} reached")
            elif used >= self.settings.notify_at * cap and self.board.get(f"notified_{kind}") != str(cap):
                self.board.set(f"notified_{kind}", str(cap))
                self.board.raise_item("budget", f"{used:g} of {cap:g} {unit} used.")

    def check_time(self) -> None:
        """Tell the Admin once when the subforum reaches the wrap-up share of its time limit, and once when the limit
        is over. The hub closes the subforum OVER_GRACE minutes past its limit, if its Admin did not; one without a
        limit runs until its Admin, its owner or a master stops it.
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
        if found["phase"] == "wrap":
            subject = (
                f"{found['wrap_percent']:g}% of the time limit is used: {found['left']:.0f} of {found['limit']:.0f} "
                "minutes left."
            )
        else:
            subject = (
                f"The time is up: the time limit of {found['limit']:.0f} minutes is over. Write the final report with "
                f"write_report now, with what is done, and stop the swarm; the hub closes it {OVER_GRACE:g} minutes "
                "past the limit."
            )
        self.board.raise_item("time", subject)

    def check_limit(self) -> None:
        """Close the subforum OVER_GRACE minutes past its time limit, paused too, if its Admin did not stop it."""
        found = time_left(self.board)
        if found["phase"] == "over" and -found["left"] >= OVER_GRACE and not self.stopping:
            self.board.log(
                "stop", "hub", "swarm", f"{OVER_GRACE:g} minutes past its time limit of {found['limit']:g} minutes"
            )
            self.stop()

    def hosts_report(self) -> list[dict[str, Any]]:
        """Return the last host report of the meter."""
        return self._hosts_report

    def tick(self) -> None:
        """Do one round of the hub: meter, check the caps and the time, run the agents, and the Admin's session."""
        if self.shared or time.time() - self._last_meter >= self.settings.meter_every:  # the pool probes for it
            self.meter()
        self.check_caps()
        self.check_time()
        self.retire_gone()
        self.crew.check()
        self.crew.schedule()
        self.retire_done()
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
        """Stop the swarm's tasks and its Admin's session, and on its own its servers too, and archive the board; a
        subforum of the daemon keeps its part of the board, and the servers stay for the others, which stop when idle.
        """
        self.board.set("status", "stopped")
        self.board.set("closed", str(time.time()))
        self.crew.stop_all()
        self.desk.join(WAKE_TIMEOUT)  # their usage goes on the board before the board closes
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
        counts from now, and its Admin starts at once to go on with what they ask.
        """
        self.board.set("started", str(time.time()))
        self.board.set("closed", "")
        self.board.set("time_told", "")  # the wrap-up and the end of the new time are told again
        self.board.set("given_back", "")  # its new accepted work goes into its owner's checkout as it ends again
        self.board.log("reopen", by, "swarm", f"{by} wrote #{post} in the closed subforum", post=post)
        self.board.raise_item(
            "reopened",
            f"{by}, the owner, opened the subforum again with #{post}: it runs again, and its time limit, if it has "
            "one, counts from now. Do what they ask, then write a new final report and stop the swarm again.",
            post=post,
        )

    def begin(self) -> None:
        """Set the swarm running: its integration branch and the merges into it that an earlier hub left to do, and
        the tasks it left working.
        """
        self.board.set("status", "running")
        self.start_integration()
        self.merges.resume()
        self.crew.recover()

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


def read_ref(board: Board, ref: str) -> dict[str, Any]:
    """Return what an agent reads of post `ref` of its board, 12: its whole thread."""
    post = board.get_post(ref_of(ref))
    if post is None:
        raise NotFound(f"No post {ref}.")
    return {"posts": with_names(board, board.thread(int(post["thread"]))), "forum": post["forum"]}


def route(hub: Hub, actor: Actor, method: str, path: str, query: dict[str, str], data: dict[str, Any]) -> Any:
    """Answer one API call."""
    board = hub.board
    parts = path.strip("/").split("/")[1:]  # after "api"
    if parts[:1] == ["relay"] and len(parts) == 2:  # ATLAS Search, Indico, GitLab or CDS, on your own swarm, as you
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
        except (McpError, IndicoError, GitLabError, CdsError) as e:
            raise BoardError(str(e)) from None
    if method == "GET":
        if parts == ["state"]:
            return hub.state()
        if parts == ["threads"]:  # the board's threads, of one type if asked, and how many threads have each type
            topic = query.get("topic") or None
            return {
                "threads": board.threads(topic=topic, kind=query.get("type") or None),
                "types": board.thread_types(topic=topic),
            }
        if parts == ["topics"]:
            return board.topics()
        if len(parts) == 2 and parts[0] == "threads":
            posts = board.thread(_int(parts[1], "thread"))
            if not posts:
                raise NotFound(f"No thread {parts[1]}.")
            return with_names(board, posts)
        if len(parts) == 2 and parts[0] == "posts":
            post = board.get_post(ref_of(parts[1]))
            if post is None:
                raise NotFound(f"No post {parts[1]}.")
            return with_names(board, [post])[0]
        if parts == ["posts"]:
            return board.latest_posts(query.get("type"), _int(query.get("limit", 50), "limit"))
        if parts == ["search"]:  # of the swarm's own board: the boards of the others would be noise
            return hub.search(query.get("q", ""), topic=query.get("topic") or None)
        if parts == ["agents"]:
            return board.actors()
        if len(parts) == 2 and parts[0] == "agents":
            found = board.actor(parts[1])
            if found is None:
                raise NotFound(f"No agent {parts[1]}.")
            return {**found, "posts": board.posts_by(parts[1]), "events": board.events(parts[1])}
        if parts == ["tasks"]:
            listed = []
            for entry in board.tasks(query.get("status")):  # copies, each of its own
                if len(entry["detail"] or "") > LIST_DETAIL:
                    entry["detail"] = f"{entry['detail'][:LIST_DETAIL].rstrip()}\n\n(cut at {LIST_DETAIL} characters)"
                listed.append(entry)
            return listed
        if len(parts) == 2 and parts[0] == "tasks":
            task = board.get_task(_int(parts[1], "task"))
            if task is None:
                raise NotFound(f"No task {parts[1]}.")
            agent = board.actor(task["assignee"]) if task["assignee"] else None
            if agent is None or agent["rank"] != "agent":
                return task
            return {**task, "budget": hub.crew.budget(task["assignee"])}
        if parts == ["me"]:
            return board.actor(actor.name) or {}
        if parts in (["meter"], ["admin", "news"]):
            if actor.rank != "admin":
                raise Forbidden("Only the Admin reads its meter and what came in for it.")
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
            name = query.get("with") if actor.rank in READERS else actor.name
            if parts == ["conversations"]:
                return board.conversations(name)
            return board.messages(name, limit=_int(query.get("limit", 200), "limit"), other=query.get("and"))
        if parts == ["inbox"]:
            if actor.rank not in READERS:
                raise Forbidden("Only the Admin, its owner and the viewer read what came in for the Admin.")
            return board.inbox()
        if parts == ["admin"]:
            if actor.rank not in READERS:
                raise Forbidden("Only the Admin, its owner and the viewer read the Admin's briefing.")
            return hub.admin()
        if parts == ["crew", "settings"]:
            return hub.crew_settings(actor)
        if parts == ["crew", "history"]:  # who started, retired or changed whom, and why, for everyone who reads it
            return board.events_of(CREW_EVENTS, CREW_HISTORY)
        if parts == ["allocations"]:  # the pcs F9 AI's masters took out of models, which no agent starts on
            return {"out": hub.crew.executor.taken_out()}
        if len(parts) == 2 and parts[0] == "read":
            return read_ref(board, parts[1])
        if parts == ["report"]:  # the final report, and where its file is once signed off
            signed = bool(board.get("report_post"))
            return {"text": hub.report(), "signed": signed, "path": str(hub.report_file()) if signed else ""}
        if parts == ["spend"]:
            return board.spend()
        if parts == ["dashboard"]:
            return board.dashboard()
        if parts == ["timeline"]:  # for the Timeline tab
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
        if parts == ["decide"]:
            return {"decisions": hub.decide(actor, data)}
        if parts == ["heartbeat"]:
            return hub.crew.heartbeat(actor, data)
        if parts == ["report"]:
            actor.check("report")
            return hub.crew.report(actor, data, lambda who, fields: hub.post(who, fields, report=True))
        if parts == ["evidence"]:  # what the process of an agent measured as its attempt ended
            actor.check("report")
            return {"post": hub.crew.evidence(actor, data)}
        if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "cancel":
            if actor.rank != "admin":
                raise Forbidden("Only the Admin stops an agent's task.")
            task_id = _int(parts[1], "task")
            hub.crew.cancel(task_id, actor.name, str(data.get("reason", "")))
            return {"cancelled": task_id}
        if parts == ["notes"]:
            hub.set_notes(actor, str(data.get("text", "")))
            return {"saved": True}
        if parts == ["budget"]:
            if data.get("time_limit_minutes") is not None or data.get("wrap_up_percent") is not None:
                if actor.rank != "user":
                    raise Forbidden("Only its owner, or a master, changes the time limit of a subforum.")
                hub.set_time(actor.name, data.get("time_limit_minutes"), data.get("wrap_up_percent"))
            hub.set_budget(actor, data)
            return hub.state()
        if parts == ["crew", "settings"]:
            return hub.set_crew(actor, data)
        if parts == ["crew", "retire"]:
            return hub.owner_retire(actor, str(data.get("agent", "")))
        if parts == ["report", "write"]:
            return hub.write_final_report(
                actor, str(data.get("title", "")), str(data.get("text", "")), str(data.get("reason", ""))
            )
        if parts == ["wake"]:  # its owner has the Admin look now, from its page
            if actor.rank not in ("user", "admin"):
                raise Forbidden("Only the owner of the subforum wakes its Admin.")
            hub.desk.ask_wake(actor.name)
            return {"asked": True}
        if parts == ["start"]:  # the Admin starts an agent on a task
            return hub.start_agent(actor, data)
        if parts in (["admin", "usage"], ["admin", "seen"]):  # what the Admin's session used, and read
            if actor.rank != "admin":
                raise Forbidden("Only the Admin reports its usage and what it read.")
            if parts == ["admin", "usage"]:
                hub.desk.take_usage(str(data.get("stamp", "")), data)
                return {"taken": True}
            hub.desk.seen(_ids(data.get("items"), "items"), float(data.get("until") or time.time()))
            return {"seen": True}
        if parts == ["stop"]:
            actor.check("stop")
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
