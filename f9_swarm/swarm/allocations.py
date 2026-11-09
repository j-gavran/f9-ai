"""What the swarm's masters allocate: who gets how much of each model, and which pcs serve which models.

By default nothing is allocated: the users share each model equally, and then the subforums of each user. A master
may weigh a user or a subforum, cap what one takes of a model, reserve slots of a model for one, keep a subforum off
the GPU pcs, and take a pc out of a model, or out of every model. The daemon keeps the allocations on the board, so
they hold across its restarts and change without one; the pool applies them when a subforum asks for room on a
model, and the hubs and the agents leave out the pcs taken out of a model.
"""

import dataclasses
import json
from dataclasses import dataclass, field
from typing import Any

ALL = "*"  # every model: of a cap, or of a pc taken out
SETTING = "allocations"  # the setting of the whole board that keeps them
MAX_WEIGHT = 100.0
MAX_AGENTS = 100


def taken_out(out: dict[str, list[str]], pc: str, model: str) -> bool:
    """Return whether pc `pc` is out of `model` in `out`, the pcs a master took out of models: of that model, or of
    every one.
    """
    models = out.get(pc, [])
    return model in models or ALL in models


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
        )

    def dump(self) -> str:
        """Return the allocations as JSON, for the board."""
        return json.dumps(dataclasses.asdict(self), sort_keys=True)

    def as_dict(self) -> dict[str, Any]:
        """Return the allocations for the website and the API."""
        return dataclasses.asdict(self)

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

    def taken_out(self, pc: str, model: str) -> bool:
        """Return whether a master took pc `pc` out of `model`, or out of every model."""
        return taken_out(self.out, pc, model)
