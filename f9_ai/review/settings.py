"""The settings of the reviews, from the `review` section of the config: how often F9 AI looks at GitLab, and what a
review has unless its user gives it other limits.
"""

from dataclasses import dataclass, field

from f9_ai.swarm.lifecycle import COMPACT_LEAST


@dataclass
class ReviewConfig:
    """How merge requests are listed and reviewed."""

    update_hours: float = 24.0  # the lists of merge requests are brought up to date this often; 0: by a user alone
    poll_minutes: float = 3.0  # how often the repositories with automatic reviews are asked for new ones; 0: never
    remind_every: int = 5  # turns of an agent between two reminders to read and write in their forum; 0: none
    checks: int = 3  # findings of others that an agent checks before it reports, when they talk; 0: none
    max_turns: int = 150  # model turns of an agent; the lead of agents that talk has them once no other works
    max_compactions: int = 5  # handoff notes of an agent on a local or CERN model
    lead_compact_tokens: int = 256000  # of context at which the lead compacts, earlier on a model with less
    command_minutes: float = 3.0  # the longest an agent waits for a command: a longer one runs in the background
    time_minutes: float = 180.0  # a review's agents stop after this long, and what they reported is used; 0: never
    pc_share: float = 0.5  # of the memory and the cores of a pc, for all the agents of reviews on it together
    skip_submodules: list[str] = field(default_factory=lambda: ["atlas/athena"])  # too large to clone for a review

    def __post_init__(self) -> None:
        self.update_hours, self.poll_minutes = float(self.update_hours), float(self.poll_minutes)
        self.command_minutes, self.time_minutes = float(self.command_minutes), float(self.time_minutes)
        self.max_turns, self.max_compactions = int(self.max_turns), int(self.max_compactions)
        self.lead_compact_tokens = int(self.lead_compact_tokens)
        self.pc_share = float(self.pc_share)
        self.remind_every, self.checks = int(self.remind_every), int(self.checks)
        whole = ("max_compactions", "remind_every", "checks")
        for name in ("update_hours", "poll_minutes", "time_minutes", *whole):
            if getattr(self, name) < 0:
                raise ValueError(f"review.{name} is 0 or more, not {getattr(self, name):g}.")
        if self.max_turns < 1 or self.command_minutes <= 0:
            raise ValueError("review.max_turns and command_minutes must be positive.")
        if self.lead_compact_tokens < COMPACT_LEAST:
            raise ValueError(
                f"review.lead_compact_tokens must be at least {COMPACT_LEAST}, got {self.lead_compact_tokens}."
            )
        if not 0 < self.pc_share <= 1:
            raise ValueError(f"review.pc_share is above 0 and at most 1, not {self.pc_share:g}.")
        if not isinstance(self.skip_submodules, list):
            raise ValueError(f"review.skip_submodules must be a list, got {self.skip_submodules!r}.")
        self.skip_submodules = [str(name) for name in self.skip_submodules]
