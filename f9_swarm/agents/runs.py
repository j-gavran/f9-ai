"""Run records: the transcript and bookkeeping of one agent run, saved as JSON."""

import dataclasses
import datetime as dt
import json
import os
import re
import secrets
import socket
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from f9_swarm.locks import held
from f9_swarm.log import logger

PLACEMENT_SECONDS = 120.0  # how long a run waits for another to choose its host, before it chooses without


@dataclass
class Run:
    """One agent run."""

    id: str
    created: str
    mode: str
    workdir: str
    messages: list[dict[str, Any]]  # what the model sees: the system prompt, the task, and what followed
    host: str = ""  # where the model ran, a resumed run goes back there
    client: str = ""  # machine of the f9-swarm process
    pid: int = 0  # of the f9-swarm process
    model: str = ""  # the name of the model in the config
    status: str = "running"  # running, done, max_turns, full, stopped, interrupted or error
    turns: int = 0  # model turns so far, over every resume
    max_turns: int = 0  # the turn at which the current execution stops, 0 when unknown
    tool_calls: int = 0
    prompt_tokens: int = 0  # prompt tokens the model had to read, over every turn, cache hits excluded
    cached_tokens: int = 0  # prompt tokens read from the cache
    completion_tokens: int = 0
    work_tokens: int = 0  # what the run read and wrote: its context's growth and its output, whatever the cache did
    cost_usd: float = 0.0  # what the run cost on a paid API
    elapsed_s: float = 0.0
    files_changed: list[str] = field(default_factory=list)
    earlier: list[dict[str, Any]] = field(default_factory=list)  # messages compactions took out of `messages`
    compactions: int = 0  # times the model wrote handoff notes and went on from them
    final: str | None = None
    error: str | None = None

    @classmethod
    def new(cls, task: str, mode: str, workdir: Path, system_prompt: str) -> Self:
        """Start a run for `task`, with an id made of the start time, a slug of the task and a random suffix.

        The suffix keeps apart runs that start in the same second with the same task, such as a job split
        over several hosts. Without it they would share, and overwrite, one transcript file.
        """
        now = dt.datetime.now().astimezone()
        slug = re.sub(r"[^a-z0-9]+", "-", task.lower()).strip("-")[:28].strip("-") or "task"
        messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": task}]
        return cls(
            id=f"{now:%Y%m%d-%H%M%S}-{slug}-{secrets.token_hex(3)}",
            created=now.isoformat(timespec="seconds"),
            mode=mode,
            workdir=str(workdir),
            messages=messages,
        )

    def process_alive(self) -> bool | None:
        """Return whether the f9-swarm process of this run runs, or None when this machine cannot tell."""
        if self.client != socket.gethostname() or not self.pid:
            return None
        try:
            os.kill(self.pid, 0)
        except (ProcessLookupError, PermissionError):  # PermissionError: the pid was reused by another user
            return False
        return True

    def tool_counts(self) -> dict[str, int]:
        """Return the tool calls of the run so far, by tool: those before its compactions too."""
        counts: dict[str, int] = {}
        for message in [*self.earlier, *self.messages]:
            for call in message.get("tool_calls") or []:
                name = str((call.get("function") or {}).get("name") or "")
                if name:
                    counts[name] = counts.get(name, 0) + 1
        return counts

    @property
    def task(self) -> str:
        """Return the first user message."""
        for message in self.messages:
            if message["role"] == "user":
                return str(message["content"])
        return ""


class RunStore:
    """Run records in one directory, one JSON file per run."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def save(self, run: Run) -> None:
        """Write `run`, atomically."""
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / f"{run.id}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dataclasses.asdict(run), indent=1, ensure_ascii=False))
        tmp.replace(path)

    def load(self, ref: str) -> Run:
        """Load the run that `ref` names: a path, an id or a unique id prefix."""
        path = Path(ref)
        if not path.is_file():
            matches = sorted(self.directory.glob(f"{ref}*.json"))
            if len(matches) != 1:
                raise ValueError(f"Run '{ref}' matches {len(matches)} runs in {self.directory}, expected one.")
            path = matches[0]
        return Run(**json.loads(path.read_text()))

    @contextmanager
    def placement(self) -> Iterator[None]:
        """Hold the lock under which your runs choose their host one at a time. A run that waits for it longer
        than a choice takes chooses without it: the lock is on a shared filesystem, where a lock can outlive
        the process that held it, and two runs that choose at once only may share a slot.
        """
        self.directory.mkdir(parents=True, exist_ok=True)
        with ExitStack() as stack:
            try:
                stack.enter_context(held(self.directory / "placement.lock", PLACEMENT_SECONDS))
            except TimeoutError as e:
                logger.warning(f"The run chooses its host without the lock: {e}")
            yield

    def placed(self, exclude: str) -> dict[tuple[str, str], int]:
        """Return how many of your running runs on this machine use each host and model, leaving out `exclude`."""
        counts: dict[tuple[str, str], int] = {}
        for path in self.directory.glob("*.json"):
            try:
                run = self.load(str(path))
            except (OSError, ValueError, TypeError):  # being replaced, or unreadable: it holds no slot
                continue
            if run.id == exclude or run.status != "running" or not run.host or not run.process_alive():
                continue
            key = (run.host, run.model)
            counts[key] = counts.get(key, 0) + 1
        return counts

    def recent(self, limit: int) -> list[Run]:
        """Return the `limit` most recent runs, oldest first."""
        runs = []
        for path in sorted(self.directory.glob("*.json"))[-limit:]:
            runs.append(self.load(str(path)))
        return runs
