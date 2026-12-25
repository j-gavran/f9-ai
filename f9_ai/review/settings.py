"""The settings of the reviews, from the `review` section of the config: how often F9 AI looks at GitLab, and what a
review has unless its user gives it other limits.
"""

from dataclasses import dataclass, field


@dataclass
class ReviewConfig:
    """How merge requests are listed and reviewed."""

    update_hours: float = 24.0  # the lists of merge requests are brought up to date this often; 0: by a user alone
    poll_minutes: float = 3.0  # how often the repositories with automatic reviews are asked for new ones; 0: never
    more_agents: int = 0  # the most that the lead of a review whose agents talk may start; 0: any number
    max_turns: int = 150  # model turns of an agent of a review
    max_compactions: int = 5  # handoff notes of an agent on a local or CERN model
    command_minutes: float = 30.0  # the longest a command of an agent may take, such as a build
    time_minutes: float = 180.0  # a review's agents stop after this long, and what they reported is used; 0: never
    pc_share: float = 0.5  # of the memory and the cores of a pc, for all the agents of reviews on it together
    skip_submodules: list[str] = field(default_factory=lambda: ["atlas/athena"])  # too large to clone for a review

    def __post_init__(self) -> None:
        self.update_hours, self.poll_minutes = float(self.update_hours), float(self.poll_minutes)
        self.command_minutes, self.time_minutes = float(self.command_minutes), float(self.time_minutes)
        self.max_turns, self.more_agents = int(self.max_turns), int(self.more_agents)
        self.max_compactions, self.pc_share = int(self.max_compactions), float(self.pc_share)
        if min(self.update_hours, self.poll_minutes, self.time_minutes, self.max_compactions, self.more_agents) < 0:
            raise ValueError(
                "review.update_hours, poll_minutes, time_minutes, max_compactions and more_agents are 0 or more."
            )
        if self.max_turns < 1 or self.command_minutes <= 0:
            raise ValueError("review.max_turns and command_minutes must be positive.")
        if not 0 < self.pc_share <= 1:
            raise ValueError(f"review.pc_share is above 0 and at most 1, not {self.pc_share:g}.")
        if not isinstance(self.skip_submodules, list):
            raise ValueError(f"review.skip_submodules must be a list, got {self.skip_submodules!r}.")
        self.skip_submodules = [str(name) for name in self.skip_submodules]
