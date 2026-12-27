"""The subforum of a review whose agents talk: a freehand swarm, whose Admin is the lead of the review, one of them.

The daemon opens it as the agents of the review start, for the review's user, and closes it as the review ends. Each
agent writes there with the token it has as an agent of its user, which stands for its name on this board alone. What
the others write reaches it with the answers of its tools and, on a local or CERN model, between its turns.

Asked to work together, the agents all took the same part of the change, repeated each other's findings and answered
none. So F9 AI sees to it: each has a role, a finding that is there already is answered and not posted again, and an
agent checks some that nobody checked before it reports.
"""

import re
import threading
import time
from pathlib import Path
from typing import Any, Protocol

from f9_ai.agents.claude import ClaudeModel
from f9_ai.config import Config
from f9_ai.review.plan import AGENT, listed
from f9_ai.swarm.board import Board, BoardError, mentioned
from f9_ai.swarm.crew import clipped, message_line
from f9_ai.swarm.forums import SHARED_DIR
from f9_ai.swarm.hub import Hub
from f9_ai.swarm.lifecycle import time_left
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.specs import RESERVED
from f9_ai.swarm.subagents import Subagent, Subagents

WAITS = 15.0  # seconds after its last look that an agent in its tool wait still counts as waiting
EXCERPT = 300  # characters of a post in the news
LINE = 120  # characters of what an agent does now, for its lead
ROLE_SECONDS = 300.0  # that a lead has from its first turn to give the roles: then the agents claim parts themselves
ASKED = 3  # reminders of a message without an answer, after which no other tool of who owes it works
REPEATS = 3  # times that an agent is held up for the same: some models write their report again and again
OFFERS = 2  # times that an agent is offered the files that nobody has before it reports
# When a finding repeats another: this part of the words of the shorter one is in both, and at least so many, or a
# smaller part when they name the same line of a file. Set on the 95 findings of five reviews: of 24 repeats it held 22,
# and one other.
ALIKE, SHARED, SAME_LINE = 0.45, 5, 0.25
PLACE = re.compile(r"([\w-]+\.[A-Za-z]\w*):(\d+)")
WORD = re.compile(r"[a-z_]{4,}")
COMMON = frozenset(
    "after also base because before both code confirmed confirms does file files from general have head independently "
    "into lead line lines more only review same test tests than that their them then there they this verified what "
    "when where which with".split()
)
REMINDER = (
    "[forum] {turns} turns since the last reminder: the others know only what you post. Read what is new with "
    "board_read. Answer the posts you can say more about, for or against, with post and reply_to, and who asks you, with "
    "message. Post what you found since your last post, each thing as a finding, and in a line what you do now. Then go "
    "on."
)
SILENT = (
    "[forum] You have posted nothing for {turns} turns, and the others know only what you post. Your next call is post: "
    "what you have established since, as a finding, or else what you suspect and how you test it, as a question to the "
    "agent who may know, named with @. Post as you go: who checks it and who builds on it must still be here."
)
LEAD_REMINDER = (
    "[forum] {turns} turns since the last reminder: read what is new with board_read. Answer the findings and questions "
    "that have no answer yet, with post and reply_to. Ask those who posted nothing what they do and what they found, "
    "with message, and say in a post what is still to be looked at. Then go on."
)
CLAIM_ONE = " You have no role yet: claim a part of the change, with claim."
FREE = "Nobody has these files of the change: {files}. A folder stands for all its files."
RESTED = """[forum] {names} reported, and can go on, unless another agent has started in its place. At work now:
{work}
Before you wait on or write the review, give the free ones what is open, each with wake_agent: a part that one at work \
has not got to, and tell that one with message, a finding that two see differently, the fix of a serious finding tried \
out, or a path that nobody ran. When nothing is open, go on."""
OWED = "[forum] The others wait for this from you:\n{owed}\nDo it now, before you go on with anything else."
GATE = """Answer first: until you have, no tool of yours works but message.
{owed}
Say in a few lines what you know so far, also when that is little, and what you still look into. You can write again \
once you know more."""
NOT_YET = """[forum] Not yet. Do this first:
{owed}

Then give your report again, whole, with what came of it: the one you just wrote is not kept."""
CHECK = (
    "Read the code it names, run what settles it, and answer in its thread, with post and reply_to: does it hold, and "
    "what did you see? The title says the result, without a number of a post."
)
OVER = "[time] Your time is over: write now, from what you have."
GOAL = (
    "Review merge request !{iid} of {project}: {url}\n\nThe lead of this review is its Admin: it gives each agent its "
    "role, checks what they find, may stop them, and writes the review once each has left with a report. The agents "
    "check each other's findings, and may start others."
)


class Daemon(Protocol):
    """What the subforums of the reviews need of the daemon."""

    config: Config
    forums: Path
    hubs: dict[str, Hub]
    subagents: Subagents

    def join(self, user: str, data: dict[str, Any]) -> dict[str, Any]: ...


def names_of(found: dict[str, Any]) -> dict[int, str]:
    """Return the name of each agent of review `found` in its subforum, by its position, such as agent-1 or lead."""
    taken, names = {*RESERVED, "user", found["user"]}, {}
    for agent in found["agents"]:
        name, number = f"{AGENT}-1" if agent["role"] == AGENT else agent["role"], 2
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
    return f"- {agent.actor} ({agent.part or 'no role yet'}), on {agent.model}, {agent.used[4]} turns: {does}{asked}"


def shared(finding: dict[str, Any], other: dict[str, Any]) -> float:
    """Return how much of `finding` is in `other`, from 0 to 1: the part of the words of the shorter one that both have,
    and 1 more when that is SAME_LINE or more and both name the same line of a file.
    """
    texts = [f"{post.get('title') or ''} {post.get('body') or ''}" for post in (finding, other)]
    first, second = (set(WORD.findall(text.lower())) - COMMON for text in texts)
    both = len(first & second)
    part = both / min(len(first), len(second)) if both else 0.0
    if part >= SAME_LINE and set(PLACE.findall(texts[0])) & set(PLACE.findall(texts[1])):
        return 1.0 + part
    return part if both >= SHARED else 0.0


def last_words(agent: Subagent) -> str:
    """Return what `agent` hears, until its report is in, once its lead stopped it."""
    return f"[stop] {agent.ending} Finish the step you are on, and write it from what you have."


class Forums:
    """The subforums of the reviews that run on `daemon`."""

    def __init__(self, daemon: Daemon) -> None:
        self.daemon = daemon
        self._begun: set[tuple[str, float]] = set()  # the agents' starts that are on their boards, for the timelines
        self._handing = threading.Lock()  # one agent at a time gets findings to check, so that no two get the same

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
        board.set("checks", str(found["plan"]["checks"]))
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
        board = self.board(forum)
        board.post(author, "guidance", title[: board.title_chars], body)

    def leave(self, forum: str, name: str, title: str, report: str, why: str = "") -> None:
        """Post `report` of agent `name` on `forum`, if it gave one, else `why`, and have it gone: who waits for its
        answer hears so.
        """
        hub = self.daemon.hubs.get(forum)
        actor = hub.board.actor(name) if hub is not None else None
        if hub is None or actor is None:
            return
        if report:
            hub.board.post(name, "conclusion", title[: hub.board.title_chars], report, whole=True)  # with all its roles
        else:
            hub.board.post("hub", "guidance", f"{name} ended without a report", why[: hub.board.body_chars])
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

    # How the agents share the work.

    def role_comes(self, agent: Subagent) -> bool:
        """Return whether `agent`, which has no role, is about to get one from the lead of its review: it leaves the
        parts of the change alone so long.
        """
        if agent.part:
            return False
        for other in self.daemon.subagents.active():
            if other.leads and other.forum == agent.forum and other.status == "running":
                return not other.began or time.time() - other.began < ROLE_SECONDS
        return False

    def post(self, agent: Subagent, data: dict[str, Any], held: dict[str, list[str]]) -> dict[str, Any]:
        """Post `data` for `agent` on its forum, and return its `id`. A new finding needs a role, or a claimed part, and
        another agent gets it to check at once, who has the file it names when `held` tells of one. One that repeats
        another's is not posted, unless `data` names a post that it `differs_from`: the other is returned, as what it is
        `like`, for `agent` to answer.
        """
        board = self.board(agent.forum)
        new = data.get("type") == "finding" and data.get("reply_to") is None
        if new:
            if not agent.leads and not agent.part and not self.role_comes(agent):
                raise BoardError("You have no role yet: claim the part of the change that this is about first.")
            if data.get("differs_from") is None:
                like, most = None, ALIKE
                for post in board.latest_posts("finding", limit=1000):
                    much = shared(data, post)
                    if much >= most and post["parent"] is None and post["author"] != agent.actor:
                        like, most = post, much  # of several, the first there
                if like is not None:
                    return {"like": {key: like[key] for key in ("id", "author", "title", "body")}}
        number = self.daemon.hubs[agent.forum].post(Actor(agent.actor, "agent"), data)
        if new:
            text = f"{data.get('title') or ''} {data.get('body') or ''}"
            owners = set[str]()
            for file, names in held.items():
                if Path(file).name in text:
                    owners.update(names)
            self._hand(agent, number, owners)
        return {"id": number}

    def _hand(self, author: Subagent, number: int, owners: set[str]) -> None:
        """Give finding `number` of `author` to another agent to check: one of `owners` before the others, and of them
        who got the fewest, while it has fewer than its review asks for. Its author still works then, and can answer.
        """
        most = int(self.board(author.forum).get("checks") or 0)
        with self._handing:
            free = []
            for other in self.daemon.subagents.active():
                here = other.forum == author.forum and other is not author and other.status == "running"
                if here and not (other.leads or other.ending) and len(other.checks) < most:
                    free.append(other)
            if free:
                min(free, key=lambda other: (other.actor not in owners, len(other.checks))).checks.append(number)

    def _waiting(self, agent: Subagent) -> list[dict[str, Any]]:
        """Return the messages that wait for an answer of `agent`, the oldest first: not those of who is gone, whom no
        answer reaches.
        """
        board, found = self.board(agent.forum), []
        for message in board.waiting_messages(agent.actor):
            asks = board.actor(message["sender"])
            if asks is not None and asks["status"] != "retired":
                found.append(message)
        return found

    def gate(self, agent: Subagent) -> str:
        """Return what the tools of `agent`, all but message, say in place of their work: nothing, unless it was
        reminded ASKED times of a message and did not answer. Nothing holds it once it is to write its report.
        """
        if not agent.asked or agent.ending or self.closes(agent.forum):
            return ""
        owed = []
        for message in self._waiting(agent):
            if agent.asked.get(message["id"], 0) >= ASKED:
                by = message["sender"]
                owed.append(f"- {by}, with message to {by} and reply_to={message['id']}: {message['body']}")
        return GATE.format(owed="\n".join(owed)) if owed else ""

    def owed(self, agent: Subagent) -> list[str]:
        """Return what the others wait for from `agent`: its answers to messages and to questions that name it, its
        checks of the findings it was given, and what it settles with another; from the lead a role for each of them,
        and after that its verdict on each finding.
        """
        if agent.leads:
            bare = []
            for other in self.daemon.subagents.active():
                if other.forum == agent.forum and other is not agent and not other.part:
                    bare.append(other.actor)
            if bare:
                return [f"- Give each of these a role, with assign: {', '.join(bare)}"]
        board, owed, last = self.board(agent.forum), [], dict[int, int]()
        for message in self._waiting(agent):
            by, body = message["sender"], clipped(message["body"], EXCERPT)
            owed.append(f"- Answer {by}, with message to {by} and reply_to={message['id']}: {body}")
        posts = board.latest_posts(limit=1000)
        for post in posts:
            if post["author"] == agent.actor:
                last[post["thread"]] = max(post["id"], last.get(post["thread"], 0))
        for post in reversed(posts):
            if post["author"] == agent.actor or last.get(post["thread"], 0) > post["id"]:
                continue
            what = f"#{post['id']} by {post['author']}: {post['title']}"
            found = post["type"] == "finding" and post["parent"] is None
            if post["type"] == "question" and agent.actor in mentioned(f"{post['title']} {post['body']}"):
                body = clipped(post["body"], EXCERPT)
                owed.append(f"- Answer {what}: {body} It asks you: post, with reply_to={post['id']}.")
            elif found and agent.leads:
                owed.append(f"- Give your verdict on {what}")
            elif found and post["id"] in agent.checks:
                owed.append(f"- Check {what}: {clipped(post['body'], EXCERPT)} {CHECK}")
        name, question = agent.partner
        partner = board.actor(name) if name else None
        if partner is not None and partner["status"] != "retired":
            if not any(message["sender"] == agent.actor for message in board.messages(agent.actor, other=name)):
                owed.append(f"- Settle with {name}, with message: {question}")
        return owed

    @staticmethod
    def _holds(agent: Subagent, owed: list[str]) -> bool:
        """Return whether `agent` is held up for `owed`: not when that changed nothing REPEATS times in a row."""
        if owed != agent.owed:
            agent.owed, agent.held = owed, 0
        agent.held += 1
        return bool(owed) and agent.held <= REPEATS

    def first(self, agent: Subagent, free: list[str]) -> list[str]:
        """Return what `agent`, which is about to report, is to do first, nothing when it may go: what it owes the
        others, checks of findings that no other agent has until it has as many as its review asks for, and a look at
        `free`, the files that nobody has. Nothing holds it once the review runs out of time or its lead asked for its
        report.
        """
        board = self.board(agent.forum)
        if agent.leads or agent.ending or self.closes(agent.forum):
            return []
        if not agent.leaving:
            agent.leaving = True
            with self._handing:
                agent.checks += self._unchecked(agent, board.latest_posts(limit=1000), int(board.get("checks") or 0))
        owed = self.owed(agent)
        if self.role_comes(agent):
            owed.append("- The lead is about to give you a role: call wait, with seconds=300.")
        elif free and agent.offers < OFFERS:
            agent.offers += 1
            files = FREE.format(files=listed(free))
            owed.append(f"- {files} Claim those that belong together, with claim, and review them.")
        return [NOT_YET.format(owed="\n".join(owed))] if self._holds(agent, owed) else []

    def _unchecked(self, agent: Subagent, posts: list[dict[str, Any]], most: int) -> list[int]:
        """Return the findings among `posts` that `agent` is to check too, so that it has checked `most`: the oldest
        that no agent but its author wrote about or has to check, those last that the lead answered. The lead answers
        most of them, which would leave the agents nothing to say to each other.
        """
        mine = {post["thread"] for post in posts if post["author"] == agent.actor}
        others = [other for other in self.daemon.subagents.active() if other.forum == agent.forum]
        leads, authors = {other.actor for other in others if other.leads}, {}
        for post in posts:
            if post["type"] == "finding" and post["parent"] is None and post["author"] != agent.actor:
                authors[post["id"]] = post["author"]
        answered, taken = set[int](), set[int]()
        for post in posts:
            if post["author"] != authors.get(post["thread"]):
                (answered if post["author"] in leads else taken).add(post["thread"])
        for other in others:
            taken.update(other.checks)
        free = sorted(set(authors) - taken, key=lambda number: (number in answered, number))
        return free[: max(0, most - len(mine & set(authors) | set(agent.checks)))]

    # What an agent hears.

    def news(self, agent: Subagent) -> list[str]:
        """Return what `agent` has not heard yet: the messages to it, the posts of the others, whole for the lead, when
        they name it, such as with its role, and when it is to check them, and once that the time of the review runs out.
        """
        board = self.board(agent.forum)
        messages, posts = board.unseen(agent.actor)
        lines = [message_line(message) for message in messages]
        mine = {post["id"] for post in board.posts_by(agent.actor, limit=200)}
        for post in posts:
            if post["type"] == "goal":
                continue
            names = agent.actor in mentioned(f"{post['title']} {post['body']}")
            whole = agent.leads or names or post["id"] in agent.checks
            by, body = str(post["author"]), post["body"] if whole else clipped(post["body"], EXCERPT)
            if post["type"] == "conclusion":
                lines.append(f"[{by} reported in #{post['id']}, and is gone] {body}")
                continue
            how = f" to your #{post['parent']}" if post["parent"] in mine else ""
            if post["parent"] and not how:
                how = f" to #{post['parent']}"
            if names:
                how += ", which names you"
            if post["id"] in agent.checks:
                how += ", for you to check"
            if by == board.get("owner"):
                by += ", who asked for this review"
            lines.append(f"[#{post['id']} {post['type']} by {by}{how}] {post['title']}: {body}")
        if agent.leads and any(post["type"] == "finding" and post["parent"] is None for post in posts):
            lines.append(
                "Check each finding, and answer in its thread, with post and reply_to: does it hold, and does it go into "
                "the review?"
            )
        if any(post["id"] in agent.checks for post in posts):
            lines.append(f"Check what is for you to check now, while who found it is here. {CHECK}")
        clock = time_left(board)
        if clock["phase"] in ("wrap", "over") and not agent.warned:
            agent.warned = True
            rest = f"[time] {max(0, clock['left']):.0f} minutes are left of the whole review"
            if agent.leads:
                lines.append(f"{rest}. The others report soon: write it as soon as all of them have.")
            else:
                lines.append(f"{rest}, and its lead needs some of them. Settle what is open, and write your report.")
        return lines

    def look(self, agent: Subagent, waiting: bool, free: list[str]) -> dict[str, Any]:
        """Return the news of `agent`, which asks for them with a tool, `waiting` when it does nothing else until some
        come; why none will, when nobody else works; and how many do. The lead hears once of `free`, the files that
        nobody has.
        """
        if agent.leads:
            return {**self._look_of_lead(agent, waiting, free), "gate": self.gate(agent)}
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
        return {"messages": lines, "idle": idle, "working": working, "gate": self.gate(agent)}

    def _look_of_lead(self, agent: Subagent, waiting: bool, free: list[str]) -> dict[str, Any]:
        """Return what `look` does for the lead `agent`, who waits until no other agent works any more, also while all
        of them wait: they are told that nobody else works, and go on. It has what each of them does too. It does not
        wait while it owes the others something, such as a role or its verdict on what they found.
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
        others = [
            other for other in self.daemon.subagents.active() if other.forum == agent.forum and other is not agent
        ]
        if free and waiting and left and not agent.offers and all(other.part for other in others):
            agent.offers += 1
            lines.append(f"[forum] {FREE.format(files=listed(free))} Give them out now, with assign.")
        if waiting and left:
            owed = self.owed(agent)
            if self._holds(agent, owed):
                lines.append(OWED.format(owed="\n".join(owed)))
                agent.reminded = agent.used[4]
        rested, crew = [], [doing(other) for other in others]
        for other in list(self.daemon.subagents.agents.values()):
            if other.forum != agent.forum or other.status != "done" or not other.result.get("final"):
                continue
            gone = all(actor["name"] != other.actor for actor in left)  # its report is on the board
            # Each once: a lead that has every agent go on after every report would never end.
            if gone and other.actor not in agent.rested and self.daemon.subagents.lasts(other):
                rested.append(other.actor)
        if rested and waiting and not self.closes(agent.forum):
            agent.rested += rested
            lines.append(RESTED.format(names=", ".join(rested), work="\n".join(crew) or "nobody"))
        agent.waited = time.time() if waiting and not lines else 0.0
        return {"messages": lines, "idle": "", "working": len(left), "crew": crew}

    def progress(self, agent: Subagent, answer: dict[str, Any]) -> dict[str, Any]:
        """Return `answer`, to what `agent` used so far, with its news, a reminder when one is due, and a stop once its
        time to write is over; with what its tools say instead of their work while it owes an answer. A Claude session
        hears the news from its tools alone: one that waits there would miss what it is told here until its wait is over.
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
            owed, said = self.owed(agent), agent.tools.get("post", 0) + agent.tools.get("message", 0)
            for message in self._waiting(agent):
                if any(f"reply_to={message['id']}:" in line for line in owed):  # a lead hears of the roles first
                    agent.asked[message["id"]] = agent.asked.get(message["id"], 0) + 1
            if first := self.gate(agent):
                reminder = f"[forum] {first}"
            elif owed:
                reminder = OWED.format(owed="\n".join(owed))
            elif agent.leads:
                reminder = LEAD_REMINDER.format(turns=turns)
            else:
                reminder = (REMINDER if said > agent.said else SILENT).format(turns=turns)
            agent.said = said
            messages.append(reminder if agent.leads or agent.part or self.role_comes(agent) else reminder + CLAIM_ONE)
        return {**answer, "messages": messages, "gate": self.gate(agent)}
