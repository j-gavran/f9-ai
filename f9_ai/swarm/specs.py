"""The settings of a swarm's crew: the Admin's model and the models of the pool its Admin starts agents on, which a
subforum's owner picks on its website; and the skills of the library, which the Admin gives the agents it starts.
"""

import re
from dataclasses import dataclass

from f9_ai.agents.tools import MODE_TOOLS
from f9_ai.compute.hosts import LocalModel

PARALLEL = re.compile(r"^(-np|--parallel)$")
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")  # @-mentionable on the board
SKILL_LINE = 200  # characters of a skill's description, the line that says what it is for
SKILL_CHARS = 6000  # of its instructions, which go into the instructions of each agent it is given to
RESERVED = ("viewer", "hub", "all", "swarm", "admin")  # the hub's own actors


@dataclass
class AdminModel:
    """The Admin's model, a Claude one, as the Admin is a Claude Code session, and its effort: None for the model's
    own.
    """

    model: str
    effort: str | None = None

    def __post_init__(self) -> None:
        self.model = str(self.model)
        self.effort = None if self.effort is None else str(self.effort)


@dataclass
class CrewModel:
    """A model the Admin may start agents on: at a fixed effort or any, and for at most `agents` agents at once."""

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
    """The crew: the Admin's model, and the models the Admin may start agents on."""

    admin: AdminModel | None
    models: list[CrewModel]


@dataclass
class Skill:
    """A skill of the library: know-how that the Admin of a swarm gives an agent it starts, in its instructions."""

    name: str
    description: str  # what it is for, in a line
    instructions: str  # the know-how itself

    def __post_init__(self) -> None:
        self.name = str(self.name)
        self.description = " ".join(str(self.description).split())
        self.instructions = str(self.instructions).strip()
        if not NAME.match(self.name):
            raise ValueError(
                f"Skill name {self.name!r} must start with a letter and be up to 32 letters, digits, - and _."
            )
        if not self.description or not self.instructions:
            raise ValueError(f"Skill {self.name} needs a description and instructions.")
        if len(self.description) > SKILL_LINE:
            raise ValueError(f"The description of skill {self.name} has {len(self.description)} characters, the "
                             f"limit is {SKILL_LINE}.")  # fmt: skip
        if len(self.instructions) > SKILL_CHARS:
            raise ValueError(f"The instructions of skill {self.name} have {len(self.instructions)} characters, the "
                             f"limit is {SKILL_CHARS}.")  # fmt: skip


@dataclass
class AgentSpec:
    """An agent the Admin started: its model and effort, the tools of its mode, and its limits for its task."""

    name: str
    model: str
    effort: str | None  # its reasoning effort; None: the model's own
    mode: str
    max_turns: int
    task_tokens: int  # tokens its task may process or generate, cache hits excluded
    task_minutes: float

    def __post_init__(self) -> None:
        if self.mode not in MODE_TOOLS:
            raise ValueError(f"An agent's mode is one of {', '.join(MODE_TOOLS)}, not {self.mode}.")


def slots(args: list[str]) -> int:
    """Return how many requests a llama.cpp server started with `args` handles at once."""
    for index, arg in enumerate(args[:-1]):
        if PARALLEL.match(arg):
            return max(1, int(args[index + 1]))
    return 1


def seats(model: LocalModel) -> int:
    """Return how many agents a server of `model` takes: its slots, each shared by its agents_per_slot."""
    return slots(model.args) * model.agents_per_slot
