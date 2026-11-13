"""What the swarm's masters allocate: who gets how much of each model, and which pcs serve which models.

By default nothing is allocated: the users share each model equally, and then the subforums of each user. A master
may weigh a user or a subforum, cap what one takes of a model, reserve slots of a model for one, keep a subforum off
the GPU pcs, take a pc out of a model, or out of every model, and allow a pc only some hours of the day, such as the
night: the rest of the day it is out of every model. A pc out of a model takes no new agent of it, and that alone:
it is probed and its GPU use reported as before, the agents on it finish their tasks, and its server stops once
idle. The daemon keeps the allocations on the board, so they hold across its restarts and change without one; the
pool applies them when a subforum, or a user's session without a board, asks for room on a model; and whatever
starts a server of a model leaves out the pcs out of it now, as the daemon says: a board's agent, a subagent, the
endpoint of a runner with the requests of its user's chats and runs, `f9-swarm server start`, the embedder and
Docling. A pc a user reserved is out of every model too, see `reservations`: the pool says both at once.
"""

import dataclasses
import json
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from f9_swarm.swarm.reservations import when

if TYPE_CHECKING:
    from f9_swarm.compute.hosts import Host
    from f9_swarm.config import Config

ALL = "*"  # every model: of a cap, or of a pc taken out
SETTING = "allocations"  # the setting of the whole board that keeps them
MAX_WEIGHT = 100.0
MAX_AGENTS = 100
HOURS = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$")  # HH:MM-HH:MM, of the daemon's clock


def taken_out(out: dict[str, list[str]], pc: str, model: str) -> bool:
    """Return whether pc `pc` is out of `model` in `out`, the pcs a master took out of models: of that model, or of
    every one.
    """
    models = out.get(pc, [])
    return model in models or ALL in models


def hosts_for(config: "Config", model: str, out: dict[str, list[str]]) -> list["Host"]:
    """Return the hosts of `config` that may serve `model` now: those the config does not skip, and not out of the
    model by `out`, the pcs out of models now, as the daemon says. Every server of a model starts on one of these,
    whatever asks for it.
    """
    skipped = config.swarm.skip_hosts
    return [host for host in config.make_hosts() if host.name not in skipped and not taken_out(out, host.name, model)]


def leaving_out(config: "Config", model: str, out: dict[str, list[str]]) -> "Config":
    """Return `config` with the pcs out of `model` now, by `out`, among the hosts it skips: for what looks over the
    hosts of a model itself, such as the embedder and Docling.
    """
    skipped = [pc for pc in out if taken_out(out, pc, model) and pc not in config.swarm.skip_hosts]
    if not skipped:
        return config
    swarm = dataclasses.replace(config.swarm, skip_hosts=[*config.swarm.skip_hosts, *skipped])
    return dataclasses.replace(config, swarm=swarm)


def why_out(found: dict[str, Any], pc: str, model: str) -> str:
    """Return why pc `pc` takes no new work on `model` now, by `found`, the pcs out now as the daemon gives them (see
    `Pool.out_answer`): a user reserved it, it is outside the hours a master allowed it, or a master took it out of
    the model.
    """
    held = (found.get("reserved") or {}).get(pc)
    if held:
        return f"{held['user']} reserved {pc} until {when(float(held['until']))}"
    if pc in (found.get("closed") or []):
        return f"{pc} takes the swarm's work only {found['hours'][pc]}, as the swarm's masters allow it"
    every = ALL in (found.get("out") or {}).get(pc, [])
    return f"the swarm's masters took {pc} out of {'every model' if every else model}"


def span_of(text: str) -> tuple[int, int] | None:
    """Return the hours of the day `text`, HH:MM-HH:MM, such as 23:00-07:00 across midnight, as the minutes of the day
    they start and end at; None when it is none, or starts as it ends.
    """
    found = HOURS.match(text.strip())
    if found is None:
        return None
    start, end = int(found[1]) * 60 + int(found[2]), int(found[3]) * 60 + int(found[4])
    return None if start == end else (start, end)


def within(span: tuple[int, int], minute: int) -> bool:
    """Return whether minute `minute` of the day is within `span`, which may run across midnight."""
    start, end = span
    return start <= minute < end if start < end else minute >= start or minute < end


def who_of(kind: str, name: str) -> str:
    """Return the key of a user or subforum in the allocations: user:NAME or forum:NAME."""
    return f"{kind}:{name}"


@dataclass
class Allocations:
    """The allocations of the swarm's masters."""

    weights: dict[str, float] = field(default_factory=dict)  # user:NAME or forum:NAME, its weight; 1 by default
    caps: dict[str, int] = field(default_factory=dict)  # WHO|MODEL, at most this many agents at once; MODEL * for all
    reserves: dict[str, int] = field(default_factory=dict)  # WHO|MODEL, this many slots kept for it while it wants them
    no_gpu: list[str] = field(default_factory=list)  # the subforums kept off the GPU pcs, on Claude and CERN models
    out: dict[str, list[str]] = field(default_factory=dict)  # pc, the models taken out of it; * for every one
    hours: dict[str, str] = field(default_factory=dict)  # pc, HH:MM-HH:MM: the only hours of the day it is used

    @classmethod
    def load(cls, text: str) -> "Allocations":
        """Return the allocations of the JSON `text`, none when it is empty or not theirs."""
        try:
            data = json.loads(text or "{}")
        except ValueError:
            return cls()
        if not isinstance(data, dict):
            return cls()
        return cls(
            weights={str(key): float(value) for key, value in (data.get("weights") or {}).items()},
            caps={str(key): int(value) for key, value in (data.get("caps") or {}).items()},
            reserves={str(key): int(value) for key, value in (data.get("reserves") or {}).items()},
            no_gpu=[str(name) for name in data.get("no_gpu") or []],
            out={str(pc): [str(model) for model in models] for pc, models in (data.get("out") or {}).items()},
            hours={str(pc): str(text) for pc, text in (data.get("hours") or {}).items() if span_of(str(text))},
        )

    def dump(self) -> str:
        """Return the allocations as JSON, for the board."""
        return json.dumps(dataclasses.asdict(self), sort_keys=True)

    def as_dict(self) -> dict[str, Any]:
        """Return the allocations for the website and the API, with the pcs outside their hours now: `closed`."""
        return {**dataclasses.asdict(self), "closed": sorted(pc for pc in self.hours if self.closed(pc))}

    def weight(self, kind: str, name: str) -> float:
        """Return the weight of user or subforum `name`, by `kind`: 1 unless a master weighs it."""
        return self.weights.get(who_of(kind, name), 1.0)

    def caps_on(self, forum: str, owner: str, model: str) -> list[tuple[str, str, int]]:
        """Return the caps that hold for subforum `forum` of `owner` on `model`: who, the model they cap, and how
        many agents at most.
        """
        found = []
        for key, agents in self.caps.items():
            who, capped = key.split("|", 1)
            if who in (who_of("forum", forum), who_of("user", owner)) and capped in (model, ALL):
                found.append((who, capped, agents))
        return found

    def reserves_on(self, model: str) -> list[tuple[str, int]]:
        """Return the reserves of `model`: who, and how many slots."""
        found = []
        for key, agents in self.reserves.items():
            who, reserved = key.split("|", 1)
            if reserved == model:
                found.append((who, agents))
        return found

    def closed(self, pc: str, now: float | None = None) -> bool:
        """Return whether pc `pc` is outside the hours a master allowed it, at `now`, by the daemon's clock."""
        span = span_of(self.hours.get(pc, ""))
        if span is None:
            return False
        moment = time.localtime(time.time() if now is None else now)
        return not within(span, moment.tm_hour * 60 + moment.tm_min)

    def out_now(self, now: float | None = None) -> dict[str, list[str]]:
        """Return the pcs out of models at `now`: those a master took out of them, and those outside their hours, out
        of every model.
        """
        found = {pc: list(models) for pc, models in self.out.items()}
        for pc in self.hours:
            if self.closed(pc, now):
                found[pc] = [ALL]
        return found

    def out_answer(self, now: float | None = None) -> dict[str, Any]:
        """Return the pcs out of models at `now`, for whatever starts a server: `out`, see `out_now`, with the hours
        of the pcs that have some and those outside them now, `closed`, to say why.
        """
        closed = sorted(pc for pc in self.hours if self.closed(pc, now))
        return {"out": self.out_now(now), "hours": dict(self.hours), "closed": closed}

    def taken_out(self, pc: str, model: str) -> bool:
        """Return whether pc `pc` is out of `model` now: a master took it out of the model, or of every model, or
        it is outside its hours.
        """
        return taken_out(self.out_now(), pc, model)
