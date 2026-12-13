"""Who may do what in a swarm, checked by the hub on every call: its Admin everything, an agent its posts, messages
and report, the owner on the website their comments, messages, goal, caps and stop, a guest a message to the Admin,
and the viewer reads.
"""

from dataclasses import dataclass

# What each kind of caller may do, but the Admin, which may do all of it.
POWERS = {
    "agent": {"post", "message", "report"},
    "user": {"post", "message", "goal", "caps", "stop"},
    "guest": {"message"},
}
READERS = ("admin", "viewer", "user")  # who reads the whole board: the Admin's inbox, every message


class Forbidden(Exception):
    """A caller tried something it may not do."""


@dataclass
class Actor:
    """Whoever calls the hub: the Admin, an agent, the owner (user), a guest, or the viewer of the website."""

    name: str
    rank: str  # admin, agent, user, guest or viewer

    def may(self, power: str) -> bool:
        """Return whether the caller has `power`."""
        return self.rank == "admin" or power in POWERS.get(self.rank, ())

    def check(self, power: str) -> None:
        """Raise `Forbidden` unless the caller has `power`."""
        if not self.may(power):
            raise Forbidden(f"{self.name} ({self.rank}) may not {power}.")
