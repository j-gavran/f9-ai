"""The records of agent configurations across sessions, and which configuration holds each job.

A configuration is what an agent is between tasks: its role, model, effort and instructions. Its record says
how its work fared over every session: tasks done and failed, conclusions accepted and rejected, and how its
decisions agreed with independent checks. The record gives new agents their starting score, and decides
when a job moves down from the helpers to a local configuration, as the delegation ladder of the design says.
"""

import hashlib
import json
import math
import time
from pathlib import Path
from typing import Any

from f9_swarm.swarm.roles import CrewAgent

COUNTS = ("tasks", "done", "failed", "accepted", "rejected")
WINDOW = 50  # checks kept per configuration and job
HELPER = "helper"  # the holder of a job that has not moved down


def config_key(agent: CrewAgent, model: str) -> str:
    """Return the key of the configuration of `agent` on `model`: role, model, effort and instructions."""
    text = f"{agent.kind}\n{agent.mode}\n{agent.prompt}"
    digest = hashlib.sha1(text.encode()).hexdigest()[:6]  # noqa: S324  a label, not a secret
    return f"{agent.role}/{model}/{agent.effort or '-'}/{digest}"


def wilson_lower(successes: int, trials: int, z: float = 1.96) -> float:
    """Return the lower bound of the 95% Wilson interval of a success rate, 0 without trials."""
    if trials == 0:
        return 0.0
    rate = successes / trials
    centre = rate + z * z / (2 * trials)
    spread = z * math.sqrt(rate * (1 - rate) / trials + z * z / (4 * trials * trials))
    return (centre - spread) / (1 + z * z / trials)


class Records:
    """The records, kept as a JSON file that the hub of the running swarm alone writes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: dict[str, Any] = {"configs": {}, "jobs": {}}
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
        record.setdefault("checks", {})
        return record

    def count(self, key: str, name: str) -> None:
        """Count one more of `name` (a task, done, failed, accepted or rejected) for configuration `key`."""
        if name not in COUNTS:
            raise ValueError(f"A record counts {', '.join(COUNTS)}, not {name}.")
        record = self.config(key)
        record[name] += 1
        record["updated"] = time.time()
        self.save()

    def check(self, key: str, job: str, agreed: bool) -> None:
        """Record whether a decision of configuration `key` on `job` agreed with an independent check."""
        checks = self.config(key)["checks"].setdefault(job, [])
        checks.append(1 if agreed else 0)
        del checks[:-WINDOW]
        self.save()

    def agreement(self, key: str, job: str, last: int = WINDOW) -> tuple[int, int]:
        """Return how many of the last `last` checks of `key` on `job` agreed, and how many there were."""
        checks = self.config(key)["checks"].get(job, [])[-last:]
        return sum(checks), len(checks)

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

    def holder(self, job: str) -> str:
        """Return the configuration that holds `job`, or `HELPER` while it has not moved down."""
        return str(self.data["jobs"].get(job, {}).get("holder", HELPER))

    def hand(self, job: str, holder: str) -> None:
        """Give `job` to `holder`: a configuration, or `HELPER`."""
        self.data["jobs"][job] = {"holder": holder, "since": time.time()}
        self.save()
