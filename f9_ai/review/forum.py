"""The subforum of a review whose agents talk: a freehand swarm, whose Admin is the lead of the review, one of them.

The daemon opens it as the agents of the review start, for the review's user, and closes it as the review ends. Each
agent is there under the name of its role. It writes with the token it has as an agent of its user, which stands for
that name on this board alone. What the others write reaches it with the answers of its tools and, on a local or CERN
model, between its turns.
"""

import re
import time
from pathlib import Path
from typing import Any, Protocol

from f9_ai.agents.claude import ClaudeModel
from f9_ai.config import Config
from f9_ai.swarm.board import Board, BoardError, mentioned
from f9_ai.swarm.crew import clipped, message_line
from f9_ai.swarm.forums import SHARED_DIR
from f9_ai.swarm.hub import Hub
from f9_ai.swarm.lifecycle import time_left
from f9_ai.swarm.specs import RESERVED
from f9_ai.swarm.subagents import Subagent, Subagents

WAITS = 15.0  # seconds after its last look that an agent in its tool wait still counts as waiting
EXCERPT = 300  # characters of a post in the news
LINE = 120  # characters of what an agent does now, for its lead
REMINDER = (
    "[forum] {turns} turns since the last reminder: the others know only what you post. Read what is new with "
    "board_read. Answer the posts you can say more about, for or against, with post and reply_to, and who asks you, with "
    "message. Post what you found since your last post, each thing as a finding, and in a line what you do now. Then go "
    "on."
)
LEAD_REMINDER = (
    "[forum] {turns} turns since the last reminder: read what is new with board_read. Answer the findings and questions "
    "that have no answer yet, with post and reply_to. Ask those who posted nothing what they do and what they found, "
    "with message, and say in a post what is still to be looked at. Then go on."
)
OVER = "[time] Your time is over: write now, from what you have."
GOAL = (
    "Review merge request !{iid} of {project}: {url}\n\nThe agents of this review organize themselves, and may start "
    "others. Their lead is the Admin: it checks what they find, may give them tasks and stop them, and writes the "
    "review once each has left with a report."
)


class Daemon(Protocol):
    """What the subforums of the reviews need of the daemon."""

    config: Config
    forums: Path
    hubs: dict[str, Hub]
    subagents: Subagents

    def join(self, user: str, data: dict[str, Any]) -> dict[str, Any]: ...


def names_of(found: dict[str, Any]) -> dict[int, str]:
    """Return the name of each agent of review `found` in its subforum, by its position: its role, with a number from
    the second of a role on.
    """
    taken, names = {*RESERVED, "user", found["user"]}, {}
    for agent in found["agents"]:
        name, number = agent["role"], 2
        while name in taken:
            name, number = f"{agent['role']}-{number}", number + 1
        taken.add(name)
        names[agent["position"]] = name
    return names


def doing(agent: Subagent) -> str:
    """Return a line for the lead of a review on what its `agent` does now: a quiet one may work on a slow model."""
    now = time.time()
    if agent.status == "waiting":
        does = "waits for its turn on its model"
    elif now - agent.waited <= WAITS:
        does = "waits for news"
    elif agent.now.get("draft"):
        does = "its model writes"
    elif agent.now:
        line = clipped(agent.now["line"], LINE)
        does = f"its last step was {max(0.0, now - agent.now['since']):.0f} s ago{f': {line}' if line else ''}"
    else:
        does = "starts"
    asked = ", and was asked for its report" if agent.ending else ""
    return f"- {agent.actor}, on {agent.model}, {agent.used[4]} turns: {does}{asked}"


def last_words(agent: Subagent) -> str:
    """Return what `agent` hears, until its report is in, once its lead stopped it."""
    return f"[stop] {agent.ending} Finish the step you are on, and write it from what you have."


class Forums:
    """The subforums of the reviews that run on `daemon`."""

    def __init__(self, daemon: Daemon) -> None:
        self.daemon = daemon
        self._begun: set[tuple[str, float]] = set()  # the agents' starts that are on their boards, for the timelines

    def open(self, found: dict[str, Any]) -> str:
        """Open the subforum of review `found`, which ends when the review does, and return its name."""
        project = re.sub(r"[^a-z0-9]+", "-", found["project"].rpartition("/")[2].lower()).strip("-")[:30]
        name = f"review-{project}-{found['iid']}-{found['id'][:6]}"
        directory = self.daemon.forums / name
        directory.mkdir()
        directory.chmod(SHARED_DIR)
        title = f"Review of !{found['iid']}: {found['title']}"[: self.daemon.config.swarm.title_chars]
        self.daemon.join(found["user"], {"forum": name, "title": title, "goal": GOAL.format(**found)})
        minutes = found["plan"]["time_minutes"]
        left = max(1.0, minutes - (time.time() - found["started"]) / 60) if minutes else 0.0
        board = self.board(name)
        board.set("time_limit_minutes", str(left))
        board.set("remind_every", str(found["plan"]["remind_every"]))
        board.set("review", found["id"])
        return name

    def is_open(self, forum: str) -> bool:
        """Return whether subforum `forum` is open: its owner may delete it, and a master stop it."""
        hub = self.daemon.hubs.get(forum)
        return hub is not None and not hub.stopping

    def board(self, forum: str) -> Board:
        """Return the board of the open subforum `forum`."""
        hub = self.daemon.hubs.get(forum)
        if hub is None:
            raise BoardError(f"The subforum {forum} of the review is closed.")
        return hub.board

    def enter(self, forum: str, name: str, agent: dict[str, Any]) -> None:
        """Have `agent`, of a review, on `forum` as `name`: again, when a restart of the daemon cut it, or its lead has
        it go on.
        """
        board = self.board(forum)
        if board.actor(name) is None:
            board.add_actor(name, "agent", model=agent["model"], effort=agent["effort"])
        board.set_status(name, "active")

    def begin(self, forum: str, name: str, agent: Subagent) -> None:
        """Mark on `forum`, once for each start, that `agent`, there as `name`, had its turn on its model and runs."""
        hub, start = self.daemon.hubs.get(forum), (agent.id, agent.started)
        if hub is not None and agent.started and start not in self._begun:
            self._begun.add(start)
            hub.board.log("run", "hub", name, f"{name} runs on {agent.model}.")

    def compacted(self, forum: str, name: str) -> None:
        """Mark on `forum`, if the review has one, that the context of its agent `name` was full and it went on from its
        notes.
        """
        hub = self.daemon.hubs.get(forum)
        if hub is not None:
            hub.board.log("compact", "hub", name, f"{name}'s context was full: it went on from its notes.")

    def tell(self, forum: str, author: str, title: str, body: str) -> None:
        """Post on `forum`, for all its agents, what `author` decided."""
        self.board(forum).post(author, "guidance", title, body)

    def leave(self, forum: str, name: str, title: str, report: str, why: str = "") -> None:
        """Post `report` of agent `name` on `forum`, if it gave one, else `why`, and have it gone: who waits for its
        answer hears so.
        """
        hub = self.daemon.hubs.get(forum)
        actor = hub.board.actor(name) if hub is not None else None
        if hub is None or actor is None:
            return
        if report:
            hub.board.post(name, "conclusion", title, report, whole=True)
        else:
            hub.board.post("hub", "guidance", f"{name} ended without a report", why)
        if actor["status"] != "retired":
            hub.retire("hub", name, "Its report is in." if report else "It ended without a report.")

    def close(self, forum: str) -> None:
        """Close `forum`, whose review is over."""
        hub = self.daemon.hubs.get(forum)
        if hub is not None:
            hub.stop()

    def sweep(self, reviews: list[str]) -> None:
        """Close the subforums of reviews that are not among `reviews`, those that run: such as one whose review ended
        as the daemon stopped.
        """
        for hub in list(self.daemon.hubs.values()):
            review = hub.board.get("review")
            if review and review not in reviews and not hub.stopping:
                hub.stop()

    def said(self, forum: str) -> list[str]:
        """Return what was said on `forum`, the oldest first, without the goal and the reports."""
        found = []
        for post in reversed(self.board(forum).latest_posts(limit=1000)):
            if post["type"] not in ("goal", "conclusion"):
                answers = f", to #{post['parent']}" if post["parent"] else ""
                found.append(
                    f"#{post['id']} {post['type']} by {post['author']}{answers}: {post['title']}\n{post['body']}"
                )
        return found

    def closes(self, forum: str) -> bool:
        """Return whether the time of the review of `forum` runs out: no agent starts any more."""
        return time_left(self.board(forum))["phase"] in ("wrap", "over")

    def due(self, forum: str, leads: bool) -> float:
        """Return when an agent on `forum` is to have written: halfway from the wrap-up to the end of the review, and
        the one that `leads` halfway from there; 0 without an end.
        """
        clock = time_left(self.board(forum))
        percent = (100 + clock["wrap_percent"]) / 2
        if leads:
            percent = (100 + percent) / 2
        minutes = clock["limit"] * percent / 100
        return time.time() + 60 * (minutes - clock["used"]) if minutes else 0.0

    def is_over(self, agent: Subagent) -> bool:
        """Return whether the time of `agent` to write is over."""
        due = self.due(agent.forum, agent.leads)
        return due > 0 and time.time() >= due

    # What an agent hears.

    def news(self, agent: Subagent) -> list[str]:
        """Return what `agent` has not heard yet: the messages to it, the posts of the others, which the lead has whole,
        and once that the time of the review runs out.
        """
        board = self.board(agent.forum)
        messages, posts = board.unseen(agent.actor)
        lines = [message_line(message) for message in messages]
        mine = {post["id"] for post in board.posts_by(agent.actor, limit=200)}
        for post in posts:
            if post["type"] == "goal":
                continue
            by, body = str(post["author"]), post["body"] if agent.leads else clipped(post["body"], EXCERPT)
            if post["type"] == "conclusion":
                lines.append(f"[{by} reported in #{post['id']}, and is gone] {body}")
                continue
            how = f" to your #{post['parent']}" if post["parent"] in mine else ""
            if post["parent"] and not how:
                how = f" to #{post['parent']}"
            if agent.actor in mentioned(f"{post['title']} {post['body']}"):
                how += ", which names you"
            if by == board.get("owner"):
                by += ", who asked for this review"
            lines.append(f"[#{post['id']} {post['type']} by {by}{how}] {post['title']}: {body}")
        if agent.leads and any(post["type"] == "finding" for post in posts):
            lines.append("Check each finding, and answer in its thread, with post and reply_to: does it hold?")
        clock = time_left(board)
        if clock["phase"] in ("wrap", "over") and not agent.warned:
            agent.warned = True
            rest = f"[time] {max(0, clock['left']):.0f} minutes are left of the whole review"
            if agent.leads:
                lines.append(f"{rest}. The others report soon: write it as soon as all of them have.")
            else:
                lines.append(f"{rest}, and its lead needs some of them. Settle what is open, and write your report.")
        return lines

    def look(self, agent: Subagent, waiting: bool) -> dict[str, Any]:
        """Return the news of `agent`, which asks for them with a tool, `waiting` when it does nothing else until some
        come; why none will, when nobody else works; and how many do.
        """
        if agent.leads:
            return self._look_of_lead(agent, waiting)
        lines, now = self.news(agent), time.time()
        if agent.ending:  # no wait goes on past either
            lines.append(last_words(agent))
        elif self.is_over(agent):
            lines.append(OVER)
        working, resting = 0, []
        for other in self.daemon.subagents.active():
            if other.forum != agent.forum or other is agent:
                continue
            if other.status == "waiting":  # for its turn on its model
                resting.append(f"{other.actor} has not started")
            elif now - other.waited <= WAITS:
                resting.append(f"{other.actor} waits too")
            else:
                working += 1
        idle = ""
        if not working and resting:
            idle = f"Nobody else works now: {', '.join(resting)}. Nothing comes until you go on: take up what is open, or report."
        elif not working:
            idle = (
                "Every other agent has reported: nobody answers any more, unless you have one go on with wake_agent. "
                "Finish your part, and report."
            )
        agent.waited = now if waiting and not lines and not idle else 0.0
        return {"messages": lines, "idle": idle, "working": working}

    def _look_of_lead(self, agent: Subagent, waiting: bool) -> dict[str, Any]:
        """Return what `look` does for the lead `agent`, who waits until no other agent works any more, also while all
        of them wait: they are told that nobody else works, and go on. It has what each of them does too.
        """
        # Before the news: a report is on the board before its agent is gone, so with none left the news have them all.
        left = [
            actor for actor in self.board(agent.forum).actors()
            if actor["rank"] == "agent" and actor["status"] == "active" and actor["name"] != agent.actor
        ]  # fmt: skip
        lines = self.news(agent)
        if not left:
            lines.append(
                "No other agent works any more. Settle what is open, with wake_agent where one of them knows it best, "
                "and write the review."
            )
        elif self.is_over(agent):
            lines.append(OVER)
        agent.waited = time.time() if waiting and not lines else 0.0
        others = [
            other for other in self.daemon.subagents.active() if other.forum == agent.forum and other is not agent
        ]
        return {"messages": lines, "idle": "", "working": len(left), "crew": [doing(other) for other in others]}

    def progress(self, agent: Subagent, answer: dict[str, Any]) -> dict[str, Any]:
        """Return `answer`, to what `agent` used so far, with its news, a reminder when one is due, and a stop once its
        time to write is over. A Claude session hears the news from its tools alone: one that waits there would miss
        what it is told here until its wait is over.
        """
        if self.is_over(agent) and not answer["stop"]:
            answer = {**answer, "stop": "The time to write in this review is over."}
        claude = isinstance(self.daemon.config.models[agent.model], ClaudeModel)
        messages = [] if claude else self.news(agent)
        every = int(self.board(agent.forum).get("remind_every") or 0)
        turns = agent.used[4] - agent.reminded
        if agent.ending:
            messages.append(last_words(agent))
        elif every and turns >= every:
            agent.reminded = agent.used[4]
            messages.append((LEAD_REMINDER if agent.leads else REMINDER).format(turns=turns))
        return {**answer, "messages": messages}
