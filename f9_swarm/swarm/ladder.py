"""The delegation ladder: a local configuration earns the helpers' second opinions by shadowing them.

While the helpers hold the job, the agents of the shadow role give their own opinion on every disputed
conclusion, unpublished, and the hub compares it with the helper's. The job moves down to their
configuration after `move_down_after` comparisons, once the lower 95% Wilson bound of their agreement reaches
`move_down_at`. From then on their opinion is published instead, and the helpers' audits keep checking it: the
job moves back up when the agreement over the last 50 checks falls below `move_up_below`, or at once after a
serious miss, a conclusion it endorsed that the Admin rejected.
"""

import json
from typing import Any

from f9_swarm.config import Config
from f9_swarm.swarm.board import Board
from f9_swarm.swarm.records import HELPER, Records, config_key, wilson_lower
from f9_swarm.swarm.roles import spec_of

JOB = "second_opinion"
VERDICT_OF_REVIEW = {"endorse": "holds", "challenge": "fails", "flag": "unsure"}


class Ladder:
    """Shadow the helpers' second opinions, compare, and move the job down or up."""

    def __init__(self, config: Config, board: Board, records: Records) -> None:
        self.config = config
        self.settings = config.reputation
        self.board = board
        self.records = records

    @property
    def role(self) -> str:
        """Return the role whose agents shadow the job, or "" when the Admin hired no agent of it."""
        for actor in self.board.actors():
            if actor["role"] == self.settings.shadow_role and actor["spec"] and actor["status"] != "retired":
                return str(actor["role"])
        return ""

    def local(self) -> bool:
        """Return whether a local configuration holds the job now."""
        return bool(self.role) and self.records.holder(JOB) != HELPER

    def queue(self, post: int, subject: str) -> None:
        """Queue the shadow role's opinion on disputed conclusion `post`."""
        if self.role:
            title = f"Second opinion on #{post}"[: self.config.swarm.title_chars]
            self.board.add_task("hub", title, subject, role=self.role, priority=1, kind="opinion", post=post)

    def key(self, review: dict[str, Any]) -> str | None:
        """Return the configuration behind an opinion `review`, or None."""
        task = self.board.get_task(review["task"]) if review["task"] else None
        actor = self.board.actor(review["author"])
        if task is None or actor is None or not task["model"]:
            return None
        return config_key(spec_of(self.config.roles, actor), task["model"])

    def review_of(self, post: int, opinion: bool) -> dict[str, Any] | None:
        """Return the latest review of `post`, of any state: the shadow role's opinion, or else the helper's."""
        for reply in self.board.latest_posts("review", limit=300):
            if reply["parent"] != post:
                continue
            task = self.board.get_task(reply["task"]) if reply["task"] else None
            if opinion and task is not None and task["kind"] == "opinion":
                return reply
            if not opinion and reply["author"] == "helper":
                return reply
        return None

    def compare(self, post: int) -> None:
        """Compare the shadow's and the helper's opinions on `post`, once both are in, and update the ladder."""
        compared = json.loads(self.board.get("compared") or "[]")
        shadow = self.review_of(post, opinion=True)
        helper = self.review_of(post, opinion=False)
        if post in compared or shadow is None or helper is None:
            return
        key = self.key(shadow)
        if key is None:
            return
        self.board.set("compared", json.dumps([*compared, post][-500:]))
        self.records.check(key, JOB, shadow["review"] == helper["review"])
        self.update(key)

    def update(self, key: str) -> None:
        """Move the job down to configuration `key` when it earned it, or back up when it no longer holds."""
        settings = self.settings
        agreed, checks = self.records.agreement(key, JOB)
        holder = self.records.holder(JOB)
        if (
            holder == HELPER
            and checks >= settings.move_down_after
            and wilson_lower(agreed, checks) >= settings.move_down_at
        ):
            self.records.hand(JOB, key)
            self.announce(
                f"The second opinions move down to {key}: it agreed with the helpers {agreed} of {checks} times."
            )
        elif holder == key and checks and agreed / checks < settings.move_up_below:
            self.records.hand(JOB, HELPER)
            self.announce(f"The second opinions move back up to the helpers: {key} agreed {agreed} of {checks} times.")

    def miss(self, post: int) -> None:
        """Move the job back up at once: the Admin rejected conclusion `post`, which the local holder endorsed."""
        opinion = self.review_of(post, opinion=True)
        if not self.local() or opinion is None or opinion["review"] != "endorse" or opinion["state"] != "visible":
            return
        key = self.key(opinion)
        if key is not None and key == self.records.holder(JOB):
            self.records.check(key, JOB, False)
            self.records.hand(JOB, HELPER)
            self.announce(
                f"The second opinions move back up to the helpers: {key} endorsed #{post}, which the Admin rejected."
            )

    def announce(self, text: str) -> None:
        """Log a move of the job, and tell the Admin."""
        self.board.log("ladder", "hub", "swarm", text)
        self.board.raise_item("admin", "ladder", text[:300], stakes=1)
