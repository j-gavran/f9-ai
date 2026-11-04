"""The crew of a swarm: its agents, each with its role, what it does, its models, its powers and its budgets."""

import dataclasses
import re
from dataclasses import dataclass
from typing import Any

from f9_swarm.agents.tools import MODE_TOOLS
from f9_swarm.swarm.powers import RANKS

# What an agent does. The first kinds are tasks the crew gives to agents: work on the goal, review a conclusion,
# summarize a thread, turn the goal or a plan into tasks, handle what the hub flags about an agent, write the
# Admin's briefing, and lead a subforum: break its sub-goal into tasks and roll its conclusions up into one. The Admin and the helpers take no tasks: the hub wakes the one and calls the others.
TASK_KINDS = ("work", "review", "summary", "dispatch", "moderate", "brief", "lead")
KINDS = (*TASK_KINDS, "admin", "helper")
ROLE_RANKS = ("admin", *RANKS)
PARALLEL = re.compile(r"^(-np|--parallel)$")
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")  # @-mentionable on the board
RESERVED = ("viewer", "hub", "all", "swarm")  # names the hub uses itself; `admin` and `helper` name those kinds


@dataclass
class CrewAgent:
    """One agent of the crew file: its role, what it does, on which models, its powers and its budgets per task."""

    name: str
    role: str  # a label, such as worker: the tasks that name it go to the agents that have it
    models: list[str]  # cheapest first: the first with a free slot that may do the task
    kind: str = "work"  # what it does: the Admin, a helper, or the kind of tasks it takes
    rank: str = "member"  # which powers it has
    effort: str | None = None  # its reasoning effort on any of its models; else each model's own
    mode: str = "read"  # the tools of its tasks, as for `f9-swarm run`
    max_turns: int = 40
    task_tokens: int = 50_000  # tokens a task may process or generate, cache hits excluded
    task_minutes: float = 30.0
    prompt: str = ""  # what it is for, added to its instructions

    def __post_init__(self) -> None:
        if not isinstance(self.models, list) or not self.models:
            raise ValueError(f"agents.{self.name}.models must be a non-empty list.")
        self.name = str(self.name)
        self.role = str(self.role)
        self.models = [str(model) for model in self.models]
        self.kind = str(self.kind)
        self.rank = str(self.rank)
        self.effort = None if self.effort is None else str(self.effort)
        self.mode = str(self.mode)
        self.max_turns = int(self.max_turns)
        self.task_tokens = int(self.task_tokens)
        self.task_minutes = float(self.task_minutes)
        self.prompt = str(self.prompt).strip()
        if self.kind not in KINDS:
            raise ValueError(f"agents.{self.name}.kind '{self.kind}' is not one of {', '.join(KINDS)}.")
        if self.rank not in ROLE_RANKS:
            raise ValueError(f"agents.{self.name}.rank '{self.rank}' is not one of {', '.join(ROLE_RANKS)}.")
        for special in ("admin", "helper"):
            if (self.kind == special) != (self.rank == special):
                raise ValueError(f"agents.{self.name}: the {special} kind goes with the {special} rank, and only it.")
            if (self.kind == special) != (self.name == special):
                raise ValueError(f"agents.{self.name}: the agent of kind {special}, and only it, is called {special}.")
        if not NAME.match(self.name) or self.name in RESERVED:
            raise ValueError(
                f"Agent name {self.name!r} must be letters, digits, - and _, and none of {', '.join(RESERVED)}."
            )
        if self.mode not in MODE_TOOLS:
            raise ValueError(f"agents.{self.name}.mode '{self.mode}' is not one of {', '.join(MODE_TOOLS)}.")
        if self.max_turns < 1 or self.task_tokens < 1 or self.task_minutes <= 0:
            raise ValueError(f"agents.{self.name}: max_turns, task_tokens and task_minutes must be positive.")


def spec_of(crew: dict[str, CrewAgent], actor: dict[str, Any]) -> CrewAgent:
    """Return the settings of agent `actor` of the board: its entry in `crew`, or the one it was added like.

    Its own models and effort, which `f9-swarm spawn` may set, win over those of the entry.
    """
    base = crew.get(actor["spec"] or actor["name"])
    if base is None:
        raise ValueError(f"{actor['name']} has no entry in the crew of this swarm.")
    models = list(actor["models"]) or base.models
    return dataclasses.replace(base, name=actor["name"], models=models, effort=actor["effort"] or base.effort)


def slots(args: list[str]) -> int:
    """Return how many requests a llama.cpp server started with `args` handles at once."""
    for index, arg in enumerate(args[:-1]):
        if PARALLEL.match(arg):
            return max(1, int(args[index + 1]))
    return 1
