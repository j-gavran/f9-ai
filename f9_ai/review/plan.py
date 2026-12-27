"""What a user sets for a review: its agents, each with a model and an effort, the lead who merges their reports, their
limits, and what happens with the result.
"""

import dataclasses
from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any

from f9_ai.agents.claude import ClaudeModel
from f9_ai.compute.hosts import LocalModel
from f9_ai.config import Config, check_effort
from f9_ai.swarm.board import BoardError
from f9_ai.swarm.lifecycle import COMPACT_LEAST

AGENT, LEAD = "agent", "lead"  # the roles of the agents of a review: the lead merges the reports
FOCUS_CHARS = 2000  # of what a user tells one agent to look at
PART_CHARS = 120  # of the role of an agent, as the others read it
LISTED = 12  # files of a change named one by one in an answer to an agent: of more, their folders
GUIDANCE_CHARS = 10_000  # of what a user tells every agent of a review, or of every review of a repository
MAX_TURNS = 2000  # of the turns a user may give an agent
MAX_COMMAND_MINUTES = 240.0
NO_CLAUDE = (
    "Reviews on Claude models are for those who pledge some of their Claude subscription to F9 AI, and you pledge 0%. "
    "Pick a local or a CERN model, or raise your pledge on the My pledge page."
)


@dataclass
class Plan:
    """The settings of a review, checked."""

    agents: list[dict[str, str]]  # each its model, effort and focus, "" for none
    lead: dict[str, str] | None  # who merges the reports of several: its model and effort
    max_turns: int
    max_compactions: int
    compact_at: float
    max_tokens: int
    command_minutes: float
    time_minutes: float
    run_code: bool = True
    submodules: bool = True
    post: bool = True
    discuss: bool = False  # the agents, of several, talk in a subforum of the review, where the lead gives them roles
    extra: list[dict[str, str]] = field(default_factory=list)  # for hire then: each starts when one of them asks
    remind_every: int = 5  # turns of an agent between two reminders to use that subforum; 0: none
    checks: int = 3  # findings of others that an agent checks there before it reports; 0: none
    lead_compact_tokens: int = 256000  # of context at which the lead compacts, earlier on a model with less
    on_lines: bool = False  # each finding a comment on its line of the change, as a person reviews, not one comment
    gpu: bool = False  # the agents on their user's own runner may use the GPU of its pc
    guidance: str = ""

    def models(self) -> list[str]:
        """Return the models it may run on, each once, its lead's last."""
        found = [agent["model"] for agent in [*self.agents, *self.extra]]
        if self.lead is not None:
            found.append(self.lead["model"])
        return list(dict.fromkeys(found))

    def at_once(self) -> dict[str, int]:
        """Return how many of its agents may run at once on each model, with those for hire: its lead too when they
        talk, else it comes last.
        """
        counts: dict[str, int] = {}
        for agent in [*self.agents, *self.extra, *([self.lead] if self.lead is not None and self.discuss else [])]:
            counts[agent["model"]] = counts.get(agent["model"], 0) + 1
        return counts

    def left(self, agents: list[dict[str, Any]]) -> list[dict[str, str]]:
        """Return the model and effort of each agent that may still start, when the review has had `agents`: those for
        hire that did not start yet, and one for each that ended without a report, unless its user killed it.
        """
        left = [{"model": agent["model"], "effort": agent["effort"]} for agent in [*self.agents, *self.extra]]
        for agent in agents:
            given = {"model": agent["model"], "effort": agent["effort"]}
            if agent["role"] != LEAD and agent["status"] not in ("failed", "stopped") and given in left:
                left.remove(given)
        return left

    def limits(self) -> dict[str, Any]:
        """Return the limits of each of its agents, as those of a subagent."""
        return {
            "max_turns": self.max_turns, "max_compactions": self.max_compactions, "compact_at": self.compact_at,
            "max_tokens": self.max_tokens, "command_seconds": int(self.command_minutes * 60),
        }  # fmt: skip


def defaults(config: Config) -> dict[str, Any]:
    """Return the settings of a review that its user gives no others: one agent for the whole change, on the first of
    the models agents run on, or the first local chat model when the config names none.
    """
    chat = [model.name for model in config.local_models() if model.kind == "chat"]
    model = [*config.agent.models, *chat, ""][0]
    plan = Plan(
        agents=[{"model": model, "effort": "", "focus": ""}],
        lead=None,
        max_turns=config.review.max_turns,
        max_compactions=config.review.max_compactions,
        compact_at=config.agent.compact_at,
        max_tokens=config.agent.max_tokens,
        command_minutes=config.review.command_minutes,
        time_minutes=config.review.time_minutes,
        lead_compact_tokens=config.review.lead_compact_tokens,
        remind_every=config.review.remind_every,
        checks=config.review.checks,
    )
    return asdict(plan)


def member(found: Any, config: Config, claude: bool, where: str) -> dict[str, str]:
    """Return the model and the effort that `found`, an agent of a review or its lead, gives, checked."""
    given = found if isinstance(found, dict) else {}
    name, effort = str(given.get("model") or ""), str(given.get("effort") or "")
    model = config.models.get(name)
    if model is None or (isinstance(model, LocalModel) and model.kind != "chat"):
        raise BoardError(f"There is no chat model {name or '(none given)'} in F9 AI, for {where}.")
    if isinstance(model, ClaudeModel) and not claude:
        raise BoardError(NO_CLAUDE)
    try:
        check_effort(effort or None, [name], config.models, where)
    except ValueError as e:
        raise BoardError(str(e)) from None
    return {"model": name, "effort": effort}


def counted(agents: list[dict[str, str]]) -> str:
    """Return `agents`, each its model and effort, as a text that says how many there are of each."""
    kinds = Counter(f"{agent['model']} ({agent['effort']})" if agent["effort"] else agent["model"] for agent in agents)
    return " and ".join(f"{count} on {kind}" for kind, count in kinds.items())


def part_of(data: dict[str, Any]) -> str:
    """Return the role that `data` gives an agent, a few words on one line, checked."""
    part = " ".join(str(data.get("role") or "").split())
    if not part or len(part) > PART_CHARS:
        raise BoardError(f"Say in a few words, at most {PART_CHARS} characters, what the agent is to find out.")
    return part


def covered(names: Any, files: list[str]) -> list[str]:
    """Return those of `files`, which a change has, that `names` name: each a file, its last part, or a folder for all
    of them in it.
    """
    found = []
    for name in names if isinstance(names, list) else []:
        path = str(name).strip().removeprefix("./").rstrip("/")
        these = [file for file in files if file == path or file.startswith(f"{path}/") or file.endswith(f"/{path}")]
        if not these and files:
            raise BoardError(f"The change has no file {name}: it changes {listed(files)}.")
        found += these
    return list(dict.fromkeys(found))


def listed(files: list[str]) -> str:
    """Return `files` as a text: of more than LISTED, each folder that has several of them, with their number."""
    if len(files) <= LISTED:
        return ", ".join(files)
    folders: dict[str, list[str]] = {}
    for file in files:
        folders.setdefault(file.rpartition("/")[0], []).append(file)
    found = []
    for folder, these in folders.items():
        found += [f"{folder}/ ({len(these)} files)"] if folder and len(these) > 1 else these
    return ", ".join(found)


def number(data: dict[str, Any], key: str, least: float, most: float) -> float:
    """Return the number `key` of `data`, from `least` to `most`."""
    try:
        value = float(data[key])
    except (TypeError, ValueError):
        raise BoardError(f"The {key} of a review is a number, not {data[key]!r}.") from None
    if not least <= value <= most:
        raise BoardError(f"The {key} of a review is from {least:g} to {most:g}, not {value:g}.")
    return value


def plan_of(data: Any, config: Config, claude: bool) -> Plan:
    """Return the settings `data` of a review, as the website or a kept preset gives them, checked, what they leave
    out as `defaults` has it; on a Claude model only when `claude`, that its user pledges some of their subscription.
    """
    if not isinstance(data, dict):
        raise BoardError("The settings of a review are its agents and their limits.")
    known = {found.name for found in dataclasses.fields(Plan)}
    unknown = sorted(set(data) - known)
    if unknown:
        raise BoardError(f"A review has no setting {', '.join(unknown)}.")
    given = {**defaults(config), **data}
    agents = given["agents"]
    if not isinstance(agents, list) or not agents:
        raise BoardError("A review has one agent or more.")
    checked = []
    for found in agents:
        chosen = member(found, config, claude, "an agent")
        focus = str(found.get("focus") or "").strip()
        if len(focus) > FOCUS_CHARS:
            raise BoardError(f"What an agent looks at above all is at most {FOCUS_CHARS} characters.")
        checked.append({**chosen, "focus": focus})
    lead = None
    if len(checked) > 1:  # one agent's report is the review
        lead = member(given["lead"] or checked[0], config, claude, "the lead")
    discuss = bool(given["discuss"]) and len(checked) > 1
    if not isinstance(given["extra"], list):
        raise BoardError("The agents for hire of a review are a list, as its agents are.")
    extra = [member(found, config, claude, "an agent for hire") for found in given["extra"]]
    guidance = str(given["guidance"] or "").strip()
    if len(guidance) > GUIDANCE_CHARS:
        raise BoardError(f"The instructions of a review are at most {GUIDANCE_CHARS} characters.")
    return Plan(
        agents=checked,
        lead=lead,
        max_turns=int(number(given, "max_turns", 1, MAX_TURNS)),
        max_compactions=int(number(given, "max_compactions", 0, 100)),
        compact_at=number(given, "compact_at", 0.1, 1.0),
        max_tokens=int(number(given, "max_tokens", 1024, 1_000_000)),
        command_minutes=number(given, "command_minutes", 1, MAX_COMMAND_MINUTES),
        time_minutes=number(given, "time_minutes", 0, 7 * 24 * 60),
        lead_compact_tokens=int(number(given, "lead_compact_tokens", COMPACT_LEAST, 1_000_000)),
        run_code=bool(given["run_code"]),
        submodules=bool(given["submodules"]),
        post=bool(given["post"]),
        discuss=discuss,
        extra=extra if discuss else [],  # the others hire nobody
        remind_every=int(number(given, "remind_every", 0, MAX_TURNS)),
        checks=int(number(given, "checks", 0, 100)),
        on_lines=bool(given["on_lines"]),
        gpu=bool(given["gpu"]),
        guidance=guidance,
    )
