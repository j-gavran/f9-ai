"""The roles of a swarm: which models play each, what they may do, and their budgets per task."""

import re
from dataclasses import dataclass

from f9_swarm.agents.tools import MODE_TOOLS
from f9_swarm.swarm.powers import RANKS

# What a role does. The first kinds are tasks the crew gives to agents: work on the goal, review a conclusion,
# summarize a thread, turn the goal or a plan into tasks, handle what the hub flags about an agent, and write
# the Admin's briefing. The Admin and the helpers are no agents of the crew: the hub wakes the one and calls
# the others.
TASK_KINDS = ("work", "review", "summary", "dispatch", "moderate", "brief")
KINDS = (*TASK_KINDS, "admin", "helper")
ROLE_RANKS = ("admin", *RANKS)
PARALLEL = re.compile(r"^(-np|--parallel)$")


@dataclass
class RoleConfig:
    """One role, from the `roles` section of the config."""

    name: str
    models: list[str]  # tried in order, cheapest first: the first with a free slot that may do the task
    rank: str = "member"
    kind: str = "work"
    mode: str = "read"  # the tools of its tasks, as for `f9-swarm run`
    max_turns: int = 40
    task_tokens: int = 50_000  # tokens a task may process or generate, cache hits excluded
    task_minutes: float = 30.0
    effort: str | None = None  # the reasoning effort of its work on any model; else the model's, else `agent.effort`
    prompt: str = ""  # what this role is for, added to the instructions of its agents

    def __post_init__(self) -> None:
        if not isinstance(self.models, list) or not self.models:
            raise ValueError(f"roles.{self.name}.models must be a non-empty list.")
        self.name = str(self.name)
        self.models = [str(model) for model in self.models]
        self.rank = str(self.rank)
        self.kind = str(self.kind)
        self.mode = str(self.mode)
        self.max_turns = int(self.max_turns)
        self.task_tokens = int(self.task_tokens)
        self.task_minutes = float(self.task_minutes)
        self.effort = None if self.effort is None else str(self.effort)
        self.prompt = str(self.prompt).strip()
        if self.rank not in ROLE_RANKS:
            raise ValueError(f"roles.{self.name}.rank '{self.rank}' is not one of {', '.join(ROLE_RANKS)}.")
        if self.kind not in KINDS:
            raise ValueError(f"roles.{self.name}.kind '{self.kind}' is not one of {', '.join(KINDS)}.")
        for special in ("admin", "helper"):
            if (self.kind == special) != (self.rank == special):
                raise ValueError(f"roles.{self.name}: the {special} kind goes with the {special} rank, and only it.")
        if self.mode not in MODE_TOOLS:
            raise ValueError(f"roles.{self.name}.mode '{self.mode}' is not one of {', '.join(MODE_TOOLS)}.")
        if self.max_turns < 1 or self.task_tokens < 1 or self.task_minutes <= 0:
            raise ValueError(f"roles.{self.name}: max_turns, task_tokens and task_minutes must be positive.")


def slots(args: list[str]) -> int:
    """Return how many requests a llama.cpp server started with `args` handles at once."""
    for index, arg in enumerate(args[:-1]):
        if PARALLEL.match(arg):
            return max(1, int(args[index + 1]))
    return 1
