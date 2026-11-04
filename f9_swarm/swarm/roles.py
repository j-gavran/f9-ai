"""The roles of a swarm, the models its crew may run on, and the agents the Admin hires.

A role of the config says what its agents do, with which powers and budgets per task. The crew file says which
models the Admin and the helpers run on, and which the Admin may hire agents on. The Admin hires the crew for its
goal: agents of a role on a model. For a special job it makes a role of its own, like one of the config.
"""

import re
from dataclasses import dataclass
from typing import Any

from f9_swarm.agents.tools import MODE_TOOLS

# What an agent does: work on the goal, review a conclusion, summarize a thread, turn the goal or a plan into
# tasks, handle what the hub flags about an agent, write the Admin's briefing, and lead a subforum: break its
# sub-goal into tasks and roll its conclusions up into one.
KINDS = ("work", "review", "summary", "dispatch", "moderate", "brief", "lead")
ROLE_RANKS = ("member", "staff", "lead")
PARALLEL = re.compile(r"^(-np|--parallel)$")
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")  # @-mentionable on the board
RESERVED = ("viewer", "hub", "all", "swarm", "admin", "helper")  # the hub's own actors


@dataclass
class Role:
    """A role of the config: what its agents do, with which powers, tools and budgets per task."""

    name: str
    kind: str = "work"  # the tasks its agents take
    rank: str = "member"  # their powers
    mode: str = "read"  # the tools of their tasks, as for `f9-swarm run`
    max_turns: int = 40
    task_tokens: int = 50_000  # tokens a task may process or generate, cache hits excluded
    task_minutes: float = 30.0
    prompt: str = ""  # what its agents are for, added to their instructions

    def __post_init__(self) -> None:
        self.name = str(self.name)
        self.kind = str(self.kind)
        self.rank = str(self.rank)
        self.mode = str(self.mode)
        self.max_turns = int(self.max_turns)
        self.task_tokens = int(self.task_tokens)
        self.task_minutes = float(self.task_minutes)
        self.prompt = str(self.prompt).strip()
        if not NAME.match(self.name) or self.name in RESERVED:
            raise ValueError(
                f"Role name {self.name!r} must be letters, digits, - and _, and none of {', '.join(RESERVED)}."
            )
        if self.kind not in KINDS:
            raise ValueError(f"roles.{self.name}.kind '{self.kind}' is not one of {', '.join(KINDS)}.")
        if self.rank not in ROLE_RANKS:
            raise ValueError(f"roles.{self.name}.rank '{self.rank}' is not one of {', '.join(ROLE_RANKS)}.")
        if self.mode not in MODE_TOOLS:
            raise ValueError(f"roles.{self.name}.mode '{self.mode}' is not one of {', '.join(MODE_TOOLS)}.")
        if self.max_turns < 1 or self.task_tokens < 1 or self.task_minutes <= 0:
            raise ValueError(f"roles.{self.name}: max_turns, task_tokens and task_minutes must be positive.")


@dataclass
class DeskModels:
    """The Claude models of the Admin or of the helpers, cheapest first, and their effort."""

    models: list[str]
    effort: str | None = None  # None: each model's own

    def __post_init__(self) -> None:
        if not isinstance(self.models, list) or not self.models:
            raise ValueError("models must be a non-empty list.")
        self.models = [str(model) for model in self.models]
        self.effort = None if self.effort is None else str(self.effort)


@dataclass
class CrewModel:
    """A model the Admin may hire agents on: at a fixed effort or any, and for at most `agents` agents at once."""

    model: str
    effort: str | None = None  # the effort of its agents; None: the Admin picks one, or the model's own
    agents: int | None = None  # None: no limit, as on a local model, whose GPU slots bound the work

    def __post_init__(self) -> None:
        self.model = str(self.model)
        self.effort = None if self.effort is None else str(self.effort)
        self.agents = None if self.agents is None else int(self.agents)
        if self.agents is not None and self.agents < 1:
            raise ValueError(f"The crew's {self.model} allows {self.agents} agents: at least 1, or no limit.")


@dataclass
class CrewFile:
    """The crew file: who decides, who helps, and the models the Admin may hire agents on."""

    admin: DeskModels | None
    helper: DeskModels | None
    models: list[CrewModel]


@dataclass
class CrewAgent:
    """An agent the Admin hired: the settings of its role, its model and its effort."""

    name: str
    role: str  # the role its tasks name: one of the config, or one the Admin made like one
    model: str
    effort: str | None  # its reasoning effort; None: the model's own
    kind: str
    mode: str
    max_turns: int
    task_tokens: int
    task_minutes: float
    prompt: str


def spec_of(roles: dict[str, Role], actor: dict[str, Any]) -> CrewAgent:
    """Return the settings of agent `actor` of the board: its role, with the prompt of a role the Admin made."""
    base = roles.get(actor["spec"])
    if base is None:
        raise ValueError(f"{actor['name']} plays {actor['spec'] or 'nothing'}, which is not a role of the config.")
    prompt = f"{base.prompt}\n\n{actor['prompt']}".strip() if actor["prompt"] else base.prompt
    return CrewAgent(
        name=actor["name"], role=actor["role"], model=actor["model"], effort=actor["effort"], kind=base.kind,
        mode=base.mode, max_turns=base.max_turns, task_tokens=base.task_tokens, task_minutes=base.task_minutes,
        prompt=prompt,
    )  # fmt: skip


def slots(args: list[str]) -> int:
    """Return how many requests a llama.cpp server started with `args` handles at once."""
    for index, arg in enumerate(args[:-1]):
        if PARALLEL.match(arg):
            return max(1, int(args[index + 1]))
    return 1
