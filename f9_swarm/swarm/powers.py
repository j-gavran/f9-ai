"""Who may do what in a swarm: the ranks of the hierarchy and their powers, checked by the hub on every call."""

from dataclasses import dataclass, field

# Every power the hub knows. The config gives them to ranks, except the Admin's own.
POWERS = {
    "post",  # write posts of the member types on the board
    "message",  # send direct messages
    "report",  # finish one's own task with a conclusion
    "vote",  # vote a post of another up or down
    "create_task",  # members split off a few subtasks of their own task
    "assign",  # assign and reassign tasks
    "nudge",  # send an instruction that the agent must acknowledge
    "review",  # endorse, challenge or flag a conclusion for Haiku
    "reject_post",  # hide a malformed post
    "lock_thread",
    "mute_temporarily",
    "small_reputation",  # change an agent's reputation by at most one point
    "settle_dispute",
    "probation",
    "hear_appeal",
    "audit",
    "review_retirement",
    "read_messages",  # read every conversation, not only one's own
}
# Powers no config can give away: the Admin's alone, as the design says.
ADMIN_ONLY = {
    "goal",  # set or change the goal
    "approve_plan",
    "accept",  # accept or reject conclusions as established
    "promote",
    "retire",
    "hire",
    "reallocate",  # large compute reallocations: budgets, phases, which models play which roles
    "sign_off",  # the final report
    "pin",
    "stop",
}
RANKS = ("member", "staff", "lead", "helper")  # the Admin, the viewer and the user are fixed ranks
USER_POWERS = {"post", "message", "vote"}  # the swarm's owner on the website: comments, messages and votes
DEFAULT_POWERS = {
    "member": ["post", "message", "report", "vote", "create_task"],
    "staff": [
        "post", "message", "report", "vote", "create_task", "assign", "nudge", "review", "reject_post",
        "lock_thread", "mute_temporarily", "small_reputation", "read_messages",
    ],
    "lead": ["post", "message", "report", "vote", "create_task", "assign", "nudge", "small_reputation"],
    "helper": [
        "post", "message", "settle_dispute", "probation", "hear_appeal", "audit", "review_retirement", "read_messages",
    ],
}  # fmt: skip


class Forbidden(Exception):
    """An actor tried something its rank may not do."""


@dataclass
class Actor:
    """Whoever calls the hub: the Admin, the viewer of the website, an agent or a helper."""

    name: str
    rank: str  # admin, viewer, or one of RANKS


@dataclass
class PowersConfig:
    """The powers of each rank, from the `powers` section of the config."""

    member: list[str] = field(default_factory=lambda: list(DEFAULT_POWERS["member"]))
    staff: list[str] = field(default_factory=lambda: list(DEFAULT_POWERS["staff"]))
    lead: list[str] = field(default_factory=lambda: list(DEFAULT_POWERS["lead"]))
    helper: list[str] = field(default_factory=lambda: list(DEFAULT_POWERS["helper"]))

    def __post_init__(self) -> None:
        for rank in RANKS:
            powers = getattr(self, rank)
            if not isinstance(powers, list):
                raise ValueError(f"powers.{rank} must be a list, got {powers!r}.")
            names = [str(power) for power in powers]
            for name in names:
                if name in ADMIN_ONLY:
                    raise ValueError(f"powers.{rank} gives {name}, which only the Admin has.")
                if name not in POWERS:
                    raise ValueError(f"powers.{rank} names {name}, which is not a power.")
            setattr(self, rank, names)

    def allows(self, actor: Actor, power: str) -> bool:
        """Return whether `actor` has `power`."""
        if actor.rank == "admin":
            return True
        if actor.rank == "user":
            return power in USER_POWERS
        if actor.rank not in RANKS:
            return False  # the viewer only reads
        return power in getattr(self, actor.rank)

    def check(self, actor: Actor, power: str) -> None:
        """Raise `Forbidden` unless `actor` has `power`."""
        if not self.allows(actor, power):
            raise Forbidden(f"{actor.name} ({actor.rank}) may not {power.replace('_', ' ')}.")
