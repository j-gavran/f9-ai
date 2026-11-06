"""The records of agent configurations across sessions.

A configuration is what an agent is between tasks: its role, model, effort and instructions. Its record says
how its work fared over every session: tasks done and failed, conclusions accepted and rejected. The record
gives new agents their starting score.
"""

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from f9_swarm.swarm.roles import CrewAgent

COUNTS = ("tasks", "done", "failed", "accepted", "rejected")


def config_key(agent: CrewAgent, model: str) -> str:
    """Return the key of the configuration of `agent` on `model`: role, model, effort and instructions."""
    text = f"{agent.kind}\n{agent.mode}\n{agent.prompt}"
    digest = hashlib.sha1(text.encode()).hexdigest()[:6]  # noqa: S324  a label, not a secret
    return f"{agent.role}/{model}/{agent.effort or '-'}/{digest}"


class Records:
    """The records, kept as a JSON file that the hub of the running swarm alone writes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {"configs": {}}
        if path.is_file():
            self.data = json.loads(path.read_text())

    def save(self) -> None:
        """Write the records, atomically."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
        tmp.replace(self.path)

    def config(self, key: str) -> dict[str, Any]:
        """Return the record of configuration `key`, empty if it has none yet."""
        record: dict[str, Any] = self.data["configs"].setdefault(key, {name: 0 for name in COUNTS})
        return record

    def count(self, key: str, name: str) -> None:
        """Count one more of `name` (a task, done, failed, accepted or rejected) for configuration `key`."""
        if name not in COUNTS:
            raise ValueError(f"A record counts {', '.join(COUNTS)}, not {name}.")
        record = self.config(key)
        record[name] += 1
        record["updated"] = time.time()
        self.save()

    def start_score(self, key: str) -> float:
        """Return the starting score of a new agent of configuration `key`, from the conclusions it decided."""
        record = self.config(key)
        decided = record["accepted"] + record["rejected"]
        if decided < 5:
            return 0.0
        rate = record["accepted"] / decided
        if rate >= 0.8:
            return 2.0
        if rate <= 0.4:
            return -2.0
        return 0.0
