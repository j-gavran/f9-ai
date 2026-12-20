"""The Admin of a subforum: one Claude Code session for the whole run, told only that it is the Admin and guides the
agents to the common goal. It starts agents of the pool on the tasks it writes, each agent for one task that ends with
its report on the board, and waits for what comes in, within the caps of time, GPU-hours and dollars. The hub meters,
keeps the caps and runs the agents it starts.

The hub starts the session as the Admin's wake (`wake.py`), on the runner of the swarm's owner; and again when one
ended while something new waits, or failed, or a restart of the daemon ended it. Its tools are served by MCP
(`mcp.py`); the answers of wait and agents end with the meter.
"""

import json
import os
import time
from pathlib import Path
from typing import Any

from f9_ai.agents.claude import ClaudeModel
from f9_ai.agents.tools import ToolError, ToolsConfig, truncate
from f9_ai.config import Config, Model, can_be_admin
from f9_ai.log import logger
from f9_ai.swarm.board import Board, BoardError, task_number, task_ref, tool_counts
from f9_ai.swarm.branches import integration_tree
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.crew import Crew, efforts_of
from f9_ai.swarm.lifecycle import time_left
from f9_ai.swarm.timeline import tier
from f9_ai.swarm.tools import SPECS as AGENT_SPECS
from f9_ai.swarm.tools import SourceTools

PROMPT = "You are the Admin of a swarm of AI agents that share a board. Guide the agents to the common goal."
WAKE = "wake"  # the key of the Admin's session among the processes of the executor
WAKE_RETRY = 60.0  # seconds after a session that failed, or could not start, before the next: twice as long after
WAKE_RETRY_MAX = 900.0  # each failure in a row, up to a quarter of an hour
SHARED = 0o640  # the files of a session: the daemon writes its order, the runner of the swarm's owner its result
USAGE_NONE = (0, 0, 0, 0.0, 0, 0.0)  # a session's tokens in, cached and out, its dollars, requests and extra dollars
OUTPUT_CHARS = ToolsConfig.max_output_chars  # of a tool's answer, as the agents': Claude Code refuses much longer
WAIT_MOST = 600.0  # seconds that wait waits at most
WAIT_POLL = 5.0  # seconds between its looks at what came in
GATHER = 60.0  # seconds wait goes on after the first thing came in, so that one answer takes in what comes close by
LOOK = "look"  # the kind of the item by which its owner has a session that runs look now: its wait ends at once
REPORT_CHARS = 1500  # of a report in what came in: read_post gives the rest, the session need not keep it all
METERED = ("wait", "agents")  # the tools whose answers end with the meter
REPORTS = 5  # the latest reports that the briefing of a session that starts again names
AT_WORK = ("assigned", "working")  # a task an agent works on, or is about to
# Where a model of the pool runs, in the order the Admin gives the pool its work.
TIERS = {"local": "local", "cern": "CERN", "claude": "Claude"}

TOOLS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "start": (
        "Start an agent of the pool on a task you write, under a name you give it. It works on it alone, with its "
        "own tools: files, a shell, the web, the knowledge base, and the board, where it reads what the "
        "others post, posts what they should know and messages them. It ends with a report on the board, which comes "
        "to you. name: a word or two for what it does, such as nan-hunter, by which the others message it; model: "
        "one of the pool, as the meter shows its free agents; effort: one of the model's, empty for its own; turns, "
        "tokens and minutes: how far its task may go, more for a long one, fewer for a short one, each empty for the "
        "crew's own, as your briefing gives them; skills: skills of the library, whose know-how goes into its "
        "instructions, none if you give none. To start several agents, call start for each in the same turn.",
        {
            "name": {
                "type": "string",
                "description": "Up to 32 letters, digits, - and _: a name no agent of the swarm had",
            },
            "title": {"type": "string", "description": "The task in a line"},
            "task": {"type": "string", "description": "What to do and what to report: the agent sees nothing else"},
            "model": {"type": "string"},
            "effort": {"type": "string"},
            "turns": {"type": "integer", "description": "The most model turns it takes"},
            "tokens": {"type": "integer", "description": "The most tokens it uses, cache hits not counted"},
            "minutes": {"type": "integer", "description": "The most minutes it works"},
            "skills": {"type": "array", "items": {"type": "string"}, "description": "Names of skills of the library"},
        },
        ["name", "title", "task", "model"],
    ),
    "skill": (
        "Write a skill into the library: know-how that you give the agents you start with start's skills. name: up to "
        "32 letters, digits, - and _; description: what it is for, in a line; instructions: the know-how itself. A "
        "skill you wrote, you change by writing it again under its name. Every user of F9 AI sees the library.",
        {"name": {"type": "string"}, "description": {"type": "string"}, "instructions": {"type": "string"}},
        ["name", "description", "instructions"],
    ),
    "wait": (
        f"Wait up to seconds, {WAIT_MOST:.0f} at most, for what comes in for you: the agents' reports, their posts and "
        f"messages to you, and the hub's notices. Once something comes, it goes on for {GATHER:.0f} seconds more and "
        "gives all that came; it returns at once when no agent works, or when the swarm's owner asks you to look now. "
        "A long report comes cut short, which read_post gives whole. It ends with the meter.",
        {"seconds": {"type": "number"}},
        ["seconds"],
    ),
    "agents": ("The agents' tasks: who works on what, and those that ended. It ends with the meter.", {}, []),
    "stop_agent": (
        "Stop the task of an agent, such as t12: it ends before its next turn, without a report.",
        {"task": {"type": "string"}, "reason": {"type": "string"}},
        ["task", "reason"],
    ),
    "read_post": ("Read a post with its whole thread.", {"post": {"type": "integer"}}, ["post"]),
    "search": ("Search the board for posts by their words.", {"query": {"type": "string"}}, ["query"]),
    "post": (
        "Post guidance on the board: every agent hears of it, and the latest is in the digest each agent starts from.",
        {"title": {"type": "string"}, "body": {"type": "string"}},
        ["title"],
    ),
    "message": (
        "Send a direct message to an agent, to all, or to a task by its number, such as t12, which reaches its agent. "
        "An agent answers yours before it reports its task; to answer one of an agent's, give its id as reply_to.",
        {
            "to": {"type": "string"},
            "text": {"type": "string"},
            "reply_to": {"type": "integer", "description": "The id of the message you answer"},
        },
        ["to", "text"],
    ),
    "knowledge_search": AGENT_SPECS["knowledge_search"],
    "knowledge_read": AGENT_SPECS["knowledge_read"],
    "accept": (
        "Accept results of agents, by their posts: the changes their work made merge into the subforum's branch, "
        "which its owner gets. Give all the posts you accept in one call.",
        {"posts": {"type": "array", "items": {"type": "integer"}}, "reason": {"type": "string"}},
        ["posts", "reason"],
    ),
    "reject": (
        "Reject results of agents, by their posts: their changes stay out.",
        {"posts": {"type": "array", "items": {"type": "integer"}}, "reason": {"type": "string"}},
        ["posts", "reason"],
    ),
    "notes": (
        "Keep notes for yourself: a session of yours that starts again begins with them. Saving replaces them.",
        {"text": {"type": "string"}},
        ["text"],
    ),
    "write_report": (
        "Write the final report, in Markdown, for the people the goal is for: it goes to them when the swarm stops.",
        {"title": {"type": "string"}, "text": {"type": "string"}},
        ["title", "text"],
    ),
    "stop_swarm": ("Stop the swarm: the agents stop and the run ends.", {"reason": {"type": "string"}}, ["reason"]),
}


def order_file(directory: Path, stamp: str) -> Path:
    """Return the file of what session `stamp` of the swarm in `directory` does, which the hub writes."""
    return directory / "logs" / f"wake-{stamp}.json"


def result_file(directory: Path, stamp: str) -> Path:
    """Return the file of how session `stamp` went, which its process writes."""
    return directory / "logs" / f"wake-{stamp}-result.json"


def usage_of(found: dict[str, Any]) -> tuple[int, int, int, float, int, float]:
    """Return what a session used, as its result or a report of it as it goes gives it, in the order of USAGE_NONE."""
    return (
        int(found.get("input_tokens") or 0), int(found.get("cached_tokens") or 0),
        int(found.get("output_tokens") or 0), float(found.get("usd") or 0.0), int(found.get("turns") or 0),
        float(found.get("extra_usd") or 0.0),
    )  # fmt: skip


def write_private(path: Path, text: str, mode: int = 0o600) -> None:
    """Write `text` to `path` with `mode`: readable by its owner alone, for the Admin's token; or by the group too,
    for what the daemon and the runner of the swarm's owner hand each other in the subforum's folder.
    """
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(descriptor, "w") as file:
        file.write(text)
    path.chmod(mode)


def task_line(task: dict[str, Any]) -> str:
    """Return the line of `task` in the Admin's agents tool: its number, state, agent, model and title."""
    model = f" on {task['model']}" if task["model"] else ""
    return f"task {task_ref(task['id'])} {task['status']} {task['assignee']}{model}: {task['title']}"


def meter_text(found: dict[str, Any]) -> str:
    """Return a meter, as `Desk.meter` gives it, in a line: what is spent of the caps, the time, the agents at work,
    and the free agents of the pool.
    """
    parts = [
        f"${found['usd']:.2f}"
        + (f" of ${found['usd_cap']:g}" if found["usd_cap"] else "")
        + f" (you ${found['admin_usd']:.2f})",
        f"{found['gpu_hours']:.2f}" + (f" of {found['gpu_cap']:g}" if found["gpu_cap"] else "") + " GPU-hours",
        f"{found['minutes']:.0f}" + (f" of {found['limit']:g}" if found["limit"] else "") + " minutes",
    ]
    working = found["working"]
    at = ", ".join(f"{model} {count}" for model, count in sorted(working.items()))
    parts.append(f"{sum(working.values())} agent(s) at work" + (f" ({at})" if at else ""))
    if found["free"] is None:
        parts.append("free now: every model of the pool")
    else:
        free = [f"{model} {count}" for model, count in sorted(found["free"].items()) if count > 0]
        parts.append("free now: " + (", ".join(free) if free else "none, a new agent waits for room"))
    paused = " The swarm is paused at a cap." if found["status"] == "paused" else ""
    return "[meter] " + " | ".join(parts) + "." + paused


def news_text(items: list[dict[str, Any]]) -> str:
    """Return what came in for the Admin, `items` as `Desk.told` gives them, each with its text: that of a post cut at
    REPORT_CHARS, as read_post gives it whole.
    """
    lines = []
    for item in items:
        lines.append(f"[{item['kind']}] {item['subject']}" + (f" (#{item['post']})" if item["post"] else ""))
        text = item["text"]
        if item["post"] and len(text) > REPORT_CHARS:
            text = f"{text[:REPORT_CHARS].rstrip()} ... [cut: read_post {item['post']} gives all of it]"
        if text:
            lines.append(f"{text}\n")
    return "\n".join(lines).rstrip()


def briefing(crew: Crew, meter: dict[str, Any], again: bool, waiting: list[dict[str, Any]]) -> str:
    """Return the first message of the Admin's session: the goal, the pool and the caps, as `meter` gives them; of a
    session that starts `again`, its notes, the tasks at work and the latest reports; and what came in for it and
    waits, `waiting` as `Desk.told` gives them.
    """
    board = crew.board
    pool = []
    order = list(TIERS)  # each tier as its owner picked its models: at most so many at once, at an effort of the model
    for offer in sorted(crew.offers(), key=lambda offer: order.index(tier(crew.config, offer.model))):
        line = f"- {offer.model}, {TIERS[tier(crew.config, offer.model)]}"
        line += f", at most {offer.agents} at once" if offer.agents is not None else ""
        efforts = [offer.effort] if offer.effort else efforts_of(crew.config.models[offer.model])
        if efforts:
            line += f", effort {efforts[0]}" if offer.effort else f", efforts {', '.join(efforts)}"
        pool.append(line)
    settings = crew.settings
    atlas = (
        "\nYour agents read ATLAS Search, as the swarm's owner does: ATLAS's internal notes, meetings, papers, code "
        "and tickets, with the aos_ tools."
        if crew.owner_atlas()
        else ""
    )
    parts = [
        f"# Goal\n{board.get('goal')}",
        "# The pool\nThe models you may start agents on:\n"
        + "\n".join(pool)
        + "\nUse the whole pool, and keep each of its free agents at work. Start agents on the local models first, "
        "then on the CERN ones, then on Claude, so that most of the work goes in that order. This is an order of "
        "preference, not a limit: Claude agents take part too.\n"
        f"An agent takes at most {settings.agent_turns} turns, {settings.agent_tokens} tokens and "
        f"{settings.agent_minutes:g} minutes for its task, unless you give it others as you start it.{atlas}",
        f"# Caps\n{meter_text(meter)} The run ends when you stop the swarm, or when its time is up.",
    ]
    library = [f"- {skill['name']}: {skill['description']}" for skill in board.skills()]
    parts.append(
        "# Skills\nThe skills of the library, which you give an agent with start's skills, and to which the skill "
        "tool adds:\n" + "\n".join(library)
        if library
        else "# Skills\nThe library has no skill yet: the skill tool writes one, which you give an agent with start's "
        "skills."
    )
    workdir = board.get("workdir")
    if workdir:
        source = board.get("source")
        copy = f", a copy of {source}" if source and source != workdir else ""  # the owner's, which gets the work
        work = f"# The work\nThe swarm works on {workdir}{copy}."
        if board.get("integration"):
            work += (
                f" The accepted work is on its integration branch {board.get('integration')}, checked out in "
                f"{integration_tree(crew.directory)}: accepting a result merges the work of its task there."
            )
        parts.append(work)
    if again:
        lines = ["Your session starts again: the board kept what happened."]
        if board.get("admin_notes"):
            lines.append(f"Your notes:\n{board.get('admin_notes')}")
        working = [task_line(task) for task in board.tasks() if task["status"] in AT_WORK]
        if working:
            lines.append("At work:\n" + "\n".join(working))
        reports: list[str] = []
        for post in board.latest_posts(None, REPORTS * 4):
            if post["task"] is not None and post["type"] in ("conclusion", "finding") and len(reports) < REPORTS:
                reports.append(f"#{post['id']} {post['title']} ({post['author']})")
        if reports:
            lines.append("The latest reports, which read_post shows:\n" + "\n".join(reports))
        parts.append("# Where it stands\n" + "\n\n".join(lines))
    if waiting:
        parts.append(f"# What came in for you\n{news_text(waiting)}")
    return "\n\n".join(parts)


class Desk:
    """Start the Admin's session, as a Claude Code session, and take it in when it ends: the first at once; again when
    one ended while something new waits, after one that failed, or after a restart of the daemon ended it.
    """

    def __init__(self, config: Config, board: Board, directory: Path, crew: Crew) -> None:
        self.config = config
        self.settings = config.swarm
        self.board = board
        self.directory = directory
        self.crew = crew
        self.executor = crew.executor  # a session is a process of its own, on the machine of the swarm's owner
        # The stamp of the session that runs, when it started, and whether on its owner's own account, else a pledge's.
        self._wake: tuple[str, float, bool] | None = None
        self._metered = USAGE_NONE  # what the board has of the session that runs, from its reports as it goes
        self._briefed = 0.0  # when the briefing of the latest session was made, with what came in until then
        self._polled = 0.0  # when the session's wait last asked what came in

    @property
    def awake(self) -> bool:
        """Return whether a session runs now."""
        return self.executor.running(WAKE)

    @property
    def waits(self) -> bool:
        """Return whether the session waits now for what comes in: its wait asks every WAIT_POLL seconds."""
        return self.awake and time.time() - self._polled < 3 * WAIT_POLL

    def waiting(self) -> list[dict[str, Any]]:
        """Return the inbox items that came in since the last session that ended well, or since its wait gave them."""
        handled = float(self.board.get("admin_handled", "0"))
        return [item for item in self.board.inbox() if item["created"] > handled]

    def due(self, waiting: list[dict[str, Any]]) -> bool:
        """Return whether to start a session now: the first; after one that ended well, as soon as something new
        waits; after any other, once its retry is due; never past the cap of dollars.
        """
        if self.board.get("status") not in ("running", "paused"):
            return False
        last = json.loads(self.board.get("last_wake") or "null")
        if last is not None and last.get("status") == "done" and not waiting:
            return False
        if time.time() < float(self.board.get("wake_retry") or 0):
            return False
        cap = float(self.board.get("budget_usd", "0"))
        return cap <= 0 or self.board.spend()["usd"] < cap

    def model(self) -> Model:
        """Return the Admin's model, as the crew names it: Claude, local or CERN, see `can_be_admin`."""
        admin = self.config.crew.admin
        if admin is None:
            raise RuntimeError("The crew names no model for the Admin.")
        model = self.config.models.get(admin.model)
        if model is None or not can_be_admin(model):
            raise RuntimeError(f"The Admin runs on a Claude, local chat or CERN model, not {admin.model}.")
        return model

    def tick(self) -> None:
        """Take in the session that ended, and start one when it is due, or when its owner or a master asked."""
        self.collect()
        if self.config.crew.admin is None or self.awake or not self.executor.can_run():
            return  # a session runs on the machine of the swarm's owner, with their Claude: it waits for it
        waiting = self.waiting()
        asked = self.board.get("wake_asked")
        if asked:  # its owner or a master asked: now, whatever waits
            self.board.set("wake_asked", "")
            self.wake(waiting, asked)
        elif self.due(waiting):
            self.wake(waiting)

    def ask_wake(self, by: str) -> None:
        """Have the Admin look now, for `by`, its owner or a master: a session that runs ends the wait it is in at once,
        or else its next wait, with what came in; without one, one starts at the next round, never past the cap of
        dollars, which a session would spend past.
        """
        if self.config.crew.admin is None:
            raise BoardError("This subforum has no Admin of its own to wake.")
        if self.awake:
            self.board.raise_item(LOOK, f"{by} asks you to look now.")
            return
        cap = float(self.board.get("budget_usd", "0"))
        if cap > 0 and self.board.spend()["usd"] >= cap:
            raise BoardError("The subforum is at its cap of dollars, which a session would spend past: raise it first.")
        self.board.set("wake_asked", by)

    def wake(self, waiting: list[dict[str, Any]], asked: str = "") -> None:
        """Start a session for `waiting` in the background, with what is left of the budget as its cap; as `asked`
        asked, if one did.
        """
        try:
            model = self.model()
        except RuntimeError as e:
            self.blocked(str(e))
            return
        order = self.order(model)
        started = time.time()
        stamp = f"{started:.6f}"
        write_private(order_file(self.directory, stamp), json.dumps(order), SHARED)
        token = self.board.token("admin")
        args, env, log = [str(self.directory), stamp], {"F9_AI_TOKEN": token}, self.directory / "logs" / "wake.log"
        own = True  # on the owner's runner and account, as the owner's Admin
        try:
            try:
                self.executor.start(WAKE, "f9_ai.swarm.wake", args, env, log, model=model.name, owner=True)
            except RuntimeError as mine:  # such as no Claude Code on the owner's runner: on a pledge of the model
                if not isinstance(model, ClaudeModel):  # through the owner's endpoint, which serves the owner alone
                    raise
                own = False
                try:
                    self.executor.start(WAKE, "f9_ai.swarm.wake", args, env, log, model=model.name)
                except RuntimeError as e:
                    raise RuntimeError(f"{mine} Nor on a pledge: {e}") from e
        except RuntimeError as e:  # a later round tries again
            self.blocked(f"The Admin cannot start on {model.name} now: {e}")
            return
        self.board.set("wake_blocked", "")
        self._wake = (stamp, started, own)
        why = f", as {asked} asked" if asked else ""
        self.board.log("wake", "hub", "swarm", f"The Admin's session starts on {model.name}{why}.")

    def order(self, model: Model) -> dict[str, Any]:
        """Return what the session does: its first message, its model and effort, at most what is left of the cap of
        dollars, none without a cap or on a model that costs none, and how full its context gets before Claude Code
        compacts it.
        """
        self._briefed = time.time()  # what came in until now is in the briefing; wait gives what comes after
        admin = self.config.crew.admin
        effort = (admin.effort if admin is not None else None) or model.effort
        cap = float(self.board.get("budget_usd", "0"))
        budget = max(cap - self.board.spend()["usd"], 0.01) if cap > 0 and isinstance(model, ClaudeModel) else 0.0
        return {
            "briefing": self.briefing_now(), "model": model.name, "effort": effort, "budget": budget,
            "config": str(self.crew.config_file),
            "compact_tokens": int(self.board.get("compact_tokens") or self.settings.compact_tokens),
        }  # fmt: skip

    def briefing_now(self) -> str:
        """Return the first message of a session that starts now: the goal, the pool and the caps; after an earlier
        session, where the run stands; and what came in for it and waits. It marks nothing read.
        """
        waiting = [self.told(item) for item in sorted(self.waiting(), key=lambda item: item["id"])]
        again = self.board.event_time("wake") > 0  # an earlier session of the run started
        return briefing(self.crew, self.meter(), again, waiting)

    def blocked(self, why: str) -> None:
        """Say once why the Admin cannot start now, and try again later."""
        if self.board.get("wake_blocked") != why:
            self.board.set("wake_blocked", why)
            self.board.log("wake-failed", "hub", "swarm", why)
        self.put_off()

    def handled(self) -> None:
        """Close what came in before the briefing of the session that ended well, which showed it; what came after
        and wait did not give it starts the next session.
        """
        for item in self.waiting():
            if item["created"] <= self._briefed:
                self.board.resolve(item["id"], "read by the Admin")
        self.board.set("admin_handled", str(max(self._briefed, float(self.board.get("admin_handled") or 0))))

    def take_usage(self, stamp: str, data: dict[str, Any]) -> None:
        """Record what the session of `stamp` used since its last report, from its counts so far in `data`: a long
        session reports as it goes, so that the caps hold while it runs. A report of a session that is over is too
        late.
        """
        if self._wake is None or self._wake[0] != stamp:
            raise BoardError("That session is over: its usage comes with its result.")
        counts = usage_of(data)
        last = self._metered
        if counts == last:
            return
        model = str(data.get("model") or "")
        self.board.record_usage(
            "admin", model, "admin", input_tokens=counts[0] - last[0], cached_tokens=counts[1] - last[1],
            output_tokens=counts[2] - last[2], usd=counts[3] - last[3], role="admin", runner=self.executor.where(WAKE),
            requests=max(counts[4] - last[4], 0), extra_usd=max(counts[5] - last[5], 0.0),
        )  # fmt: skip
        self._metered = counts

    def collect(self) -> None:
        """Take in the session that ended: what it used and how it went, and, when it went well, that the items its
        briefing showed are handled; and mark its end on the board, for the timeline.
        """
        if WAKE not in self.executor.keys():
            return
        code = self.executor.poll(WAKE)
        if code is None:
            return
        runner = self.executor.where(WAKE)  # whose runner ran it, on whose accounts: the owner's for its own
        self.executor.forget(WAKE)
        if self._wake is None:
            return
        stamp, started, _ = self._wake
        self._wake = None
        try:
            result: dict[str, Any] = json.loads(result_file(self.directory, stamp).read_text())
        except (OSError, ValueError):
            result = {"status": "error", "error": f"its process ended with code {code} and left no result"}
        model = str(result.get("model") or "")
        if result.get("status") == "error":
            error = str(result.get("error") or "unknown")
            logger.warning(f"The Admin's session failed: {error}")
            self.board.log("error", "hub", "swarm", f"The Admin's session failed: {error[:300]}")
        metered, self._metered = self._metered, USAGE_NONE
        if model:  # what its reports as it went did not record
            counts = usage_of(result)
            self.board.record_usage(
                "admin", model, "admin", input_tokens=counts[0] - metered[0], cached_tokens=counts[1] - metered[1],
                output_tokens=counts[2] - metered[2], usd=counts[3] - metered[3],
                seconds=float(result.get("seconds") or 0.0), role="admin", runner=runner,
                requests=max(counts[4] - metered[4], 0), extra_usd=max(counts[5] - metered[5], 0.0),
            )  # fmt: skip
            self.board.record_tools("admin", tool_counts(result.get("tools")), "board")
        if result.get("status") == "done":
            self.handled()
            self.board.set("wake_failures", "")
            self.board.set("wake_retry", "")
        elif not result.get("limited"):  # at its login's limit, the next round starts it on a pledge, if one has room
            self.put_off()
        last = {"run": result.get("run"), "model": model, "status": result.get("status"), "usd": result.get("usd", 0.0)}
        final = result.get("final") or result.get("error")
        self.board.set(
            "last_wake", json.dumps({**last, "started": started, "turns": result.get("turns", 0), "final": final})
        )
        self.board.log("wake-end", "hub", "swarm", f"The Admin's session ended: {result.get('status') or 'unknown'}.")

    def put_off(self) -> None:
        """Put off the next session after one that failed or could not start: by WAKE_RETRY, twice as long after each
        failure in a row, up to WAKE_RETRY_MAX. One that fails again and again costs no session at every round; its
        owner's ask starts one at once all the same.
        """
        failures = int(self.board.get("wake_failures") or 0) + 1
        self.board.set("wake_failures", str(failures))
        self.board.set("wake_retry", str(time.time() + min(WAKE_RETRY * 2 ** (failures - 1), WAKE_RETRY_MAX)))

    def join(self, timeout: float) -> None:
        """End the session, as the swarm stops, and take it in within `timeout` seconds."""
        if self.awake:
            self.executor.terminate(WAKE)
        if WAKE in self.executor.keys():
            self.executor.wait(WAKE, timeout)
        self.collect()

    def meter(self) -> dict[str, Any]:
        """Return the meter: the spend and the caps, the time and its limit, the agents at work by model, and the free
        agents of the pool by model, None on a swarm of your own, whose accounts give every model.
        """
        spend = self.board.spend()
        timing = time_left(self.board)
        working: dict[str, int] = {}
        for task in self.board.tasks("working"):
            actor = self.board.actor(task["assignee"]) if task["assignee"] else None
            if actor is not None:
                working[str(actor["model"])] = working.get(str(actor["model"]), 0) + 1
        supply = self.executor.supply()
        free: dict[str, int] | None = None
        if supply is not None:
            rooms: dict[str, int] = {}  # of each model, the agents its quota takes more, -1 for no cap
            for offer in self.crew.offers():
                room = -1 if offer.agents is None else max(0, offer.agents - self.crew.hired(offer))
                rooms[offer.model] = -1 if -1 in (room, rooms.get(offer.model)) else rooms.get(offer.model, 0) + room
            free = {}
            for model, room in rooms.items():
                found = supply.get(model)
                if found is not None:
                    count = int(found.get("free") or 0)
                    free[model] = count if room < 0 else min(count, room)
        return {
            "usd": spend["usd"], "usd_cap": float(self.board.get("budget_usd") or 0),
            "admin_usd": self.board.spent_by("admin"), "gpu_hours": spend["gpu_hours"],
            "gpu_cap": float(self.board.get("budget_gpu_hours") or 0), "minutes": timing["used"],
            "limit": timing["limit"], "status": self.board.get("status"), "working": working, "free": free,
        }  # fmt: skip

    def told(self, item: dict[str, Any]) -> dict[str, Any]:
        """Return inbox `item` as the Admin reads it: with the whole text of its post or message."""
        text = ""
        if item["post"]:
            post = self.board.get_post(int(item["post"]))
            text = post["body"] if post is not None else ""
        elif item["kind"] == "message" and item["agent"]:
            for message in self.board.messages("admin", limit=20, other=str(item["agent"])):
                if message["sender"] == item["agent"] and message["created"] <= item["created"]:
                    text = message["body"]  # the latest of the agent's messages, which the item cuts short
                    break
        return {"id": item["id"], "kind": item["kind"], "subject": item["subject"], "post": item["post"], "text": text}

    def news(self) -> dict[str, Any]:
        """Return what came in for the Admin since the briefing of its session and since it last looked, `as_of` now,
        each with its whole text, and how many agents work or are about to.
        """
        now = time.time()
        self._polled = now
        items = []
        for item in sorted(self.waiting(), key=lambda item: item["id"]):
            if item["created"] > self._briefed:
                items.append(self.told(item))
        working = 0
        for task in self.board.tasks():
            if task["status"] in AT_WORK:
                working += 1
        return {"items": items, "working": working, "as_of": now}

    def seen(self, items: list[int], until: float) -> None:
        """Mark what came in until `until` as read by the Admin, and close `items`, which it read."""
        mine = {item["id"] for item in self.board.inbox()}
        for item in items:
            if item in mine:
                self.board.resolve(item, "read by the Admin")
        mark = max(min(until, time.time()), float(self.board.get("admin_handled") or 0))
        self.board.set("admin_handled", str(mark))


class AdminTools(SourceTools):
    """The Admin's tools, called through the hub with the Admin's token: the answers of wait and agents with the
    meter.
    """

    upfront: tuple[str, ...] = ("start", "wait", "post", "message")  # loaded when its session starts

    def __init__(self, client: HubClient) -> None:
        self.client = client
        self.changed: set[str] = set()  # the files a run changed: the Admin changes none
        self.atlas = None
        self.config = ToolsConfig()
        self.paths = True  # its Claude session reads the base's files where they are

    def instructions(self) -> str:
        """Return what its session hears of these tools at its start."""
        return "Your tools over the swarm: its agents, its board, the knowledge base, and the end of the run."

    def schemas(self) -> list[dict[str, Any]]:
        """Return the tool definitions, in the shape of the agents' tools."""
        schemas = []
        for name, (description, properties, required) in TOOLS.items():
            parameters = {"type": "object", "properties": properties, "required": required}
            schemas.append(
                {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}
            )
        return schemas

    def call(self, name: str, arguments: str) -> str:
        """Run tool `name` with JSON `arguments`, and return what happened, or the error; of METERED, with the meter."""
        if name not in TOOLS:
            return f"Error: there is no tool {name}."
        try:
            kwargs = json.loads(arguments or "{}")
        except json.JSONDecodeError as e:
            return f"Error: arguments are not valid JSON ({e})."
        if not isinstance(kwargs, dict):
            return "Error: arguments must be a JSON object."
        try:
            text = truncate(str(getattr(self, f"_{name}")(**kwargs)), OUTPUT_CHARS)
        except (HubError, ToolError) as e:
            text = f"Error: {e}"
        except (TypeError, ValueError) as e:
            text = f"Error: wrong arguments for {name}: {e}"
        if name not in METERED:
            return text
        try:
            return f"{text}\n\n{meter_text(self.client.get('/api/meter'))}"
        except HubError as e:
            return f"{text}\n\n[meter] unknown now: {e}"

    def _start(
        self,
        name: str,
        title: str,
        task: str,
        model: str,
        effort: str = "",
        turns: int | None = None,
        tokens: int | None = None,
        minutes: int | None = None,
        skills: list[str] | None = None,
    ) -> str:
        data = {
            "name": name, "title": title, "task": task, "model": model, "effort": effort, "turns": turns,
            "tokens": tokens, "minutes": minutes, "skills": skills or [],
        }  # fmt: skip
        started = self.client.post("/api/start", data)
        given = f", with the skills {', '.join(started['skills'])}" if started["skills"] else ""
        return (
            f"Started {started['agent']} on task t{started['task']}: at most {started['turns']} turns, "
            f"{started['tokens']} tokens and {started['minutes']:g} minutes{given}."
        )

    def _skill(self, name: str, description: str, instructions: str) -> str:
        written = self.client.post(
            "/api/skills", {"name": name, "description": description, "instructions": instructions}
        )
        return f"{'Added' if written['new'] else 'Changed'} skill {written['skill']} in the library."

    def _wait(self, seconds: float) -> str:
        seconds = float(seconds)
        if not 0 < seconds <= WAIT_MOST:
            raise ToolError(f"Wait more than 0 and at most {WAIT_MOST:.0f} seconds, not {seconds:g}.")
        deadline = time.monotonic() + seconds
        gathering = False
        while True:
            news = self.client.get("/api/admin/news")
            if not news["working"] or time.monotonic() >= deadline:
                break
            if any(item["kind"] == LOOK for item in news["items"]):  # its owner asks it to look now: no gathering
                break
            if news["items"] and not gathering:  # what comes close by comes in the same answer: fewer turns
                gathering = True
                deadline = min(deadline, time.monotonic() + GATHER)
            time.sleep(max(0.0, min(WAIT_POLL, deadline - time.monotonic())))
        if not news["items"]:
            if not news["working"]:
                return "Nothing new, and no agent works."
            return f"Nothing new in {seconds:.0f} s: {news['working']} agent(s) work."
        self.client.post("/api/admin/seen", {"items": [item["id"] for item in news["items"]], "until": news["as_of"]})
        return news_text(news["items"])

    def _agents(self) -> str:
        found = self.client.get("/api/tasks")
        lines = [task_line(task) for task in sorted(found, key=lambda task: task["id"])]
        return "\n".join(lines) or "No agent was started yet."

    def _stop_agent(self, task: str, reason: str) -> str:
        number = task_number(task)
        if number is None:
            raise HubError(f"{task} is no task: name it as t12.")
        self.client.post(f"/api/tasks/{number}/cancel", {"reason": reason})
        return f"Stopped task {task_ref(number)}."

    def _read_post(self, post: int) -> str:
        found = self.client.get(f"/api/posts/{int(post)}")
        parts = []
        for item in self.client.get(f"/api/threads/{found['thread']}"):
            verdict = f" [{item['verdict']}]" if item["verdict"] else ""
            parts.append(f"#{item['id']} [{item['type']}] {item['title']}{verdict} -- {item['author']}\n{item['body']}")
        return "\n\n".join(parts)

    def _search(self, query: str) -> str:
        lines = []
        for post in self.client.get("/api/search", q=query):
            lines.append(f"#{post['id']} [{post['type']}] {post['title']} ({post['author']})")
        return "\n".join(lines) or "Nothing matches."

    def _post(self, title: str, body: str = "") -> str:
        return f"Posted #{self.client.post('/api/posts', {'type': 'guidance', 'title': title, 'body': body})['id']}."

    def _message(self, to: str, text: str, reply_to: int | None = None) -> str:
        self.client.post("/api/messages", {"to": to, "body": text, "reply_to": reply_to})
        return f"Sent to {to}."

    def _decide(self, posts: list[int], reason: str, verdict: str) -> str:
        answer = self.client.post("/api/decide", {"posts": posts, "verdict": verdict, "reason": reason})
        return (
            f"{verdict.capitalize()}; the decisions are posts {', '.join(f'#{post}' for post in answer['decisions'])}."
        )

    def _accept(self, posts: list[int], reason: str) -> str:
        return self._decide(posts, reason, "accepted")

    def _reject(self, posts: list[int], reason: str) -> str:
        return self._decide(posts, reason, "rejected")

    def _notes(self, text: str) -> str:
        self.client.post("/api/notes", {"text": text})
        return "Your notes are saved for your next session."

    def _write_report(self, title: str, text: str) -> str:
        answer = self.client.post("/api/report/write", {"title": title, "text": text, "reason": "The Admin wrote it."})
        return f"Signed off the final report #{answer['post']}, in {answer['path']}: it goes out when the swarm stops."

    def _stop_swarm(self, reason: str) -> str:
        self.client.post("/api/stop", {"reason": reason})
        return "The swarm stops. Reply with one line."
