"""The roles of a swarm, the models its crew may run on, and the agents the Admin hires.

A role of the config says what its agents do, with which powers and budgets per task. The crew says which models
the Admin runs on, and which the Admin may hire agents on: a subforum's owner picks it on its website. The
specialists file holds roles
for jobs that recur, each like a role of the config, and the skills file know-how for the agents of given roles.
The Admin hires the crew for its goal: agents of a role or a specialist on a model, with skills. For a special job
it makes a role of its own, like one of the config.
"""

import re
from dataclasses import dataclass, field
from typing import Any

from f9_ai.agents.tools import MODE_TOOLS
from f9_ai.compute.hosts import LocalModel

# What an agent does: work on the goal, review a conclusion, summarize a thread, turn the goal or a plan into
# tasks, handle what the hub flags about an agent, write the Admin's briefing, lead a subforum: break its sub-goal
# into tasks and roll its conclusions up into one; and tend the work graph as it grows.
KINDS = ("work", "review", "summary", "dispatch", "moderate", "brief", "lead", "decide", "tend")
ROLE_RANKS = ("member", "staff", "lead")
PARALLEL = re.compile(r"^(-np|--parallel)$")
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")  # @-mentionable on the board
RESERVED = ("viewer", "hub", "all", "swarm", "admin")  # the hub's own actors


@dataclass
class Role:
    """A role of the config: what its agents do, with which powers, tools and budgets per task."""

    name: str
    kinds: list[str] = field(default_factory=lambda: ["work"])  # the kinds of the hub's tasks its agents take
    rank: str = "member"  # their powers
    mode: str = "read"  # the tools of their tasks, as for `f9-ai run`
    max_turns: int = 40
    task_tokens: int = 300_000  # tokens a task may process or generate, cache hits excluded
    task_minutes: float = 30.0
    prompt: str = ""  # what its agents are for, added to their instructions
    description: str = ""  # what its agents do, in a sentence or two, for the profiles the other agents read

    def __post_init__(self) -> None:
        self.name = str(self.name)
        self.description = " ".join(str(self.description).split())
        if not isinstance(self.kinds, list) or not self.kinds:
            raise ValueError(f"roles.{self.name}.kinds must be a list of the kinds of tasks it takes.")
        self.kinds = list(dict.fromkeys(str(kind) for kind in self.kinds))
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
        for kind in self.kinds:
            if kind not in KINDS:
                raise ValueError(f"roles.{self.name}.kinds names '{kind}', which is not one of {', '.join(KINDS)}.")
        if self.rank not in ROLE_RANKS:
            raise ValueError(f"roles.{self.name}.rank '{self.rank}' is not one of {', '.join(ROLE_RANKS)}.")
        if self.mode not in MODE_TOOLS:
            raise ValueError(f"roles.{self.name}.mode '{self.mode}' is not one of {', '.join(MODE_TOOLS)}.")
        if self.max_turns < 1 or self.task_tokens < 1 or self.task_minutes <= 0:
            raise ValueError(f"roles.{self.name}: max_turns, task_tokens and task_minutes must be positive.")


@dataclass
class DeskModels:
    """The models of the Admin, its first for the routine wakes and its last for the high-stakes ones, and their
    efforts: of a model, the one `efforts` names for it, else `effort`, else the model's own.
    """

    models: list[str]
    effort: str | None = None  # None: each model's own
    efforts: dict[str, str] = field(default_factory=dict)  # of one model each, in the place of effort

    def __post_init__(self) -> None:
        if not isinstance(self.models, list) or not self.models:
            raise ValueError("models must be a non-empty list.")
        self.models = [str(model) for model in self.models]
        self.effort = None if self.effort is None else str(self.effort)
        if not isinstance(self.efforts, dict):
            raise ValueError("efforts maps models of the Admin to their efforts.")
        self.efforts = {str(model): str(effort) for model, effort in self.efforts.items() if effort}
        stray = sorted(set(self.efforts) - set(self.models))
        if stray:
            raise ValueError(f"efforts names {', '.join(stray)}, which the Admin does not wake on.")

    def effort_of(self, model: str) -> str | None:
        """Return the effort of a wake on `model`: its own, else the Admin's, else None for the model's own."""
        return self.efforts.get(model) or self.effort


def desk_text(admin: dict[str, Any] | None) -> str:
    """Return the Admin of crew settings `admin` in words: its models, each at its effort when one is set."""
    if not admin or not admin.get("models"):
        return "nothing"
    efforts = admin.get("efforts") or {}
    words = []
    for model in admin["models"]:
        effort = efforts.get(model) or admin.get("effort")
        words.append(f"{model} at effort {effort}" if effort else str(model))
    return ", then ".join(words)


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
    """The crew: who decides, and the models the Admin may hire agents on. A subforum's owner picks it on its
    website; a swarm of your own may take it from the crew file of its config.
    """

    admin: DeskModels | None
    models: list[CrewModel]


@dataclass
class Specialist:
    """A specialist of the specialists file: a role for a job that recurs, which the Admin hires by its name."""

    name: str
    description: (
        str  # what its agents do, in the third person: the Admin reads it to pick them, and it is their profile
    )
    # The models it may be hired on: `local` stands for every local chat model of the config, and none for any model.
    models: list[str] = field(default_factory=list)
    like: str = "worker"  # the role of the config whose kind, tools and budgets it has
    prompt: str = ""  # what its agents are for, added to their instructions; by default its description

    def __post_init__(self) -> None:
        self.name = str(self.name)
        self.description = " ".join(str(self.description).split())
        self.prompt = str(self.prompt).strip()
        self.like = str(self.like)
        if not NAME.match(self.name) or self.name in RESERVED:
            raise ValueError(
                f"Specialist name {self.name!r} must be letters, digits, - and _, and none of {', '.join(RESERVED)}."
            )
        if not self.description:
            raise ValueError(f"Specialist {self.name} needs a description: what its agents can do.")
        if not isinstance(self.models, list):
            raise ValueError(f"models of specialist {self.name} must be a list of models, or left out for any model.")
        self.models = [str(model) for model in self.models]


# The board tools a skill may give: those that search arXiv and keep the knowledge base, which every agent reads.
SKILL_TOOLS = (
    "arxiv_search",
    "knowledge_add",
    "knowledge_summarize",
    "knowledge_tag",
    "knowledge_merge",
    "knowledge_edit",
    "knowledge_remove",
    "knowledge_topics",
    "knowledge_list",
    "knowledge_todo",
)


@dataclass
class Skill:
    """A skill of the skills file: know-how that goes into the instructions of the agents that have it, and the board
    tools it gives them, such as those that keep the knowledge base.
    """

    name: str
    description: str  # what it is for, in a line: the Admin reads it to give the skill
    instructions: str  # the know-how itself
    agents: list[str] = field(default_factory=list)  # the roles and specialists whose agents have it
    tools: list[str] = field(default_factory=list)  # the board tools it gives, of SKILL_TOOLS

    def __post_init__(self) -> None:
        self.name = str(self.name)
        self.description = " ".join(str(self.description).split())
        self.instructions = str(self.instructions).strip()
        if not NAME.match(self.name):
            raise ValueError(f"Skill name {self.name!r} must be letters, digits, - and _.")
        if not self.description or not self.instructions:
            raise ValueError(f"Skill {self.name} needs a description and instructions.")
        if not isinstance(self.agents, list):
            raise ValueError(f"agents of skill {self.name} must be a list of roles and specialists.")
        self.agents = [str(agent) for agent in self.agents]
        if not isinstance(self.tools, list):
            raise ValueError(f"tools of skill {self.name} must be a list of tools, of {', '.join(SKILL_TOOLS)}.")
        self.tools = [str(tool) for tool in self.tools]
        unknown = [tool for tool in self.tools if tool not in SKILL_TOOLS]
        if unknown:
            raise ValueError(f"Skill {self.name} gives {', '.join(unknown)}, not of {', '.join(SKILL_TOOLS)}.")


@dataclass
class CrewAgent:
    """An agent the Admin hired: the settings of its role, its model and its effort."""

    name: str
    role: str  # the role its tasks name: one of the config, or one the Admin made like one
    model: str
    effort: str | None  # its reasoning effort; None: the model's own
    kinds: list[str]
    mode: str
    max_turns: int
    task_tokens: int
    task_minutes: float
    prompt: str


def spec_of(roles: dict[str, Role], actor: dict[str, Any]) -> CrewAgent:
    """Return the settings of agent `actor` of the board: its role, with the prompt of a role the Admin made and the
    limits the Admin of a freehand subforum gave it.
    """
    base = roles.get(actor["spec"])
    if base is None:
        raise ValueError(f"{actor['name']} plays {actor['spec'] or 'nothing'}, which is not a role of the config.")
    prompt = f"{base.prompt}\n\n{actor['prompt']}".strip() if actor["prompt"] else base.prompt
    limits = actor.get("limits") or {}  # of an agent the Admin of a freehand subforum sized
    return CrewAgent(
        name=actor["name"], role=actor["role"], model=actor["model"], effort=actor["effort"], kinds=base.kinds,
        mode=base.mode, max_turns=int(limits.get("max_turns", base.max_turns)),
        task_tokens=int(limits.get("task_tokens", base.task_tokens)),
        task_minutes=float(limits.get("task_minutes", base.task_minutes)), prompt=prompt,
    )  # fmt: skip


def slots(args: list[str]) -> int:
    """Return how many requests a llama.cpp server started with `args` handles at once."""
    for index, arg in enumerate(args[:-1]):
        if PARALLEL.match(arg):
            return max(1, int(args[index + 1]))
    return 1


def seats(model: LocalModel) -> int:
    """Return how many agents a server of `model` takes: its slots, each shared by its agents_per_slot."""
    return slots(model.args) * model.agents_per_slot
