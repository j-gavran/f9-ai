"""Run records: the transcript and bookkeeping of one agent run, saved as JSON."""

import dataclasses
import datetime as dt
import fcntl
import json
import os
import re
import secrets
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self


@dataclass
class Run:
    """One agent run."""

    id: str
    created: str
    mode: str
    workdir: str
    messages: list[dict[str, Any]]
    host: str = ""  # where the model ran, a resumed run goes back there
    client: str = ""  # machine of the local-agent process
    pid: int = 0  # of the local-agent process
    model: str = ""
    status: str = "running"  # running, done, max_turns, interrupted or error
    turns: int = 0  # model turns so far, over every resume
    max_turns: int = 0  # the turn at which the current execution stops, 0 when unknown
    tool_calls: int = 0
    completion_tokens: int = 0
    elapsed_s: float = 0.0
    files_changed: list[str] = field(default_factory=list)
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
        """Return whether the local-agent process of this run runs, or None when this machine cannot tell."""
        if self.client != socket.gethostname() or not self.pid:
            return None
        try:
            os.kill(self.pid, 0)
        except (ProcessLookupError, PermissionError):  # PermissionError: the pid was reused by another user
            return False
        return True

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
        data = json.loads(path.read_text())
        # Runs saved before steps were renamed to turns, also by agents still running the old code.
        if "steps" in data:
            data["turns"] = data.pop("steps")
        if data.get("status") == "max_steps":
            data["status"] = "max_turns"
        return Run(**data)

    @contextmanager
    def placement(self) -> Iterator[None]:
        """Hold the lock under which your runs choose their host one at a time."""
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / "placement.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # released when the file closes
            yield

    def placed(self, exclude: str) -> dict[str, int]:
        """Return how many of your running runs on this machine use each host, leaving out run `exclude`."""
        counts: dict[str, int] = {}
        for path in self.directory.glob("*.json"):
            try:
                run = self.load(str(path))
            except (OSError, ValueError, TypeError):  # being replaced, or unreadable: it holds no slot
                continue
            if run.id == exclude or run.status != "running" or not run.host or not run.process_alive():
                continue
            counts[run.host] = counts.get(run.host, 0) + 1
        return counts

    def recent(self, limit: int) -> list[Run]:
        """Return the `limit` most recent runs, oldest first."""
        runs = []
        for path in sorted(self.directory.glob("*.json"))[-limit:]:
            runs.append(self.load(str(path)))
        return runs
