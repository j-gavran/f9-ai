"""Run records: the transcript and bookkeeping of one agent run, saved as JSON."""

import dataclasses
import datetime as dt
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from local_agents.settings import RUNS_DIR


@dataclass
class Run:
    """One agent run, resumable from its JSON file in `RUNS_DIR`."""

    id: str
    created: str
    mode: str
    workdir: str
    messages: list[dict[str, Any]]
    model: str = ""
    status: str = "running"  # running, done, max_steps, interrupted or error
    steps: int = 0
    tool_calls: int = 0
    completion_tokens: int = 0
    elapsed_s: float = 0.0
    files_changed: list[str] = field(default_factory=list)
    final: str | None = None
    error: str | None = None

    @classmethod
    def new(cls, task: str, mode: str, workdir: Path, system_prompt: str) -> Self:
        """Start a run for `task`, with an id made of the start time and a slug of the task."""
        now = dt.datetime.now().astimezone()
        slug = re.sub(r"[^a-z0-9]+", "-", task.lower()).strip("-")[:28].strip("-") or "task"
        messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": task}]
        return cls(
            id=f"{now:%Y%m%d-%H%M%S}-{slug}",
            created=now.isoformat(timespec="seconds"),
            mode=mode,
            workdir=str(workdir),
            messages=messages,
        )

    @classmethod
    def load(cls, ref: str) -> Self:
        """Load the run that `ref` names: a path, an id or a unique id prefix."""
        path = Path(ref)
        if not path.is_file():
            matches = sorted(RUNS_DIR.glob(f"{ref}*.json"))
            if len(matches) != 1:
                raise ValueError(f"Run '{ref}' matches {len(matches)} runs in {RUNS_DIR}, expected one.")
            path = matches[0]
        return cls(**json.loads(path.read_text()))

    @property
    def task(self) -> str:
        """Return the first user message."""
        for message in self.messages:
            if message["role"] == "user":
                return str(message["content"])
        return ""

    def save(self) -> None:
        """Write the run to `RUNS_DIR`, atomically."""
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        path = RUNS_DIR / f"{self.id}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dataclasses.asdict(self), indent=1, ensure_ascii=False))
        tmp.replace(path)
