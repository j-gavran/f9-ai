"""The F9 AI daemon: one for every user, always on, on one machine.

It holds the one board, with a subforum for each goal a user brings, and runs a hub for each open subforum: its
scheduling, its Admin's inbox, the reputation of its agents and its decisions. The users' runners run the work:
the pool hands them the processes, as fairly as it can between the users. It serves the website, whose front
page draws what F9 AI does and did, on the board and without one, and the API of the agents, the runners and the
users.

It listens on 127.0.0.1 of its machine; users and runners reach it through ssh tunnels of their own. A user signs
in once, through its login socket, which knows them by their user on the machine:

    python -m f9_ai.swarm.daemon [CONFIG]         # `f9-ai daemon start` runs it in screen
"""

import base64
import dataclasses
import datetime as dt
import faulthandler
import gzip
import json
import logging
import math
import os
import pwd
import queue
import re
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import FrameType
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import yaml

from f9_ai.agents.claude import ClaudeModel
from f9_ai.cern.gateway import CernModel
from f9_ai.compute import docling
from f9_ai.compute.embed import embedding_model, reranking_model
from f9_ai.compute.hosts import LocalModel, host_report, model_power
from f9_ai.config import Config, config_path, load_config
from f9_ai.gitlab import SPECS as GITLAB_SPECS
from f9_ai.log import logger, setup_logging
from f9_ai.swarm import forums as folders
from f9_ai.swarm import reservations
from f9_ai.swarm.board import (
    CLIENT_CHARS,
    TOOL_VIAS,
    VECTOR_KINDS,
    Board,
    BoardError,
    client_name,
    tool_counts,
    tool_name,
)
from f9_ai.swarm.cached import Cached
from f9_ai.swarm.cds import SPECS as CDS_SPECS
from f9_ai.swarm.client import HubError
from f9_ai.swarm.codebase import CodeBase, CodeError, Memory, Missing
from f9_ai.swarm.crew import capacity_of
from f9_ai.swarm.executor import task_key
from f9_ai.swarm.hub import Hub, NotFound, check_crew, check_freehand, check_running, crew_options, route
from f9_ai.swarm.indico import SPECS as INDICO_SPECS
from f9_ai.swarm.indico_daily import IndicoDaily
from f9_ai.swarm.knowledge import FETCH_SECONDS, FIND, MAX_BYTES, Knowledge, KnowledgeError, Page
from f9_ai.swarm.lens import COOKIE, HOP, HOST, HOURS, Lens
from f9_ai.swarm.library import CONFIG, EDITABLE, NOTE_CHARS, TEXT_CHARS, Library, description_of
from f9_ai.swarm.lifecycle import COMPACT_LEAST, check_time, files_of, time_left
from f9_ai.swarm.link import FORUM_HEADER, prepare_shared
from f9_ai.swarm.mail import report_mail, send
from f9_ai.swarm.master import Master
from f9_ai.swarm.mattermost import Mattermost, kb_images, linked, report_text
from f9_ai.swarm.merges import WAITING as MERGING
from f9_ai.swarm.optimize import Optimizer
from f9_ai.swarm.pool import SERVICES, YOURS, Pool, PoolExecutor, pledge_text
from f9_ai.swarm.powers import Actor, Forbidden
from f9_ai.swarm.recurring import Schedules, check_address
from f9_ai.swarm.relays import FIRST_SECONDS, IDLE_SECONDS, Relays
from f9_ai.swarm.roles import NAME, RESERVED, Skill
from f9_ai.swarm.subagents import Subagents
from f9_ai.web import WEB, page

OPEN = ("starting", "running", "paused")  # a subforum in one of these states has its hub running
REOPENS = ("/api/posts", "/api/goal")  # what its owner writes there opens a closed subforum again
FRONT_SECONDS = 2.0  # the front page, its now and the list of the subforums are made again at most this often
COSTS_SECONDS = 30.0  # the Costs page is made again at most this often: it sums every call and GPU interval
DAY = 86400  # the step of the history by local day
STEPS = (60, 300, 900, 3600, 3 * 3600, 6 * 3600, DAY)  # the steps of history the front page may ask for, in seconds
MAX_BUCKETS = 400  # steps of one range of history at most
MAX_DAYS = 400  # days that one range of history spans at most
HISTORY_SECONDS = 60.0  # a range of history is made again at most this often
HISTORY_KEPT = 24  # ranges of history kept made, those asked for last
SAMPLE_SECONDS = 60.0  # how busy the pcs and the models are is sampled this often, for its history
PROBE_FRESH = 300.0  # a probe of the pcs by the runners is sampled while at most this old
SESSION_SECONDS = 300.0  # an MCP session that told nothing for this long is over
MCP_DAY = 86400.0  # the front page shows the users whose MCP clients F9 AI heard of in this long
SESSION_ID = re.compile(r"[0-9a-f]{16}")  # the id an MCP session gives itself
SPECS_SECONDS = 3600.0  # the tools of ATLAS Search, as a runner listed them, are asked for again after this long
ITEM_ROWS = 12  # of each breakdown of a range of history: the users, models, subforums and tools that did the most
LISTED = (
    "owner", "status", "goal_post", "created", "run_on", "crew", "closed", "background", "recurring", "freehand",
)  # what the list of the subforums shows of their settings  # fmt: skip
# Of a subforum, for a runner's poll: its work goes back to its owner once it stopped and no merge waits.
COPIES = ("owner", "status", "source", "workdir", "given_back", "source_host", MERGING)
SOURCES = (
    "board",
    "subagent",
    "session",
    "mcp",
)  # where work came from: a subforum's agents, a user's subagents, their sessions, and of tool calls their MCP clients
VIA_SOURCE = {"board": "board", "agent": "subagent", "mcp": "mcp", "session": "session"}  # a tool's caller
MCP_TOP = 8  # of each user of MCP, the tools they called most, and of each tool, its users, in a breakdown's tooltip
TIERS = ("local", "cern", "claude")  # where a model runs: the GPU pcs, the CERN AI Gateway, Claude
BODY_LIMIT = 4_000_000  # bytes of a request
FILE_LIMIT = MAX_BYTES * 4 // 3 + BODY_LIMIT  # of a request that adds a file to the knowledge base, in base64
FILE_ROUTE = ["api", "knowledge", "documents"]  # where such a request goes
KATEX = WEB / "katex"  # KaTeX, which typesets the knowledge base's math on the website
STATIC = {".js": "text/javascript", ".css": "text/css", ".woff2": "font/woff2"}  # the kinds of file the daemon serves
GZIP_BYTES = 32_000  # an answer this long goes compressed, to a client that takes gzip: the knowledge base's graph
SLOW_SECONDS = 2.0  # a request that takes longer is logged with its path: what holds up the others
WAITING = ("/runner/poll",)  # requests that wait on purpose, for work: never logged as slow
RUN_ON = ("any", "owner")
BACKUP_SECONDS = 86400.0  # a copy of the board a day
FOLDER_SECONDS = 600.0  # for a runner to make the folder of a new subforum, with the copy of its repository
LEASE_WAIT = 3.0  # seconds a runner waits to ask again for a lease of a slot, its user's turn not come yet


def listed(value: Any) -> list[str]:
    """Return `value` of a request, a list, as a list of texts; anything else as an empty list."""
    return [str(item) for item in value] if isinstance(value, list) else []


def check_compact(value: Any) -> str:
    """Return the context at which a freehand Admin's session compacts, as the form gives it in tokens, for the
    board: empty for the config's own.
    """
    if value in (None, ""):
        return ""
    try:
        tokens = int(value)
    except (TypeError, ValueError):
        raise BoardError(f"The context at which the Admin compacts is a number of tokens, not {value!r}.") from None
    if tokens < COMPACT_LEAST:
        raise BoardError(f"The Admin compacts at {COMPACT_LEAST} tokens of context or more, not {tokens}.")
    return str(tokens)


def owner_actor(board: Board) -> str:
    """Return the name of the actor that is the user who owns `board`'s subforum."""
    for actor in board.actors():
        if actor["rank"] == "user":
            return str(actor["name"])
    raise NotFound("The subforum has no user.")


EMBED_EVERY = 3.0  # seconds between the embedder's looks for new posts and tasks
EMBED_BATCH = 16  # posts or tasks a runner embeds at once
KNOWLEDGE_BATCH = (
    256  # passages of the knowledge base a runner embeds at once, shared among the embedders: a big import
)
EMBED_BACKOFF = 60.0  # seconds it waits when no runner reaches the GPU pcs, or no pc serves the model
READ_EVERY = 30.0  # seconds between looks for a PDF of the knowledge base that waits for Docling
MAP_EVERY = 300.0  # seconds between looks whether the heads of the knowledge base changed, to draw its map anew
MAP_FIRST = 60.0  # seconds after the start to the first look: the start brings the base up to date first
READ_BACKOFF = 300.0  # seconds it waits when no runner with Docling reaches the GPU pcs, or no pc has room
READ_START = 600.0  # seconds a conversion may wait for the server of its model to start


class Swarm:
    """F9 AI on its daemon: the one board, a hub for each open subforum, the pool of the runners."""

    def __init__(self, config: Config, config_file: Path) -> None:
        self.config = config
        self.config_file = config_file
        self.settings = config.daemon
        self.directory = Path(self.settings.dir)
        self.forums = Path(self.settings.forums)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.directory.chmod(0o711)  # the users reach its login socket, and nothing else
        limits = config.swarm
        self.board = Board(
            self.directory / "board.db", limits.title_chars, limits.body_chars, limits.admin_body_chars, wal=True
        )
        (self.directory / "board.db").chmod(0o600)
        self.pool = Pool(config.models, self.board, self.settings.poll_seconds)
        self.hosts = [host for host in config.make_hosts() if host.name not in config.swarm.skip_hosts]
        self.subagents = Subagents(self.pool, config, self.capacity, self.board)  # of the users without a board
        self.relays = Relays(self.pool, self.board, config)  # their sessions' requests to the pledges of others
        self.hubs: dict[str, Hub] = {}  # the open subforums
        self.master = Master(self)  # what F9 AI's masters see and do
        self._views: dict[str, Hub] = {}  # the hubs that show a closed subforum on the website, and run nothing
        self._closing: dict[str, threading.Thread] = {}  # the shutdown of each subforum that closed
        self._lock = threading.RLock()
        self._stopping = threading.Event()
        self._read_wait = ""  # why Docling waits, said in the log once
        # What the website shows every user, each made by one request at a time: see Cached.
        self._front = Cached(FRONT_SECONDS, self._make_front)
        self._forums = Cached(FRONT_SECONDS, self._make_forums)
        self._activity = Cached(FRONT_SECONDS, self._make_activity)
        self._costs = Cached(COSTS_SECONDS, self._make_costs)
        self._histories: dict[tuple[float, float, int, bool], Cached[dict[str, Any]]] = {}  # the last asked last
        self._sampled = 0.0  # when the pcs and the models were last sampled
        self._atlas_specs: tuple[float, dict[str, Any]] = (
            0.0,
            {},
        )  # the tools of ATLAS Search, when a runner listed them
        self._turn = 0  # the subforum whose hub goes first in the next round, in turn
        self._backed_up = 0.0
        # The knowledge base: its folder for everyone to read, its index on the daemon's disk, beside the board.
        folder = config.swarm.knowledge_dir
        self.knowledge = (
            Knowledge(
                Path(folder),
                self.directory / "knowledge.db",
                owner_of=self.owner_of,
                uses_docling=config.docling.enabled,
                through_cern=self.through_cern,
                through_indico=self.through_indico,
                through_cds=self.through_cds,
                indico=config.indico,
            )
            if folder
            else None
        )
        # The code base: the repositories the users add, their folders for everyone to read, their indexes beside the
        # board, and their Lens for the users.
        code, cbm = config.swarm.code_dir, config.swarm.cbm
        memory = Memory(cbm, self.directory / "cbm", Path(code), config.swarm.cbm_port) if code and cbm else None
        minutes = self.config.swarm.code_update_minutes
        self.code = CodeBase(Path(code), self.board, self.pool, memory, 60 * minutes) if code else None
        self.lens = Lens(config.swarm.cbm_port) if memory is not None else None
        # The role library: every subforum's specialists and the roles their Admins made, beside the board.
        self.library = Library(self.directory / "library.db")
        self.seed_library()
        self.optimizer = Optimizer(self)  # how F9 AI learns from its board: distillations, versions
        # The daily import of Indico, with which each run of one recurring swarm starts, as a master turns it on.
        self.indico_daily = IndicoDaily(config.indico, self.board, self.knowledge, self.through_indico)
        # The recurring swarms, each of which opens a run of its own at its times, as the form for a new swarm does.
        self.schedules = Schedules(
            self.board, self.open_forum, self.last_run, self.open_forums, self.indico_daily.prepare
        )
        # F9 AI's webhook on Mattermost, which posts the final reports of subforums to the channels their owners give.
        self.mattermost = Mattermost(
            config.swarm.mattermost_url,
            config.swarm.mattermost_team,
            self.directory / config.swarm.mattermost_webhook_file,
        )

    def is_master(self, user: str) -> bool:
        """Return whether `user` is a master of F9 AI, who steers every subforum, job, pc and user: one of
        `daemon.masters`, by default the user the daemon runs as.
        """
        masters = self.settings.masters
        return user in (masters if masters is not None else [pwd.getpwuid(os.getuid()).pw_name])

    def owner_of(self, forum: str) -> str:
        """Return the user who owns subforum `forum`, "" for one the board no longer has."""
        return self.board.scope(forum).get("owner")

    def work_of(self, token: str) -> str:
        """Return the user whose work the caller of `token` does: the owner of the subforum of an agent or its Admin,
        the user of a subagent, or a user themselves.
        """
        found = self.board.find_actor(token)
        if found is not None:
            owner = self.owner_of(found[0])
            if not owner:
                raise Forbidden(f"Subforum {found[0]} has no owner.")
            return owner
        agent = self.subagents.of_token(token)
        return agent.user if agent is not None else self.user(token)

    def relay_api(self, token: str, method: str, service: str, data: dict[str, Any]) -> dict[str, Any]:
        """Answer an agent's or a subagent's call to `service`, ATLAS Search, Indico, GitLab or CDS, as the user whose
        work it does sees it: GET its tools, none when that user added no token; POST a call of one, made on that
        user's runner, with their token, wherever the caller runs. A token serves its user's work alone.
        """
        if service not in SERVICES:
            raise NotFound(f"No service {service}: {', '.join(SERVICES)}.")
        user = self.work_of(token)
        if method == "GET":
            return {"tools": self.relay_tools(user, service)}
        name = str(data.get("name") or "")
        if not name:
            raise BoardError(f"Name the tool of {SERVICES[service][1]} to call.")
        found = data.get("arguments")
        arguments = found if isinstance(found, dict) else {}
        timeout = max(self.config.atlas.timeout, self.config.indico.timeout, self.config.gitlab.timeout)
        if service == "cds":  # a sign-in first, of two requests, when its session has none
            timeout = 3 * self.config.cds.timeout
        status, output = self.pool.through_tool(user, service, name, arguments, timeout)
        if status != "done":
            raise BoardError(output)
        return {"text": output}

    def relay_tools(self, user: str, service: str) -> dict[str, Any]:
        """Return the tools of `service` that the agents of `user`'s work get, by name: its description and the schema
        of its arguments; none while no runner of theirs has their token.
        """
        if not self.pool.serves(user, service):
            return {}
        if service == "indico":
            return {name: [text, schema] for name, (text, schema) in INDICO_SPECS.items()}
        if service == "gitlab":
            return {name: [text, schema] for name, (text, schema) in GITLAB_SPECS.items()}
        if service == "cds":
            return {name: [text, schema] for name, (text, schema) in CDS_SPECS.items()}
        when, tools = self._atlas_specs
        if tools and time.time() - when < SPECS_SECONDS:
            return tools
        status, output = self.pool.through_tool(user, service, "", {}, self.config.atlas.timeout)
        try:
            listed = json.loads(output) if status == "done" else None
        except ValueError:
            listed = None
        if not isinstance(listed, dict):
            logger.warning(f"The runner of {user} did not list the tools of ATLAS Search: {output}")
            return tools  # the last that a runner listed, if any
        self._atlas_specs = (time.time(), listed)
        return listed

    # The subforums.

    def config_of(self, directory: Path) -> Config:
        """Return the config of the subforum in `directory`: the daemon's, with the specialists and skills files the
        subforum keeps; a copy of the daemon's alone when they no longer load, since its hub sets its own crew.
        """
        try:
            return load_config(self.config_file, files_of(directory))
        except (OSError, ValueError, yaml.YAMLError) as e:
            logger.warning(f"The files of {directory.name} do not load, it shows with F9 AI's: {e}")
            return dataclasses.replace(self.config)

    def make_hub(self, forum: str) -> Hub:
        """Return a hub of subforum `forum`, not started."""
        board = self.board.scope(forum)
        directory = self.forums / forum
        executor = PoolExecutor(self.pool, forum, board.get("owner"), board)
        return Hub(self.config_of(directory), directory, self.config_file, executor, board, self.library)

    def open_hub(self, forum: str) -> Hub:
        """Start the hub of subforum `forum` and return it."""
        with self._lock:
            hub = self.make_hub(forum)
            hub.begin()
            self.hubs[forum] = hub
            self._views.pop(forum, None)
            return hub

    def call(self, hub: Hub, actor: Actor, method: str, path: str, query: dict[str, str], data: dict[str, Any]) -> Any:
        """Answer the call of `actor` to the API of the subforum of `hub`. A post or a new goal in it once closed, which
        its owner alone may write, opens it again: written first, then its hub starts anew, and its Admin wakes at once
        to go on.
        """
        forum = hub.board.forum
        running = self.hubs.get(forum)
        if method != "POST" or path not in REOPENS or (running is not None and not running.stopping):
            return route(hub, actor, method, path, query, data)
        with self._lock:
            running = self.hubs.get(forum)
            if running is not None and not running.stopping:  # opened again by a call just before
                return route(running, actor, method, path, query, data)
            closing = self._closing.get(forum)
            if running is not None or (closing is not None and closing.is_alive()):
                # Asked to stop, or stopping: its shutdown would undo a new start, and nothing reads what it takes.
                raise BoardError(f"Subforum {forum} is still closing: write again in a minute.")
            answer = route(hub, actor, method, path, query, data)
            hub.reopen(actor.name, int(answer["id"]))
            self.open_hub(forum)
        logger.info(f"{actor.name} opened subforum {forum} again")
        return answer

    def hub_of(self, forum: str) -> Hub:
        """Return the hub of subforum `forum`: the running one, or one that shows it while it is closed."""
        with self._lock:
            if forum in self.hubs:
                return self.hubs[forum]
            if forum not in self.board.forums():
                raise NotFound(f"No subforum {forum}.")
            if forum not in self._views:
                self._views[forum] = self.make_hub(forum)
            return self._views[forum]

    def seed_library(self) -> int:
        """Keep in the library the specialists and the skills of F9 AI and of each subforum: each once, by its
        name; and forget the roles and the skills Admins made up, which a library kept before. Return how many are
        new.
        """
        gone = self.library.forget_made_up()
        if gone:
            logger.info(f"The library keeps no role or skill an Admin made up any more: {', '.join(gone)} left it")
        added = 0
        for specialist in self.config.specialists.values():
            added += self.library.add(
                specialist.name, specialist.like, specialist.description, specialist.prompt or specialist.description,
                specialist.models, "specialists",
            )  # fmt: skip
        for skill in self.config.skills.values():
            added += self.library.add_skill(
                skill.name, skill.description, skill.instructions, skill.agents, skill.tools, "skills"
            )
        for forum in self.board.forums():
            board = self.board.scope(forum)
            owner = board.get("owner")
            directory = self.forums / forum
            if directory.is_dir():
                for specialist in self.config_of(directory).specialists.values():
                    added += self.library.add(
                        specialist.name, specialist.like, specialist.description,
                        specialist.prompt or specialist.description, specialist.models, "specialists", forum, owner,
                    )  # fmt: skip
                for skill in self.config_of(directory).skills.values():
                    added += self.library.add_skill(
                        skill.name, skill.description, skill.instructions, skill.agents, skill.tools, "skills", forum,
                        owner,
                    )  # fmt: skip
        return added

    # The Library tab of the website: the role and the skill library, which every user reads and adds to.

    def library_page(self, user: str) -> dict[str, Any]:
        """Return the role and the skill library, as the Library tab shows them to `user`: those retired too, each
        with whether they may edit it; and the roles of the config that a new role may be like.
        """
        roles = [{**role, "editable": self.may_edit(user, role)} for role in self.library.roles(retired=True)]
        skills = [{**skill, "editable": self.may_edit(user, skill)} for skill in self.library.skills(retired=True)]
        return {"roles": roles, "skills": skills, "likes": list(self.config.roles), "master": self.is_master(user)}

    def may_edit(self, user: str, entry: dict[str, Any]) -> bool:
        """Return whether `user` may edit or retire role or skill `entry` of the library: one an Admin made or a user
        added, theirs, or of a subforum of theirs; or any such one, for a master.
        """
        return entry["source"] in EDITABLE and (entry["user"] == user or self.is_master(user))

    def library_entry(self, user: str, kind: str, name: str) -> dict[str, Any]:
        """Return role or skill `name` of the library as its page shows it to `user`: with its revisions, the latest
        first, and whether they may edit it.
        """
        entry = self.library.get(name) if kind == "role" else self.library.get_skill(name)
        if entry is None:
            raise NotFound(f"The library has no {kind} {name}.")
        return {**entry, "kind": kind, "history": self.library.history(kind, name),
                "editable": self.may_edit(user, entry), "likes": list(self.config.roles)}  # fmt: skip

    def edit_entry(self, user: str, kind: str, name: str, data: dict[str, Any]) -> dict[str, Any]:
        """Keep the edit that `user` made of role or skill `name` of the library, `data`, as its next revision: what
        it is for, its prompt or its know-how, the role it is like, and why. Return it.
        """
        entry = self.library.get(name) if kind == "role" else self.library.get_skill(name)
        if entry is None:
            raise NotFound(f"The library has no {kind} {name}.")
        if not self.may_edit(user, entry):
            raise Forbidden(f"The {kind} {name} is not yours to edit: its author or a master edits it.")
        text = str(data.get("prompt" if kind == "role" else "instructions") or "").strip()
        description = " ".join(str(data.get("description") or "").split())
        note = " ".join(str(data.get("note") or "").split())
        if not text or len(text) > TEXT_CHARS or len(description) > NOTE_CHARS or len(note) > NOTE_CHARS:
            raise BoardError(
                f"An edit gives the {'prompt' if kind == 'role' else 'know-how'}, of at most {TEXT_CHARS} characters; "
                f"what it is for and why, of at most {NOTE_CHARS} each."
            )
        like = str(data.get("like") or entry.get("like") or "")
        if kind == "role" and like not in self.config.roles:
            raise BoardError(f"A role is like one of {', '.join(self.config.roles)}, not {like or 'none'}.")
        try:
            number = self.library.revise(kind, name, user, description, text, like, note)
        except ValueError as e:
            raise BoardError(str(e)) from e
        logger.info(f"{user} edited the {kind} {name} of the library: revision {number}.")
        return self.library_entry(user, kind, name)

    def retire_entry(self, user: str, kind: str, name: str, why: str, back: bool = False) -> dict[str, Any]:
        """Retire role or skill `name` of the library as `user` asks, for `why`; or bring it back, if `back`."""
        entry = self.library.get(name) if kind == "role" else self.library.get_skill(name)
        if entry is None:
            raise NotFound(f"The library has no {kind} {name}.")
        if not self.may_edit(user, entry):
            raise Forbidden(f"The {kind} {name} is not yours to retire: its author or a master retires it.")
        try:
            self.library.retire(kind, name, "" if back else user, why)
        except ValueError as e:
            raise BoardError(str(e)) from e
        logger.info(f"{user} {'brought back' if back else 'retired'} the {kind} {name} of the library.")
        return self.library_entry(user, kind, name)

    def library_name(self, name: str, kind: str) -> str:
        """Return `name` for a new role or skill of the library, checked: free, of letters, digits, - and _."""
        name = name.strip()
        if not NAME.match(name) or name in RESERVED:
            raise BoardError(f"A {kind} needs a name of letters, digits, - and _, not {name!r}.")
        taken = (  # a name is one role or skill for good, retired or not
            {*self.config.roles, *self.config.specialists, *(role["name"] for role in self.library.roles(retired=True))}
            if kind == "role" else
            {*self.config.skills, *(skill["name"] for skill in self.library.skills(retired=True))}
        )  # fmt: skip
        if name in taken:
            raise BoardError(f"The library has a {kind} {name} already: give yours another name.")
        return name

    def add_role(self, user: str, data: dict[str, Any]) -> dict[str, Any]:
        """Add the role of `data` that `user` wrote on the Library tab: its name, the role of the config it is like,
        what it is for, and its prompt. Return it.
        """
        name = self.library_name(str(data.get("name") or ""), "role")
        like = str(data.get("like") or "")
        if like not in self.config.roles:
            raise BoardError(f"A role is like one of {', '.join(self.config.roles)}, not {like or 'none'}.")
        prompt = str(data.get("prompt") or "").strip()
        description = " ".join(str(data.get("description") or "").split())
        if not prompt or len(prompt) > TEXT_CHARS or len(description) > NOTE_CHARS:
            raise BoardError(
                f"A role needs its prompt, of at most {TEXT_CHARS} characters, and what it is for in a line of at "
                f"most {NOTE_CHARS}."
            )
        self.library.add(name, like, description or description_of(prompt, name, like), prompt, [], "user", "", user)
        logger.info(f"{user} added the role {name} to the role library.")
        return dict(self.library.get(name) or {})

    def add_skill(self, user: str, data: dict[str, Any]) -> dict[str, Any]:
        """Add the skill of `data` that `user` wrote on the Library tab: its name, what it is for, and its know-how.
        Return it.
        """
        name = self.library_name(str(data.get("name") or ""), "skill")
        description = " ".join(str(data.get("description") or "").split())
        instructions = str(data.get("instructions") or "").strip()
        if len(description) > NOTE_CHARS or len(instructions) > TEXT_CHARS:
            raise BoardError(f"A skill says what it is for in at most {NOTE_CHARS} characters, and its know-how in "
                             f"at most {TEXT_CHARS}.")  # fmt: skip
        try:
            Skill(name, description, instructions)
        except ValueError as e:
            raise BoardError(str(e)) from e
        self.library.add_skill(name, description, instructions, [], [], "user", "", user)
        logger.info(f"{user} added the skill {name} to the skill library.")
        return dict(self.library.get_skill(name) or {})

    def load(self) -> None:
        """Start the hubs of the subforums that were open when the daemon last stopped. The merges that a closed one
        still had to do, when the daemon stopped as it closed, are dropped: no hub does them, and its work goes back to
        its owner once none waits.
        """
        for forum in self.board.forums():
            board = self.board.scope(forum)
            if board.get("status") in OPEN:
                try:
                    self.open_hub(forum)
                    logger.info(f"Subforum {forum} goes on")
                except Exception as e:  # noqa: BLE001  one broken subforum must not keep the others down
                    logger.warning(f"Subforum {forum} does not start: {type(e).__name__}: {e}")
            elif board.get(MERGING):
                refs = ", ".join(f"#{job['post']}" for job in json.loads(board.get(MERGING)))
                said = f"The daemon stopped before the work of {refs} was merged: it stays on its branches."
                board.log("merge", "hub", "swarm", said)
                board.keep(MERGING, "")
                logger.warning(f"Subforum {forum} stopped before the work of {refs} was merged")

    def join(self, user: str, data: dict[str, Any]) -> dict[str, Any]:
        """Open subforum `data["forum"]` for `user`, with its goal and settings, and return where it is: the hub wakes
        its Admin. Its folder, with the copy of the repository and the swarm files, was made by the user's runner.
        """
        with self._lock:
            try:
                forum = folders.check_name(str(data.get("forum", "")), self.board.forum_names())
            except ValueError as e:
                raise BoardError(str(e)) from e
            directory = self.forums / forum
            if not directory.is_dir():
                raise BoardError(f"The folder of subforum {forum} is missing: {directory}.")
            goal = str(data.get("goal", "")).strip()
            if not goal:
                raise BoardError("The goal is empty.")
            caps: dict[str, float] = {}  # 0 for no cap, the default
            for key in ("budget_usd", "budget_gpu_hours"):
                given = data.get(key)
                caps[key] = float(given) if given is not None else float(getattr(self.config.swarm, key))
                if caps[key] < 0:
                    raise BoardError(f"The cap {key} must not be negative, 0 for none, not {caps[key]:g}.")
            try:
                minutes, percent = check_time(
                    data.get("time_limit_minutes") or self.config.swarm.time_limit_minutes,
                    data.get("wrap_up_percent") or self.config.swarm.wrap_up_percent,
                )
            except ValueError as e:
                raise BoardError(str(e)) from e
            run_on = str(data.get("run_on") or "any")
            if run_on not in RUN_ON:
                raise BoardError(f"A subforum runs its work on {' or '.join(RUN_ON)} runner, not {run_on}.")
            channel = self.mattermost.check(str(data.get("mattermost") or ""))
            email = check_address(str(data.get("email") or ""))
            repo = directory / "repo"
            workdir = str(repo) if (repo / ".git").exists() else str(data.get("source") or "")
            if not (repo / ".git").exists():
                run_on = "owner"  # without a copy of a repository, the work is on the owner's machine alone
            board = self.board.scope(forum)
            version = self.take_prompts(directory) if data.get("prompts") else CONFIG
            for key, value in (
                ("prompts", version),  # every task and post says it
                ("owner", user),
                ("created", str(time.time())),
                ("status", "starting"),
                ("workdir", workdir),
                ("source", str(data.get("source") or "")),
                ("source_host", str(data.get("source_host") or "")),  # the machine of the source, which gets the work
                ("budget_usd", str(caps["budget_usd"])),
                ("budget_gpu_hours", str(caps["budget_gpu_hours"])),
                ("time_limit_minutes", str(minutes)),
                ("wrap_up_percent", str(percent)),
                ("external", "1" if data.get("external") else ""),  # any user of F9 AI may message its Admin
                ("phase", "wide"),
                ("run_on", run_on),
                # Opened without a folder of its owner's: its agents need nothing of theirs, and run sandboxed on the
                # owner's runner too, as on any other.
                ("confined", "" if data.get("source") else "1"),
                ("background", "1" if data.get("background") else ""),  # it takes what no other swarm waits for
                # Its Admin is one Claude Code session, which starts the agents of the pool, see `freehand.py`.
                ("freehand", "1" if data.get("freehand") else ""),
                ("compact_tokens", check_compact(data.get("compact_tokens"))),
                ("mattermost", channel),  # the Mattermost channel its final report is posted to when it closes
                ("email", email),  # and the address it is mailed to
                ("recurring", str(data.get("recurring") or "")),  # the recurring swarm it is a run of
            ):
                board.set(key, value)
            board.add_actor("admin", "admin")
            board.add_actor("viewer", "viewer")
            board.add_actor(user if user not in RESERVED else "user", "user")
            hub = self.open_hub(forum)
            hub.set_goal(Actor("admin", "admin"), goal, str(data.get("title") or ""))
            self.show_now()  # the website lists it at once
            logger.info(f"{user} opened subforum {forum}: {goal[:100]}")
            return {"forum": forum, "path": f"/f/{forum}/"}

    def take_prompts(self, directory: Path) -> str:
        """Give the subforum in `directory` the active version of the optimized prompts, as a file of its folder that
        it keeps while it runs, whatever version comes after; return the version, config when none is active.
        """
        version = self.library.active()
        if version == CONFIG:
            return CONFIG
        path = directory / "prompts.yaml"
        path.write_text(yaml.safe_dump({"version": version, "files": self.library.version_files(version)},
                                       sort_keys=False, allow_unicode=True))  # fmt: skip
        path.chmod(folders.SHARED_FILE)
        return version

    def options(self, user: str) -> dict[str, Any]:
        """Return what the website's form for a new subforum offers `user`: what its crew may be picked from, their
        runner, which makes its folder, and the caps a subforum has unless they give others, 0 for none.
        """
        settings = self.config.swarm
        return {
            "crew": crew_options(self.config, self.pool.supply()),
            "runner": next((found for found in self.pool.listing() if found["user"] == user), None),
            "budget_usd": settings.budget_usd, "budget_gpu_hours": settings.budget_gpu_hours,
            "time_limit_minutes": settings.time_limit_minutes, "wrap_up_percent": settings.wrap_up_percent,
            "title_chars": settings.title_chars, "compact_tokens": settings.compact_tokens,
            "prompts": self.library.active(), "mail": bool(settings.mail_host),
            # The channels of the team of F9 AI's webhook on Mattermost take the final reports
            "mattermost": {"url": self.mattermost.url, "team": self.mattermost.team} if self.mattermost.ready() else None,
        }  # fmt: skip

    def check_form(self, data: dict[str, Any]) -> tuple[str, str, str, dict[str, Any]]:
        """Return the title, the goal, the folder and the crew settings that `data`, the website's form for a new swarm,
        gives, checked: before the folder of a subforum is made, and before a recurring swarm keeps them.
        """
        title = " ".join(str(data.get("title") or "").split())
        goal = str(data.get("description") or "").strip()
        if data.get("seat"):  # asked by the swarm tool of an f9-ai mcp that started before the tool went
            raise BoardError("Claude Code no longer plays the Admin of a subforum: open it on F9 AI's website.")
        if not title or len(title) > self.config.swarm.title_chars:
            raise BoardError(f"Give the subforum a title of at most {self.config.swarm.title_chars} characters.")
        if not goal:
            raise BoardError("Describe the goal: what the subforum should achieve, and what done means.")
        workdir = str(data.get("workdir") or "").strip()
        if workdir and not workdir.startswith(("/", "~")):
            raise BoardError("Give the folder as a full path on the machine of your runner, such as ~/project.")
        settings, crew = check_crew(data.get("crew") or {}, self.config)
        if data.get("freehand"):
            check_freehand(settings, crew, self.config)
            check_compact(data.get("compact_tokens"))
        check_running(settings, self.pool.supply())  # before its folder: no agent of it waits for good
        self.mattermost.check(str(data.get("mattermost") or ""))
        check_address(str(data.get("email") or ""))
        return title, goal, workdir, settings

    def open_forum(self, user: str, data: dict[str, Any]) -> dict[str, Any]:
        """Open a subforum for `user` from the website, with its title and description, the folder it works on if
        any, its Admin and its crew; and return where it is. Their runner makes its folder, as them.
        """
        title, goal, workdir, settings = self.check_form(data)
        try:
            forum = folders.check_name(str(data.get("name") or ""), self.taken_names())
        except ValueError as e:
            raise BoardError(str(e)) from e
        files = {name: str(path) for name, path in self.config.files.items()}
        job = {"kind": "folder", "forum": forum, "directory": str(self.forums / forum), "workdir": workdir,
               "files": files}  # fmt: skip
        missing = "Your runner does not run: start it with `f9-ai login` on your machine."
        status, code, output = self.pool.ask(forum, user, job, FOLDER_SECONDS, missing)
        if status != "ok" or code != 0:
            raise BoardError(f"Your runner could not make the folder of the subforum: {output}")
        made = json.loads(output)
        answer = self.join(
            user,
            {**data, "forum": forum, "goal": goal, "title": title, "source": made["workdir"],
             "source_host": made.get("host", "")},
        )  # fmt: skip
        self.hub_of(forum).set_crew(Actor(owner_actor(self.board.scope(forum)), "user"), settings)
        return answer

    def add_recurring(self, user: str, data: dict[str, Any]) -> dict[str, Any]:
        """Keep a recurring swarm of `user` from the website's form for a new swarm, with the times it runs at: each
        opens a run of it as the form would, whose goal tells what the last run did. Return it as the website lists it.
        """
        self.check_form(data)  # as each of its runs is checked when it opens
        found = self.schedules.add(user, data, self.taken_names())
        self.show_now()  # the website lists it at once
        return found

    def recurring_action(self, user: str, name: str, action: str, data: dict[str, Any]) -> dict[str, Any]:
        """Do `action` to recurring swarm `name` for `user`: run it now, pause, resume, edit with the form `data` or
        delete it, which its owner or a master does; subscribe them, any user, with the address `data` gives, or
        unsubscribe them; or, for a master, add or remove the address `data` gives, or send the final report of its
        last run again, to its channel or its subscribers as `data` says, which the masters' log keeps.
        """
        found: dict[str, Any]
        master = self.is_master(user)
        if action == "edit":
            self.check_form(data)
            found = self.schedules.edit(name, user, data, master)
        elif action == "run":
            found = {"run": self.schedules.run_now(name, user, master)}
        elif action in ("pause", "resume"):
            self.schedules.pause(name, user, action == "pause", master)
            found = {"recurring": name, action: True}
        elif action == "delete":
            self.schedules.remove(name, user, master)
            found = {"deleted": name}
        elif action in ("subscribe", "unsubscribe"):
            self.schedules.subscribe(name, user, str(data.get("email") or "") if action == "subscribe" else None)
            found = {"recurring": name, "subscribed": action == "subscribe"}
        elif action in ("add-address", "remove-address"):
            if not master:
                raise Forbidden("Only a master adds or removes the addresses of a recurring swarm.")
            if action == "add-address":
                address = self.schedules.add_address(name, str(data.get("email") or ""))
                self.master.record(user, f"added {address} to the subscribers of the recurring swarm {name}")
            else:
                address = str(data.get("email") or "").strip()
                self.schedules.remove_address(name, address)
                self.master.record(user, f"removed {address} from the subscribers of the recurring swarm {name}")
            found = {"recurring": name, "addresses": self.schedules.details(name, master=True)["addresses"]}
        elif action == "send-again":
            if not master:
                raise Forbidden("Only a master sends the final report of a recurring swarm again.")
            found = {
                "recurring": name,
                "said": self.send_again(name, user, bool(data.get("channel")), bool(data.get("mail"))),
            }
        else:
            raise NotFound(
                f"A recurring swarm runs now, pauses, resumes, is edited, deleted, subscribed to or sent again: not "
                f"{action}."
            )
        self.show_now()
        return found

    def last_run(self, forum: str) -> dict[str, Any] | None:
        """Return when run `forum` of a recurring swarm ran, and its final report; None for one the board has no more."""
        if forum not in self.board.forums():
            return None
        board = self.board.scope(forum)
        signed = board.get_post(int(board.get("report_post") or 0))
        return {
            "forum": forum, "started": float(board.get("created") or 0), "closed": float(board.get("closed") or 0),
            "report": signed["body"] if signed is not None else "",
        }  # fmt: skip

    def open_forums(self) -> set[str]:
        """Return the subforums whose hubs run now."""
        with self._lock:
            return set(self.hubs)

    def finish(self, forum: str, hub: Hub) -> None:
        """Shut subforum `forum` down, as its `hub` runs it, then post its final report to its channel, if it has one,
        and mail it to whom asked for it.
        """
        hub.shutdown()
        self.post_report(forum)
        self.mail_report(forum)

    def post_report(self, forum: str) -> str:
        """Post the final report of subforum `forum`, which closed, to the Mattermost channel it was given, if any;
        its log says whether it went, as does what this returns: "" when it has no channel.
        """
        board = self.board.scope(forum)
        channel = board.get("mattermost")
        if not channel:
            return ""
        try:
            text = report_text(board, forum)
            count = self.mattermost.post(channel, linked(text, self.sources_of(text)))
        except (OSError, BoardError) as e:
            said = f"The final report was not posted to its Mattermost channel: {e}"
            logger.warning(f"Subforum {forum}: {said}")
        else:
            said = "The final report was posted to its Mattermost channel" + (
                f", in {count} posts." if count > 1 else "."
            )
            logger.info(f"Subforum {forum}: {said}")
        board.log("mattermost", "hub", "swarm", said)
        return said

    def mail_report(self, forum: str) -> str:
        """Mail the final report of subforum `forum`, which closed, to the address its owner gave it, and to the
        subscribers of the recurring swarm it is a run of; its log says to how many it went, never to whom, as does
        what this returns: "" when it has no address, or F9 AI no mail server.
        """
        board = self.board.scope(forum)
        recurring = board.get("recurring")
        addresses = set(self.schedules.subscribers(recurring)) if recurring else set()
        if board.get("email"):
            addresses.add(board.get("email"))
        if not addresses or not self.config.swarm.mail_host:
            return ""
        subject, text = report_mail(board, forum)
        images = self.images_of(text)
        sent = 0
        for address in sorted(addresses):  # one mail each: no subscriber sees the others' addresses
            try:
                send(self.config.swarm, address, subject, text, images)
                sent += 1
            except OSError as e:
                logger.warning(f"The final report of {forum} was not mailed to one of its addresses: {e}")
        said = f"The final report was mailed to {sent} of {len(addresses)} address(es)."
        board.log("mail", "hub", "swarm", said)
        logger.info(f"Subforum {forum}: {said}")
        return said

    def sources_of(self, text: str) -> dict[str, str]:
        """Return the source of each document of the knowledge base whose image `text` shows, such as the address of
        a talk's slides, which it was added from.
        """
        found: dict[str, str] = {}
        for doc, _ in kb_images(text):
            if self.knowledge is not None and doc not in found:
                try:
                    meta = self.knowledge.get(doc)
                except KnowledgeError as e:
                    logger.warning(f"A report shows an image of {doc}, which has no source: {e}")
                    continue
                found[doc] = str(meta.get("url") or meta.get("source") or "")
        return found

    def images_of(self, text: str) -> dict[tuple[str, str], tuple[bytes, str]]:
        """Return each image of the knowledge base that `text` shows, by its document and file, as its bytes and
        media type: those there.
        """
        found: dict[tuple[str, str], tuple[bytes, str]] = {}
        for doc, path in kb_images(text):
            if self.knowledge is not None:
                try:
                    found[(doc, path)] = self.knowledge.raw(doc, path)
                except KnowledgeError as e:
                    logger.warning(f"A report shows an image that is not there: {e}")
        return found

    def send_again(self, name: str, master: str, channel: bool, mail: bool) -> list[str]:
        """Post the final report of the last run of recurring swarm `name` to the run's channel again, if `channel`,
        and mail it to the swarm's subscribers of now, if `mail`, as `master` asks; the masters' log keeps it. Return
        what each did.
        """
        forum = str(self.schedules.details(name)["last"] or "")
        if not forum or forum not in self.board.forums():
            raise NotFound(f"Recurring swarm {name} has no run whose report could go again.")
        if forum in self.open_forums():
            raise BoardError(f"Its last run, {forum}, still runs: its report goes when it ends.")
        if not channel and not mail:
            raise BoardError("Say where the report goes again: to its channel, to its subscribers, or both.")
        said = []
        if channel:
            said.append(self.post_report(forum) or "Its last run has no Mattermost channel.")
        if mail:
            said.append(self.mail_report(forum) or "It has no subscribers, or F9 AI no mail server.")
        self.master.record(master, f"sent the final report of {forum} again", " ".join(said), forum)
        return said

    def taken_names(self) -> set[str]:
        """Return the names no new subforum may have: those of the subforums the board has or had, and of the folders
        of the subforums.
        """
        names = set(self.board.forum_names())
        if self.forums.is_dir():
            names.update(path.name for path in self.forums.iterdir())
        return names

    def delete_forum(self, forum: str, user: str, master: bool = False) -> dict[str, Any]:
        """Delete subforum `forum` of `user`, or of anyone when a `master` of F9 AI deletes it, for good: its work
        stops, and its board and its folder go; what it spent stays in the books, and its branches in the checkout
        they were brought to. Return what could not be deleted.
        """
        with self._lock:
            if forum not in self.board.forums():
                raise NotFound(f"No subforum {forum}.")
            if self.board.scope(forum).get("owner") != user and not (master and self.is_master(user)):
                raise Forbidden(f"Subforum {forum} is not yours: only its owner deletes it.")
            hub = self.hubs.pop(forum, None)
            self._views.pop(forum, None)
        if hub is not None:
            hub.checker.stop(5)
            hub.jobs.stop(5)  # else its watch goes on, over a board that has no part of it
            for key in hub.crew.executor.keys():
                hub.crew.executor.kill(key)
                hub.crew.executor.forget(key)
        self.board.delete_forum(forum)
        left: list[str] = []
        shutil.rmtree(self.forums / forum, onexc=lambda function, path, error: left.append(str(path)))
        self.show_now()
        logger.info(f"{user} deleted subforum {forum}" + (f"; left {len(left)} path(s) in its folder" if left else ""))
        return {"deleted": forum, "left": left}

    def forums_of(self, user: str | None = None) -> list[dict[str, Any]]:
        """Return the subforums, the newest first, of `user` only if given: owner, status, goal, counts. Made again at
        most every FRONT_SECONDS, each a copy of its own for the caller to change.
        """
        return [dict(found) for found in self._forums.get() if user is None or found["owner"] == user]

    def _make_forums(self) -> list[dict[str, Any]]:
        """Return every subforum for `forums_of`: their settings and what they spent read for all at once."""
        spent = self.board.spent_by_forum()
        found = []
        for forum, settings in self.board.forum_settings(LISTED).items():
            board = self.board.scope(forum)
            goal_id = settings.get("goal_post")
            goal = board.get_post(int(goal_id)) if goal_id else None
            spend = spent.get(forum, {"usd": 0.0, "gpu_hours": 0.0})
            found.append({
                "forum": forum, "owner": settings.get("owner", ""), "status": settings.get("status", ""),
                "created": float(settings.get("created") or 0), "goal": goal["title"] if goal else "",
                "tasks": board.task_counts(),
                "agents": sum(1 for actor in board.actors() if actor["spec"] and actor["status"] != "retired"),
                "usd": spend["usd"], "gpu_hours": spend["gpu_hours"], "run_on": settings.get("run_on") or "any",
                "crew": bool(settings.get("crew")), "closed": float(settings.get("closed") or 0),
                "time": time_left(board), "background": bool(settings.get("background")),
                "recurring": settings.get("recurring", ""), "freehand": bool(settings.get("freehand")),
            })  # fmt: skip
        return sorted(found, key=lambda item: -item["created"])

    def show_now(self) -> None:
        """Make what the website shows every user anew at its next request: what a user just did shows at once."""
        for cached in (self._front, self._forums, self._activity, self._costs):
            cached.drop()

    def tier(self, model: str, recorded: str = "") -> str:
        """Return where `model` runs, one of TIERS, by the config; else as it was recorded, else "other"."""
        found = self.config.models.get(model)
        if isinstance(found, ClaudeModel):
            return "claude"
        if isinstance(found, CernModel):
            return "cern"
        if isinstance(found, LocalModel):
            return "local"
        return recorded if recorded in TIERS else "other"

    def activity(self) -> dict[str, Any]:
        """Return what F9 AI does now, for the front page: every process that runs; the open subforums, each with
        its crew, every agent at work or not, and whether its Admin is awake; the subagents and the sessions of the
        users without a board; how busy each model is; the runners; and today's tokens and dollars. Made again at most
        every FRONT_SECONDS.
        """
        return self._activity.get()

    def _make_activity(self) -> dict[str, Any]:
        """Return what F9 AI does now, for `activity`."""
        now = time.time()
        running = []
        for job in self.pool.running():
            process = job["process"]
            what = "session" if process.startswith("lease-") else "admin" if process == "wake" else "task"
            if job["forum"].startswith(YOURS) and what == "task":
                what = "agent"  # a user's agent without a board
            tier = self.tier(job["model"]) if job["model"] else "other"
            running.append({"forum": job["forum"], "process": process, "model": job["model"], "tier": tier,
                            "user": job["user"], "since": job["since"], "what": what})  # fmt: skip
        keys = {(job["forum"], job["process"]) for job in running}
        with self._lock:
            hubs = dict(self.hubs)
        forums = []
        for forum in self.forums_of():
            if forum["status"] not in OPEN:
                continue
            hub = hubs.get(forum["forum"])
            crew = []
            for actor in hub.crew.agents() if hub is not None else []:
                task = actor["task"]
                crew.append({
                    "name": actor["name"], "role": actor["role"], "model": actor["model"],
                    "tier": self.tier(actor["model"]), "task": task,
                    "working": task is not None and (forum["forum"], task_key(int(task))) in keys,
                })  # fmt: skip
            awake = (forum["forum"], "wake") in keys and not (hub is not None and hub.desk.waits)  # at work
            forums.append({**forum, "crew": crew, "admin_awake": awake})
        agents = []
        for agent in self.subagents.active():
            agents.append({
                "user": agent.user, "model": agent.model, "tier": self.tier(agent.model), "status": agent.status,
                "mode": agent.mode, "client": agent.client, "since": agent.started or agent.created,
            })  # fmt: skip
        today = dt.datetime.fromtimestamp(now, tz=dt.UTC).astimezone()
        midnight = today.replace(hour=0, minute=0, second=0, microsecond=0)
        day = self.history(midnight.timestamp(), (midnight + dt.timedelta(days=1)).timestamp(), DAY, details=False)
        return {
            "now": now, "running": running, "forums": forums, "subagents": agents,
            "sessions": self.board.open_sessions(now - SESSION_SECONDS), "models": self.loads(),
            "runners": self.pool.listing(), "today": day["buckets"][0],
        }  # fmt: skip

    def loads(self) -> list[dict[str, Any]]:
        """Return how busy each chat model is now: the processes on it, its slots or the agents its pledges give at once
        on the runners there are, both no more than the masters' budget gives, and the shares that wait for it; the
        models that have none of these left out, such as a local one the budget gives no agent.
        """
        loads = self.pool.loads()
        report = host_report(self.hosts, self.pool.states(self.hosts))
        supply = self.pool.supply()
        found = []
        for name, model in self.config.models.items():
            if isinstance(model, LocalModel):
                if model.kind != "chat":
                    continue
                capacity = capacity_of(model, report, self.pool.out_now(), self.config.swarm.skip_hosts)
                cap = self.pool.budget.get(name)  # the masters' cap of its agents, if any
                capacity = capacity if cap is None else min(capacity, cap)
            else:
                capacity = int((supply.get(name) or {}).get("online") or 0)
            load = loads.get(name, {"running": 0, "waiting": 0})
            if capacity or load["running"] or load["waiting"]:
                found.append({"model": name, "tier": self.tier(name), "capacity": capacity, **load})
        return found

    def sample(self) -> None:
        """Record, every SAMPLE_SECONDS, how busy the GPU pcs and the models are, for their history on the front page:
        each pc's GPU work, memory and power by the runners' latest probe, while it is fresh; each model's slots; and
        the GPU time that no hub counts, by `meter`.
        """
        now = time.time()
        if now - self._sampled < SAMPLE_SECONDS:
            return
        self._sampled = now
        pcs = []
        if now - self.pool.probe[0] < PROBE_FRESH:
            for host in self.compute():
                gpus = host.get("gpus") or []
                if host.get("error") or not gpus:
                    continue
                busy = [gpu["utilization"] for gpu in gpus if gpu.get("utilization") is not None]
                power = [gpu["power_w"] for gpu in gpus if gpu.get("power_w") is not None]
                pcs.append({
                    "host": host["name"], "utilization": sum(busy) / len(busy) if busy else None,
                    "used_mib": sum(gpu.get("used_mib") or 0 for gpu in gpus),
                    "total_mib": sum(gpu.get("total_mib") or 0 for gpu in gpus),
                    "swarm_mib": sum(p.get("used_mib") or 0 for p in host.get("processes") or [] if p.get("swarm")),
                    "power_w": sum(power) if power else None,
                })  # fmt: skip
        self.board.record_samples(pcs, self.loads())
        self.meter(fresh=now - self.pool.probe[0] < PROBE_FRESH)

    def meter(self, fresh: bool) -> None:
        """Record the GPU time of the local models' slots that no hub counts as its tasks': each user's own, of their
        subagents and their sessions' requests outside the boards, and each subforum's of its Admin's wakes. Its GPU
        draws what `model_power` says, by the runners' latest probe while it is `fresh`.
        """
        used = self.pool.meter()
        power = model_power(self.pool.states(self.hosts)) if used and fresh else {}
        for (forum, model), seconds in used.items():
            self.board.scope(forum).record_gpu(model, seconds, True, None, power.get(model))

    def history(self, start: float, end: float, step: int, details: bool = True) -> dict[str, Any]:
        """Return F9 AI's history from `start` to `end` in buckets of `step` seconds, one of STEPS, local days for
        DAY, for the pictures of the front page: made again at most every HISTORY_SECONDS, by one request at a time.
        Without `details`, the totals alone, without its breakdowns by who and what, as the front page's now takes
        today's.
        """
        if step not in STEPS:
            raise BoardError(f"A step is one of {', '.join(str(step) for step in STEPS)} seconds.")
        if not 0 < end - start <= MAX_DAYS * DAY:
            raise BoardError(f"A range of history ends after it starts, at most {MAX_DAYS} days later.")
        if (end - start) / step > MAX_BUCKETS:
            raise BoardError(f"A range of history has at most {MAX_BUCKETS} steps: take longer ones.")
        key = (start, end, step, details)
        with self._lock:
            found = self._histories.pop(key, None)
            if found is None:
                found = Cached(HISTORY_SECONDS, lambda: self._history(start, end, step, details))
            self._histories[key] = found  # the last asked for last
            for old in list(self._histories)[:-HISTORY_KEPT]:
                del self._histories[old]
        return found.get()

    def _history(self, start: float, end: float, step: int, details: bool = True) -> dict[str, Any]:
        """Return F9 AI's history for `history`."""
        if step == DAY:  # local days, which are 23 or 25 hours long when the clocks change
            first = dt.datetime.fromtimestamp(start, tz=dt.UTC).astimezone().date()
            last = dt.datetime.fromtimestamp(end - 1, tz=dt.UTC).astimezone().date()
            dates = [first + dt.timedelta(days=back) for back in range((last - first).days + 1)]
            edges = [
                dt.datetime.combine(date, dt.time()).astimezone().timestamp()
                for date in [*dates, last + dt.timedelta(days=1)]
            ]
            keys: list[Any] = [date.isoformat() for date in dates]
            start, end = edges[0], edges[-1]
            raw = self.board.history(start, end, None, details)
        else:
            count = math.ceil((end - start) / step)
            edges = [start + index * step for index in range(count + 1)]
            keys = list(range(count))
            raw = self.board.history(start, end, step, details)
        index = {key: position for position, key in enumerate(keys)}
        buckets = [
            {
                "start": edges[position], "end": edges[position + 1], "tokens": dict.fromkeys((*TIERS, "other"), 0),
                "requests_by": dict.fromkeys((*TIERS, "other"), 0), "usd_by": dict.fromkeys((*TIERS, "other"), 0.0),
                "own": 0, "usd": 0.0, "requests": 0, "gpu_hours": 0.0, "kwh": 0.0, "gpu_own": 0.0, "done": 0,
                "failed": 0, "done_own": 0, "failed_own": 0, "accepted": 0, "own_by": dict.fromkeys((*TIERS, "other"), 0),
                "own_requests": 0, "own_clients": {}, "opened": 0, "subagents": 0, "tools": dict.fromkeys(TOOL_VIAS, 0),
                "sources": dict.fromkeys(SOURCES, 0),
                "slots": {"running": 0.0, "capacity": 0.0, "waiting": 0.0},
            }
            for position in range(len(keys))
        ]  # fmt: skip

        def at(row: dict[str, Any]) -> dict[str, Any] | None:
            position = index.get(row["b"])
            return buckets[position] if position is not None else None

        for row in raw["usage"]:
            if (bucket := at(row)) is not None:
                tier = self.tier(row["model"], row["tier"])
                tokens, usd, requests = int(row["tokens"] or 0), float(row["usd"] or 0), int(row["requests"] or 0)
                bucket["tokens"][tier] += tokens
                bucket["requests_by"][tier] += requests
                bucket["usd_by"][tier] += usd
                bucket["own"] += tokens if row["own"] else 0
                if row["own"]:
                    bucket["own_by"][tier] += tokens
                    bucket["own_requests"] += requests
                bucket["usd"] += usd
                bucket["requests"] += requests
        for row in raw["items"]:  # where the tokens came from: a subforum's agents, a user's subagents or sessions
            if (bucket := at(row)) is not None:
                forum = str(row["forum"])
                own = forum.startswith(YOURS)
                source = "board" if not own else "subagent" if row["role"] == "subagent" else "session"
                bucket["sources"][source] += int(row["tokens"] or 0)
        for row in raw["gpu"]:
            if (bucket := at(row)) is not None:
                bucket["gpu_hours"] += float(row["gpu_hours"] or 0)
                bucket["kwh"] += float(row["kwh"] or 0)
                bucket["gpu_own"] += float(row["gpu_hours"] or 0) if row["own"] else 0.0
        for row in raw["own_clients"]:
            if (bucket := at(row)) is not None and int(row["n"] or 0):
                client = str(row["client"] or "other")
                bucket["own_clients"][client] = bucket["own_clients"].get(client, 0) + int(row["n"] or 0)
        for row in raw["opened"]:
            if (bucket := at(row)) is not None:
                bucket["opened"] += int(row["n"] or 0)
        for row in raw["tasks"]:
            if (bucket := at(row)) is not None:
                bucket["done" if row["status"] == "done" else "failed"] += int(row["n"] or 0)
        for row in raw["ended"]:  # the subagents, the work outside the boards, with the tasks
            if (bucket := at(row)) is not None:
                status = "done" if row["status"] == "done" else "failed"
                bucket[status] += int(row["n"] or 0)
                bucket[f"{status}_own"] += int(row["n"] or 0)
        for row in raw["accepted"]:
            if (bucket := at(row)) is not None:
                bucket["accepted"] += 1
        for row in raw["subagents"]:
            if (bucket := at(row)) is not None:
                bucket["subagents"] += int(row["n"] or 0)
        for row in raw["tools"]:
            if (bucket := at(row)) is not None and row["via"] in bucket["tools"]:
                bucket["tools"][row["via"]] += int(row["n"] or 0)
        loads: dict[str, list[dict[str, float] | None]] = {}
        for row in raw["load"]:
            if (bucket := at(row)) is None or row["model"] not in self.config.models:
                continue  # a model taken out of the config, whose old samples tell nothing now
            cells = loads.setdefault(row["model"], [None] * len(buckets))
            cells[index[row["b"]]] = {
                key: round(float(row[key] or 0), 2) for key in ("running", "capacity", "waiting", "most")
            }
            if self.tier(row["model"]) == "local":
                for key in ("running", "capacity", "waiting"):
                    bucket["slots"][key] += float(row[key] or 0)
        pcs: dict[str, list[dict[str, float] | None]] = {}
        for row in raw["pcs"]:
            if at(row) is None:
                continue
            cells = pcs.setdefault(row["host"], [None] * len(buckets))
            cells[index[row["b"]]] = {
                key: round(float(row[key]), 1) for key in ("utilization", "used_mib", "total_mib", "swarm_mib")
                if row[key] is not None
            }  # fmt: skip
        forums = self.forums_of()
        owners = {forum["forum"]: forum["owner"] for forum in forums}
        merged: dict[str, dict[str, Any]] = {}  # by model: a model recorded under two tiers, such as an Admin's, is one
        for row in raw["by_model"]:
            entry = merged.setdefault(str(row["model"]), {
                "model": str(row["model"]), "tier": self.tier(row["model"], row["tier"]), "input": 0, "cached": 0,
                "output": 0, "usd": 0.0, "requests": 0,
            })  # fmt: skip
            for key in ("input", "cached", "output", "requests"):
                entry[key] += int(row[key] or 0)
            entry["usd"] += float(row["usd"] or 0)
        return {
            "start": start, "end": end, "step": step, "buckets": buckets,
            "load": [{"model": model, "tier": self.tier(model), "cells": cells} for model, cells in sorted(loads.items())],
            "pcs": [{"host": host, "cells": cells} for host, cells in sorted(pcs.items())],
            "breakdowns": self.breakdowns(raw, len(buckets), index, owners, merged) if details else {},
        }  # fmt: skip

    def breakdowns(
        self, raw: dict[str, list[dict[str, Any]]], count: int, index: dict[Any, int], owners: dict[str, str],
        models: dict[str, dict[str, Any]],
    ) -> dict[str, list[dict[str, Any]]]:  # fmt: skip
        """Return what the range of history `raw`, of `count` buckets by `index`, holds by user, model, subforum and
        tool, a user's own use outside the boards among the subforums: of the ITEM_ROWS of each that did the most, the
        tokens (of a tool, its calls) in the range and of all time, by where they came from (SOURCES), and in each
        bucket, as `cells`: none, or those of each source.
        """
        kinds: dict[str, dict[str, dict[str, Any]]] = {
            "users": {}, "models": {}, "forums": {}, "tools": {}, "mcp_users": {}, "mcp_tools": {},
        }  # fmt: skip

        def entry(kind: str, name: str, **more: Any) -> dict[str, Any]:
            if name not in kinds[kind]:
                kinds[kind][name] = {
                    "name": name, "total": 0, "all_time": 0, "usd": 0.0, "requests": 0, **dict.fromkeys(SOURCES, 0),
                    "cells": [None] * count, **more,
                }  # fmt: skip
            return kinds[kind][name]

        def add(found: dict[str, Any], b: Any, source: str, n: int, usd: float = 0.0, requests: int = 0) -> None:
            found["total"] += n
            found[source] += n
            found["usd"] += usd
            found["requests"] += requests
            position = index.get(b)
            if position is not None and n:
                cell = found["cells"][position] or [0] * len(SOURCES)
                cell[SOURCES.index(source)] += n
                found["cells"][position] = cell

        def named(forum: str, role: str) -> tuple[str, str, str]:
            own = forum.startswith(YOURS)
            user = forum[len(YOURS) :] if own else owners.get(forum) or "(deleted subforums)"
            source = "board" if not own else "subagent" if role == "subagent" else "session"
            return user, f"{user}, outside the boards" if own else forum, source

        for row in raw["items"]:
            user, place, source = named(str(row["forum"]), str(row["role"]))
            n, usd, requests = int(row["tokens"] or 0), float(row["usd"] or 0), int(row["requests"] or 0)
            model = str(row["model"])
            known = models.get(model, {})
            for found in (
                entry("users", user), entry("forums", place, owner=user, own=source != "board"),
                entry("models", model, tier=self.tier(model, row["tier"]), **{key: known.get(key, 0) for key in ("input", "cached", "output")}),
            ):  # fmt: skip
                add(found, row["b"], source, n, usd, requests)
        for row in raw["tool_items"]:
            add(
                entry("tools", tool_name(str(row["tool"]))),
                row["b"],
                VIA_SOURCE.get(str(row["via"]), "board"),
                int(row["n"] or 0),
            )
        for row in raw["all_usage"]:
            user, place, _ = named(str(row["forum"]), str(row["role"]))
            for kind, name in (("users", user), ("forums", place), ("models", str(row["model"]))):
                if name in kinds[kind]:
                    kinds[kind][name]["all_time"] += int(row["tokens"] or 0)
        for row in raw["all_tools"]:
            name = tool_name(str(row["tool"]))
            if name in kinds["tools"]:
                kinds["tools"][name]["all_time"] += int(row["n"] or 0)
        # How people use MCP: the calls of each user's MCP clients, by user with the tools they called most, and by
        # tool with the users who called it most.
        for row in raw["mcp_items"]:
            user, tool, n = str(row["actor"]), tool_name(str(row["tool"])), int(row["n"] or 0)
            for kind, name, other in (("mcp_users", user, tool), ("mcp_tools", tool, user)):
                found = entry(kind, name, top={})
                add(found, row["b"], "mcp", n)
                found["top"][other] = found["top"].get(other, 0) + n
        for row in raw["all_mcp"]:
            for kind, name in (("mcp_users", str(row["actor"])), ("mcp_tools", tool_name(str(row["tool"])))):
                if name in kinds[kind]:
                    kinds[kind][name]["all_time"] += int(row["n"] or 0)
        for kind in ("mcp_users", "mcp_tools"):
            for found in kinds[kind].values():
                found["top"] = sorted(found["top"].items(), key=lambda item: (-item[1], item[0]))[:MCP_TOP]
        return {
            kind: sorted(found.values(), key=lambda row: -row["total"])[:ITEM_ROWS] for kind, found in kinds.items()
        }

    def front(self, user: str) -> dict[str, Any]:
        """Return what every page of the website shows, for `user`: the subforums, the topics of every subforum, the
        runners, the pledges, the spend and the masters' allocations.
        """
        return {
            **self.front_data(), "user": user, "master": self.is_master(user),
            "subscribed": self.schedules.subscribed(user),  # the recurring swarms they get the reports of, and where
        }  # fmt: skip

    def mcp_users(self) -> list[dict[str, Any]]:
        """Return the users whose MCP clients F9 AI heard of in the last MCP_DAY, one each: their clients, how many
        sessions of them, how many of those are open now, and the tool calls of that day, in all and by tool.
        """
        now = time.time()
        tools: dict[str, list[list[Any]]] = {}  # of each user, [tool, calls], the most called first
        for row in self.board.tool_calls_since(now - MCP_DAY, "mcp"):
            tools.setdefault(str(row["actor"]), []).append([str(row["tool"]), int(row["calls"])])
        found: dict[str, dict[str, Any]] = {}
        for session in self.board.sessions_since(now - MCP_DAY):
            user = str(session["user"])
            calls = sum(count for _, count in tools.get(user, []))  # of the day: a session may be older
            entry = found.setdefault(
                user,
                {"user": user, "clients": [], "sessions": 0, "calls": calls, "open": 0, "tools": tools.get(user, [])},
            )
            entry["sessions"] += 1
            if session["client"] not in entry["clients"]:
                entry["clients"].append(session["client"])
            if session["ended"] is None and session["seen"] >= now - SESSION_SECONDS:
                entry["open"] += 1
        return [{**entry, "clients": sorted(entry["clients"])} for entry in found.values()]

    def front_data(self) -> dict[str, Any]:
        """Return what `front` shows every user: made again at most every FRONT_SECONDS."""
        return self._front.get()

    def _make_front(self) -> dict[str, Any]:
        """Return what `front` shows every user, for `front_data`."""
        return {
            "forums": self.forums_of(), "topics": self.board.topics(30, everywhere=True),
            "runners": self.pool.listing(), "pledges": self.board.pledges(), "supply": self.pool.supply(),
            "mcp": self.mcp_users(), "budget": self.pool.budget,
            "allocations": self.pool.allocations.as_dict(), "recurring": self.schedules.listing(),
            "version": self.board.everywhere_version, "refresh": self.config.swarm.refresh,
        }  # fmt: skip

    def topic_threads(self, topic: str, kind: str | None = None) -> dict[str, Any]:
        """Return the threads of topic `topic` in every subforum, the latest active first, of type `kind` alone if
        given, and how many threads of the topic have each type, for the front page.
        """
        return {
            "threads": self.board.threads(topic=topic, everywhere=True, kind=kind),
            "types": self.board.thread_types(topic=topic, everywhere=True),
        }

    def compute(self) -> list[dict[str, Any]]:
        """Return the GPU pcs, as the runners saw them at their latest probe, for the front page: each with its
        reservations that hold now, `reserved`, and those to come, `upcoming`.
        """
        report = host_report(self.hosts, self.pool.states(self.hosts))
        now, booked = time.time(), self.pool.reservations_ahead()
        for host in report:
            mine = [dataclasses.asdict(found) for found in booked if found.pc == host["name"]]
            host["reserved"] = [found for found in mine if found["since"] <= now]
            host["upcoming"] = [found for found in mine if found["since"] > now]
        return report

    # The pcs the users reserve.

    def pc_named(self, text: str) -> str:
        """Return the GPU pc of F9 AI that `text` names: by its name, its address or its number."""
        try:
            return reservations.pc_of({host.name: host.config.ssh for host in self.hosts}, text)
        except ValueError as e:
            raise BoardError(str(e)) from None

    def reserve(self, user: str, data: dict[str, Any]) -> dict[str, Any]:
        """Reserve the pc that `data` names for `user`, from its `start` until its `end`, in seconds since 1970, or for
        its `minutes` from its `start`, by default now: F9 AI keeps off it while it holds, and its servers there
        stop, at once when it holds now.
        Return the reservation, with those of `user` of the pc it overlaps or meets; the servers the latest probe saw
        up or loading there, which stop now; and the users whose runners were asked to stop them.
        """
        pc = self.pc_named(str(data.get("pc") or ""))
        now = time.time()
        try:
            since, until = reservations.times_of(data.get("start"), data.get("minutes"), data.get("end"), now)
        except ValueError as e:
            raise BoardError(str(e)) from None
        made = self.pool.reserve(pc, user, since, until)
        held = reservations.held_text(made, now)
        asked: list[str] = []
        running: list[str] = []
        if made.since <= now:  # it holds now: the servers there stop at once; else as it begins, see Pool.keep_off
            served = [
                name
                for name, model in self.config.models.items()
                if isinstance(model, LocalModel) and pc in model.hosts
            ]
            asked = self.pool.clear(pc, served, held)
            [state] = self.pool.states([host for host in self.hosts if host.name == pc])
            running = sorted(name for name, server in state.servers.items() if server.healthy or server.supervised)
        text = f"{held}: F9 AI keeps off it"
        self.board.log(reservations.KIND, user, pc, text)
        logger.info(text)
        return {"reservation": dataclasses.asdict(made), "servers": running, "asked": asked}

    def unreserve(self, user: str, data: dict[str, Any]) -> dict[str, Any]:
        """Release a reservation, or cancel one to come: the one `data` names by its `id`; else the one of the pc it
        names, by `user`, or by the user it names, that holds now, else their next one. `user` releases their own; a
        master any. Return the pc and the reservation.
        """
        ident = str(data.get("id") or "")
        if ident:
            found = self.pool.reservation(ident)
            if found is None:
                raise NotFound("No such reservation now: it is over, or released already.")
        else:
            pc = self.pc_named(str(data.get("pc") or ""))
            whose = str(data.get("user") or user)
            found = self.pool.next_reservation(pc, whose)
            if found is None:
                raise NotFound(f"{whose} holds no reservation of {pc} now, nor one to come.")
        if found.user != user and not self.is_master(user):
            raise Forbidden(f"The reservation of {found.pc} is {found.user}'s: they release it, or a master does.")
        if self.pool.unreserve(found.id) is None:
            raise NotFound("No such reservation now: it is over, or released already.")
        whose = "their" if found.user == user else f"{found.user}'s"
        text = f"{user} released {whose} reservation of {found.pc} {reservations.span_text(found)}"
        self.board.log(reservations.KIND, user, found.pc, text)
        logger.info(text)
        return {"released": found.pc, "reservation": dataclasses.asdict(found)}

    def costs(self) -> dict[str, Any]:
        """Return what every subforum spent together, for the front page, with the owner and state of each; and what
        each user spent outside the boards, as state outside. Made again at most every COSTS_SECONDS.
        """
        return self._costs.get()

    def _make_costs(self) -> dict[str, Any]:
        """Return what every subforum spent together, for `costs`."""
        found = self.board.costs()
        known = {forum["forum"]: forum for forum in self.forums_of()}
        for row in found["by_forum"]:
            if row["forum"].startswith(YOURS):  # a user's own use, outside the boards
                row.update(owner=row["forum"][len(YOURS) :], status="outside")
                continue
            forum = known.get(row["forum"], {})
            row.update(owner=forum.get("owner") or "", status=forum.get("status") or "deleted")
        return found

    # The pledges.

    def pledge(self, user: str) -> dict[str, Any]:
        """Return the pledge of `user`, for the website and `f9-ai login`: what they give F9 AI, a share of the
        week of their Claude subscription and their CERN models or not; their runner; and the masters' budget, which
        says how many agents of each Claude and CERN model F9 AI runs.
        """
        runner = next((found for found in self.pool.listing() if found["user"] == user), None)
        return {"user": user, "pledge": self.board.pledge_of(user), "runner": runner, "budget": self.pool.budget}

    def set_pledge(self, user: str, data: dict[str, Any]) -> dict[str, Any]:
        """Keep what `user` pledges F9 AI, and return their pledge as `pledge` does: the share of the week of their
        Claude subscription and their CERN models or not, each as they had it unless they give another.
        """
        old = self.board.pledge_of(user)
        pledge = self.pool.set_pledge(user, data.get("quota_pct", old["quota_pct"]), data.get("cern", old["cern"]))
        self.show_now()  # the front page shows every pledge
        logger.info(f"{user} pledges {pledge_text(pledge)}")
        return self.pledge(user)

    # The rounds.

    def back_up(self) -> Path | None:
        """Copy the board to the backups folder once a day, keep the latest copies, and return the new one."""
        if not self.settings.backups or time.time() - self._backed_up < BACKUP_SECONDS:
            return None
        folder = Path(self.settings.backups)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.chmod(0o700)
        path = folder / f"board-{time.strftime('%Y%m%d-%H%M%S')}.db"
        self.board.backup(path)
        self._backed_up = time.time()
        for old in sorted(folder.glob("board-*.db"))[: -self.settings.keep_backups]:
            old.unlink()
        logger.info(f"The board is backed up to {path}")
        return path

    def capacity(self, model: LocalModel) -> int:
        """Return how many requests the servers of local `model` take at once, by the runners' latest probe: those
        that run, and those that could start; not on the pcs the masters took out of it.
        """
        report = host_report(self.hosts, self.pool.states(self.hosts))
        return capacity_of(model, report, self.pool.out_now(), self.config.swarm.skip_hosts)

    def lease(self, token: str, model: str) -> dict[str, Any]:
        """Return a lease of a slot of local `model` for a request of a user's session without a board, which their
        runner makes, in their fair share; or how long to wait for their turn.
        """
        found = self.config.models.get(model)
        if not isinstance(found, LocalModel):
            raise BoardError(f"{model} is no local model: only the GPU pcs' slots are leased.")
        key = self.pool.lease(token, model, self.capacity(found))
        return {"lease": key} if key is not None else {"wait": LEASE_WAIT}

    def used(self, token: str, data: dict[str, Any]) -> dict[str, Any]:
        """Record what a request of the session of the user of runner `token` used of a local or CERN model, made on
        their own runner, such as one of VS Code to their endpoint, with the tool calls whose results it brought back:
        as their own use without a board.
        """
        runner = self.pool.runner(token)
        if runner is None:
            raise NotFound("Unknown runner: say hello again.")
        model = str(data.get("model") or "")
        if not isinstance(self.config.models.get(model), LocalModel | CernModel):
            raise BoardError(f"{model} is no model of the endpoints: a local or CERN one.")
        given = data.get("usage")
        usage: dict[str, Any] = given if isinstance(given, dict) else {}

        def count(key: str) -> int:
            value = usage.get(key)
            return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0

        seconds = data.get("seconds")
        client = client_name(str(data.get("client") or ""))[:CLIENT_CHARS]
        board = self.board.scope(f"{YOURS}{runner.user}")
        board.record_usage(
            runner.user, model, self.tier(model), input_tokens=count("input_tokens") + count("cache_creation_input_tokens"),
            cached_tokens=count("cache_read_input_tokens"), output_tokens=count("output_tokens"),
            seconds=float(seconds) if isinstance(seconds, int | float) and seconds > 0 else 0.0, role="session",
            runner=runner.user, client=client, requests=1,
        )  # fmt: skip
        board.record_tools(runner.user, tool_counts(data.get("tools")), "session", client)
        return {"taken": True}

    def mcp(self, user: str, data: dict[str, Any]) -> dict[str, Any]:
        """Take what the MCP session of a client of `user`, such as VS Code's, tells: that it opened, that it is still
        open with the tool calls since it last told, or that it ended.
        """
        ident = str(data.get("session") or "")
        if not SESSION_ID.fullmatch(ident):
            raise BoardError("A session names itself by 16 hexadecimal digits.")
        client = client_name(str(data.get("client") or ""))[:CLIENT_CHARS]
        tools = tool_counts(data.get("tools"))
        self.board.scope(f"{YOURS}{user}").record_tools(user, tools, "mcp", client)
        ended = data.get("event") == "close"
        self.board.keep_session(ident, user, "mcp", client, calls=sum(tools.values()), ended=ended)
        return {"taken": True}

    def tick(self) -> None:
        """Do one round: the pool's upkeep, the subagents of the users, then the round of every open subforum, each in
        turn going first.
        """
        self.pool.upkeep()
        self.pool.keep_off(self.hosts)  # a server that runs on a reserved pc all the same stops
        self.subagents.step()
        try:
            self.optimizer.step()
        except (OSError, sqlite3.Error, BoardError) as e:
            logger.warning(f"The prompt optimization's round failed: {e}")
        try:
            self.sample()
        except (OSError, sqlite3.Error) as e:
            logger.warning(f"How busy the pcs and the models are was not sampled: {e}")
        try:
            self.back_up()
        except (OSError, sqlite3.Error) as e:
            logger.warning(f"The backup of the board failed: {e}")
        try:
            self.schedules.step()
        except (OSError, sqlite3.Error) as e:
            logger.warning(f"The round of the recurring swarms failed: {e}")
        with self._lock:
            forums = sorted(self.hubs)
            hubs = dict(self.hubs)
        background = set()
        for name, found in hubs.items():
            if found.board.get("background"):
                background.add(name)
        self.pool.background = background  # they take only what no other swarm waits for
        if forums:
            self._turn = (self._turn + 1) % len(forums)
            forums = forums[self._turn :] + forums[: self._turn]
        for forum in forums:
            hub = self.hubs.get(forum)
            if hub is None:
                continue
            try:
                if hub.stopping:
                    with self._lock:
                        del self.hubs[forum]
                        # Its tasks and its wake end on the runners meanwhile: the other subforums go on.
                        closing = threading.Thread(
                            target=self.finish, args=(forum, hub), daemon=True, name=f"close-{forum}"
                        )
                        self._closing[forum] = closing
                        closing.start()  # under the lock: no reopening finds it closed but not yet closing
                    continue
                hub.tick()
            except Exception as e:  # noqa: BLE001  one subforum's failure must not stop the others
                logger.warning(f"The round of {forum} failed: {type(e).__name__}: {e}")

    def keep_knowledge(self) -> None:
        """Bring the knowledge base up to date at the start: index what changed in its folder while the daemon was
        down, index anew the documents whose embedded text changes when its rule changed, find again the documents
        close in meaning to each when the
        rule of that changed, and name the users who added the documents from before the users were kept.
        """
        if self.knowledge is None:
            return
        self.knowledge.sync()
        heads = self.knowledge.refresh_embedded()
        if heads:
            logger.info(
                f"The knowledge base indexed {heads} document(s) anew without their authors in what it embeds: their "
                "heads embed again, and their other passages keep their vectors"
            )
        looked = self.knowledge.renear()
        if looked:
            logger.info(f"The knowledge base found again the documents close in meaning to {looked} document(s)")
        named = self.knowledge.fill_users()
        if named:
            logger.info(f"The knowledge base names the users who added {named} document(s)")

    def read_forever(self) -> None:
        """Have the runners read the knowledge base's PDFs and images without a TeX source with Docling's model, one
        at a time, the longest waiting first, those from before it read them too. Each keeps pdftotext's text, or
        none, until then, and for good when Docling cannot read it. Write the web pages from before in Markdown first.
        """
        if self.knowledge is None or not self.config.docling.enabled:
            return
        try:
            docling.check(self.config.docling)
        except ValueError as e:  # else each PDF would fail, and keep pdftotext's text for good
            logger.error(f"Docling reads no PDF: {e}")
            return
        written = self.knowledge.reread_pages()
        if written:
            logger.info(f"Docling wrote {written} web page(s) of the knowledge base from before in Markdown")
        queued = self.knowledge.queue_unread()
        if queued:
            logger.info(f"Docling will read the PDFs and images of {queued} document(s) of the knowledge base")
        wait = READ_EVERY
        while not self._stopping.wait(wait):
            wait = self.read_round()

    def read_round(self) -> float:
        """Have a runner read the PDF or image that waits the longest with Docling, and return how long to wait for
        the next: at once after one, longer when none waits or no runner could take it.
        """
        knowledge = self.knowledge
        found = knowledge.unread() if knowledge is not None else None
        if knowledge is None or found is None:
            return READ_EVERY
        doc, queued = found
        path = knowledge.original(doc)
        if path is None:  # its files changed by hand
            knowledge.missed_reading(doc, queued, "It has no PDF or image to read.")
            return 0.1
        settings = self.config.docling
        try:  # as long as its pages may take, should one pc read them all: never that of the longest of all
            pages = min(docling.pages_of(path), settings.max_pages)
        except (RuntimeError, OSError):  # a PDF that pdfium cannot open: the runner says why
            pages = 1
        timeout = READ_START + pages * settings.page_seconds / settings.concurrency
        status, output = self.pool.convert(path, timeout)
        if status == "wait":
            if output != self._read_wait:
                logger.info(f"Docling waits to read the PDFs: {output[:300]}")
            self._read_wait = output
            return READ_BACKOFF
        self._read_wait = ""
        if status == "done":
            if knowledge.keep_reading(doc, queued, output):
                logger.info(f"Docling read {path.name} of {doc}")
        elif knowledge.missed_reading(doc, queued, output[:300]):
            logger.warning(f"Docling could not read {path.name} of {doc}, which keeps the text it has: {output[:300]}")
        else:
            logger.info(f"Docling could not read {path.name} of {doc}, and tries again later: {output[:300]}")
        return 0.1

    def map_forever(self) -> None:
        """Draw the knowledge base's map of meaning anew whenever its heads changed: looked at every MAP_EVERY
        seconds, the drawing in a process of its own, so that the daemon serves on meanwhile.
        """
        wait = MAP_FIRST
        while not self._stopping.wait(wait):
            wait = MAP_EVERY
            self.map_round()

    def map_round(self) -> int:
        """Draw the map of meaning anew if the heads changed, and return how many documents it places: 0 if none
        changed, or when the drawing failed, which the next look tries again.
        """
        if self.knowledge is None:
            return 0
        started = time.monotonic()
        try:
            placed = self.knowledge.redraw()
        except (RuntimeError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as e:
            logger.warning(f"The knowledge base's map of meaning was not drawn: {type(e).__name__}: {e}")
            return 0
        if placed:
            seconds = time.monotonic() - started
            logger.info(f"The knowledge base's map of meaning is drawn anew: {placed} document(s), {seconds:.0f} s")
        return placed

    def embed_forever(self) -> None:
        """Have the runners embed the board's posts and tasks without a vector yet, the newest first, so that its
        search, its news and its planners find them by meaning: those from before too, a batch at a time.
        """
        model = embedding_model(self.config.models)
        if model is None or not self.board.vectors:
            return
        wait = EMBED_EVERY
        while not self._stopping.wait(wait):
            wait = self.embed_round(model.name)

    def embed_round(self, model: str) -> float:
        """Embed a batch of the posts and one of the tasks without a vector of embedding model `model`, then one of
        the roles of the library and one of the passages of the knowledge base, and return how long to wait for the
        next round: at once while posts from before wait, longer when no runner reaches the GPU pcs or no pc serves
        the model.
        """
        wait = EMBED_EVERY
        self.board.keep_vectors_of(model)
        for kind in VECTOR_KINDS:
            rows = self.board.unembedded(kind, EMBED_BATCH)
            if not rows:
                continue
            vectors = self.pool.embed([str(row["text"]) for row in rows])
            if vectors is None:
                return EMBED_BACKOFF
            pairs = zip(rows, vectors, strict=True)
            self.board.store_vectors(
                kind, [(int(row["ref"]), str(row["forum"]), vector) for row, vector in pairs], model
            )
            if len(rows) == EMBED_BATCH:
                wait = 0.1
        if wait == EMBED_EVERY:  # the roles and skills of the library, which the Admins search by meaning
            self.library.keep_vectors_of(model)
            for kind in ("role", "skill"):
                items = self.library.unembedded(EMBED_BATCH, kind)
                if not items:
                    continue
                vectors = self.pool.embed([text for _, text in items])
                if vectors is None:
                    return EMBED_BACKOFF
                self.library.store_vectors(
                    [(item, vector) for (item, _), vector in zip(items, vectors, strict=True)], model, kind
                )
                if len(items) == EMBED_BATCH:
                    wait = 0.1
        if self.knowledge is not None and wait == EMBED_EVERY:  # after the board's: its posts are news for agents
            self.knowledge.keep_vectors_of(model)
            passages = self.knowledge.unembedded(KNOWLEDGE_BATCH)
            if passages:
                vectors = self.pool.embed([text for _, text in passages])
                if vectors is None:
                    return EMBED_BACKOFF
                self.knowledge.store_vectors(
                    [(chunk, vector) for (chunk, _), vector in zip(passages, vectors, strict=True)], model
                )
                if len(passages) == KNOWLEDGE_BATCH:
                    wait = 0.1
            if len(passages) < KNOWLEDGE_BATCH:  # every passage has its vector: and the documents close in meaning?
                looked = self.knowledge.renear()
                if looked:
                    logger.info(
                        f"The knowledge base found again the documents close in meaning to {looked} document(s)"
                    )
        return wait

    # The knowledge base, which every agent and user reads, and the agents whose skills give it keep.

    def knowledge_api(
        self, token: str, method: str, parts: list[str], query: dict[str, str], data: dict[str, Any]
    ) -> Any:
        """Answer a call to the knowledge base, at /api/knowledge/`parts`: of a user, who may do anything there, or
        of an agent, which reads, and writes with the tools its skills give it.
        """
        if self.knowledge is None:
            raise NotFound("F9 AI has no knowledge base: set swarm.knowledge_dir in its config.")
        who, forum, tools = self.knowledge_caller(token)

        def allow(tool: str) -> None:
            if tools is not None and tool not in tools:
                raise Forbidden(f"{who} has no skill that gives {tool}.")

        base = self.knowledge
        if method == "GET":
            if parts == ["search"]:
                text = query.get("q", "")
                vectors = self.pool.embed([text], query=True) if text.strip() else None
                vector = vectors[0] if vectors else None
                rerank = self.pool.rerank if reranking_model(self.config.models) else None
                return base.search(
                    text, int(query.get("k", 8)), vector, query.get("topic", ""), query.get("since", ""),
                    query.get("until", ""), query.get("kind", ""), query.get("sort", ""), rerank,
                )  # fmt: skip
            if parts == ["documents"]:
                return base.documents(
                    query.get("sort", "added"), query.get("order", ""), query.get("topic", ""),
                    int(query.get("page", 1)), int(query.get("per", 0)),
                )  # fmt: skip
            if parts == ["topics"]:
                return base.topics()
            if parts == ["aliases"]:  # the topics merged into others: old -> kept
                return base.aliases()
            if parts == ["todo"]:
                return base.todo(query.get("topic", ""), int(query.get("most", 20)))
            if parts == ["graph"]:
                return base.graph()
            if parts == ["arxiv"]:
                allow("arxiv_search")
                return base.arxiv_search(query.get("q", ""), int(query.get("max", 10)))
            if len(parts) == 2 and parts[0] == "documents":
                return base.get(parts[1])
            if len(parts) == 3 and parts[0] == "documents" and parts[2] == "find":
                text = query.get("q", "")
                if not text.strip():
                    raise KnowledgeError("Say what to find in it: words, or a question.")
                vectors = self.pool.embed([text], query=True)
                return base.find(parts[1], text, int(query.get("k", FIND)), vectors[0] if vectors else None)
            if len(parts) == 3 and parts[0] == "documents" and parts[2] == "file":
                return base.read(parts[1], query.get("file", ""), int(query.get("offset", 0)))
        if method == "POST":
            if parts == ["places"]:  # a part of the base on a map of its own: its documents, too many for an address
                docs = data.get("docs")
                return {"places": base.part_places([str(doc) for doc in docs] if isinstance(docs, list) else [])}
            if parts == ["documents"]:
                allow("knowledge_add")
                return base.add(
                    str(data.get("source", "")), who, forum, title=str(data.get("title", "")),
                    content=str(data.get("content", "")), filename=str(data.get("filename", "")),
                    topics=listed(data.get("topics")),
                )  # fmt: skip
            if parts == ["prefetch"]:
                allow("knowledge_add")
                papers = data.get("arxiv")
                return {"records": base.prefetch([str(paper) for paper in papers] if isinstance(papers, list) else [])}
            if len(parts) == 3 and parts[0] == "documents" and parts[2] == "summary":
                allow("knowledge_summarize")
                return base.summarize(
                    parts[1], str(data.get("summary", "")), str(data.get("conclusions", "")), who, forum,
                    topics=listed(data.get("topics")),
                )  # fmt: skip
            if len(parts) == 3 and parts[0] == "documents" and parts[2] == "topics":
                allow("knowledge_tag")
                topics, drop = listed(data.get("topics")), listed(data.get("drop"))
                return {"topics": base.tag(parts[1], topics, who, forum, bool(data.get("replace")), drop)}
            if parts == ["topics", "merge"]:
                allow("knowledge_merge")
                return base.merge_topic(
                    str(data.get("old", "")), str(data.get("kept", "")), who, forum, str(data.get("reason", ""))
                )
            if len(parts) == 3 and parts[0] == "documents" and parts[2] == "edit":
                allow("knowledge_edit")
                changes = {key: value for key, value in data.items() if key != "reason"}
                return base.edit(parts[1], changes, str(data.get("reason", "")), who, forum)
            if len(parts) == 3 and parts[0] == "documents" and parts[2] == "remove":
                allow("knowledge_remove")
                # Whoever added it removes it, or a master of F9 AI in person.
                added = base.user_of(parts[1])
                acting = self.owner_of(forum) if forum else who  # an agent or an Admin acts for its subforum's owner
                master = not forum and self.is_master(who)
                if acting != added and not master:
                    raise Forbidden(
                        f"{added or 'Someone else'} added {parts[1]}: only they, or a master, may remove it."
                    )
                return base.remove(parts[1], str(data.get("reason", "")), who, forum)
        raise NotFound(f"No page /api/knowledge/{'/'.join(parts)}.")

    def through_cern(self, url: str) -> Page:
        """Return `url`, a file of CDS, as a runner fetched it through its tunnel to CERN, for the knowledge base: CDS
        lets CERN's network in without its bot check.
        """
        status, output, body = self.pool.through_cern(url, FETCH_SECONDS)
        if status != "done":
            raise KnowledgeError(f"{url} could not be fetched through CERN: {output}")
        found = json.loads(output)
        return Page(str(found["url"]), str(found["type"]), body, str(found.get("charset") or "utf-8"))

    def through_indico(self, url: str, user: str) -> Page:
        """Return `url`, a page or a file that Indico protects, as the runner of `user` fetched it with their Indico API
        token, for the knowledge base: the daemon reads nobody's token. Of what CERN protects, Indico's alone.
        """
        if not self.config.indico.owns(url):
            raise KnowledgeError(
                f"{url} asks for a CERN login, and the knowledge base keeps nothing of it: of what CERN protects, it "
                "takes Indico's pages alone, with the Indico API token of who adds them."
            )
        status, output, body = self.pool.through_indico(url, user, FETCH_SECONDS)
        if status != "done":
            raise KnowledgeError(output if output.startswith("Indico protects") else f"Indico protects {url}: {output}")
        found = json.loads(output)
        return Page(str(found["url"]), str(found["type"]), body, str(found.get("charset") or "utf-8"))

    def through_cds(self, url: str, user: str) -> Page:
        """Return `url`, a page or a file of CDS, as the runner of `user` fetched it, signed in to CDS with the ticket
        of their CERN account, for the knowledge base: the daemon holds nobody's ticket. Of CDS alone.
        """
        address = f"https://{url[len('http://') :]}" if url.startswith("http://") else url  # as records name files
        if not self.config.cds.owns(address):
            raise KnowledgeError(f"{url} is no address of CDS: a runner signs in to CDS alone for the base.")
        status, output, body = self.pool.through_cds(address, user, FETCH_SECONDS + 3 * self.config.cds.timeout)
        if status != "done":
            raise KnowledgeError(output if output.startswith("CDS restricts") else f"CDS restricts {url}: {output}")
        found = json.loads(output)
        return Page(str(found["url"]), str(found["type"]), body, str(found.get("charset") or "utf-8"))

    def knowledge_image(self, token: str, doc: str, path: str) -> tuple[bytes, str]:
        """Return image `path` of document `doc` of the knowledge base, and its media type, for whoever reads it."""
        if self.knowledge is None:
            raise NotFound("F9 AI has no knowledge base: set swarm.knowledge_dir in its config.")
        self.knowledge_caller(token)
        return self.knowledge.raw(doc, path)

    def code_caller(self, token: str) -> tuple[str, str | None]:
        """Return who calls the code base with `token`, and the user when it is one, who changes it: an agent of a
        subforum, its Admin or a user's subagent reads it, and that alone.
        """
        found = self.board.find_actor(token)
        if found is not None:
            forum, actor = found
            return f"{actor['name']} of {forum}", None
        agent = self.subagents.of_token(token)
        if agent is not None:
            return f"subagent {agent.id} of {agent.user}", None
        user = self.user(token)
        return user, user

    def code_api(self, token: str, method: str, parts: list[str], query: dict[str, str], data: dict[str, Any]) -> Any:
        """Answer a call to the code base at /api/code/`parts`: a user's, who adds, updates, switches and removes its
        repositories and reads them; an agent's, which reads them.
        """
        if self.code is None:
            raise NotFound("F9 AI has no code base: set swarm.code_dir in its config.")
        code = self.code
        who, user = self.code_caller(token)

        def changing() -> str:
            if user is None:
                raise Forbidden(f"{who} reads the code base; the users change it.")
            return user

        try:
            if parts == [] and method == "GET":
                return {"repos": code.listing()}
            if parts == [] and method == "POST":
                return code.add(changing(), str(data.get("url") or ""), str(data.get("branch") or ""))
            # The repository a call is of, by its name, such as atlas/athena, which has slashes: a parameter, never a
            # part of the path.
            action = "/".join(parts)
            if method == "GET" and action == "read":
                return code.read(
                    query.get("repo", ""), query.get("file", ""), int(query.get("offset") or 0), query.get("branch", "")
                )
            if method == "GET" and action == "grep":
                return code.grep(
                    query.get("repo", ""), query.get("pattern", ""), query.get("branch", ""), query.get("path", "")
                )
            if method == "GET" and action == "branches":
                return code.branches(query.get("repo", ""))
            if method == "POST" and action == "tool":  # a tool of codebase-memory-mcp, which everyone reads with
                arguments = data.get("arguments")
                return code.tool(str(data.get("tool") or ""), arguments if isinstance(arguments, dict) else {})
            if method == "POST":
                name = str(data.get("repo") or "")
                if action == "update":
                    return code.update(changing(), name, str(data.get("branch") or ""))
                if action == "index":
                    changing()
                    return code.reindex(name)
                if action == "remove":
                    mover = changing()
                    return {"removed": code.remove(mover, name, self.is_master(mover))}
        except Missing as e:
            raise NotFound(str(e)) from None
        except PermissionError as e:
            raise Forbidden(str(e)) from None
        except CodeError as e:
            raise BoardError(str(e)) from None
        raise NotFound(f"No {method} /api/code/{'/'.join(parts)}.")

    def knowledge_caller(self, token: str) -> tuple[str, str, set[str] | None]:
        """Return who calls the knowledge base with `token`, the subforum of an agent, and the tools it may use: an
        agent those its skills give, a user's subagent arXiv's search, the Admin of a subforum and a user every one
        (None).
        """
        found = self.board.find_actor(token)
        if found is None:
            agent = self.subagents.of_token(token)
            if agent is not None:  # a user's subagent: it reads and searches arXiv, and writes nothing
                return f"subagent {agent.id} of {agent.user}", "", {"arxiv_search"}
            return self.user(token), "", None
        forum, actor = found
        if actor["rank"] == "admin":
            return f"the Admin of {forum}", forum, None
        hub = self.hubs.get(forum)
        if hub is None:
            raise Forbidden(f"Subforum {forum} is closed.")
        return str(actor["name"]), forum, set(hub.crew.skill_tools(str(actor["name"])))

    def stop(self) -> None:
        """Ask the daemon to stop; the subforums stay open, and go on when it starts again."""
        self._stopping.set()

    def run(self) -> None:
        """Serve the website and the API, and run the rounds of the subforums, until stopped."""
        prepare_shared()
        stacks = (self.directory / "stacks.txt").open("a")  # `kill -USR1 <pid>` writes the stack of every thread there
        faulthandler.register(signal.SIGUSR1, file=stacks, all_threads=True)
        self.load()
        server = DaemonServer(("127.0.0.1", self.settings.port), self)
        threading.Thread(target=server.serve_forever, daemon=True, name="http").start()
        threading.Thread(target=self.serve_logins, daemon=True, name="logins").start()
        threading.Thread(target=self.embed_forever, daemon=True, name="embedder").start()
        threading.Thread(target=self.read_forever, daemon=True, name="reader").start()
        if self.knowledge is not None:  # the folder may have changed while the daemon was down, by hand or not
            threading.Thread(target=self.keep_knowledge, daemon=True, name="knowledge").start()
            threading.Thread(target=self.map_forever, daemon=True, name="map").start()
        info = {"pid": os.getpid(), "port": server.server_address[1], "started": time.time()}
        (self.directory / "daemon.json").write_text(json.dumps(info))
        logger.info(f"The F9 AI daemon serves 127.0.0.1:{server.server_address[1]}, {len(self.hubs)} subforum(s) open")
        try:
            while not self._stopping.wait(self.config.swarm.refresh):
                self.tick()
        finally:
            server.shutdown()
            server.server_close()
            for hub in list(self.hubs.values()):
                hub.checker.stop(5)  # their processes run on, on the runners, and their hubs go on at the next start
                hub.jobs.stop(5)  # before the board closes under their watch
            (self.directory / "daemon.json").unlink(missing_ok=True)
            (self.directory / "login.sock").unlink(missing_ok=True)
            if self.code is not None:
                self.code.close()  # codebase-memory-mcp's daemon, with Lens
            self.library.close()
            self.board.close()
            faulthandler.unregister(signal.SIGUSR1)
            stacks.close()
            logger.info("The F9 AI daemon stopped")

    def serve_logins(self) -> None:
        """Hand each user of this machine who connects to the login socket their token: the socket knows them by
        their user id.
        """
        path = self.directory / "login.sock"
        path.unlink(missing_ok=True)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
            path.chmod(0o666)
            server.listen(16)
            server.settimeout(1.0)
            while not self._stopping.is_set():
                try:
                    connection, _ = server.accept()
                except TimeoutError:
                    continue
                with connection:
                    credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                    _, uid, _ = struct.unpack("3i", credentials)
                    try:
                        user = pwd.getpwuid(uid).pw_name
                        answer = {"user": user, "token": self.board.user_token(user)}
                    except KeyError:
                        answer = {"error": f"No user with id {uid} on this machine."}
                    connection.sendall(json.dumps(answer).encode())

    # The callers.

    def user(self, token: str) -> str:
        """Return the user whose token is `token`."""
        found = self.board.user_of(token)
        if found is None:
            raise Forbidden("Unknown token: sign in with `f9-ai login`, and take your link from `f9-ai board`.")
        blocked = self.board.blocked(found)
        if blocked:
            raise Forbidden(f"F9 AI's master blocked {found}: {blocked}")
        return found

    def as_user(self, forum: str, user: str) -> Actor:
        """Return who `user` is in subforum `forum`: its user when they own it, and in the subforum of another a viewer,
        who reads. Its Admin is the hub's alone.
        """
        board = self.board.scope(forum)
        if board.get("owner") != user:
            return Actor("viewer", "viewer")
        return Actor(owner_actor(board), "user")

    def talk(self, forum: str, user: str, method: str, data: dict[str, Any]) -> dict[str, Any]:
        """Send `user`'s message from outside the website to the Admin of subforum `forum`, whose owner allows external
        communication, and return its id; or return their conversation with its Admin. Any user of F9 AI may: its
        owner as themself, another as a guest of the board, by their name. A message wakes the Admin at once.
        """
        if not forum:
            raise BoardError("Say which subforum's Admin you talk to.")
        hub = self.hub_of(forum)
        board = hub.board
        if board.get("external") != "1":
            raise Forbidden(
                f"The Admin of subforum {forum} takes no messages from outside its website: its owner did not allow "
                "external communication."
            )
        name = owner_actor(board) if board.get("owner") == user else hub.guest_name(user)
        if method != "POST":
            return {"as": name, "messages": board.messages(name, limit=100, other="admin")}
        if forum not in self.hubs:
            raise BoardError(f"Subforum {forum} does not run: its Admin answers no more.")
        rank = "user" if board.get("owner") == user else "guest"
        return {"as": name, "id": hub.talk(Actor(name, rank), str(data.get("text") or ""))}


class DaemonServer(ThreadingHTTPServer):
    """HTTP server that hands requests to the `Swarm`."""

    daemon_threads = True

    def __init__(self, address: tuple[str, int], swarm: Swarm) -> None:
        super().__init__(address, DaemonHandler)
        self.swarm = swarm


class DaemonHandler(BaseHTTPRequestHandler):
    """Answer the website, the API of the agents and the users, and the runners."""

    protocol_version = "HTTP/1.1"  # the runners and the hubs' clients keep their connections
    timeout = 300  # seconds an idle connection stays open
    server: DaemonServer

    def _token(self, query: dict[str, str]) -> str:
        header = self.headers.get("Authorization", "")
        return header.removeprefix("Bearer ").strip() if header.startswith("Bearer ") else query.get("token", "")

    def _body(self, limit: int = BODY_LIMIT) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length > limit:
            raise BoardError("The request is too large.")
        data = json.loads(self.rfile.read(length) or b"{}") if length else {}
        if not isinstance(data, dict):
            raise BoardError("The request body must be a JSON object.")
        return data

    def _handle(self, method: str) -> None:
        url = urlsplit(self.path)
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        swarm = self.server.swarm
        start = time.monotonic()
        try:
            if self.headers.get("Host", "").startswith(HOST):  # a page of Lens, or a call of one
                self._lens(method, url.path, query)
                return
            parts = [part for part in url.path.split("/") if part]
            data = self._body(FILE_LIMIT if parts == FILE_ROUTE else BODY_LIMIT) if method == "POST" else {}
            token = self._token(query)
            if method == "GET" and not parts:
                self._send(200, page("front.html", refresh=str(swarm.config.swarm.refresh)).encode(), "text/html")
                return
            if method == "GET" and parts[:1] == ["katex"]:
                self._static(KATEX, parts[1:])
                return
            if method == "GET" and parts == ["health"]:
                self._json(200, {"ok": True, "forums": len(swarm.hubs), "runners": len(swarm.pool.runners)})
                return
            if parts == ["runner", "relay"] and method == "POST":
                self._relay(swarm, token, data)
                return
            if parts[:1] == ["runner"] and method == "POST":
                self._json(200, self.runner(swarm, parts[1:], token, data))
                return
            if parts == ["api", "front"]:
                self._json(200, swarm.front(swarm.user(token)))
                return
            if parts[:2] == ["api", "library"]:  # every user reads the role and the skill library, and adds to them
                user = swarm.user(token)
                kind = {"roles": "role", "skills": "skill"}.get(parts[2] if len(parts) > 2 else "")
                if method == "GET" and parts == ["api", "library"]:
                    self._json(200, swarm.library_page(user))
                elif method == "POST" and parts == ["api", "library", "roles"]:
                    self._json(200, swarm.add_role(user, data))
                elif method == "POST" and parts == ["api", "library", "skills"]:
                    self._json(200, swarm.add_skill(user, data))
                elif kind is not None and len(parts) == 4 and method == "GET":
                    self._json(200, swarm.library_entry(user, kind, parts[3]))
                elif kind is not None and len(parts) == 4 and method == "POST":
                    self._json(200, swarm.edit_entry(user, kind, parts[3], data))
                elif kind is not None and len(parts) == 5 and parts[4] in ("retire", "restore") and method == "POST":
                    why = str(data.get("reason") or "")
                    self._json(200, swarm.retire_entry(user, kind, parts[3], why, back=parts[4] == "restore"))
                else:
                    raise NotFound(f"No {method} {url.path}.")
                return
            if parts == ["api", "topic"]:
                swarm.user(token)
                self._json(200, swarm.topic_threads(query.get("topic", ""), query.get("type") or None))
                return
            if parts[:2] == ["api", "knowledge"] and parts[2:3] == ["documents"] and parts[4:] == ["raw"]:
                body, kind = swarm.knowledge_image(token, parts[3], query.get("file", ""))
                self._send(200, body, kind)
                return
            if parts[:2] == ["api", "knowledge"]:
                self._json(200, swarm.knowledge_api(token, method, parts[2:], query, data))
                return
            if parts[:2] == ["api", "relay"] and len(parts) == 3:  # ATLAS Search, Indico or GitLab, as its user
                self._json(200, swarm.relay_api(token, method, parts[2], data))
                return
            if parts[:2] == ["api", "code"]:  # the code base: its repositories, their files and their indexes
                self._json(200, swarm.code_api(token, method, parts[2:], query, data))
                return
            if parts == ["api", "pledge"]:
                user = swarm.user(token)
                self._json(200, swarm.set_pledge(user, data) if method == "POST" else swarm.pledge(user))
                return
            if parts == ["api", "subagents", "report"] and method == "POST":
                self._json(200, swarm.subagents.report(token, data))
                return
            if parts == ["api", "subagents", "progress"] and method == "POST":
                self._json(200, swarm.subagents.progress(token, data))
                return
            if parts == ["api", "mcp"] and method == "POST":
                self._json(200, swarm.mcp(swarm.user(token), data))
                return
            if parts[:2] == ["api", "subagents"]:
                user = swarm.user(token)
                if parts == ["api", "subagents"]:
                    answer = swarm.subagents.start(user, data) if method == "POST" else swarm.subagents.listing(user)
                    self._json(200, answer)
                elif len(parts) == 4 and parts[3] == "stop" and method == "POST":
                    self._json(200, swarm.subagents.stop(user, parts[2]))
                else:
                    raise NotFound(f"No {method} {url.path}.")
                return
            if parts == ["api", "user"]:
                user = swarm.user(token)
                self._json(200, {"user": user, "master": swarm.is_master(user)})
                return
            if parts[:2] == ["api", "reservations"] and method == "POST":  # a user keeps F9 AI off a pc
                user = swarm.user(token)
                if parts == ["api", "reservations"]:
                    self._json(200, swarm.reserve(user, data))
                elif parts == ["api", "reservations", "release"]:
                    self._json(200, swarm.unreserve(user, data))
                else:
                    raise NotFound(f"No {method} {url.path}.")
                return
            if parts == ["api", "out"]:  # the pcs out of models now, which whatever starts a server leaves out
                if swarm.subagents.of_token(token) is None:
                    swarm.user(token)  # a user's, as their run or `server start` asks; or refused
                self._json(200, swarm.pool.out_answer())
                return
            if parts[:2] == ["api", "master"]:
                user = swarm.user(token)
                if not swarm.is_master(user):
                    raise Forbidden("Only F9 AI's masters steer the whole swarm.")
                if method == "GET" and parts == ["api", "master"]:
                    self._json(200, swarm.master.overview())
                elif method == "POST":
                    self._json(200, swarm.master.act(user, parts[2:], data))
                else:
                    raise NotFound(f"No {method} {url.path}.")
                return
            if parts[:2] == ["api", "optimize"]:
                user = swarm.user(token)
                if not swarm.is_master(user):
                    raise Forbidden("Only F9 AI's masters optimize its prompts.")
                if method == "GET" and parts == ["api", "optimize"]:
                    self._json(200, swarm.optimizer.overview())
                elif method == "GET":
                    self._json(200, swarm.optimizer.get(parts[2:]))
                elif method == "POST":
                    self._json(200, swarm.optimizer.act(user, parts[2:], data))
                else:
                    raise NotFound(f"No {method} {url.path}.")
                return
            if parts == ["api", "compute"]:
                swarm.user(token)
                self._json(200, swarm.compute())
                return
            if parts == ["api", "costs"]:
                swarm.user(token)
                self._json(200, swarm.costs())
                return
            if parts == ["api", "activity"]:
                swarm.user(token)
                self._json(200, swarm.activity())
                return
            if parts == ["api", "history"]:
                swarm.user(token)
                try:
                    start, end, step = float(query["from"]), float(query["to"]), int(query["step"])
                except (KeyError, ValueError) as e:
                    raise BoardError(
                        "A range of history needs its from and to, in seconds since 1970, and its step."
                    ) from e
                self._json(200, swarm.history(start, end, step))
                return
            if parts == ["api", "new"]:
                self._json(200, swarm.options(swarm.user(token)))
                return
            if parts == ["api", "forums"]:
                if method == "POST":
                    self._json(200, swarm.open_forum(swarm.user(token), data))
                else:
                    self._json(200, swarm.forums_of(swarm.user(token) if query.get("mine") else None))
                return
            if parts == ["api", "recurring"]:
                user = swarm.user(token)
                self._json(200, swarm.add_recurring(user, data) if method == "POST" else swarm.schedules.listing())
                return
            if parts[:2] == ["api", "recurring"] and len(parts) == 3 and method == "GET":
                self._json(200, swarm.schedules.details(parts[2], swarm.is_master(swarm.user(token))))
                return
            if parts[:2] == ["api", "recurring"] and len(parts) == 4 and method == "POST":
                self._json(200, swarm.recurring_action(swarm.user(token), parts[2], parts[3], data))
                return
            if parts[:1] == ["f"] and len(parts) >= 2:
                forum = parts[1]
                if method == "GET" and len(parts) == 2:
                    html = page("site.html", refresh=str(swarm.config.swarm.refresh), base=f"/f/{forum}")
                    self._send(200, html.encode(), "text/html")
                    return
                if parts[2:] == ["api", "delete"] and method == "POST":
                    self._json(200, swarm.delete_forum(forum, swarm.user(token)))
                    return
                if parts[2:3] == ["api"]:
                    hub = swarm.hub_of(forum)
                    actor = swarm.as_user(forum, swarm.user(token))
                    self._json(200, swarm.call(hub, actor, method, "/" + "/".join(parts[2:]), query, data))
                    return
            if parts == ["api", "talk"]:  # a user, from outside the website, to the Admin of a subforum that allows it
                self._json(200, swarm.talk(self.headers.get(FORUM_HEADER, ""), swarm.user(token), method, data))
                return
            if parts[:1] == ["api"]:
                hub, actor = self.caller(swarm, token)
                self._json(200, swarm.call(hub, actor, method, url.path, query, data))
                return
            raise NotFound(f"No page {url.path}.")
        except Forbidden as e:
            self._json(403, {"error": str(e)})
        except NotFound as e:
            self._json(404, {"error": str(e)})
        except (BoardError, KnowledgeError, ValueError, TypeError) as e:
            self._json(400, {"error": str(e)})
        except HubError as e:
            self._json(503, {"error": str(e)})
        except Exception as e:  # noqa: BLE001  the answer says what went wrong, and the daemon goes on
            logger.exception(f"{method} {url.path} failed")
            self._json(500, {"error": f"{type(e).__name__}: {e}"})
        finally:
            took = time.monotonic() - start
            # Its path and subforum, never its query, which may hold a token; not a poll, which waits on purpose.
            if took > SLOW_SECONDS and url.path not in WAITING:
                forum = self.headers.get(FORUM_HEADER, "")
                logger.warning(f"{method} {url.path}{f' of {forum}' if forum else ''} took {took:.1f} s")

    def caller(self, swarm: Swarm, token: str) -> tuple[Hub, Actor]:
        """Return the hub and the caller of an API call: an agent or a wake by its token, or a user in a subforum."""
        found = swarm.board.find_actor(token)
        if found is not None:
            forum, actor = found
            hub = swarm.hubs.get(forum)
            if hub is None:
                raise Forbidden(f"Subforum {forum} is closed.")
            return hub, Actor(actor["name"], actor["rank"])
        user = swarm.user(token)
        forum = self.headers.get(FORUM_HEADER, "")
        if not forum:
            raise BoardError("Say which subforum you act in.")
        return swarm.hub_of(forum), swarm.as_user(forum, user)

    def runner(self, swarm: Swarm, parts: list[str], token: str, data: dict[str, Any]) -> Any:
        """Answer a runner: its hello, its polls and its goodbye."""
        pool = swarm.pool
        if parts == ["hello"]:
            user = swarm.user(token)
            runner = pool.hello(
                user, str(data.get("host", "")), dict(data.get("ready") or {}), data["cern_ends"],
                restarts=bool(data.get("restarts")),
            )  # fmt: skip
            pledge = {"quota_pct": runner.quota_pct, "cern": runner.cern}
            logger.info(f"The runner of {user} on {runner.host} gives {pledge_text(pledge)}")
            return {
                "runner": runner.token, "poll": swarm.settings.poll_seconds, "forums": str(swarm.forums),
                "pledge": pledge,
            }  # fmt: skip
        if parts == ["poll"]:
            wait = min(float(data.get("wait") or 0), swarm.settings.poll_seconds)
            answer = pool.poll(token, data, wait)
            if answer is None:
                raise NotFound("Unknown runner: say hello again.")
            polled = pool.runner(token)
            sources, finished = [], []  # the copies of its user's subforums, open or ended with work to give back
            # Read for every subforum in one query: a runner polls often, and the answer waits for it.
            copies = swarm.board.forum_settings(COPIES) if polled is not None else {}
            for forum, settings in copies.items():
                source = settings.get("source", "")
                if polled is None or settings.get("owner") != polled.user or not source:
                    continue
                if settings.get("workdir", "") == source:
                    continue  # no copy: worked on in place
                found = {"forum": forum, "source": source, "repo": settings.get("workdir", "")}
                if settings.get("status") in OPEN:
                    sources.append(found)
                elif settings.get("status") == "stopped" and not settings.get("given_back"):
                    if settings.get("source_host") == polled.host and not settings.get(MERGING):
                        finished.append(found)
            return {**answer, "sources": sources, "finished": finished}
        if parts == ["given"]:
            giver = pool.runner(token)
            name = str(data.get("forum") or "")
            if giver is None or name not in swarm.board.forums() or swarm.board.scope(name).get("owner") != giver.user:
                raise NotFound(f"No subforum {name} of this runner's user.")
            board = swarm.board.scope(name)
            board.set("given_back", str(time.time()))
            said = " ".join(str(data.get("said") or "what became of its work went unsaid").split())[:1000]
            board.log("given", giver.user, "swarm", said)
            return {"given": bool(data.get("given"))}
        if parts == ["result"]:
            pool.result(token, str(data.get("id", "")), list(data.get("result") or ["fail", None, "no result"]))
            return {"taken": True}
        if parts == ["part"]:  # of a file it fetched, such as a PDF of CDS, before its result
            pool.part(token, str(data.get("id", "")), base64.b64decode(str(data.get("data") or "")))
            return {"taken": True}
        if parts == ["lease"]:
            return swarm.lease(token, str(data.get("model", "")))
        if parts == ["route"]:
            model = str(data.get("model", ""))
            if not isinstance(swarm.config.models.get(model), CernModel):
                raise BoardError(
                    f"{model} is no CERN model: a local one's slots are leased, and Claude runs whole on a runner."
                )
            return pool.route(token, model)
        if parts == ["relayed"]:
            return swarm.relays.put(token, data)
        if parts == ["release"]:
            pool.release(token, str(data.get("lease", "")))
            return {"released": True}
        if parts == ["used"]:
            return swarm.used(token, data)
        if parts == ["bye"]:
            pool.bye(token)
            return {"bye": True}
        raise NotFound(f"No runner call {'/'.join(parts)}.")

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def _relay(self, swarm: Swarm, token: str, data: dict[str, Any]) -> None:
        """Relay a request of a session to the pledger's runner of its lease, and its answer back as it comes, in
        chunks, as HTTP/1.1 sends a body of no known length; then record what it used on that pledge.
        """
        relay = swarm.relays.open(token, data)
        usage: dict[str, int] = {}
        try:
            try:
                first = relay.batches.get(timeout=FIRST_SECONDS)
            except queue.Empty:
                self._json(504, {"error": f"The runner of {relay.pledger}'s pledge did not take the request."})
                return
            self.send_response(int(first.get("status") or 502))
            self.send_header("Content-Type", str(first.get("kind") or "application/json"))
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            batch = first
            while True:
                if batch["data"]:
                    self.wfile.write(f"{len(batch['data']):x}\r\n".encode() + batch["data"] + b"\r\n")
                    self.wfile.flush()
                if batch.get("done"):
                    usage = dict(batch.get("usage") or {})
                    break
                try:
                    batch = relay.batches.get(timeout=IDLE_SECONDS)
                except queue.Empty:
                    break  # its runner left: the answer ends where it is
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        finally:
            swarm.relays.close(relay, usage)

    def _lens(self, method: str, path: str, query: dict[str, str]) -> None:
        """Pass a request of Lens's pages on to codebase-memory-mcp, and its answer back as it comes, for a user signed
        in to Lens: the Code base page's link signs them in with their token, which leaves the address at once.
        """
        swarm = self.server.swarm
        if swarm.lens is None:
            raise NotFound("F9 AI has no Lens: set swarm.code_dir and swarm.cbm in its config.")
        lens = swarm.lens
        if query.get("token"):
            session = lens.open(swarm.user(query["token"]))
            kept = urlencode({key: value for key, value in query.items() if key != "token"})
            self.send_response(303)
            self.send_header("Location", f"{path}?{kept}" if kept else path)
            # Lax: the link is on the board's site, and a Strict cookie follows no navigation another site starts.
            cookie = f"{COOKIE}={session}; Path=/; HttpOnly; SameSite=Lax; Max-Age={int(HOURS * 3600)}"
            self.send_header("Set-Cookie", cookie)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if lens.user(self.headers.get("Cookie", "")) is None:
            raise Forbidden("Open Lens from the Code base page of F9 AI's website.")
        length = int(self.headers.get("Content-Length") or 0)
        if length > BODY_LIMIT:
            raise BoardError("The request is too large.")
        body = self.rfile.read(length) if length else b""
        refused = lens.refusal(method, self.path, body)
        if refused is not None:
            raise Forbidden(refused)
        try:
            answer = lens.forward(method, self.path, self.headers, body)
        except OSError as e:
            raise HubError(f"Lens does not answer: {e}") from None
        self.send_response(answer.status)
        for key, value in answer.getheaders():
            if key.lower() not in HOP:
                self.send_header(key, value)
        chunked = answer.getheader("Content-Length") is None and answer.status not in (204, 304)
        if chunked:  # an answer of no known length, sent on as it comes
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        try:
            while chunk := answer.read1(65536):
                self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n" if chunked else chunk)
                self.wfile.flush()
            if chunked:
                self.wfile.write(b"0\r\n\r\n")
        except OSError:  # the browser left, or codebase-memory-mcp did: the answer ends where it is
            self.close_connection = True
        finally:
            answer.close()

    def _json(self, status: int, data: Any) -> None:
        self._send(status, json.dumps(data).encode(), "application/json")

    def _static(self, folder: Path, parts: list[str]) -> None:
        """Send file `parts` of `folder`, of a kind of STATIC, such as KaTeX's fonts: anyone may have them, and the
        browser keeps them.
        """
        target = folder.joinpath(*parts).resolve() if parts else folder
        kind = STATIC.get(target.suffix)
        if kind is None or not target.is_relative_to(folder.resolve()) or not target.is_file():
            raise NotFound(f"No file {'/'.join(parts)}.")
        self._send(200, target.read_bytes(), kind, keep=True)

    def _send(self, status: int, body: bytes, content_type: str, keep: bool = False) -> None:
        self.send_response(status)
        self.send_header(
            "Content-Type", f"{content_type}; charset=utf-8" if content_type == "text/html" else content_type
        )
        accepted = self.headers.get("Accept-Encoding", "")
        if len(body) > GZIP_BYTES and content_type in ("application/json", "text/html") and "gzip" in accepted:
            body = gzip.compress(body, 5)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=604800" if keep else "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002  the signature of the base class
        logger.debug(f"daemon: {format % args}")


def main(argv: list[str]) -> int:
    """Run the F9 AI daemon with the config `argv[0]`, if given."""
    setup_logging(logging.INFO)
    path = config_path(argv[0] if argv else None)
    config = load_config(path)
    if not config.daemon.host or not config.daemon.here():
        logger.error(f"The F9 AI daemon runs on {config.daemon.host or 'the host of daemon.host'}, not here.")
        return 1
    swarm = Swarm(config, path.resolve())

    def stop(signum: int, frame: FrameType | None) -> None:
        swarm.stop()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    swarm.run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
