"""Reputation: the score of each agent in a session, its level, and what crossing a threshold does to it.

Plain arithmetic of the hub on the outcomes logged on the board, as the design asks: no model judges here.
Outcomes count, not volume. Every change is an event of the moderation log with its reason, so the swarm
sees what good work looks like.
"""

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from f9_swarm.swarm.board import Board, BoardError
from f9_swarm.swarm.records import Records, config_key
from f9_swarm.swarm.roles import CrewAgent, spec_of

if TYPE_CHECKING:
    from f9_swarm.config import Config  # which imports this module for `ReputationConfig`

# What each outcome is worth, by the kind of event that logs it.
DELTAS = {
    "done": 1.0,  # a work task reported done
    "accept": 3.0,  # a conclusion accepted by the Admin
    "reject": -3.0,  # a conclusion rejected
    "fail": -1.0,  # a task failed for good
    "cited": 1.0,  # another agent built on a post of it
    "upvoted": 0.5,  # an agent, the Admin or the user voted a post of it up
    "downvoted": -0.5,  # or down, as noise
    "hidden": -1.0,  # a moderator hid a post of it as noise
    "loop": -1.0,  # the hub stopped it in a loop
    "mute": -2.0,  # a moderator muted it
    "review_right": 1.0,  # a review of it agreed with the Admin's decision
    "review_wrong": -2.0,  # a review of it went against the decision
    "team": 1.0,  # a task it dispatched led to an accepted conclusion; the opposite for a rejected one
    "contributed": 1.0,  # an accepted conclusion of another built on its post or on the result of its task
    "audit_miss": -2.0,  # an audit found a decision of it wrong
}
LEVELS = ("probation", "reduced", "normal", "trusted", "senior")  # lowest first


@dataclass
class ReputationConfig:
    """The arithmetic of reputation, from the `reputation` section of the config."""

    deltas: dict[str, float] = field(default_factory=lambda: dict(DELTAS))
    senior_at: float = 10.0  # twice the budgets per task, and tasks before the others
    trusted_at: float = 5.0  # one and a half times the budgets, and tasks before the others
    reduced_at: float = -3.0  # half the budgets, at this score and below
    probation_at: float = -5.0  # its posts wait for a moderator's approval
    mute_at: float = -8.0  # muted for mute_minutes
    mute_minutes: float = 30.0
    retire_at: float = -10.0  # a helper reviews its history and the Admin decides whether to retire it
    audits_per_hour: int = 10  # decisions of local agents the helpers check each hour
    move_down_after: int = 20  # checks of a job's shadow before the job may move down to it
    move_down_at: float = 0.85  # the lower 95% Wilson bound of its agreement for that
    move_up_below: float = 0.75  # the job moves back up when its agreement over the last 50 checks falls below
    shadow_role: str = "inspector"  # the role whose agents shadow the helpers' second opinions, to earn the job

    def __post_init__(self) -> None:
        if not isinstance(self.deltas, dict):
            raise ValueError(f"reputation.deltas must be a mapping of outcomes to points, got {self.deltas!r}.")
        unknown = sorted(set(self.deltas) - set(DELTAS))
        if unknown:
            raise ValueError(f"reputation.deltas names {', '.join(unknown)}; the outcomes are {', '.join(DELTAS)}.")
        self.deltas = {**DELTAS, **{str(name): float(value) for name, value in self.deltas.items()}}
        for name in ("senior_at", "trusted_at", "reduced_at", "probation_at", "mute_at", "retire_at"):
            setattr(self, name, float(getattr(self, name)))
        thresholds = (self.senior_at, self.trusted_at, self.reduced_at, self.probation_at, self.mute_at, self.retire_at)
        if list(thresholds) != sorted(thresholds, reverse=True):
            raise ValueError(
                "reputation: senior_at, trusted_at, reduced_at, probation_at, mute_at and retire_at fall in order."
            )
        self.mute_minutes = float(self.mute_minutes)
        self.audits_per_hour = int(self.audits_per_hour)
        self.move_down_after = int(self.move_down_after)
        self.move_down_at = float(self.move_down_at)
        self.move_up_below = float(self.move_up_below)
        self.shadow_role = str(self.shadow_role or "")
        if self.mute_minutes <= 0 or self.audits_per_hour < 0 or self.move_down_after < 1:
            raise ValueError(
                "reputation: mute_minutes and move_down_after must be positive, audits_per_hour not negative."
            )


class Reputation:
    """Keep the scores of a swarm's agents, and apply what their thresholds mean."""

    def __init__(self, config: "Config", board: Board, records: Records) -> None:
        self.config = config
        self.settings: ReputationConfig = config.reputation
        self.board = board
        self.records = records

    def level(self, score: float) -> str:
        """Return the level of an agent with `score`."""
        if score >= self.settings.senior_at:
            return "senior"
        if score >= self.settings.trusted_at:
            return "trusted"
        if score <= self.settings.probation_at:
            return "probation"
        if score <= self.settings.reduced_at:
            return "reduced"
        return "normal"

    def factor(self, score: float) -> float:
        """Return how much of the budgets of its tasks an agent with `score` gets."""
        return {"senior": 2.0, "trusted": 1.5, "normal": 1.0, "reduced": 0.5, "probation": 0.5}[self.level(score)]

    def spec(self, name: str) -> CrewAgent | None:
        """Return the settings of crew agent `name`, or None for the Admin, the helpers, the user and the hub."""
        actor = self.board.actor(name)
        if actor is None or not actor["spec"]:
            return None
        try:
            return spec_of(self.config.roles, actor)
        except ValueError:
            return None

    def start(self, name: str) -> None:
        """Give a new agent its starting score, from the record of its configuration."""
        spec = self.spec(name)
        if spec is None:
            return
        key = config_key(spec, spec.model)
        score = self.records.start_score(key)
        if score:
            self.board.reward("record", "hub", name, f"Starts from the record of {key}.", score)

    def apply(self, kind: str, by: str, name: str, reason: str, sign: float = 1.0, post: int | None = None) -> None:
        """Count outcome `kind` for agent `name`, with `sign` -1 for its opposite, and apply the thresholds."""
        if self.spec(name) is None:
            self.board.log(kind, by, name, reason, post=post)  # the Admin, the helpers and the hub have no score
            return
        self.board.reward(kind, by, name, reason, sign * self.settings.deltas[kind], post=post)
        self.enforce(name)

    def count(self, task: dict[str, Any], name: str) -> None:
        """Count `name` (tasks, done, failed, accepted or rejected) in the record of the configuration of `task`."""
        spec = self.spec(task["assignee"]) if task["assignee"] else None
        if spec is not None and task["model"]:
            self.records.count(config_key(spec, task["model"]), name)

    def enforce(self, name: str) -> None:
        """Apply the thresholds to agent `name`: probation, a mute, or a review before retirement."""
        actor = self.board.actor(name)
        if actor is None:
            return
        score = float(actor["score"])
        settings = self.settings
        if score <= settings.retire_at and not self.retirement_raised(name):
            tier = "helper" if self.config.crew.helper is not None else "admin"
            subject = f"{name}'s score fell to {score:g}: retire it, or keep it?"
            self.board.raise_item(tier, "retire", subject, stakes=2, agent=name)
        if score <= settings.mute_at and actor["status"] != "muted":
            self.board.set_status(name, "muted", until=time.time() + settings.mute_minutes * 60)
            self.board.log("mute", "hub", name, f"Its score fell to {score:g} ({settings.mute_minutes:g} min)")
        elif score <= settings.probation_at and actor["status"] == "active":
            self.board.set_status(name, "probation")
            self.board.log("probation", "hub", name, f"Its score fell to {score:g}: its posts wait for approval")
        elif score > settings.probation_at and actor["status"] == "probation":
            self.board.set_status(name, "active")
            self.board.log("probation", "hub", name, f"Its score rose to {score:g}: probation is over")

    def overturn(self, by: str, event_id: int, reason: str) -> None:
        """Give an agent back the points of penalty `event_id`, once, and lift the mute it brought."""
        event = self.board.event(event_id)
        if event is None or event["delta"] >= 0:
            raise BoardError(f"Event {event_id} is no penalty.")
        name = str(event["subject"])
        for earlier in self.board.events(name):
            if earlier["kind"] == "overturned" and earlier["reason"].startswith(f"Event {event_id} "):
                raise BoardError(f"Event {event_id} was overturned already.")
        why = f"Event {event_id} overturned: {reason}"
        self.board.reward("overturned", by, name, why, -float(event["delta"]), post=event["post"])
        actor = self.board.actor(name)
        if event["kind"] == "mute" and actor is not None and actor["status"] == "muted":
            self.board.set_status(name, "active")
        self.enforce(name)

    def penalties(self, name: str) -> list[dict[str, Any]]:
        """Return the latest penalties of agent `name` that it has not appealed yet."""
        appealed = set()
        for item in self.board.inbox() + self.board.inbox(resolved=True):
            if item["kind"] == "appeal" and item["agent"] == name:
                appealed.add(item["event"])
        found = []
        for event in self.board.events(name, limit=50):
            if event["delta"] < 0 and event["id"] not in appealed:
                found.append(event)
        return found[:3]

    def retirement_raised(self, name: str) -> bool:
        """Return whether a review before retiring `name` already waits."""
        for item in self.board.inbox():
            if item["kind"] == "retire" and item["agent"] == name:
                return True
        return False

    def standing(self, name: str) -> dict[str, Any]:
        """Return the score, level and budget factor of agent `name`."""
        actor = self.board.actor(name)
        score = float(actor["score"]) if actor is not None else 0.0
        return {"score": score, "level": self.level(score), "factor": self.factor(score)}
