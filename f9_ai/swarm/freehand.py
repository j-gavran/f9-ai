"""A freehand subforum: its Admin is one Claude Code session for the whole run, told only that it is the Admin and
guides the agents to the common goal. It starts agents of the pool on the tasks it writes, each agent for one task
that ends with its report on the board, and waits for what comes in, within the caps of time, GPU-hours and dollars.
No crew to pick, roles, plan, reviews or rounds: the hub meters, keeps the caps and runs the agents it starts.

The hub starts the session as the Admin's wake (`wake.py`), on the runner of the swarm's owner; and again when one
ended while something new waits, or failed, or a restart of the daemon ended it. Its tools are served by MCP
(`mcp.py`); the answers of wait and agents end with the meter.
"""

import json
import time
from typing import Any

from f9_ai.agents.claude import ClaudeModel
from f9_ai.agents.tools import ToolError, ToolsConfig, truncate
from f9_ai.config import Model
from f9_ai.swarm.admin import OUTPUT_CHARS, SPECS, WAKE, AdminDesk, AdminTools, task_line
from f9_ai.swarm.board import URGENT
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.crew import Crew, efforts_of
from f9_ai.swarm.lifecycle import time_left
from f9_ai.swarm.timeline import tier
from f9_ai.swarm.tools import SPECS as AGENT_SPECS
from f9_ai.swarm.tools import SourceTools

PROMPT = "You are the Admin of a swarm of AI agents that share a board. Guide the agents to the common goal."
SERVER = "freehand"  # what the MCP server of its tools is started with, in the place of a task
WAIT_MOST = 600.0  # seconds that wait waits at most
WAIT_POLL = 5.0  # seconds between its looks at what came in
GATHER = 60.0  # seconds wait goes on after the first thing came in, so that one answer takes in what comes close by
LOOK = "wake"  # the kind of the item by which its owner has a session that runs look now: its wait ends at once
REPORT_CHARS = 1500  # of a report in what came in: read_post gives the rest, the session need not keep it all
METERED = ("wait", "agents")  # the tools whose answers end with the meter
REPORTS = 5  # the latest reports that the briefing of a session that starts again names
AT_WORK = ("open", "assigned", "working")  # a task an agent works on, or is about to
# Where a model of the pool runs, in the order the Admin gives the pool its work.
TIERS = {"local": "local", "cern": "CERN", "claude": "Claude"}

TOOLS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "start": (
        "Start an agent of the pool on a task you write, under a name you give it. It works on it alone, with its "
        "own tools and skills: files, a shell, the web, the knowledge base, and the board, where it reads what the "
        "others post, posts what they should know and messages them. It ends with a report on the board, which comes "
        "to you. name: a word or two for what it does, such as nan-hunter, by which the others message it; model: "
        "one of the pool, as the meter shows its free agents; effort: one of the model's, empty for its own; turns, "
        "tokens and minutes: how far its task may go, more for a long one, fewer for a short one, each empty for the "
        "crew's own, as your briefing gives them. To start several agents, call start for each in the same turn.",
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
        },
        ["name", "title", "task", "model"],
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
    "read_post": SPECS["read_post"],
    "search": SPECS["search"],
    "post": SPECS["post"],
    "message": SPECS["message"],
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


def meter_text(found: dict[str, Any]) -> str:
    """Return a meter, as `FreehandDesk.meter` gives it, in a line: what is spent of the caps, the time, the agents at
    work, and the free agents of the pool.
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
    """Return what came in for the Admin, `items` as `FreehandDesk.told` gives them, each with its text: that of a
    post cut at REPORT_CHARS, as read_post gives it whole.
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
    """Return the first message of a freehand Admin's session: the goal, the pool and the caps, as `meter` gives them;
    of a session that starts `again`, its notes, the tasks at work and the latest reports; and what came in for it
    and waits, `waiting` as `FreehandDesk.told` gives them.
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
    role = crew.freehand_role()
    parts = [
        f"# Goal\n{board.get('goal')}",
        "# The pool\nThe models you may start agents on:\n"
        + "\n".join(pool)
        + "\nUse the whole pool, and keep each of its free agents at work. Start agents on the local models first, "
        "then on the CERN ones, then on Claude, so that most of the work goes in that order. This is an order of "
        "preference, not a limit: Claude agents take part too.\n"
        f"An agent takes at most {role.max_turns} turns, {role.task_tokens} tokens and {role.task_minutes:g} minutes "
        "for its task, unless you give it others as you start it.",
        f"# Caps\n{meter_text(meter)} The run ends when you stop the swarm, or when its time is up.",
    ]
    if again:
        lines = ["Your session starts again: the board kept what happened."]
        if board.get("admin_notes"):
            lines.append(f"Your notes:\n{board.get('admin_notes')}")
        working = [task_line(task) for task in board.tasks() if task["kind"] == "work" and task["status"] in AT_WORK]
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


class FreehandDesk(AdminDesk):
    """The desk of a freehand Admin: one session for the run, started at once; again when one ended while something
    new waits, after one that failed, or after a restart of the daemon ended it. No scribe's briefing.
    """

    _briefed = 0.0  # when the briefing of the latest session was made, with what came in until then
    _polled = 0.0  # when the session's wait last asked what came in

    @property
    def waits(self) -> bool:
        """Return whether the session waits now for what comes in: its wait asks every WAIT_POLL seconds."""
        return self.awake and time.time() - self._polled < 3 * WAIT_POLL

    def ask_wake(self, by: str) -> None:
        """Have the Admin look now, for `by`, its owner: a session that runs ends the wait it is in at once, or else its
        next wait, with what came in; without one, one starts at the next round, never past the cap of dollars.
        """
        if not self.awake:
            super().ask_wake(by)
            return
        self.board.raise_item("admin", LOOK, f"{by} asks you to look now.", stakes=URGENT)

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

    def briefed(self) -> bool:
        """Return True: the session reads the board itself, with no scribe."""
        return True

    def model(self, waiting: list[dict[str, Any]]) -> Model:
        """Return the Admin's last model, the strongest it was given."""
        if self.role is None:
            raise RuntimeError("The crew names no models for the Admin.")
        return self.config.models[self.role.models[-1]]

    def wake(self, waiting: list[dict[str, Any]], asked: str = "") -> None:
        """Start the session, on a Claude model alone: a freehand Admin is a Claude Code session."""
        model = self.model(waiting)
        if not isinstance(model, ClaudeModel):
            self.blocked(f"A freehand Admin is a Claude Code session: give the Admin a Claude model, not {model.name}.")
            return
        super().wake(waiting, asked)

    def order(self, model: Model) -> dict[str, Any]:
        """Return what the session does: its first message, its model and effort, at most what is left of the cap of
        dollars, none without a cap, and how full its context gets before Claude Code compacts it.
        """
        self._briefed = time.time()  # what came in until now is in the briefing; wait gives what comes after
        effort = (self.role.effort_of(model.name) if self.role is not None else None) or model.effort
        cap = float(self.board.get("budget_usd", "0"))
        budget = max(cap - self.board.spend()["usd"], 0.01) if cap > 0 else 0.0
        return {
            "briefing": self.briefing_now(), "model": model.name, "effort": effort,
            "budget": budget, "config": str(self.crew.config_file), "freehand": True,
            "compact_tokens": int(self.board.get("compact_tokens") or self.settings.compact_tokens),
        }  # fmt: skip

    def briefing_now(self) -> str:
        """Return the first message of a session that starts now: the goal, the pool and the caps; after an earlier
        session, where the run stands; and what came in for it and waits. It marks nothing read.
        """
        waiting = [self.told(item) for item in sorted(self.waiting(), key=lambda item: item["id"])]
        again = self.board.event_time("wake") > 0  # an earlier session of the run started
        return briefing(self.crew, self.meter(), again, waiting)

    def handled(self, started: float) -> None:
        """Close what came in before the briefing of the session that ended well, which showed it; what came after
        and wait did not give it starts the next session.
        """
        for item in self.waiting():
            if item["created"] <= self._briefed:
                self.board.resolve(item["id"], "read by the Admin")
        self.board.set("admin_handled", str(max(self._briefed, float(self.board.get("admin_handled") or 0))))

    def collect(self) -> None:
        """Take in the session that ended, and mark its end on the board, for the timeline."""
        running = self._wake
        super().collect()
        if running is not None and self._wake is None:
            last = json.loads(self.board.get("last_wake") or "{}")
            self.board.log("wake-end", "hub", "swarm", f"The Admin's session ended: {last.get('status') or 'unknown'}.")

    def join(self, timeout: float) -> None:
        """End the session, as the swarm stops, and take it in within `timeout` seconds."""
        if self.awake:
            self.executor.terminate(WAKE)
        super().join(timeout)

    def meter(self) -> dict[str, Any]:
        """Return the meter: the spend and the caps, the time and its limit, the agents at work by model, and the free
        agents of the pool by model, None on a swarm of your own, whose accounts give every model.
        """
        spend = self.board.spend()
        timing = time_left(self.board)
        working: dict[str, int] = {}
        for task in self.board.tasks("working"):
            actor = self.board.actor(task["assignee"]) if task["kind"] == "work" and task["assignee"] else None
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
            if task["kind"] == "work" and task["status"] in AT_WORK:
                working += 1
        return {"items": items, "working": working, "as_of": now}

    def seen(self, items: list[int], until: float) -> None:
        """Mark what came in until `until` as read by the Admin, and close `items`, which it read."""
        mine = {item["id"] for item in self.board.inbox("admin")}
        for item in items:
            if item in mine:
                self.board.resolve(item, "read by the Admin")
        mark = max(min(until, time.time()), float(self.board.get("admin_handled") or 0))
        self.board.set("admin_handled", str(mark))


class FreehandTools(AdminTools, SourceTools):
    """The tools of a freehand Admin, called through the hub with the Admin's token: the answers of wait and agents
    with the meter.
    """

    upfront: tuple[str, ...] = ("start", "wait", "post", "message")

    def __init__(self, client: HubClient) -> None:
        super().__init__(client)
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
    ) -> str:
        data = {
            "name": name, "title": title, "task": task, "model": model, "effort": effort, "turns": turns,
            "tokens": tokens, "minutes": minutes,
        }  # fmt: skip
        started = self.client.post("/api/start", data)
        return (
            f"Started {started['agent']} on task t{started['task']}: at most {started['turns']} turns, "
            f"{started['tokens']} tokens and {started['minutes']:g} minutes."
        )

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
        found = [task for task in self.client.get("/api/tasks") if task["kind"] == "work"]
        lines = [task_line(task) for task in sorted(found, key=lambda task: task["id"])]
        return "\n".join(lines) or "No agent was started yet."

    def _stop_agent(self, task: str, reason: str) -> str:
        return self._cancel_task(task, reason)

    def _write_report(self, title: str, text: str, reason: str = "") -> str:
        return super()._write_report(title, text, reason or "The Admin wrote it.")
