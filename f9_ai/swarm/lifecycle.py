"""A swarm on disk: its settings, its directory with the board and the tokens, and the hub process that runs it."""

import datetime as dt
import getpass
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from f9_ai.agents.tools import MODE_TOOLS
from f9_ai.swarm.board import Board
from f9_ai.swarm.specs import RESERVED

HUB_START_TIMEOUT = 30.0  # seconds for the hub to bind its port
GONE = ".gone-"  # the start of the name of a directory on its way out, see `discard`
GONE_RETRY = 600.0  # seconds between tries at such a directory that would not all go, such as files of another user
# The files a swarm keeps a copy of, as NAME.yaml in its directory: the models of its crew, and the skills of its
# agents.
SWARM_FILES = ("crew", "skills")
COMPACT_LEAST = 100000  # the least context at which Claude Code compacts a session: it ignores a smaller one


@dataclass
class SwarmConfig:
    """How swarms run, from the `swarm` section of the config."""

    dir: str = "/tmp/f9-ai-{user}/swarms"  # noqa: S108  local disk: each swarm's database, logs and tokens
    skip_hosts: list[str] = field(default_factory=list)  # hosts a swarm leaves alone
    knowledge_dir: str = ""  # the knowledge base, which every user reads and the daemon writes; empty: none
    code_dir: str = ""  # the code base: the repositories the users add, which their runners clone; empty: none
    code_update_minutes: float = 480.0  # each repository to its branch's latest commit, indexed if changed; 0: never
    cbm: str = ""  # codebase-memory-mcp, which indexes the code base's repositories on the daemon's pc; empty: none
    cbm_port: int = 9749  # its Lens's port on 127.0.0.1 of the daemon's pc, which the website passes on
    mattermost_url: str = "https://mattermost.web.cern.ch"  # the server whose channels take final reports; "": none
    mattermost_team: str = "ijs"  # the team of F9 AI's incoming webhook there, whose channels it posts to; "": none
    mattermost_webhook_file: str = "mattermost.webhook"  # the file of the webhook's address, in the daemon's folder
    mail_host: str = "localhost"  # the SMTP server that takes F9 AI's mail, such as the daemon pc's own; "": none
    mail_port: int = 25
    mail_from: str = ""  # the sender of F9 AI's mail; "" for f9-ai at the daemon's pc
    budget_usd: float = 0.0  # the default cap of a subforum's Claude spend: 0 for none
    budget_gpu_hours: float = 0.0  # the default cap of a subforum's GPU time: 0 for none
    notify_at: float = 0.8  # the share of a cap at which the Admin is told
    time_limit_minutes: float = 0.0  # the default time limit of a subforum, from its start: 0 for none
    wrap_up_percent: float = 80.0  # the share of its time limit from which its Admin wraps up at the latest
    title_chars: int = 100
    body_chars: int = 1500
    admin_body_chars: int = 6000  # the Admin's posts may be longer: guidance, decisions, notes; a goal has no limit
    refresh: float = 3.0  # seconds between the hub's rounds, and between updates of the website
    meter_every: float = 60.0  # seconds between the hub's probes of the hosts, for the GPU meter
    stall_minutes: float = 20.0  # a task without a sign of life for this long has failed
    attempts: int = 2  # runs of a task that end without a report, by a crash or a stall, before it fails for good
    max_runs: int = 4  # runs of a task at most: one stopped at its budget goes on in the next, up to the last
    compact_tokens: int = 150000  # of the Admin's session: the context at which Claude Code compacts it
    post_every: int = 5  # turns of a task without a post after which its agent is told to share what it found
    # Closeness in meaning, from 0 to 1, by the board's vectors: measured on 278 tasks and 328 posts of past swarms.
    news_similarity: float = 0.65  # a post or task of others this close to an agent's task is news for it
    # An agent's task, unless its Admin gives it other limits: the tools of its mode, as for `f9-ai run`, and its
    # turns, its tokens, read or written, cache hits excluded, and its minutes, after which it must report.
    agent_mode: str = "full"
    agent_turns: int = 60
    agent_tokens: int = 450000
    agent_minutes: float = 45.0

    def __post_init__(self) -> None:
        if not isinstance(self.skip_hosts, list):
            raise ValueError(f"swarm.skip_hosts must be a list, got {self.skip_hosts!r}.")
        self.knowledge_dir = str(Path(str(self.knowledge_dir)).expanduser()) if self.knowledge_dir else ""
        self.code_dir = str(Path(str(self.code_dir)).expanduser()) if self.code_dir else ""
        self.code_update_minutes = float(self.code_update_minutes)
        if self.code_update_minutes < 0:
            raise ValueError(f"swarm.code_update_minutes is 0, for never, or more, not {self.code_update_minutes}.")
        self.cbm = str(Path(str(self.cbm)).expanduser()) if self.cbm else ""
        self.cbm_port = int(self.cbm_port)
        self.mattermost_url = str(self.mattermost_url or "").strip().rstrip("/")
        if self.mattermost_url and not self.mattermost_url.startswith("https://"):
            raise ValueError(f"swarm.mattermost_url is a server's https address, or empty, not {self.mattermost_url}.")
        self.mattermost_team = str(self.mattermost_team or "").strip()
        self.mattermost_webhook_file = str(self.mattermost_webhook_file or "").strip()
        self.mail_host = str(self.mail_host or "").strip()
        self.mail_port = int(self.mail_port)
        self.mail_from = str(self.mail_from or "").strip()
        self.stall_minutes = float(self.stall_minutes)
        self.attempts = int(self.attempts)
        self.max_runs = int(self.max_runs)
        if self.stall_minutes <= 0 or self.attempts < 1 or self.max_runs < 1:
            raise ValueError("swarm.stall_minutes, swarm.attempts and swarm.max_runs must be positive.")
        self.compact_tokens = int(self.compact_tokens)
        if self.compact_tokens < COMPACT_LEAST:
            raise ValueError(f"swarm.compact_tokens must be at least {COMPACT_LEAST}, got {self.compact_tokens}.")
        self.post_every = int(self.post_every)
        if self.post_every < 0:
            raise ValueError(f"swarm.post_every must be 0, which turns it off, or more, got {self.post_every}.")
        self.news_similarity = float(self.news_similarity)
        if not 0 < self.news_similarity <= 1:
            raise ValueError(
                f"swarm.news_similarity is a closeness in meaning, above 0 and at most 1, not {self.news_similarity}."
            )
        self.agent_mode = str(self.agent_mode)
        if self.agent_mode not in MODE_TOOLS:
            raise ValueError(f"swarm.agent_mode is one of {', '.join(MODE_TOOLS)}, not {self.agent_mode}.")
        self.agent_turns = int(self.agent_turns)
        self.agent_tokens = int(self.agent_tokens)
        self.agent_minutes = float(self.agent_minutes)
        if self.agent_turns < 1 or self.agent_tokens < 1 or self.agent_minutes <= 0:
            raise ValueError("swarm.agent_turns, agent_tokens and agent_minutes must be positive.")
        self.dir = str(self.dir)
        self.skip_hosts = [str(host) for host in self.skip_hosts]
        positive = ("notify_at", "refresh", "meter_every")
        for name in positive:
            setattr(self, name, float(getattr(self, name)))
            if getattr(self, name) <= 0:
                raise ValueError(f"swarm.{name} must be positive, got {getattr(self, name)}.")
        for name in ("budget_usd", "budget_gpu_hours"):
            setattr(self, name, float(getattr(self, name)))
            if getattr(self, name) < 0:
                raise ValueError(f"swarm.{name} must not be negative, 0 for no cap, got {getattr(self, name)}.")
        self.title_chars = int(self.title_chars)
        self.body_chars = int(self.body_chars)
        self.admin_body_chars = int(self.admin_body_chars)
        if self.admin_body_chars < self.body_chars:
            raise ValueError(
                f"swarm.admin_body_chars must be at least body_chars, {self.body_chars}, got {self.admin_body_chars}."
            )
        if self.notify_at > 1:
            raise ValueError(f"swarm.notify_at is a share of the cap, at most 1, got {self.notify_at}.")
        self.time_limit_minutes, self.wrap_up_percent = check_time(self.time_limit_minutes, self.wrap_up_percent)

    def directory(self) -> Path:
        """Return the directory of this user's swarms."""
        return Path(self.dir.replace("{user}", getpass.getuser())).expanduser()


def new_id(goal: str) -> str:
    """Return a new swarm id: the start time, a slug of the goal and a random suffix."""
    slug = re.sub(r"[^a-z0-9]+", "-", goal.lower()).strip("-")[:24].strip("-") or "swarm"
    return f"{dt.datetime.now().astimezone():%Y%m%d-%H%M%S}-{slug}-{secrets.token_hex(2)}"


def check_time(minutes: Any, percent: Any) -> tuple[float, float]:
    """Return the time limit of a subforum in minutes, 0 for none, and the share of it in percent from which its
    Admin wraps up, as numbers; ValueError when one is not a number, or out of range.
    """
    try:
        minutes, percent = float(minutes), float(percent)
    except (TypeError, ValueError) as e:
        raise ValueError(f"The time limit and its wrap-up share are numbers, not {minutes!r} and {percent!r}.") from e
    if minutes < 0:
        raise ValueError(f"The time limit must not be negative, 0 for none, not {minutes:g} minutes.")
    if not 0 < percent <= 100:
        raise ValueError(f"The wrap-up share is a percent of the time limit, above 0 and at most 100, not {percent:g}.")
    return minutes, percent


OVER_GRACE = 30.0  # minutes past its time limit after which the hub closes a subforum its Admin did not stop


def time_left(board: Board, now: float | None = None) -> dict[str, Any]:
    """Return the time of subforum `board` since its start, or since its owner opened it again once closed: the
    minutes used, its time limit and wrap-up share if it has a limit, the minutes left, and its phase: plan before the
    wrap-up share, wrap from it, over past the limit; none without a limit, when nothing but its Admin, its owner or a
    master closes it. The hub closes one OVER_GRACE minutes past its limit.
    """
    now = time.time() if now is None else now
    used = max(0.0, (now - float(board.get("started") or board.get("created") or now)) / 60)
    limit = float(board.get("time_limit_minutes") or 0)
    percent = float(board.get("wrap_up_percent") or 0) or 100.0
    found: dict[str, Any] = {"used": used, "limit": limit, "wrap_percent": percent}
    if limit <= 0:
        return {**found, "phase": "none", "left": None}
    left = limit - used
    phase = "over" if left <= 0 else "wrap" if used >= limit * percent / 100 else "plan"
    return {**found, "phase": phase, "left": left}


def spend_text(usd: float, gpu_hours: float, cap_usd: float, cap_gpu_hours: float) -> str:
    """Return the spend of a subforum against its caps, where 0 is none: `$1.5 of $5, 2 GPU-hours (no cap)`."""
    money = f"${usd:g} of ${cap_usd:g}" if cap_usd > 0 else f"${usd:g} (no cap)"
    hours = (
        f"{gpu_hours:g} of {cap_gpu_hours:g} GPU-hours" if cap_gpu_hours > 0 else f"{gpu_hours:g} GPU-hours (no cap)"
    )
    return f"{money}, {hours}"


def create(
    settings: SwarmConfig,
    goal: str,
    workdir: Path,
    budget_usd: float,
    budget_gpu_hours: float,
    files: dict[str, Path] | None = None,
    time_limit_minutes: float = 0.0,
    wrap_up_percent: float | None = None,
) -> Path:
    """Make the directory and the board of a new swarm, with the Admin's and the viewer's tokens, and return it.

    A copy of each of `files`, its crew and skills files, goes into the directory: the swarm keeps them while the
    files change. `time_limit_minutes` is its time limit from its start, 0 for none, and `wrap_up_percent` the share
    of it from which its Admin wraps up.
    """
    minutes, percent = check_time(time_limit_minutes, wrap_up_percent or settings.wrap_up_percent)
    directory = settings.directory() / new_id(goal)
    directory.mkdir(mode=0o700, parents=True)
    board = Board(directory / "swarm.db", settings.title_chars, settings.body_chars, settings.admin_body_chars)
    try:
        for key, value in (
            ("owner", getpass.getuser()),
            ("created", str(time.time())),
            ("status", "starting"),
            ("workdir", str(workdir)),
            ("budget_usd", str(budget_usd)),
            ("budget_gpu_hours", str(budget_gpu_hours)),
            ("time_limit_minutes", str(minutes)),
            ("wrap_up_percent", str(percent)),
        ):
            board.set(key, value)
        for name, rank in (("admin", "admin"), ("viewer", "viewer")):
            token_file = directory / f"{name}.token"
            token_file.write_text(board.add_actor(name, rank))
            token_file.chmod(0o600)
        # The owner comments on the board under their own name, which no agent the Admin hires may take.
        user = getpass.getuser() if getpass.getuser() not in RESERVED else "user"
        token_file = directory / "user.token"
        token_file.write_text(board.add_actor(user, "user"))
        token_file.chmod(0o600)
    finally:
        board.close()
    for name, file in (files or {}).items():
        shutil.copyfile(file, directory / f"{name}.yaml")
    return directory


def scratch_of(directory: Path, task: int) -> Path:
    """Return the scratch directory of task `task` of the swarm in `directory`: its $TMPDIR, which goes with it."""
    return directory / "scratch" / f"t{task}"


_gone_lock = threading.Lock()
_going: set[str] = set()  # the directories that a thread deletes now
_gone_tried: dict[str, float] = {}  # and when the last try at each began, of those still there


def discard(path: Path) -> None:
    """Delete directory `path` in the background: renamed at once to a name that starts with GONE, then deleted by a
    thread, since a big tree on ceph takes minutes that the hub's round must not wait for. A directory named so
    already, such as one an earlier hub left half deleted, is deleted again, every GONE_RETRY seconds at most.
    """
    gone = path if path.name.startswith(GONE) else path.with_name(f"{GONE}{path.name}-{time.time_ns()}")
    key = str(gone)
    with _gone_lock:
        if key in _going or time.time() - _gone_tried.get(key, -GONE_RETRY) < GONE_RETRY:
            return
        if gone != path:
            try:
                path.rename(gone)
            except OSError:
                return  # gone already
        _going.add(key)
        _gone_tried[key] = time.time()

    def delete() -> None:
        shutil.rmtree(gone, ignore_errors=True)
        with _gone_lock:
            _going.discard(key)
            if not gone.exists():
                _gone_tried.pop(key, None)

    threading.Thread(target=delete, daemon=True, name=f"discard {gone.name}").start()


def files_of(directory: Path) -> dict[str, Path]:
    """Return the copies of the crew and skills files that the swarm in `directory` keeps."""
    found = {}
    for name in SWARM_FILES:
        copy = directory / f"{name}.yaml"
        if copy.is_file():
            found[name] = copy
    return found


def current(settings: SwarmConfig) -> Path | None:
    """Return the directory of your running swarm, or None."""
    link = settings.directory() / "current"
    if not link.is_symlink():
        return None
    target = link.resolve()
    return target if target.is_dir() else None


def set_current(settings: SwarmConfig, directory: Path) -> None:
    """Make `directory` your current swarm."""
    link = settings.directory() / "current"
    link.unlink(missing_ok=True)
    link.symlink_to(directory.name)


def start_hub(directory: Path, config_file: Path) -> int:
    """Start the hub of the swarm in `directory` as a detached process, and return its port once it serves."""
    log = (directory / "hub.log").open("ab")
    # A new session keeps the hub running after this command, and after the terminal, exits.
    process = subprocess.Popen(
        [sys.executable, "-m", "f9_ai.swarm.hub", str(directory), str(config_file)],
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        start_new_session=True,
    )
    deadline = time.monotonic() + HUB_START_TIMEOUT
    info = directory / "hub.json"
    while time.monotonic() < deadline:
        if info.exists():
            return int(json.loads(info.read_text())["port"])
        if process.poll() is not None:
            tail = (directory / "hub.log").read_text(errors="replace").strip().splitlines()[-1:]
            raise RuntimeError(f"The hub exited with code {process.returncode}: {' '.join(tail) or 'no output'}")
        time.sleep(0.1)
    process.terminate()
    raise RuntimeError(f"The hub did not start within {HUB_START_TIMEOUT:.0f} s, see {directory / 'hub.log'}.")


def hub_alive(directory: Path) -> bool:
    """Return whether the hub of the swarm in `directory` runs."""
    try:
        pid = int(json.loads((directory / "hub.json").read_text())["pid"])
        os.kill(pid, 0)
    except (OSError, ValueError, KeyError):
        return False
    return True
