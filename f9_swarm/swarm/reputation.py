"""Reputation: the score of each agent in a session, for the user who watches the board, and for the deputy and
the Admin. It does nothing to an agent by itself: no budget, order or status depends on it, and the agents of the
work do not see it.

Plain arithmetic of the hub on the outcomes logged on the board, as the design asks: no model judges here.
Outcomes count, not volume. Every change is an event of the moderation log with its reason. A score that falls
low is flagged to the deputy, which looks into it, acts within its powers, and takes it to the Admin when it
needs more.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from f9_swarm.swarm.board import Board, BoardError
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
    "upvoted": 1.0,  # an agent, the Admin or the user voted a post of it up
    "downvoted": -1.0,  # or down, as noise
    "hidden": -1.0,  # the deputy hid a post of it as noise
    "loop": -1.0,  # the hub stopped it in a loop
    "mute": -2.0,  # the deputy muted it
    "review_right": 1.0,  # a review of it agreed with the Admin's decision
    "review_wrong": -2.0,  # a review of it went against the decision
    "team": 1.0,  # a task it dispatched led to an accepted conclusion; the opposite for a rejected one
    "contributed": 1.0,  # an accepted conclusion of another built on its post or on the result of its task
    "helped": 1.0,  # its answer to a question or a blocker, used by the asker; its check of a finding that held
}


@dataclass
class ReputationConfig:
    """The arithmetic of reputation, from the `reputation` section of the config."""

    deltas: dict[str, float] = field(default_factory=lambda: dict(DELTAS))
    flag_at: float = -5.0  # a score that falls to this is flagged to the deputy
    flag_every: float = 5.0  # and again each time it falls this much lower

    def __post_init__(self) -> None:
        if not isinstance(self.deltas, dict):
            raise ValueError(f"reputation.deltas must be a mapping of outcomes to points, got {self.deltas!r}.")
        unknown = sorted(set(self.deltas) - set(DELTAS))
        if unknown:
            raise ValueError(f"reputation.deltas names {', '.join(unknown)}; the outcomes are {', '.join(DELTAS)}.")
        self.deltas = {**DELTAS, **{str(name): float(value) for name, value in self.deltas.items()}}
        self.flag_at = float(self.flag_at)
        self.flag_every = float(self.flag_every)
        if self.flag_every <= 0:
            raise ValueError("reputation: flag_every must be positive.")


class Reputation:
    """Keep the scores of a swarm's agents, and tell the deputy of a score that falls low."""

    def __init__(self, config: "Config", board: Board) -> None:
        self.config = config
        self.settings: ReputationConfig = config.reputation
        self.board = board
        self.flagged: Callable[[str, float], None] | None = None  # the crew's: it queues a task for the deputy

    def spec(self, name: str) -> CrewAgent | None:
        """Return the settings of crew agent `name`, or None for the Admin, the user and the hub."""
        actor = self.board.actor(name)
        if actor is None or not actor["spec"]:
            return None
        try:
            return spec_of(self.config.roles, actor)
        except ValueError:
            return None

    def apply(self, kind: str, by: str, name: str, reason: str, sign: float = 1.0, post: int | None = None) -> None:
        """Count outcome `kind` for agent `name`, with `sign` -1 for its opposite, and flag a score that fell low."""
        if self.spec(name) is None:
            self.board.log(kind, by, name, reason, post=post)  # the Admin and the hub have no score
            return
        self.board.reward(kind, by, name, reason, sign * self.settings.deltas[kind], post=post)
        self.watch(name)

    def watch(self, name: str) -> None:
        """Flag agent `name` to the deputy when its score fell to `flag_at`, and each `flag_every` lower."""
        actor = self.board.actor(name)
        if actor is None:
            return
        score = float(actor["score"])
        settings = self.settings
        depth = int((settings.flag_at - score) // settings.flag_every) if score <= settings.flag_at else -1
        key = f"flagged_score:{name}"
        before = int(self.board.get(key) or -1)
        if depth != before:
            self.board.set(key, str(depth))  # a score that rose again is flagged again when it falls back
        if depth > before and self.flagged is not None:
            self.flagged(name, score)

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
        self.watch(name)
