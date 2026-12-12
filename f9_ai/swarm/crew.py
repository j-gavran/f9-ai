"""The members of a swarm: who takes which task on which model, the process of each task, and what the hub
tells a working agent between its turns.

Plain code, no model: assignment by priority, budgets, loops and stalls are all mechanical.
"""

import json
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from f9_ai.agents.agent import WRAP_UP
from f9_ai.agents.claude import EFFORTS, ClaudeModel
from f9_ai.agents.tools import MODE_TOOLS
from f9_ai.board_graph.graph import WorkGraph, edge_state, input_state, work_graph
from f9_ai.board_graph.reading import SHOWN, frontier_text, held_lines, node_text, numbers_text, result_text
from f9_ai.cern.gateway import CernModel, ready
from f9_ai.compute.hosts import LocalModel
from f9_ai.config import Config, check_effort
from f9_ai.swarm.allocations import taken_out
from f9_ai.swarm.board import URGENT, Board, BoardError, counted, mentioned, plural, task_ref, tool_counts
from f9_ai.swarm.checks import endorsed as endorsed_post
from f9_ai.swarm.checks import facts, hold
from f9_ai.swarm.closures import table
from f9_ai.swarm.executor import Executor, LocalExecutor, task_key, task_of_key
from f9_ai.swarm.jobs import state_line
from f9_ai.swarm.library import QUERY as LIBRARY_QUERY
from f9_ai.swarm.library import SKILL_QUERY, Library
from f9_ai.swarm.lifecycle import GONE, discard, scratch_of, time_left
from f9_ai.swarm.powers import Actor, Forbidden
from f9_ai.swarm.quota import LIMIT_EXIT
from f9_ai.swarm.reputation import Reputation
from f9_ai.swarm.roles import (
    NAME,
    RESERVED,
    SKILL_TOOLS,
    CrewAgent,
    CrewFile,
    CrewModel,
    Role,
    Skill,
    seats,
    spec_of,
)

LOOP_WARN = 3  # the same tool call this many times in a row earns a warning
LOOP_STOP = 5  # and this many ends the task
SUMMARY_EVERY = 3  # new posts in a thread before the scribe summarizes it again
ABOUT_CHARS = 160  # of what a role does, in the list of the crew in a digest
SUMMARY_MIN = 6  # posts a thread has before it gets a summary: a shorter one is quicker to read than to summarize
DIGEST_CHARS = 24000  # about 6000 tokens: the crew, the results a task builds on and the related posts fit
DIGEST_SHOWN = 6  # pieces of each kind of the frontier a planner's digest names, besides how many there are
INPUT_CHARS = 1500  # of each result a task builds on, in its digest, when they all fit
INPUT_MIN = 300  # of each such result at least, when many share the digest: its start and where its work is
CHECKPOINT_CHARS = 4000  # of the checkpoint the swarm continues from, in a digest: board_read gives the rest
AREA_GOAL_CHARS = 600  # of the sub-goal of an area, in a planner's digest
WORD = re.compile(r"[A-Za-z0-9_]{4,}")
NEWS_RELATED = 3  # posts and tasks of others on its topic that a working agent hears of per turn
NEWS_NEAR = 100  # the posts, and the tasks, closest in meaning to an agent's task, among which its news are
TALKING_KINDS = ("work", "revise", "answer")  # tasks whose agent is told to share what it found as it goes
PROPOSING_KINDS = TALKING_KINDS  # tasks whose agent proposes the follow-ups it finds, which branch off its task
DISCUSSED_TYPES = ("finding", "proposal", "question", "blocker")  # posts an idle agent votes on and answers
ROUND_POSTS = 5  # posts in one round on the board
ROUND_LINE = re.compile(r"^- #(\d+) \[", re.MULTILINE)  # a post that a round hands out, in its task's detail
ROUND_CHECK_SECONDS = 30.0  # how often the hub counts the new posts, to call a round itself
FINDINGS_SECONDS = 30.0  # how often the hub looks for findings that work came to build on, to have them checked
FINDINGS_SCAN = 100  # the latest findings it looks at
COMMON = frozenset(
    "about after also been before both check could does done each find from have into just make more most must "
    "need only other over same should some such than that their them then there these they this those through "
    "under until what when where which while will with without would your task tasks".split()
)  # too common to tie a post to the topic of a task
OUTCOMES = {
    "work": ("done", "failed", "blocked"),
    "review": ("endorse", "challenge", "flag"),
    "summary": ("done",),
    "dispatch": ("done",),
    "tend": ("done",),  # the gardener tended the work graph
    "moderate": ("done",),
    "brief": ("done",),
    "opinion": ("endorse", "challenge", "flag"),  # a second opinion on a disputed conclusion
    "lead": ("done",),  # a lead broke its subforum's sub-goal into tasks
    "rollup": ("done", "failed", "blocked"),  # a lead rolled its team's conclusions up into one
    "report": ("done",),  # the scribe's draft of the final report
    "checkpoint": ("done",),  # the scribe's checkpoint, which the swarm continues from
    "answer": ("answered", "unknown"),  # an answer to a question no agent answered
    "revise": ("done", "holds", "failed"),  # a fix, or a defence, of a challenged conclusion
    "discuss": ("done",),  # a round on the board's new posts: votes and replies
    "reply": ("done",),  # the answers of an idle agent to the messages that wait for it
    "decide": ("accept", "pass"),  # the deputy's decision on a routine conclusion, for the Admin
    "check": ("confirm", "contest", "add", "none"),  # another agent's check of a new finding; none: its run ended
}
LONG_KINDS = ("report", "checkpoint")  # drafts that read the whole knowledge base: four times the budget
# The evidence of a result: what its agent said, and what its process measured, each this long at most.
EVIDENCE_CHARS = 500
EVIDENCE_FILES = 200
EVIDENCE_COMMANDS = 20
EVIDENCE_OUTPUT = 600
REPORTED = ("conclusion", "finding", "blocker")  # the posts a work task's report makes
TAKEN_SKILLS = "library_skills"  # the skills of the skill library that a subforum took, in its settings
ONE_ROLE = 6  # agents that do work, from which the hub says so when most of them share one role
SHORT_KINDS = ("discuss", "reply", "check")  # a round, answers to messages, a check: a quarter of the budget
MATERIAL_CHARS = 60000  # of the scribe's material for a checkpoint or a draft of the final report
IDLE_BACKOFF = 4  # the wait for planning doubles this many times at most, while agents stay idle after it
NEWS_TYPES = ("finding", "conclusion", "decision", "question", "blocker", "proposal")  # what may call for new work
PLAN_GRACE = 60.0  # seconds agents are idle before their tasks are planned: the Admin's setup comes first
SPLIT_AFTER = 3  # turns of a task, to read it first, before its agent hears that agents of its role are idle
SPLIT_EVERY = 10  # turns between those reminders
NEIGHBOURS = 10  # tasks of each side a digest names next to the task
UNFINISHED = "Unfinished, its next run goes on"  # the title of the report of a run that stopped unfinished
FAILING_SECONDS = 3600.0  # a model whose runs stop twice in this time keeps failing: the Admin hears so once in it
NOTES = 50  # the latest messages to a task, of those it reads in its digest
NOTE_CHARS = 600  # of each
TEND_CHECK_SECONDS = 30.0  # how often the hub looks whether something new calls for the gardener, once it may tend
TEND_SHOWN = 15  # proposals, findings and held-up tasks each that the gardener reads at a look, besides how many more
TEND_DETAIL = 300  # characters of the detail of a proposal, there
TEND_ENDED = 5  # pieces finished since its last look that it reads, besides how many there are
GARDENER_WINDOWS = (
    3  # replan_minutes that work stays held up, though a gardener tends the graph, before the Admin hears
)
HELD_EVERY = 5  # turns between the reminders that work waits for an agent's task while agents could take it
HELD_STEP = 30.0  # seconds that one round of the hub counts of a wait at most: a pause or a restart is none
HELD_SAVE = 60.0  # seconds between the saves of what the waits cost, besides those when a wait starts or ends
LOW_BUDGET = 0.8  # the share of its token budget at which an agent is told to wrap up
PLANNING_KINDS = ("dispatch", "lead", "tend")  # tasks that are done by creating tasks
# The tasks that leave the goal open while they wait, run or are in review: the work, its plans and roll-ups, the
# reviews and decisions of its results, and the jobs the hub watches. Rounds, answers to messages, checks of findings
# and the scribe's texts do not.
DONE_KINDS = ("work", "revise", "answer", "lead", "dispatch", "tend", "rollup", "review", "opinion", "decide", "job")
LEFT_STATES = ("open", "assigned", "working", "review")
PLANNED_KINDS = ("work", "revise", "dispatch", "lead")  # the tasks a planner must not create again
# Why an endorsed conclusion waits, rather than go to the Admin: its work was checked against an older integration
# branch, or is being checked; the hub checks it again, and gives it to the deputy once it passes.
CHECK_BEHIND = "its check is older than the latest merges into the integration branch, and runs again"
BEHIND_WORDS = ("checking", "merges", "passes its check")  # what facts() says of work whose check is not current
# The crew's own work, and its rounds on the board: on a local model whose agents also review, decide, plan or
# summarize, they leave its last slot to those tasks, which the rest of the work waits for.
WORK_KINDS = ("work", "revise", "answer", "discuss", "reply", "check")
PLAN_AFTER = 4  # turns of a planning task without a task created, before the hub tells its agent to plan
PLAN_EVERY = 3  # turns between those reminders
LOOSE_SCAN = 300  # the latest posts in which a planner looks for findings no task takes up
ANSWER_EVERY = 5  # turns between the reminders of the messages that wait for an agent's answer
TASK_TOOLS = (*MODE_TOOLS["full"], *SKILL_TOOLS)  # the tools a task may need, which not every agent has
MODE_WORDS = {"none": "no files", "read": "reads files", "write": "edits files", "full": "edits files, runs commands"}
TITLE_IDS = re.compile(r"(?:task\s+)?#\d+|\bf/[a-z0-9_-]+/\d+|(?-i:\bt\d+\b)", re.IGNORECASE)  # posts, tasks by number
TITLED_KINDS = ("work", "rollup", "revise", "answer", "check")  # reports whose title is a post the others read
CHECK_WORDS = {"confirm": "Confirmed", "contest": "Contested", "add": "Adds"}  # how a check's answer starts
RELATED_FULL = 3  # related posts whose text a digest carries in full, besides the titles of the rest
RELATED_CHARS = 400  # of each
EXCERPT_CHARS = 160  # of a post on an agent's topic, in its news
LEDGER_LINES = 5  # entries of each part of the ledger, besides the work under way
LEDGER_TITLE = 90  # characters of a title in the ledger


def message_line(message: dict[str, Any]) -> str:
    """Return how an agent hears `message`: who sent it, and how to answer it when it waits for an answer."""
    sender, body = message["sender"], message["body"]
    if message["recipient"] == "all":
        return f"[message from {sender} to all] {body}"
    if message["kind"] != "message":
        return f"[{message['kind']} from {sender}] {body}"
    if message["reply_to"]:
        return f"[{sender} answers your message #{message['reply_to']} in #{message['id']}] {body}"
    return (
        f"[message #{message['id']} from {sender}] {body}\n(Answer it before you report: message to {sender} with "
        f"reply_to {message['id']}.)"
    )


def waiting_lines(waiting: list[dict[str, Any]]) -> list[str]:
    """Return a line for each of the messages `waiting` for an agent's answer."""
    lines = []
    for message in waiting:
        lines.append(f"- #{message['id']} from {message['sender']}: {' '.join(message['body'].split())[:200]}")
    return lines


def clipped(text: str, chars: int) -> str:
    """Return `text` on one line: whole up to `chars` characters, else cut with an ellipsis."""
    said = " ".join(text.split())
    return said if len(said) <= chars else said[: chars - 3] + "..."


def inputs_section(inputs: list[tuple[str, str]], room: int) -> str:
    """Return the section of a digest on the results its task builds on, `inputs` as the line and the result of
    each ("" for none), in about `room` characters: each result whole up to INPUT_CHARS when they all fit, else an
    equal share of the room, at least INPUT_MIN, which keeps its start and the line that says where its work is.
    """
    if not inputs:
        return ""
    results = sum(1 for _, body in inputs if body)
    share = INPUT_CHARS
    lines = sum(len(line) + 2 for line, _ in inputs) + 200  # with the section's first line
    if results and lines + share * results > room:
        share = max(INPUT_MIN, (room - lines) // results)
    parts = [f"{line}\n{result_text(body, share)}" if body else line for line, body in inputs]
    return (
        f"Your task builds on the results of these tasks, each whole up to {share} characters; read the rest with "
        "board_read, and what else they connect to with graph_node:\n" + "\n".join(parts)
    )


def related_section(posts: list[tuple[str, str]], room: int) -> str:
    """Return the section of a digest on the posts related to its task, `posts` as the line and the text of each,
    which the closest carry, in `room` characters: when they do not fit, the texts give way, the furthest first,
    then the furthest posts; "" when none fits.
    """
    first = "Related posts on the board, the closest with their text; build on them instead of repeating work:"
    lines = [f"{line}: {text}" if text else line for line, text in posts]
    texts = [index for index, (_, text) in enumerate(posts) if text]
    while lines and len(first) + sum(len(line) + 1 for line in lines) > room:
        if texts:
            index = texts.pop()
            lines[index] = posts[index][0]
        else:
            lines.pop()
    return "\n".join([first, *lines]) if lines else ""


def listed(title: str, lines: list[str], room: int, left: str) -> str:
    """Return list `title` with as many of `lines` as fit in `room` characters, the first first, and a last line
    that says how many more there are, which `left` names; "- none" for no lines.
    """
    kept: list[str] = []
    used = len(title) + 100  # the line of those left out
    for line in lines:
        if used + len(line) + 1 > room:
            break
        kept.append(line)
        used += len(line) + 1
    if len(kept) < len(lines):
        kept.append(f"- and {len(lines) - len(kept)} {left}, not shown here: board_search finds them")
    return "\n".join([title, *(kept or ["- none"])])


def topic(text: str) -> set[str]:
    """Return the words of `text` that tie a post or a task to it: four letters or more, and not too common."""
    words = set()
    for word in WORD.findall(text):
        if word.lower() not in COMMON:
            words.add(word.lower())
    return words


def efforts_of(model: Any) -> list[str]:
    """Return the efforts agents on `model` may work at: none when it has no effort levels."""
    if isinstance(model, ClaudeModel):
        return list(EFFORTS)
    if isinstance(model, CernModel):
        return list(model.efforts)
    return list(model.efforts) if model.effort is not None else []


def capacity_of(model: LocalModel, report: list[dict[str, Any]], out: dict[str, list[str]], skip: list[str]) -> int:
    """Return how many agents the servers of `model` take at once, by `report`, a probe of the pcs: those that run,
    and those that could start where the GPU is free; by the config before the first probe. Not on the pcs of `out`,
    which F9 AI's masters took out of models, nor on those of `skip`. A slot takes the model's agents_per_slot.
    """
    per_server = seats(model)
    total = 0
    if not report:  # not probed yet: trust the config
        for host_name in model.hosts:
            if host_name not in skip and not taken_out(out, host_name, model.name):
                total += per_server
        return total
    for host in report:
        for server in host["servers"]:
            if server["name"] != model.name or host["error"] or taken_out(out, host["name"], model.name):
                continue
            if server["healthy"]:
                total += server["capacity"] * model.agents_per_slot
            elif server["usable"]:
                total += per_server
    return total


def neighbour_text(task: dict[str, Any]) -> str:
    """Return a task as a digest names it next to another: its number, state and agent."""
    who = f", {task['assignee']}" if task["assignee"] and task["status"] != "open" else ""
    return f"{task_ref(task['id'])} ({task['status']}{who})"


def capped_list(items: list[str], shown: int) -> list[str]:
    """Return the first `shown` of `items`, and how many more there are."""
    return items[:shown] + ([f"and {len(items) - shown} more"] if len(items) > shown else [])


def held_groups(gates: list[int], kept: dict[int, dict[str, Any]]) -> list[list[int]]:
    """Return `gates` in groups that hold the same work up, one of the tasks behind them or more, as `kept` has them."""
    groups: list[tuple[set[int], set[int]]] = []  # the gates of a group, and the tasks behind them
    for gate in sorted(gates):
        tasks = {int(number) for number in kept[gate]["tasks"]}
        joined = [group for group in groups if group[1] & tasks]
        merged = ({gate}, set(tasks))
        for group in joined:
            merged[0].update(group[0])
            merged[1].update(group[1])
            groups.remove(group)
        groups.append(merged)
    return sorted(sorted(group[0]) for group in groups)


class Crew:
    """Assign tasks to agents, run each task in its own process, and answer the agents between turns."""

    def __init__(
        self,
        config: Config,
        board: Board,
        directory: Path,
        config_file: Path,
        reputation: Reputation,
        executor: Executor | None = None,
        library: Library | None = None,
    ) -> None:
        self.config = config
        self.library = library  # the swarm's role and skill library, of every subforum; none for a swarm of one's own
        self.reputation = reputation
        reputation.flagged = self.flag_score  # a score that falls low goes to the deputy
        self.settings = config.swarm
        self.board = board
        self.directory = directory
        self.config_file = config_file
        self.hosts_report: list[dict[str, Any]] = []  # the hub's last probe, for the free slots
        self.executor = executor or LocalExecutor()  # where the processes of the tasks run
        # Per attempt at a task: its tokens and dollars at its last heartbeat.
        self._last: dict[tuple[int, int], tuple[int, int, int, float, int, float]] = {}
        self._tools: dict[tuple[int, int], dict[str, int]] = {}  # each attempt's tool calls, as it last told
        self._round_checked = 0.0  # when the hub last counted the new posts for a round of its own
        self._findings_checked = 0.0  # when the hub last looked for findings that work came to build on
        self._graph: tuple[int, WorkGraph] | None = None  # the work graph, and the board's version it is of
        # The tasks that hold work up while agents that could take it have nothing to do, as `check_held` counts
        # them, and when it last counted and saved them: loaded from the board at the first use.
        self._held: dict[int, dict[str, Any]] | None = None
        self._held_minutes = -1.0  # the subforum's agent-minutes held up so far; below 0 until loaded
        self._held_at = 0.0
        self._held_saved = 0.0
        self._tend_checked = 0.0  # when the hub last looked whether something new calls for the gardener
        # Of each model of the gateway whose server failed runs of a freehand subforum: when they stopped, in the last
        # FAILING_SECONDS, and when the Admin last heard of it.
        self._failing: dict[str, list[float]] = {}
        self._failing_told: dict[str, float] = {}
        # A lock per task for its report: one sent again while its first waits, such as on a slow board, gets its post.
        self._reports = threading.Lock()
        self._reporting: dict[int, threading.Lock] = {}
        (directory / "logs").mkdir(exist_ok=True)
        taken = {name: self.skill_of(name, skill) for name, skill in self.taken_skills().items()}
        if taken:  # the skills of the library that this subforum took; a new dict, which no other config shares
            self.config.skills = {**taken, **self.config.skills}

    # The skills of the skill library that the subforum took, which its skills file does not have: kept on its board,
    # so that its agents' processes read them through the hub.

    def taken_skills(self) -> dict[str, dict[str, Any]]:
        """Return the skills of the skill library that this subforum took, by name."""
        found = json.loads(self.board.get(TAKEN_SKILLS) or "{}")
        return found if isinstance(found, dict) else {}

    def skill_of(self, name: str, kept: dict[str, Any]) -> Skill:
        """Return skill `name` of the skill library, as `kept` has it, with the know-how of this subforum's version
        of the prompts, if it has one: for the agents it is given to alone.
        """
        instructions = self.config.prompts.text(f"skills/{name}.md") or str(kept["instructions"])
        tools = [str(tool) for tool in kept.get("tools") or [] if tool in SKILL_TOOLS]
        return Skill(name, str(kept["description"]), instructions, [], tools)

    def take_skill(self, name: str) -> Skill:
        """Take skill `name` of the skill library into this subforum, so that the Admin gives it; return it. Raises
        BoardError when the library has none of that name.
        """
        if name in self.config.skills:
            return self.config.skills[name]
        kept = self.library.get_skill(name) if self.library is not None else None
        if kept is not None and kept["retired"]:
            raise BoardError(f"Skill {name} was retired from the skill library: give another, or make one.")
        if kept is None:
            known = ", ".join(self.config.skills) or "none"
            raise BoardError(
                f"There is no skill {name}: give one of {known}, or of the skill library, which skills searches."
            )
        taken = self.taken_skills()
        taken[name] = {key: kept[key] for key in ("description", "instructions", "tools")}
        self.board.set(TAKEN_SKILLS, json.dumps(taken))
        skill = self.skill_of(name, kept)
        self.config.skills = {**self.config.skills, name: skill}  # a new dict, which no other config shares
        return skill

    def make_skill(self, by: str, name: str, description: str, instructions: str) -> str:
        """Make skill `name`, for `description`, with the know-how of `instructions`, as the Admin `by` asks: this
        subforum keeps it on its board, as it fits this subforum alone; the skill library never does. Return a line
        of what was done.
        """
        name = name.strip()
        if not NAME.match(name) or name in RESERVED:
            raise BoardError(f"A skill needs a name of letters, digits, - and _, not {name!r}.")
        if name in self.config.skills or (self.library is not None and self.library.get_skill(name) is not None):
            raise BoardError(f"Skill {name} exists already: give it as it is, or make a skill of another name.")
        try:
            skill = Skill(name, description, instructions)
        except ValueError as e:
            raise BoardError(str(e)) from e
        taken = self.taken_skills()
        taken[name] = {"description": skill.description, "instructions": skill.instructions, "tools": []}
        self.board.set(TAKEN_SKILLS, json.dumps(taken))
        self.config.skills = {**self.config.skills, name: skill}
        self.board.log("skill", by, name, f"Made the skill {name}: {skill.description}")
        return f"Made the skill {name}: give it with hire's skills."

    def skill_search(self, query: str, k: int = 8) -> list[dict[str, Any]]:
        """Return the skills of the skill library that best match `query`, by meaning and by words: by words alone
        when no runner embeds the query now. Raises BoardError for a swarm without a library.
        """
        if self.library is None:
            raise BoardError("This swarm has no skill library: it runs without the F9 AI daemon.")
        vector = None
        if query.strip() and self.library.vectors:
            found = self.executor.embed([f"{SKILL_QUERY}{query.strip()}"])
            vector = found[0] if found else None
        return self.library.search(query, vector, k, kind="skill")

    # The crew: the agents the Admin hired, of the roles of the config or of roles it made, on the crew's models.

    def spec_of(self, name: str) -> CrewAgent:
        """Return the settings of agent `name`: its role, model and effort."""
        actor = self.board.actor(name)
        if actor is None:
            raise BoardError(f"There is no agent {name}.")
        try:
            return spec_of(self.config.roles, actor)
        except ValueError as e:
            raise BoardError(str(e)) from e

    def freehand_role(self) -> Role:
        """Return the role of the config whose limits the agents of a freehand subforum have, unless its Admin gives
        them others: the first whose agents work, as members. Not its name or its prompt.
        """
        for role in self.config.roles.values():
            if "work" in role.kinds and role.rank == "member":
                return role
        raise BoardError("The config has no role whose agents work.")

    def owner_atlas(self) -> bool:
        """Return whether the owner of the swarm added ATLAS Search: as its runner says, or on a swarm of your own,
        whose hub runs as its owner, by the token.
        """
        found = self.executor.atlas()
        return self.config.atlas.token(self.config.cern.private()) is not None if found is None else found

    @property
    def freehand(self) -> bool:
        """Return whether the subforum is freehand: its Admin, one session for the run, starts each agent on a task
        of its own, and no roles plan, review or decide, see `freehand.py`.
        """
        return self.board.get("freehand") == "1"

    def skill_tools(self, name: str) -> list[str]:
        """Return the board tools that the skills of agent `name` give it, such as those of the knowledge base; every
        one to an agent of a freehand subforum, whose Admin says what it does with them.
        """
        if self.freehand:
            return list(SKILL_TOOLS)
        actor = self.board.actor(name)
        found: list[str] = []
        for skill in actor["skills"] if actor is not None else []:
            for tool in self.config.skills[skill].tools if skill in self.config.skills else []:
                if tool not in found:
                    found.append(tool)
        return found

    def picked(self) -> bool:
        """Return whether the owner picked the crew agent by agent, which the hub hires and keeps so: no one else
        hires.
        """
        settings = json.loads(self.board.get("crew") or "null")
        return bool(settings) and settings.get("mode") == "explicit"

    def agents(self) -> list[dict[str, Any]]:
        """Return the agents the Admin hired and did not retire, in the order of their hiring."""
        found = []
        for actor in self.board.actors():
            if actor["spec"] and actor["status"] != "retired":
                found.append(actor)
        return found

    def about(self, actor: dict[str, Any]) -> str:
        """Return what agent `actor` does, for its profile: the description of its specialist or of its role of the
        config, else the first sentence of the role's prompt; for a role the Admin made, the prompt the Admin gave it.
        """
        role = str(actor["role"])
        if role in self.config.specialists:
            return self.config.specialists[role].description
        if role in self.config.roles:
            found = self.config.roles[role]
            if found.description:
                return found.description
            prompt = " ".join(found.prompt.split())
            return prompt.split(". ")[0].rstrip(".") + "." if prompt else ""
        return " ".join(str(actor["prompt"] or "").split())

    def profiles(self, name: str | None = None) -> list[dict[str, Any]]:
        """Return the profiles of the crew, or of agent `name`: its role, what it does, its model, its skills and the
        task it works on now; never its score, which the agents do not see.
        """
        found = []
        for actor in self.agents():
            if name is not None and actor["name"] != name:
                continue
            task = self.board.get_task(int(actor["task"])) if actor["task"] else None
            found.append(
                {
                    "name": actor["name"], "role": actor["role"], "rank": actor["rank"], "model": actor["model"],
                    "effort": actor["effort"], "skills": actor["skills"], "status": actor["status"],
                    "about": self.about(actor),
                    "task": None if task is None else {"id": task["id"], "title": task["title"], "kind": task["kind"]},
                }
            )  # fmt: skip
        return found

    def made_roles(self) -> dict[str, tuple[str, str]]:
        """Return the roles the Admin made, by name: the role of the config each is like, and its own prompt."""
        made = {}
        for actor in self.board.actors():
            role = str(actor["role"])
            if actor["spec"] and role not in self.config.roles and role not in self.config.specialists:
                made[role] = (str(actor["spec"]), str(actor["prompt"]))
        return made

    def base(self, role: str) -> Role | None:
        """Return the role of the config that `role` is, or that a specialist or a role the Admin made is like, or
        None.
        """
        if role in self.config.roles:
            return self.config.roles[role]
        if role in self.config.specialists:
            return self.config.roles[self.config.specialists[role].like]
        made = self.made_roles().get(role)
        return self.config.roles.get(made[0]) if made is not None else None

    def role_of_kind(self, kind: str) -> str | None:
        """Return the role of hired agents that takes the hub's tasks of `kind`: a role of the config first."""
        made = None
        for actor in self.agents():
            base = self.config.roles.get(actor["spec"])
            if base is None or kind not in base.kinds:
                continue
            if actor["role"] in self.config.roles:
                return str(actor["role"])
            if made is None:
                made = str(actor["role"])
        return made

    def set_crew(self, crew: CrewFile) -> None:
        """Take `crew` as the crew of the swarm: the Admin's models and the models it may hire agents on."""
        self.config.crew = crew

    def offers(self) -> list[CrewModel]:
        """Return the models the Admin may hire agents on: of the config, since one that left it has no pc any more."""
        return [offer for offer in self.config.crew.models if offer.model in self.config.models]

    def offer(self, model: str, effort: str | None) -> CrewModel:
        """Return the entry of the crew's models that hires agents on `model` at `effort`."""
        found = []
        names: list[str] = []
        for offer in self.offers():
            if offer.model == model:
                found.append(offer)
            if offer.model not in names:
                names.append(offer.model)
        if not names:
            raise BoardError(
                "The subforum has no crew yet: its owner picks it on its website, under Crew: the agents one by one, "
                "or the models the Admin may hire on."
            )
        if not found:
            raise BoardError(f"The crew may not run on {model}, only on {', '.join(names)}.")
        if len(found) == 1 and effort in (None, found[0].effort):
            return found[0]
        for offer in found:
            if offer.effort in (None, effort):
                return offer
        efforts = []
        for offer in found:
            efforts.append(str(offer.effort))
        raise BoardError(f"Agents on {model} work at {' or '.join(efforts)} effort; name one, not {effort or 'none'}.")

    def hired(self, offer: CrewModel) -> int:
        """Return how many agents the crew has on `offer`."""
        count = 0
        for actor in self.agents():
            if actor["model"] == offer.model and offer.effort in (None, actor["effort"]):
                count += 1
        return count

    def seat(self, model: str, effort: str | None, count: int = 1) -> str | None:
        """Return the effort of `count` more agents on `model` at `effort`, if the crew's models allow them."""
        if model not in self.config.models:
            raise BoardError(f"There is no model {model}.")
        offer = self.offer(model, effort)
        effort = offer.effort or effort
        try:
            check_effort(effort, [model], self.config.models, "hire")
        except ValueError as e:
            raise BoardError(str(e)) from e
        hired = self.hired(offer)
        if offer.agents is not None and hired + count > offer.agents:
            at = f" at {offer.effort} effort" if offer.effort else ""
            then = "start one once one of them is done, or stop one" if self.freehand else "retire one first"
            raise BoardError(f"The crew may have {offer.agents} agent(s) on {model}{at}, and has {hired}: {then}.")
        return effort

    def role_spec(self, role: str, like: str = "", prompt: str = "") -> tuple[str, str]:
        """Return the role of the config that `role` follows, and its own prompt.

        `role` is a role of the config, a specialist, a role the Admin made earlier, or a new one: made like role
        `like` of the config, with `prompt`.
        """
        like = like.strip()
        prompt = prompt.strip()
        made = self.made_roles()
        specialist = self.config.specialists.get(role)
        if role in self.config.roles or specialist is not None or role in made:
            if role in self.config.roles:
                spec, own = role, ""
            elif specialist is not None:
                spec, own = specialist.like, specialist.prompt or specialist.description
            else:
                spec, own = made[role]
            if like not in ("", spec) or prompt not in ("", own):
                raise BoardError(f"Role {role} exists already: hire it as it is, or make a role of another name.")
            return spec, own
        kept = self.library.get(role) if self.library is not None else None
        if kept is not None and kept["retired"]:
            raise BoardError(
                f"Role {role} was retired from the role library: hire another, or make a role of another name."
            )
        if kept is not None and kept["like"] in self.config.roles:  # a role of the library: a specialist, or a user's
            if like not in ("", kept["like"]) or prompt not in ("", kept["prompt"]):
                raise BoardError(
                    f"Role {role} is in the role library already: hire it as it is, or make a role of another name."
                )
            return str(kept["like"]), self.config.prompts.text(f"specialists/{role}.md") or str(kept["prompt"])
        if like not in self.config.roles:
            known = ", ".join([*self.config.roles, *self.config.specialists]) or "none"
            raise BoardError(
                f"There is no role {role}: hire one of {known}, or make {role} like a role of the config, with a prompt."
            )
        if not NAME.match(role) or role in RESERVED:
            raise BoardError(f"A new role needs a name of letters, digits, - and _, not {role!r}.")
        if not prompt:
            raise BoardError(f"The new role {role} needs a prompt: what its agents are for.")
        return like, prompt

    def hire(
        self,
        by: str,
        role: str,
        model: str,
        effort: str | None = None,
        count: int = 1,
        name: str = "",
        like: str = "",
        prompt: str = "",
        skills: list[str] | None = None,
        limits: dict[str, float] | None = None,
    ) -> list[str]:
        """Hire `count` agents of `role` on `model`, and return their names.

        A specialist runs on its models only. A new role is made like role `like` of the config, with `prompt` added
        to its instructions: a special job, whose tasks go to its agents alone. The agents have the skills of the
        skills file for their role, and `skills` besides. An agent of a freehand subforum has no role, as the task
        its Admin writes says what it does, and every skill but the Admin's; `limits` replace those of its role's
        turns, tokens and minutes that its Admin changed.
        """
        if count < 1:
            raise BoardError("Hire at least one agent.")
        if name and count > 1:
            raise BoardError("Hire a named agent alone; agents hired together are named after their role.")
        spec, own = self.role_spec(role, like, prompt)
        specialist = self.config.specialists.get(role)
        if specialist is not None and model not in specialist.models:
            raise BoardError(f"A {role} works on {', '.join(specialist.models)}, not on {model}.")
        kept = self.library.get(role) if self.library is not None and spec != role else None
        if specialist is None and kept is not None and kept["models"] and model not in kept["models"]:
            raise BoardError(f"A {role} works on {', '.join(kept['models'])}, not on {model}.")
        for wanted in skills or []:
            self.take_skill(wanted)  # of the subforum's skills file, or of the skill library
        has = []
        for skill in self.config.skills.values():
            if role in skill.agents or skill.name in (skills or []) or (self.freehand and "admin" not in skill.agents):
                has.append(skill.name)
        effort = self.seat(model, effort, count)
        taken = set()
        for actor in self.board.actors():
            taken.add(actor["name"])
        names = []
        if name:
            if not NAME.match(name) or name in RESERVED or name in taken:
                raise BoardError(f"An agent needs a new name of up to 32 letters, digits, - and _, not {name!r}.")
            names.append(name)
        number = 0
        while len(names) < count:
            number += 1
            if f"{role}-{number}" not in taken:
                names.append(f"{role}-{number}")
        at = f" at {effort} effort" if effort else ""
        known = f", with skills {', '.join(has)}" if has else ""
        said = f"Started on {model}{at}." if self.freehand else f"Hired as {role} on {model}{at}{known}."
        for new in names:
            self.board.add_actor(
                new, self.config.roles[spec].rank, role="" if self.freehand else role, model=model, effort=effort,
                spec=spec, prompt=own, skills=has, limits=limits,
            )  # fmt: skip
            self.board.log("hire", by, new, said)
        for item in self.board.inbox("admin"):
            if item["kind"] == "crew":
                self.board.resolve(item["id"], f"hired {', '.join(names)}")
        if self.library is not None and spec != role:  # a specialist is every subforum's; a role made up, its own
            if kept is None and specialist is not None:
                self.library.add(
                    role, spec, specialist.description, own, specialist.models, "specialists", self.board.forum,
                    self.board.get("owner"),
                )  # fmt: skip
            self.library.hired(role, len(names))
        if self.library is not None and not self.freehand:  # a freehand agent has every skill, chosen by nobody
            for given in has:
                self.library.used(given, len(names))
        return names

    def said_evidence(self, post_id: int | None, data: dict[str, Any]) -> None:
        """Keep on result `post_id` what its agent said of its evidence in its report: the test that fails before its
        change and passes after, and what it did not verify. The files and the commands come measured, as it ends.
        """
        said = {key: " ".join(str(data.get(key) or "").split())[:EVIDENCE_CHARS] for key in ("test", "unverified")}
        if post_id is not None and any(said.values()):
            self.board.add_evidence(post_id, {key: value for key, value in said.items() if value})

    def evidence(self, actor: Actor, data: dict[str, Any]) -> int | None:
        """Add the evidence that the process of `actor` measured as its attempt at a task ended, the files its branch
        changed and the commands it ran, to the result it reported in that attempt; and return that post, None when it
        reported none: its own latest result of the task, unless an earlier attempt measured it already.
        """
        task = int(data.get("task") or 0)
        reported = None
        for post in self.board.latest_posts(limit=200):
            if post["task"] == task and post["author"] == actor.name and post["type"] in REPORTED:
                reported = post  # the latest first: the report of this attempt, if it made one
                break
        if reported is None or "files" in reported["evidence"]:
            return None
        files = [str(name)[:EVIDENCE_CHARS] for name in data.get("files") or [] if str(name).strip()][:EVIDENCE_FILES]
        commands = []
        for found in data.get("commands") or []:
            if isinstance(found, dict) and str(found.get("command") or "").strip():
                code = found.get("exit")
                commands.append({
                    "command": str(found["command"])[:EVIDENCE_CHARS],
                    "exit": int(code) if isinstance(code, int) and not isinstance(code, bool) else None,
                    "output": str(found.get("output") or "")[-EVIDENCE_OUTPUT:],
                })  # fmt: skip
        self.board.add_evidence(int(reported["id"]), {"files": files, "commands": commands[-EVIDENCE_COMMANDS:]})
        return int(reported["id"])

    def library_search(self, query: str, k: int = 8) -> list[dict[str, Any]]:
        """Return the roles of the role library that best match `query`, by meaning and by words: by words alone when
        no runner embeds the query now. Raises BoardError for a swarm without a library.
        """
        if self.library is None:
            raise BoardError("This swarm has no role library: it runs without the F9 AI daemon.")
        vector = None
        if query.strip() and self.library.vectors:
            found = self.executor.embed([f"{LIBRARY_QUERY}{query.strip()}"])
            vector = found[0] if found else None
        return self.library.search(query, vector, k)

    def describe(self, roles: bool = True, grouped: bool = False) -> str:
        """Return the crew as the Admin reads it: the roles, specialists and skills it may hire and give if `roles`,
        the models it may hire agents on, and its agents with what they do now: each on a line of its own, or if
        `grouped`, in a line per role and model, as the briefing has them.
        """
        lines = []
        if roles:
            lines.append("Roles you may hire, with the kind of tasks they take and their tools:")
            for role in self.config.roles.values():
                said = role.description or " ".join(role.prompt.split())
                about = f": {said}" if said else ""
                lines.append(f"- {role.name} ({', '.join(role.kinds)}, {role.mode} tools, {role.rank}){about}")
            made = self.made_roles()
            for name, (like, prompt) in made.items():
                lines.append(f"- {name} (made like {like}): {' '.join(prompt.split())}")
            if self.library is not None:
                known = {*self.config.roles, *self.config.specialists, *made}
                more = sum(1 for kept in self.library.roles() if kept["name"] not in known)
                if more:
                    lines.append(
                        f"- and {counted(more, 'role')} of the role library, made for other subforums: search it with "
                        "roles, and hire one by its name, as it is"
                    )
            lines.append("")
            if self.config.specialists:
                offered = set()
                for offer in self.offers():
                    offered.add(offer.model)
                lines.append("Specialists you may hire by name, for the jobs they know, on the models given:")
                for specialist in self.config.specialists.values():
                    on = []
                    for allowed in specialist.models:
                        if allowed in offered:
                            on.append(allowed)
                    where = f"on {', '.join(on)}" if on else "on none of the crew's models"
                    lines.append(f"- {specialist.name} (like {specialist.like}; {where}): {specialist.description}")
                lines.append("")
            if self.config.skills:
                lines.append("Skills, which agents get with their role, and which you may give the agents you hire:")
                for skill in self.config.skills.values():
                    has = f" (for {', '.join(skill.agents)})" if skill.agents else ""
                    lines.append(f"- {skill.name}{has}: {skill.description}")
            if self.library is not None:
                more = sum(1 for kept in self.library.skills() if kept["name"] not in self.config.skills)
                if more:
                    lines.append(
                        f"- and {counted(more, 'skill')} of the skill library, made for other subforums: search it "
                        "with skills, and give one by its name, as it is"
                    )
            if self.config.skills or self.library is not None:
                lines.append("")
        lines.append("Models you may hire agents on:")
        for offer in self.offers():
            model = self.config.models[offer.model]
            if isinstance(model, ClaudeModel):
                why = self.unusable(model)
                where = f"Claude, ${model.input_usd:g} and ${model.output_usd:g} per million tokens in and out" + (
                    f", unusable now: {why}" if why else "")  # fmt: skip
                efforts = "low to max"
            elif isinstance(model, CernModel):
                why = self.unusable(model)
                where = "CERN AI Gateway, free" + (f", unusable now: {why}" if why else "")
                efforts = ", ".join(model.efforts)
            elif self.unusable(model) is not None:
                where = f"local, unusable now: {self.unusable(model)}"
                efforts = ""
            else:
                gpus = sorted(self.free_gpus([model]))
                up, sharers = self.slots_up(model), self.executor.sharers(model.name)
                shared = (
                    f", shared with {sharers - 1} other subforum(s): about {up // sharers} for this one"
                    if sharers > 1 else ""
                )  # fmt: skip
                mine = up // sharers if sharers > 1 else up
                each = seats(model)
                where = f"local, {up} slot(s) running now{shared}" + (
                    f"; it may start on the free GPU of {', '.join(gpus)}, with {each} slot(s) each, which another "
                    f"model may take first: up to {mine + each * len(gpus)} of its agents work at once"
                    if gpus else "")  # fmt: skip
                supply = self.executor.supply() or {}
                cap = (supply.get(model.name) or {}).get("budget")
                if cap is not None:
                    where += (
                        f"; the masters' budget lets at most {cap} of its agents work at once, in all the subforums"
                    )
                efforts = ", ".join(model.efforts)
            if offer.effort:
                effort = f"effort {offer.effort}"
            elif not efforts or (model.effort is None and isinstance(model, LocalModel)):
                effort = "no effort levels"
            else:
                effort = f"effort {efforts}, else {model.effort}" if model.effort else f"effort {efforts}"
            limit = f" of {offer.agents}" if offer.agents is not None else ""
            lines.append(
                f"- {offer.model} ({where}; family {model.family}): {effort}; {self.hired(offer)}{limit} agent(s)"
            )
        agents = self.agents()
        if grouped:
            return "\n".join([*lines, *self.groups(agents)])
        working = {}
        for task in self.board.tasks("working"):
            working[task["id"]] = task
        lines.append(f"\nThe crew: {len(agents)} agent(s).")
        for actor in agents:
            effort = f" at {actor['effort']}" if actor["effort"] else ""
            found = working.get(actor["task"])
            doing = "idle"
            if found is not None:
                doing = f"working on task {task_ref(found['id'])}, turn {found['turns']}, {found['tokens']} tokens: {found['title']}"
            status = f", {actor['status']}" if actor["status"] != "active" else ""
            skills = f"; skills {', '.join(actor['skills'])}" if actor["skills"] else ""
            lines.append(
                f"- {actor['name']}: {actor['role']} on {actor['model']}{effort}{skills}; score {actor['score']:g}{status}; {doing}"
            )
        return "\n".join(lines)

    def groups(self, agents: list[dict[str, Any]]) -> list[str]:
        """Return the crew in a line per role, model, effort and skills, and under it a line of its agents at work,
        with their tasks, and one of the idle ones, with each one's score. Nothing is left out: the crew tool shows the
        same at length.
        """
        if not agents:
            return ["\nThe crew: no agent yet."]
        found: dict[tuple[str, str, str, tuple[str, ...]], list[dict[str, Any]]] = {}
        for actor in agents:
            key = (str(actor["role"]), str(actor["model"]), str(actor["effort"] or ""), tuple(actor["skills"] or []))
            found.setdefault(key, []).append(actor)
        busy = sum(1 for actor in agents if actor["task"] is not None)
        lines = [
            f"\nThe crew: {counted(len(agents), 'agent')}, {busy} at work and {len(agents) - busy} idle. The crew tool "
            "shows what each one works on."
        ]
        for (role, model, effort, skills), members in found.items():
            at = f" at {effort}" if effort else ""
            known = f", skills {', '.join(skills)}" if skills else ""
            lines.append(f"- {counted(len(members), role)} on {model}{at}{known}")
            for state, chosen in (
                ("at work", [actor for actor in members if actor["task"] is not None]),
                ("idle", [actor for actor in members if actor["task"] is None]),
            ):
                if chosen:
                    names = ", ".join(
                        f"{actor['name']} ({task_ref(actor['task']) + ', ' if actor['task'] is not None else ''}"
                        f"score {actor['score']:g}{', ' + actor['status'] if actor['status'] != 'active' else ''})"
                        for actor in chosen
                    )
                    lines.append(f"  {state}: {names}")
        return lines

    def recover(self) -> None:
        """Reopen the tasks a previous hub left working, since their processes are gone: no fault of theirs, so the
        run does not count as a failed one. A job goes on: its process is not the hub's, and the hub watches it again.
        """
        for task in self.board.tasks("working"):
            if task["kind"] != "job":
                self._release(task, "the hub restarted", failed=False)

    # Assignment.

    def tools_of(self, name: str) -> set[str]:
        """Return the tools of agent `name` that not every agent has: the file tools of its role's mode, and those its
        skills give.
        """
        return {*MODE_TOOLS.get(self.spec_of(name).mode, []), *self.skill_tools(name)}

    def lacks(self, name: str, tools: list[str]) -> list[str]:
        """Return those of `tools` that agent `name` lacks."""
        have = self.tools_of(name)
        return [tool for tool in tools if tool not in have]

    def role_for(self, task: dict[str, Any]) -> str | None:
        """Return the role that does `task`: the one it names, else the role that takes the hub's tasks of its kind;
        for a task that needs tools that no agent of that role has, a role whose agents have them and take its kind.
        """
        role = str(task["role"])
        if not (role and (role in self.config.roles or role in self.config.specialists or role in self.made_roles())):
            found = self.role_of_kind(task["kind"])
            if found is None:
                return None
            role = found
        tools = task.get("tools") or []
        if not tools:
            return role
        able = []
        for actor in self.agents():
            base = self.base(str(actor["role"]))
            if actor["status"] == "active" and base is not None and task["kind"] in base.kinds:
                if not self.lacks(str(actor["name"]), tools):
                    able.append(str(actor["role"]))
        return role if role in able or not able else able[0]

    def need_tools(self, task: dict[str, Any]) -> None:
        """Tell the Admin, once, when no agent of the crew has the tools that `task` needs: it waits for one."""
        tools = task.get("tools") or []
        if not tools:
            return
        for actor in self.agents():
            if actor["status"] != "retired" and not self.lacks(str(actor["name"]), tools):
                return
        if any(
            item["kind"] == "tools" and item["subject"].startswith(f"Task {task_ref(task['id'])} ")
            for item in self.board.inbox("admin")
        ):
            return
        skills = [skill.name for skill in self.config.skills.values() if set(tools) & set(skill.tools)]
        hint = f", such as one with the skill {' or '.join(skills)}" if skills else ""
        subject = (
            f"Task {task_ref(task['id'])} needs {', '.join(tools)}, which no agent of the crew has: hire an agent that has "
            f"them{hint}. It waits for one: {task['title']}"
        )
        self.board.raise_item("admin", "tools", subject[: self.settings.title_chars * 2], stakes=2)

    def capacity(self, model: LocalModel) -> int:
        """Return how many requests the servers of `model` can take at once, from the last probe; not on the pcs F9
        AI's masters took out of it.
        """
        return capacity_of(model, self.hosts_report, self.executor.taken_out(), self.settings.skip_hosts)

    def slots_up(self, model: LocalModel) -> int:
        """Return the slots of the servers of `model` that run now, each for its agents_per_slot, from the last probe;
        none before it, nor on a pc F9 AI's masters took out of it.
        """
        out = self.executor.taken_out()
        total = 0
        for host in self.hosts_report:
            for server in host["servers"]:
                if server["name"] == model.name and server["healthy"] and not host["error"]:
                    if not taken_out(out, host["name"], model.name):
                        total += server["capacity"] * model.agents_per_slot
        return total

    def free_gpus(self, models: list[LocalModel]) -> dict[str, list[str]]:
        """Return the pcs whose GPU could start one of `models` now, each with the names of those it could start,
        from the last probe, or before it the config: the GPU runs one of them, so a pc counts once, not once for
        each model.
        """
        found: dict[str, list[str]] = {}
        out = self.executor.taken_out()  # the pcs F9 AI's masters took out of models
        if not self.hosts_report:
            for model in models:
                for name in model.hosts:
                    if name not in self.settings.skip_hosts and not taken_out(out, name, model.name):
                        found.setdefault(name, []).append(model.name)
            return found
        names = {model.name for model in models}
        for host in self.hosts_report:
            if host["error"]:
                continue
            for server in host["servers"]:
                if server["name"] in names and server["usable"] and not server["healthy"]:
                    if not taken_out(out, host["name"], server["name"]):
                        found.setdefault(host["name"], []).append(server["name"])
        return found

    def running(self, model: str) -> int:
        """Return how many tasks run on `model` now."""
        count = 0
        for task in self.board.tasks("working"):
            if task["model"] == model:
                count += 1
        return count

    def unusable(self, model: ClaudeModel | CernModel | LocalModel) -> str | None:
        """Return why agents on `model` cannot work now, None when they can. On the swarm of every user, its runners give
        a Claude or CERN model, on their users' pledges, logins, keys and tunnels, so the pool says: not this machine,
        the daemon's, which reaches CERN on no one's tunnel; and the masters' budget may give a model, a local one too,
        no agent. On a swarm of your own, your accounts give it: a Claude model always, a CERN one while this machine
        has your key and reaches the gateway, and a local one while a pc serves it.
        """
        supply = self.executor.supply()
        if supply is None:
            return ready(self.config.cern, model) if isinstance(model, CernModel) else None
        found = supply.get(model.name) or {}
        if isinstance(model, LocalModel):
            return found.get("why")  # the masters' budget gives it none; the pcs and their slots, the rest says
        if found.get("online"):
            return None
        if not found.get("users"):
            return "nobody pledges it"
        return str(found.get("why") or "no runner of those who pledge it runs now")  # such as no budget for it

    def free(self, model: str, kind: str) -> bool:
        """Return whether a task of `kind` may start on `model` now: a Claude model, a CERN one with its key and the
        way to the gateway, or a local one with a free slot. The crew's work leaves the last slot of a local model
        to the reviews, decisions, plans and summaries, when agents on it take those: they unblock the rest.
        """
        found = self.config.models.get(model)
        if found is None:
            return False  # it left the config: its agents retire once their task is over
        room = None
        if isinstance(found, LocalModel):
            room = self.capacity(found)
            if kind in WORK_KINDS and room > 1 and self.hosts_staff(model):
                room -= 1
        verdict = self.executor.admits(model, room)  # the daemon's pool, shared fairly with the other users
        if verdict is not None:
            return verdict
        if isinstance(found, CernModel):
            return ready(self.config.cern, found) is None
        if isinstance(found, ClaudeModel):
            return True
        return self.running(model) < (room or 0)

    def hosts_staff(self, model: str) -> bool:
        """Return whether agents on `model` review, decide, plan or summarize: of a role that takes no work."""
        for actor in self.agents():
            base = self.base(str(actor["role"]))
            if (
                actor["model"] == model
                and actor["status"] == "active"
                and base is not None
                and "work" not in base.kinds
            ):
                return True
        return False

    def idle(self, role: str) -> list[dict[str, Any]]:
        """Return the idle agents of `role` that may work, in the order of the crew."""
        found = []
        for actor in self.board.actors():
            if actor["role"] == role and actor["status"] == "active" and actor["task"] is None:
                found.append(actor)
        return found

    def pick(
        self,
        role: str,
        family: str | None,
        busy: set[str],
        kind: str,
        unpaid: bool = False,
        tools: list[str] | None = None,
    ) -> tuple[str, str] | None:
        """Return the agent of `role` idle the longest whose model can take a task of `kind` now, and that model;
        none of `busy`, such as the agent whose work a review is about, none that lacks one of `tools`, and if
        `unpaid`, none on a Claude model.

        Every agent of the crew works, whatever its model: a local one needs a free slot, a Claude one none. A
        task about the work of a model of `family`, such as a review, goes to an agent of another family when one
        is free, since another model sees other mistakes, and else to any other agent of the role.
        """
        last = self.board.busy_times()

        # Never busy first, in the order of the crew, then idle the longest.
        def rank(actor: dict[str, Any]) -> float:
            return last.get(actor["name"], 0.0)

        free = []
        for actor in sorted(self.idle(role), key=rank):
            if unpaid and self.costs(actor["model"]):
                continue
            if tools and self.lacks(str(actor["name"]), tools):
                continue
            if actor["name"] not in busy and self.free(actor["model"], kind):
                free.append(actor)
        for actor in free:
            if family is None or self.family(actor["model"]) != family:
                return str(actor["name"]), str(actor["model"])
        return (str(free[0]["name"]), str(free[0]["model"])) if free else None

    def planner(self, busy: set[str]) -> tuple[str, str] | None:
        """Return an agent that does work, idle with nothing to take, and its model, to plan the work of the idle
        agents itself when no planner is free: one on a model that costs nothing first, then idle the longest.
        """
        last = self.board.busy_times()
        found = [actor for actor in self.unoccupied() if actor["name"] not in busy]
        if not found:
            return None
        best = min(
            found,
            key=lambda actor: (self.costs(str(actor["model"])), last.get(actor["name"], 0)),
        )
        return str(best["name"]), str(best["model"])

    def costs(self, model: str) -> bool:
        """Return whether agents on `model` cost money: a Claude model."""
        return isinstance(self.config.models.get(model), ClaudeModel)

    def fallbacks(self, role: str) -> list[str]:
        """Return the roles that a task for `role` falls back to, once it waited `fallback_minutes` with none of its
        own agents free: for a specialist, or a role the Admin made, the role of the config it is like; for a role
        of the config, the specialists and made roles like it, whose agents know as much and more. None with
        `fallback_minutes` 0.
        """
        if not self.settings.fallback_minutes:
            return []
        made = self.made_roles()
        if role in self.config.specialists:
            like = self.config.specialists[role].like
            return [like] if like and like != role else []
        if role in made:
            like = made[role][0]
            return [like] if like and like != role else []
        if role not in self.config.roles:
            return []
        found = [name for name, specialist in self.config.specialists.items() if specialist.like == role]
        return found + [name for name, (like, _) in made.items() if like == role and name not in found]

    def one_role(self) -> str:
        """Return a line that says so when most of the agents that do work share one role, in a crew of `ONE_ROLE`
        of them or more that the Admin hires within a quota: such a role is a generic worker, whatever its name.
        Empty otherwise, and for a crew that its owner picked.
        """
        if self.picked():
            return ""
        counts: dict[str, int] = {}
        for actor in self.agents():
            base = self.base(str(actor["role"]))
            if base is not None and "work" in base.kinds:
                counts[str(actor["role"])] = counts.get(str(actor["role"]), 0) + 1
        total = sum(counts.values())
        if total < ONE_ROLE:
            return ""
        role, most = max(counts.items(), key=lambda item: item[1])
        if 2 * most <= total:
            return ""
        return (
            f"{most} of the {total} agents that do work share one role, {role}: a role that most of the crew shares "
            "is a generic worker under another name. Unless the work is of one kind, split it: a role for each "
            "kind of know-how the work takes, and retire the agents that the new roles replace."
        )

    def staffed(self, role: str) -> bool:
        """Return whether the crew has an agent of `role`, at work or idle."""
        return any(actor["role"] == role for actor in self.agents())

    def waited(self, task: dict[str, Any]) -> bool:
        """Return whether open task `task` waited `fallback_minutes`, so that a role like its own may take it."""
        minutes = self.settings.fallback_minutes
        return bool(minutes) and time.time() - task["updated"] >= minutes * 60

    def preempt(self, role: str, busy: set[str], ended: set[int]) -> None:
        """End a round on the board that keeps a ready task of `role` waiting: the round of an agent of the role,
        or one on the model an idle agent of the role needs a slot of. Work and reviews come before rounds.
        """
        wanted = set()  # the models of the idle agents of the role that may take the task
        for actor in self.idle(role):
            if actor["name"] not in busy:
                wanted.add(actor["model"])
        for task in self.board.tasks("working"):
            if task["kind"] != "discuss" or task["id"] in ended:
                continue
            agent = self.board.actor(task["assignee"])
            if agent is None:
                continue
            if (agent["role"] == role and agent["name"] not in busy) or task["model"] in wanted:
                self.cancel(task["id"], "hub", f"Round task {task_ref(task['id'])} ends: a task of the {role}s waits.")
                ended.add(task["id"])
                return

    def family_of_author(self, task: dict[str, Any]) -> str | None:
        """Return the model family behind the post a review or a decision is about."""
        if task["kind"] not in ("review", "decide") or task["post"] is None:
            return None
        post = self.board.get_post(task["post"])
        if post is None or post["task"] is None:
            return None
        source = self.board.get_task(post["task"])
        return self.family(source["model"]) if source is not None else None

    def family(self, model: str) -> str | None:
        """Return the family of `model`, None when the config does not know it."""
        found = self.config.models.get(model)
        return found.family if found is not None else None

    # The deputy: an agent the Admin hires to accept the routine conclusions, which the hub checks are routine.

    def not_routine(self, conclusion: int) -> str:
        """Return why conclusion `conclusion` is not the deputy's to accept, or "" when it is: undisputed work of a
        task, endorsed by a reviewer, an agent other than its author, and ready, its work merging and
        passing the hub's check against the integration branch as it is now. The rest is the Admin's.
        """
        post = self.board.get_post(conclusion)
        task = self.board.get_task(post["task"]) if post is not None and post["task"] is not None else None
        if post is None or post["type"] != "conclusion" or task is None or task["kind"] not in ("work", "revise"):
            return "it is no conclusion of a task's work"
        if post["verdict"]:
            return f"it is {post['verdict']}"
        endorsed = False
        for reply in self.board.thread(post["thread"]):
            if reply["type"] != "review" or reply["parent"] != conclusion:
                continue
            if reply["review"] in ("challenge", "flag"):
                return f"{reply['author']} {reply['review']}s it in #{reply['id']}"
            if reply["review"] == "endorse" and reply["author"] != post["author"]:
                endorsed = True
        if not endorsed:
            return "no reviewer endorsed it"
        for item in self.board.inbox("admin"):
            if item["post"] == conclusion and item["stakes"] >= 3:
                return f"an urgent item is about it: {item['subject']}"
        known = facts(self.board, self.directory, post)
        if not known["ready"]:
            return CHECK_BEHIND if known["check"] in BEHIND_WORDS else f"its work is not ready: it {known['check']}"
        return ""

    def endorsed(self, conclusion: int, subject: str) -> None:
        """Send endorsed conclusion `conclusion` on: to the deputy when it is routine and the swarm has one, else
        to the Admin, with `subject`. One whose check is behind the integration branch waits for its next check,
        which sends it on.
        """
        deputy = self.role_of_kind("decide")
        why = self.not_routine(conclusion) if deputy is not None else "the swarm has no deputy"
        if not why:
            self.queue_decision(conclusion)
            return
        if why != CHECK_BEHIND:
            self.board.raise_item("admin", "conclusion", subject, stakes=2, post=conclusion)

    def queue_decision(self, conclusion: int) -> None:
        """Give routine conclusion `conclusion` to the deputy, unless it has it already."""
        deputy = self.role_of_kind("decide")
        if deputy is None or any(task["post"] == conclusion for task in self.in_flight("decide")):
            return
        post = self.board.get_post(conclusion)
        title = f"Decide #{conclusion}: {post['title'] if post else ''}"[: self.settings.title_chars]
        # Before new work: what is accepted is merged into the integration branch, where the next tasks start.
        self.board.add_task("hub", title, role=deputy, priority=1, kind="decide", post=conclusion)

    def rechecked(self, conclusion: int) -> None:
        """Send an endorsed conclusion on after a later check of its work: to the deputy when it is routine now, or
        to the Admin when its work now conflicts or fails the check. Its next check decides one that is behind
        again.
        """
        post = self.board.get_post(conclusion)
        if post is None or post["verdict"] or not endorsed_post(self.board, post):
            return
        why = self.not_routine(conclusion) if self.role_of_kind("decide") is not None else "the swarm has no deputy"
        if not why:
            self.queue_decision(conclusion)
            return
        if why == CHECK_BEHIND or not why.startswith("its work is not ready"):
            return  # behind again; or challenged, which the Admin hears of anyway
        if not any(item["post"] == conclusion and item["kind"] == "conclusion" for item in self.board.inbox("admin")):
            subject = f"{post['author']}: {post['title']}; {why}"[: self.settings.title_chars * 2]
            self.board.raise_item("admin", "conclusion", subject, stakes=2, post=conclusion)

    # Subforums: a sub-goal each, led by a lead agent that rolls its team's conclusions up into one.

    def subforums(self) -> dict[str, Any]:
        """Return the subforums of the swarm by name: their sub-goal, lead and state."""
        found: dict[str, Any] = json.loads(self.board.get("subforums") or "{}")
        return found

    # The work as a graph, which the website draws and the planners, the deputy and the Admin read.

    def graph(self) -> WorkGraph:
        """Return the work graph of the subforum, built again only after a write to the board."""
        version = self.board.version
        if self._graph is None or self._graph[0] != version:
            self._graph = (version, work_graph(self.board, self.subforums()))
        return self._graph[1]

    def frontier(self, area: str | None = None, shown: int = SHOWN) -> str:
        """Return the frontier of the work of area `area`, across for the work across areas, or of every area: the
        work ready, blocked, waiting, under way and in review, the latest finished and the loose ends.
        """
        graph = self.graph()
        names = graph.area_names()
        if "" not in names and self.loose_findings(""):  # findings across areas, before any work there
            names = ["", *names]
        if area is not None:
            name = "" if area.strip().lower() in ("", "across", "across areas") else area.strip()
            if name and name not in self.subforums() and name not in names:
                raise BoardError(f"There is no area {area}: name one of {', '.join(n or 'across' for n in names)}.")
            names = [name]
        loose = {name: self.loose_findings(name) for name in names}
        return frontier_text(graph, names, loose, time.time(), shown, self.held())

    def node(self, task: int | None = None, post: int | None = None) -> str:
        """Return the piece of work of task `task` or post `post`, with everything it connects to."""
        return node_text(self.graph(), self.board, task, post, self.held())

    def idle_leads(self) -> list[str]:
        """Return the open subforums whose lead may plan more for idle agents now: the lead is active and has no
        task of its own, and the team still works on the area. One whose work is over rolls it up first.
        """
        working = {
            task["subforum"]
            for task in self.board.tasks()
            if task["kind"] in ("work", "revise") and task["status"] in ("open", "assigned", "working")
        }
        found = []
        for name, forum in self.subforums().items():
            lead = self.board.actor(forum["lead"])
            if forum["state"] != "open" or name not in working or lead is None:
                continue
            if lead["status"] == "active" and lead["task"] is None:
                found.append(name)
        return found

    def free_leads(self, forums: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the active agents that may lead a subforum, such as planners, and lead none of `forums` that is not
        closed, in the order of their hiring.
        """
        busy = {forum["lead"] for forum in forums.values() if forum["state"] != "closed"}
        free = []
        for agent in self.board.actors():
            spec = self.reputation.spec(agent["name"])
            if spec is None or "lead" not in spec.kinds or agent["name"] in busy:
                continue
            if agent["status"] == "active":
                free.append(agent)
        return free

    def hand_over(self, name: str, forum: dict[str, Any], forums: dict[str, Any]) -> bool:
        """Give subforum `name`, whose lead is retired or gone, to a free agent that may lead it, with the tasks its
        lead had not started; or, when none is free, tell the Admin once to hire one. Return whether `forum` changed.
        """
        gone = forum["lead"]
        free = self.free_leads(forums)
        if not free:
            if forum.get("leadless"):
                return False
            forum["leadless"] = True
            subject = f"Subforum {name} has no lead: {gone} left it. Hire a planner, and it leads the subforum."
            self.board.raise_item("admin", "subforum", subject, stakes=2, post=forum["post"])
            return True
        lead = free[0]
        forum.update(lead=lead["name"], leadless=False)
        for task in self.board.tasks():
            if task["subforum"] == name and task["assignee"] == gone and task["status"] in ("open", "assigned"):
                self.board.update_task(task["id"], assignee=lead["name"], status="open")
        why = f"Leads subforum {name} in place of {gone}, who left it: {forum['goal']}"[:300]
        self.board.log("subforum", "hub", lead["name"], why, post=forum["post"])
        return True

    def open_subforums(self) -> list[str]:
        """Return the names of the subforums that are open."""
        return [name for name, forum in self.subforums().items() if forum["state"] == "open"]

    def plan_subforum(self, name: str, why: str) -> int | None:
        """Give the lead of subforum `name` a task to plan its team's work, saying `why`, and return it."""
        forum = self.subforums().get(name)
        lead = self.board.actor(forum["lead"]) if forum is not None else None
        if forum is None or lead is None:
            return None
        detail = (
            f"{why}\nYour sub-goal: {forum['goal']}\nBreak it into tasks for your team: small, each with one goal and "
            "a check that says when it is done, for the role that fits it: a specialist of the crew for work in its "
            "field, else worker. Lay out tasks that wait for each other in one call with plan, a single one with "
            "create_task. Create them as soon as you know them, before you read more: tasks you did not create are "
            "lost when your budget runs out."
        )
        return self.board.add_task(
            "hub", f"Plan subforum {name}", detail, role=str(lead["role"]), priority=1, assignee=forum["lead"],
            kind="lead", subforum=name,
        )  # fmt: skip

    def check_subforums(self) -> None:
        """Keep each subforum moving. When its team's work is over and holds conclusions not rolled up yet, its lead
        rolls them up into one. When it has nothing in progress and nothing new, its lead plans again, once, then the
        Admin hears of it. A roll-up that failed, or was cancelled, opens it again.
        """
        forums = self.subforums()
        changed = False
        wrapping = self.wrapping()
        for name, forum in forums.items():
            if forum["state"] == "closed":
                continue
            lead = self.board.actor(forum["lead"])
            if lead is None or lead["status"] == "retired":  # a subforum keeps a lead, as long as the crew has one
                changed = self.hand_over(name, forum, forums) or changed
                if forum.get("leadless"):
                    continue
            tasks = [task for task in self.board.tasks() if task["subforum"] == name]
            if forum["state"] == "rolling up":
                rollups = sorted((task for task in tasks if task["kind"] == "rollup"), key=lambda task: task["id"])
                if rollups and rollups[-1]["status"] in ("failed", "cancelled"):
                    forum.update(state="open", asked=1)  # the plan below is its lead's one more
                    changed = True
                    why = f"Your roll-up, task {task_ref(rollups[-1]['id'])}, {rollups[-1]['status']}."
                    self.plan_subforum(name, f"{why} Plan the work the sub-goal still needs.")
                continue
            running = ("open", "assigned", "working")
            if any(task["status"] in running and task["kind"] in ("lead", "work", "revise") for task in tasks):
                continue  # its lead plans, or its team works
            team = [
                post for post in self.board.latest_posts("conclusion", limit=300)
                if post["subforum"] == name and post["author"] != forum["lead"] and post["verdict"] != "revised"
            ]  # fmt: skip
            concluded = {post["id"] for post in team}
            # Each conclusion of the team is reviewed and decided as it comes: the roll-up waits for those in hand.
            if any(
                task["kind"] in ("review", "opinion", "decide") and task["post"] in concluded
                and task["status"] in running
                for task in self.board.tasks()
            ):  # fmt: skip
                continue
            if concluded - set(forum.get("rolled", [])):
                lines = []
                for post in team:
                    state = {"accepted": "accepted", "rejected": "rejected", "contested": "challenged"}.get(
                        post["verdict"], "not decided yet"
                    )
                    lines.append(f"- #{post['id']} {post['title']} ({post['author']}, {state})")
                detail = (
                    f"Your sub-goal: {forum['goal']}\nThe conclusions of your team, each decided as it came:\n"
                    + "\n".join(lines)
                    + "\nSum up for the Admin what your area established, with the report tool: the claim for the "
                    "sub-goal, with the evidence, citing the accepted conclusions in refs, and what was rejected or is "
                    "still missing. Report failed if the sub-goal was not met."
                )  # fmt: skip
                lead = self.board.actor(forum["lead"])
                self.board.add_task(
                    "hub", f"Roll up subforum {name}", detail, role=lead["role"] if lead is not None else "",
                    priority=1, assignee=forum["lead"], kind="rollup", subforum=name,
                )  # fmt: skip
                forum.update(state="rolling up", rolled=sorted(concluded), asked=0, stuck=False)
                changed = True
                continue
            if wrapping:
                continue  # no new part of the work starts: the Admin closes the area as it wraps up
            # Nothing in progress, and nothing new to roll up: its lead plans once more, then the Admin decides.
            if not forum.get("asked"):
                forum["asked"] = 1
                changed = True
                self.plan_subforum(name, "Your subforum has no work in progress, and nothing new to roll up.")
            elif not forum.get("stuck"):
                forum["stuck"] = True
                changed = True
                subject = (
                    f"Subforum {name} has no work and nothing to roll up, though its lead planned twice. Close it "
                    "with close_subforum when its part of the goal is done; else add the tasks it lacks, in its "
                    "subforum, or have it planned on a stronger model."
                )
                self.board.raise_item("admin", "subforum", subject, stakes=2, post=forum["post"])
        if changed:
            self.board.set("subforums", json.dumps(forums))

    def waited_for(self) -> set[int]:
        """Return the tasks that other work builds on: those a task that was not cancelled waits for."""
        return {earlier for task in self.board.tasks() if task["status"] != "cancelled" for earlier in task["after"]}

    def ask_check(self, post: dict[str, Any], waited: set[int] | None = None) -> bool:
        """Have another agent check `post`, a finding of the work that other work builds on, as a task waits for the
        task that found it: confirm it, contest it or add to it, with its evidence, in the finding's thread, after the
        work in hand. One check per finding, and at most one waiting or under way per agent that does work. Return
        whether it asked one. A finding that nothing builds on yet gets one once a task comes to wait for its task,
        from `check_findings`; `waited` are the tasks waited for, when the caller has them.
        """
        if post["type"] != "finding" or post["parent"] is not None or post["task"] is None:
            return False
        if self.board.get("finding_checks") == "off":
            return False  # the subforum goes without them: its conclusions are reviewed all the same
        source = self.board.get_task(int(post["task"]))
        role = self.role_of_kind("work")
        if source is None or source["kind"] not in ("work", "revise", "answer") or role is None:
            return False
        if source["id"] not in (self.waited_for() if waited is None else waited):
            return False  # nothing builds on it: its task's conclusion is reviewed, and that is enough
        workers = 0
        for actor in self.agents():
            base = self.base(str(actor["role"]))
            if actor["status"] == "active" and base is not None and "work" in base.kinds:
                workers += 1
        if workers < 2 or len(self.in_flight("check")) >= workers:
            return False  # nobody else to check it, or the checks would crowd out the work
        title = f"Check #{post['id']}: {post['title']}"[: self.settings.title_chars]
        self.board.add_task(
            "hub", title, role=role, priority=3, kind="check", post=post["id"], subforum=post["subforum"]
        )  # fmt: skip
        return True

    def check_findings(self) -> None:
        """Ask the checks of the findings that other work came to build on after they were posted: a task now waits
        for the task that found them, which is still under way. Every FINDINGS_SECONDS, over the latest
        FINDINGS_SCAN findings.
        """
        if self.board.get("status") != "running" or self.board.get("finding_checks") == "off":
            return
        if time.time() - self._findings_checked < FINDINGS_SECONDS:
            return
        self._findings_checked = time.time()
        checked = {task["post"] for task in self.board.tasks() if task["kind"] == "check"}
        waited = self.waited_for()
        for post in self.board.latest_posts("finding", limit=FINDINGS_SCAN):
            if post["id"] in checked or post["state"] != "visible" or post["task"] not in waited:
                continue
            source = self.board.get_task(int(post["task"]))
            if source is None or source["status"] not in ("assigned", "working"):
                continue  # its task concluded: the review of its conclusion checks what it found
            self.ask_check(post, waited)

    def checks_of(self, finding: int) -> list[dict[str, Any]]:
        """Return the checks of finding `finding` that found it held: confirmed, or added to."""
        post = self.board.get_post(finding)
        if post is None or post["type"] != "finding":
            return []
        found = []
        for reply in self.board.thread(post["thread"]):
            task = self.board.get_task(int(reply["task"])) if reply["parent"] == finding and reply["task"] else None
            if task is not None and task["kind"] == "check" and not reply["title"].startswith(CHECK_WORDS["contest"]):
                found.append(reply)
        return found

    def answered(self, post_id: int) -> bool:
        """Return whether post `post_id` has a reply of another than its author."""
        post = self.board.get_post(post_id)
        if post is None:
            return True
        for reply in self.board.thread(post["thread"]):
            if reply["parent"] == post_id and reply["author"] != post["author"]:
                return True
        return False

    def check_questions(self) -> None:
        """Give a question or a blocker of an agent that no other agent answered within `answer_minutes` to an idle
        worker, as a task to answer it or to do what it needs. One task at a time unblocks a task: the blockers its
        runs post meanwhile wait for it, and it answers those it is told of too.
        """
        role = self.role_of_kind("work")
        if role is None or self.board.get("status") != "running":
            return
        blockers = self.board.latest_posts("blocker", limit=100)
        blocked_by = {post["id"]: int(post["task"]) for post in blockers if post["task"] is not None}
        asked = set()
        unblocking: dict[int, list[dict[str, Any]]] = {}  # a blocked task, and the tasks that were to unblock it
        for task in self.board.tasks():
            if task["kind"] == "answer":
                asked.add(task["post"])
                if task["post"] in blocked_by:
                    unblocking.setdefault(blocked_by[task["post"]], []).append(task)
        replied: dict[int, bool] = {}

        def answered(post: dict[str, Any]) -> bool:
            if post["id"] not in replied:
                replied[post["id"]] = any(
                    reply["parent"] == post["id"] and reply["author"] != post["author"]
                    for reply in self.board.thread(post["thread"])
                )
            return replied[post["id"]]

        for question in self.board.latest_posts("question", limit=100) + blockers:
            if question["id"] in asked or question["state"] != "visible":
                continue
            if time.time() - question["created"] < self.settings.answer_minutes * 60:
                continue
            author = self.board.actor(question["author"])
            if author is None or not author["spec"]:
                continue  # the Admin asks with tasks, and the user's questions are in the Admin's inbox
            if answered(question):
                continue
            blocked = blocked_by.get(question["id"]) if question["type"] == "blocker" else None
            if blocked is not None:
                tried = unblocking.get(blocked, [])
                if any(task["status"] in ("open", "assigned", "working") for task in tried):
                    continue  # one task unblocks it at a time, and the blockers it was not told of wait for its end
                if any(task["status"] != "cancelled" and task["created"] > question["created"] for task in tried):
                    continue  # a task made after it was to unblock the same task, and was told of it
                over = self.board.get_task(blocked)
                if over is not None and over["status"] in ("done", "cancelled"):
                    continue  # the task it blocked is over
            if question["type"] == "blocker":
                detail = (
                    f"{question['author']} is blocked, #{question['id']}, and no agent helped. Find or do what it "
                    "needs: read the board, the code and the data, and run what you need. Then answer in its thread."
                )
                others = [
                    f"#{post['id']}"
                    for post in blockers
                    if blocked is not None and post["id"] != question["id"] and blocked_by.get(post["id"]) == blocked
                    and post["state"] == "visible" and not answered(post)
                ]  # fmt: skip
                if others:
                    detail += (
                        f" Task {task_ref(blocked)} posted these blockers too: {', '.join(others)}. Answer each in its "
                        "thread with what you found, as they say the same need or what changed since."
                    )
                if blocked is not None:
                    unblocking.setdefault(blocked, []).append({"status": "open", "created": time.time()})
                title = f"Unblock #{question['id']}: {question['title']}"[: self.settings.title_chars]
            else:
                detail = (
                    f"{question['author']} asked #{question['id']}, and no agent answered. Answer it with what you know "
                    "or can find out: read the board, the code and the data, and run what you need."
                )
                title = f"Answer #{question['id']}: {question['title']}"[: self.settings.title_chars]
            self.board.add_task(
                "hub", title, detail, role=role, priority=2, kind="answer", post=question["id"],
                subforum=question["subforum"],
            )  # fmt: skip

    def revise(self, conclusion: int, why: str, summary: str) -> bool:
        """Give conclusion `conclusion` back to its role, to fix or to defend, for `why`, a challenge of a reviewer
        or the hub's check, and return whether it went; `summary` says why in a few words, for the log.

        It goes back once: a revision, a roll-up, and work that no hired agent can do go on up.
        """
        post = self.board.get_post(conclusion)
        task = self.board.get_task(post["task"]) if post is not None and post["task"] else None
        if post is None or task is None or task["kind"] != "work":
            return False
        role = self.role_for(task)
        if role is None or not any(actor["role"] == role for actor in self.agents()):
            return False
        detail = (
            f"Conclusion #{conclusion} of task {task_ref(task['id'])} ({task['title']}) goes back to be fixed. {why}\n\n"
            "Read the conclusion and its thread with board_read. Fix the work and report done with the revised "
            "conclusion, or report holds with the evidence that it is right as it is, or failed if it cannot be fixed."
        )
        title = f"Fix #{conclusion}: {post['title']}"[: self.settings.title_chars]
        self.board.add_task(
            "hub", title, detail, role=role, priority=1, parent=task["id"], subforum=task["subforum"], kind="revise",
            post=conclusion, closes=task["closes"],
        )  # fmt: skip
        self.board.log("revise", "hub", post["author"], f"#{conclusion} goes back to be fixed: {summary}")
        return True

    def forward(self, task: dict[str, Any], conclusion: int) -> None:
        """Send conclusion `conclusion` of `task` on: to its review, else to the Admin. One of a subforum's team too:
        each conclusion is decided as it comes, and the lead's roll-up sums up the decided work.
        """
        if self.ask_review(task, conclusion):
            return
        post = self.board.get_post(conclusion)
        if post is not None:
            self.board.raise_item(
                "admin", "conclusion", f"{post['author']}: {post['title']}", stakes=2, post=conclusion
            )

    def drop_reviews(
        self, conclusion: int, reason: str, kinds: tuple[str, ...] = ("review", "opinion"), keep: str = ""
    ) -> None:
        """Cancel the tasks of `kinds` about conclusion `conclusion` that are not over, for `reason`: it was decided
        or replaced, so they would judge what is judged already. The task of agent `keep`, the decider, stays.
        """
        for task in self.board.tasks():
            if (
                task["post"] == conclusion
                and task["kind"] in kinds
                and task["status"] in ("open", "assigned", "working")
                and (not keep or task["assignee"] != keep)
            ):
                self.cancel(task["id"], "hub", f"Task {task_ref(task['id'])} is over: {reason}")

    def in_flight(self, kind: str) -> list[dict[str, Any]]:
        """Return the tasks of `kind` that are open or being worked on."""
        found = []
        for task in self.board.tasks():
            if task["kind"] == kind and task["status"] in ("open", "assigned", "working"):
                found.append(task)
        return found

    def dispatch(self, title: str, detail: str = "", post: int | None = None) -> int | None:
        """Queue a planning task, when the swarm has a planner, and return it. When none of its planners can take it,
        an idle agent with nothing to take plans instead.
        """
        role = self.role_of_kind("dispatch")
        if role is None:
            return None
        self.board.set("last_dispatch", str(time.time()))
        self.board.set("plan_mark", str(self.news_mark()))
        return self.board.add_task("hub", title, detail, role=role, priority=1, kind="dispatch", post=post)

    def brief(self, detail: str) -> int | None:
        """Queue the Admin's briefing for the role that briefs it, the scribe, when the swarm has one; return the task."""
        role = self.role_of_kind("brief")
        if role is None:
            return None
        return self.board.add_task("hub", "Brief the Admin", detail, role=role, priority=1, kind="brief")

    def cancel(self, task_id: int, by: str, reason: str) -> None:
        """Cancel a task that is not over: its agent stops before its next turn."""
        task = self.board.get_task(task_id)
        if task is None:
            raise BoardError(f"There is no task {task_id}.")
        if task["status"] in ("done", "failed", "cancelled"):
            raise BoardError(f"Task {task_ref(task_id)} is {task['status']} already.")
        self.board.update_task(task_id, status="cancelled")
        self.board.log("cancel", by, task["assignee"] or "hub", reason or f"Task {task_ref(task_id)} cancelled")

    def draft(self, kind: str, guidance: str = "") -> int | None:
        """Queue the scribe's draft of the final report or of a checkpoint, and return it; one at a time. Its
        material lists the conclusions the newest first, so that what does not fit in MATERIAL_CHARS is the oldest,
        and says how many it leaves out.
        """
        scribe = self.role_of_kind("summary")
        if scribe is None:
            return None
        for task in self.in_flight(kind):
            return int(task["id"])
        board = self.board
        accepted = []
        rejected = []
        for post in board.latest_posts("conclusion", limit=500):  # the newest first
            if post["verdict"] == "accepted":
                accepted.append(
                    f"- #{post['id']} {post['title']} ({post['author']}): {' '.join(post['body'].split())[:400]}"
                )
            elif post["verdict"] == "rejected":
                rejected.append(f"- #{post['id']} {post['title']}")
        open_tasks = []
        for task in board.tasks():
            if task["kind"] == "work" and task["status"] in ("open", "assigned", "working", "review"):
                open_tasks.append(f"- task {task_ref(task['id'])} {task['status']}: {task['title']}")
        if kind == "report":
            title = "Draft the final report"
            ask = (
                "Write the final report of the swarm, for the user: the goal; what the swarm established, citing "
                "the conclusions as #id; where the work is, with its branches; what failed or is still open. Short "
                f"paragraphs and lists, at most {board.body_chars * 4} characters."
            )
        else:
            title = "Write a checkpoint"
            ask = (
                "Write the checkpoint the swarm continues from: what is established, citing the conclusions as #id; "
                f"what is open; and the plan from here. At most {board.body_chars * 2} characters."
            )
        closed = table(board)
        if closed and kind == "report":
            ask += " Include the closure table of the review comments below as it is, one row per comment."
        if guidance.strip():
            ask += f"\nThe Admin asks: {guidance.strip()}"
        goal = board.get("goal")
        if len(goal) > self.settings.admin_body_chars:  # a goal has no limit: the material keeps room for the rest
            goal = (
                f"{goal[: self.settings.admin_body_chars]} ... (the whole goal: board_read #{board.get('goal_post')})"
            )
        material = [f"The goal: {goal}"]
        if closed:
            material += ["", "The review comments, and how each was closed, from the hub's ledger:", closed]
        head = f"{ask}\n\n" + "\n".join(material)
        room = MATERIAL_CHARS - len(head)  # the short lists first, so that the conclusions take the rest
        still = listed("Work still open:", open_tasks, room // 6, "more open tasks")
        lost = listed("Rejected conclusions:", rejected, room // 6, "older rejected conclusions")
        kept = listed(
            "Accepted conclusions, the knowledge base, the newest first:",
            accepted,
            room - len(still) - len(lost) - 6,
            "older accepted conclusions",
        )
        detail = f"{head}\n\n{kept}\n\n{lost}\n\n{still}"
        if len(detail) > MATERIAL_CHARS:  # the goal and the comments alone are longer
            detail = detail[: MATERIAL_CHARS - 40] + "\n[material cut short]"
        return board.add_task("hub", title, detail, role=scribe, priority=1, kind=kind)

    def unoccupied(self) -> list[dict[str, Any]]:
        """Return the idle agents that do work and have nothing to take: their model could start a task now, and
        no ready open task waits for them, of their role or of one that falls back to theirs.
        """
        found = []
        for actor in self.agents():
            base = self.base(str(actor["role"]))
            if base is None or "work" not in base.kinds or actor["task"] is not None:
                continue
            if actor["status"] != "active" or not self.free(actor["model"], "work"):
                continue
            found.append(actor)
        names = {actor["name"] for actor in found}
        taking = self.share(self.ready_roles(), lambda actor: actor["name"] in names)[1]  # they take one next round
        return [actor for actor in found if actor["name"] not in taking]

    def ready_roles(self) -> dict[str, int]:
        """Return how many open tasks of each role are ready to start: all they wait for reported."""
        ready: dict[str, int] = {}
        for task in self.board.tasks("open"):
            role = self.role_for(task)
            if role is not None and self.ready(task) and task["kind"] != "check":  # a check is no work to plan around
                ready[role] = ready.get(role, 0) + 1
        return ready

    def spare(self) -> list[dict[str, Any]]:
        """Return the agents that do work and have nothing to do: idle, or on a round of the board or answers to
        messages, which give way to any task; less those that take a ready task at the next round.
        """
        found = []
        for actor in self.agents():
            base = self.base(str(actor["role"]))
            if base is None or "work" not in base.kinds or actor["status"] != "active":
                continue
            if actor["task"] is not None:
                task = self.board.get_task(int(actor["task"]))
                if task is None or task["kind"] not in ("discuss", "reply"):
                    continue
            found.append(actor)
        names = {actor["name"] for actor in found}
        taking = self.share(self.ready_roles(), lambda actor: actor["name"] in names)[1]
        return [actor for actor in found if actor["name"] not in taking]

    def share(self, ready: dict[str, int], can: Callable[[dict[str, Any]], bool]) -> tuple[dict[str, int], set[str]]:
        """Match ready tasks, counted by role in `ready`, with the idle agents for which `can` holds, as the hub
        gives tasks out: to the agents of their role first, then to those of the roles they fall back to, see
        `fallbacks`. Return the tasks left over, by role, and the names of the agents matched.
        """
        left = dict(ready)
        taken: set[str] = set()

        def take(wanted: str, role: str) -> None:
            unpaid = role != wanted and wanted in self.config.roles and self.staffed(wanted)  # as `schedule` gives them
            for actor in self.idle(role):
                if not left[wanted]:
                    return
                if actor["name"] in taken or (unpaid and self.costs(actor["model"])) or not can(actor):
                    continue
                taken.add(actor["name"])
                left[wanted] -= 1

        for role in left:
            take(role, role)
        for role in left:
            for like in self.fallbacks(role):
                take(role, like)
        return {role: count for role, count in left.items() if count}, taken

    def at_work(self) -> bool:
        """Return whether an agent that does work has a task other than a round on the board or answers to
        messages: work that the plans, the leads or the Admin gave it.
        """
        for actor in self.agents():
            base = self.base(str(actor["role"]))
            if base is None or "work" not in base.kinds or actor["task"] is None:
                continue
            task = self.board.get_task(int(actor["task"]))
            if task is not None and task["kind"] not in SHORT_KINDS:
                return True
        return False

    def loose_findings(self, subforum: str | None = None, since: float = 0.0) -> list[str]:
        """Return the findings on the board, newest first, as lines, that no task names in its title or detail and
        no post cites: the work they may call for is not planned yet. Those of `subforum` alone, when given, and
        those posted after `since` alone.
        """
        named = " ".join(f"{task['title']} {task['detail']}" for task in self.board.tasks())
        posts = self.board.latest_posts(limit=LOOSE_SCAN)
        cited = {ref for post in posts for ref in post["refs"]}
        lines = []
        for post in posts:
            if post["type"] != "finding" or post["state"] != "visible" or post["id"] in cited:
                continue
            if (subforum is not None and post["subforum"] != subforum) or post["created"] <= since:
                continue
            if re.search(rf"#{post['id']}(?!\d)", named):
                continue
            lines.append(f"- #{post['id']} {post['title']} (by {post['author']})")
        return lines

    def news_mark(self) -> int:
        """Return the newest post that may call for new work: a new finding, question, blocker or proposal, not a
        reply in a thread; a conclusion that no other work waits for, or the decision on one; 0 for none. Other work
        that waits for a conclusion is what follows it, planned already: in a pipeline, where a result lands every
        few minutes, those would have the agents whose work is done planned for again and again.
        """
        graph = self.graph()
        waited = {  # the pieces of work that other work waits for
            graph.piece_of.get(earlier, earlier)
            for task in graph.tasks.values()
            if task["status"] not in ("failed", "cancelled")
            for earlier in task["after"]
        }

        def followed(post: dict[str, Any] | None) -> bool:
            """Return whether `post` is a conclusion that other work waits for."""
            if post is None or post["type"] != "conclusion" or post["task"] is None:
                return False
            return graph.piece_of.get(post["task"], post["task"]) in waited

        for post in self.board.latest_posts(limit=50):
            if post["type"] not in NEWS_TYPES:
                continue
            if post["type"] == "decision":
                if post["parent"] is not None and followed(self.board.get_post(post["parent"])):
                    continue
            elif post["parent"] is not None or followed(post):
                continue
            return int(post["id"])
        return 0

    def wrapping(self) -> bool:
        """Return whether the subforum wraps up: the wrap-up share of its time limit is used, or the limit itself."""
        return time_left(self.board)["phase"] in ("wrap", "over")

    def work_left(self) -> bool:
        """Return whether work keeps the goal open: a task of DONE_KINDS waits, runs or is in review."""
        return any(task["kind"] in DONE_KINDS and task["status"] in LEFT_STATES for task in self.board.tasks())

    def last_work(self) -> float:
        """Return when a task of DONE_KINDS last changed, or a conclusion was last accepted; 0 for neither."""
        changed = [float(task["updated"]) for task in self.board.tasks() if task["kind"] in DONE_KINDS]
        return max([*changed, self.board.event_time("accept")])

    def keep_busy(self) -> None:
        """Keep the agents that do work busy. Those with nothing to take get tasks planned for them after
        PLAN_GRACE, so that the Admin's hires, subforums and tasks come first; again `dispatch_minutes` after the
        last plan once the board has news that may call for work, such as a finding or a decision; and without
        news, less and less often while the plans leave them idle. An agent whose role has open work that waits for
        tasks under way is not idle: that work is its, once they report. The leads of the open subforums plan them
        first, each for its area, else a planner; never while a lead plans, whose tasks are on their way. Nor while
        the work waits for tasks under way: those of the Admin's hold, until their results are decided, or those
        that all the open work waits for, whose plan is laid: work made up to fill idle agents only costs its
        reviews. Nor while the hub's item that no work is left asks the Admin whether the goal is met: it adds the
        work that is missing. Agents idle for `idle_minutes` raise an item for the Admin, unless the work waits so: the
        whole crew is hired at the start, and waits for its work; nor while the hub's item that no work is left
        waits for it, which asks more. The narrow phase runs few tasks on purpose. From the wrap-up share of the
        time limit nothing is planned, and no item raised: no new part of the work starts, and the Admin wraps up.
        """
        idle = self.idle_agents()
        now = time.time()
        if not idle or self.board.get("phase") == "narrow":
            self.board.set("idle_since", "")
            # Planning starts over from its first, quick round only once the agents stayed at work for a while: an
            # agent that is idle between two tasks does not make the planner plan again at once, nor rounds on
            # the board, which the Admin calls for agents with nothing to do and which give way to any task.
            busy_since = float(self.board.get("busy_since") or 0)
            if not self.at_work():
                self.board.set("busy_since", "")
            elif not busy_since:
                self.board.set("busy_since", str(now))
            elif now - busy_since >= self.settings.dispatch_minutes * 60:
                self.board.set("idle_plans", "0")
            for item in self.board.inbox("admin"):
                if item["kind"] == "idle":  # it is over: the agents have work again
                    self.board.resolve(item["id"], "The agents have work again.")
            return
        self.board.set("busy_since", "")
        since = float(self.board.get("idle_since") or 0)
        if not since:
            since = now
            self.board.set("idle_since", str(now))
        names = ", ".join(f"{actor['name']} ({actor['role']})" for actor in idle)
        held = self.held_for()
        waits = held or self.plan_waits()
        plans = int(self.board.get("idle_plans") or 0)
        wait = self.settings.dispatch_minutes * 60 * 2 ** min(plans, IDLE_BACKOFF)
        if self.news_mark() > int(self.board.get("plan_mark") or 0):
            wait = self.settings.dispatch_minutes * 60  # the board moved since the last plan: plan again soon
        wrapping = self.wrapping()
        asked = any(item["kind"] == "done" for item in self.board.inbox("admin"))  # the Admin judges the goal met
        due = (
            now - since >= PLAN_GRACE
            and not waits
            and not wrapping
            and not asked
            and not self.in_flight("dispatch")
            and not self.in_flight("lead")
            and now - float(self.board.get("last_dispatch", "0")) >= wait
        )
        forums = self.idle_leads() if due else []
        if forums:
            for name in forums:
                self.plan_subforum(
                    name,
                    f"These agents have nothing to do: {names}. Plan the next tasks of your sub-goal for them, where "
                    "it needs more: a part that no task covers yet, a part split off a big task, or what a finding of "
                    "your area calls for. Work that needs a result in progress waits for it: create it with after. "
                    "When the work of your area only waits for reviews or results in progress, or your sub-goal is "
                    "met, plan nothing, and say so: never make up work to fill an idle agent.",
                )
            self.board.set("last_dispatch", str(now))
            self.board.set("plan_mark", str(self.news_mark()))
            self.board.set("idle_plans", str(plans + 1))
        elif due and self.role_of_kind("tend") is None:  # a gardener gives idle agents work as it tends the graph
            planned = self.dispatch(
                "Plan tasks for the idle agents",
                f"These agents have nothing to do: {names}. Plan a small task for each, for its role, toward the "
                "goal, where there is such work: what a finding that no task takes up yet calls for, a part of the "
                "work that no task covers yet, a part split off a big task, or the next step that builds on accepted "
                "work. Never a task that only reviews, checks or "
                "reruns work that is done: the reviewers and the hub's check do that. Work that needs a result in "
                "progress waits for it: create it with after. When all the work left for a role waits for reviews, "
                "decisions or results in progress, plan nothing for it, and say so: never make up work to fill an "
                "idle agent, which only costs its reviews. When the goal is met, plan nothing, and say so: the Admin "
                "wraps up." + (" Put each task in the subforum of its area." if self.open_subforums() else ""),
            )
            if planned is not None:
                self.board.set("idle_plans", str(plans + 1))
        if self.settings.idle_minutes and now - since >= self.settings.idle_minutes * 60 and not waits and not wrapping:
            open_items = [item for item in self.board.inbox("admin") if item["kind"] in ("idle", "done")]
            if not open_items:
                minutes = int((now - since) / 60)
                self.board.raise_item(
                    "admin", "idle",
                    f"{len(idle)} agents have had nothing to do for {minutes} minutes: {names}; {self.open_work()}. "
                    + (
                        "Add tasks only for a part of the goal that no task covers yet, or have the big ones split: "
                        "the owner picked the crew."
                        if self.picked()
                        else "Retire the agents the work cannot use, and add tasks only for a part of the goal that no "
                        "task covers yet, or have the big ones split."
                    )
                    + " Never work made up to keep them busy: once the goal is met, wrap up.",
                    stakes=URGENT,  # the Admin wakes at once: every minute of an idle crew is lost
                )  # fmt: skip
                self.board.set("idle_since", str(now))  # the next item after as long again

    def held_up(self) -> dict[int, dict[str, Any]]:
        """Return the tasks that hold open work up while agents that could take it have nothing to do, by number:
        each with the open tasks behind it (`tasks`), those of them that wait for nothing else, which a part of its
        result handed on starts (`alone`), and the names of those agents (`agents`), at most one for each of those
        tasks. An agent could take a task of its role, or one whose role falls back to its own (`fallbacks`).
        """
        graph = self.graph()
        behind = graph.gates()
        if not behind:
            return {}
        spare = self.spare()
        found: dict[int, dict[str, Any]] = {}
        for gate, numbers in behind.items():
            wanted: dict[str, int] = {}
            for number in numbers:
                role = self.role_for(graph.tasks[number])
                if role is not None:
                    wanted[role] = wanted.get(role, 0) + 1
            agents: list[str] = []
            for role, count in wanted.items():
                able = {role, *self.fallbacks(role)}
                for actor in spare:
                    if count and actor["role"] in able and actor["name"] not in agents:
                        agents.append(str(actor["name"]))
                        count -= 1
            if not agents:
                continue
            alone = []
            for number in numbers:
                states = self.input_states(graph.tasks[number])
                if [earlier for earlier, state in states.items() if state != "met"] == [gate]:
                    alone.append(number)
            found[gate] = {"tasks": numbers, "alone": alone, "agents": agents}
        return found

    def held(self) -> dict[int, dict[str, Any]]:
        """Return the tasks that hold work up while agents that could take it have nothing to do, as `check_held`
        last counted them, by number: each with the tasks behind it (`tasks`), those agents (`agents`), since when
        (`since`), the agent-minutes it cost so far (`minutes`), and the re-plan around it (`plan`, `planned`).
        """
        if self._held is None:
            kept = json.loads(self.board.get("held") or "{}")
            self._held = {int(gate): entry for gate, entry in kept.items()}
            self._held_minutes = float(self.board.get("held_minutes") or 0)
        return self._held

    def held_minutes(self) -> float:
        """Return the agent-minutes that agents that could have worked waited for tasks under way, so far."""
        self.held()
        return self._held_minutes

    def check_held(self) -> None:
        """Count what the waits of the open work cost, and have a plan that holds agents idle re-formed.

        For each task that holds open work up while agents that could take it have nothing to do, see `held_up`,
        the hub counts the agent-minutes, and the whole subforum's, in which each agent counts once. Once a task held
        at least `replan_agents` of them for `replan_minutes`, the lead of the work's area, else a planner, re-forms
        the plan around it and the tasks that hold the same work up: once. When they still hold it up
        `replan_minutes` after that plan ended, the Admin hears of it. A task that stops holding work up leaves its
        count in the log. Nothing is counted while the subforum does not run, and nothing planned while it wraps up.
        """
        now = time.time()
        if self.board.get("status") != "running":
            self._held_at = 0.0
            return
        kept = dict(self.held())  # a new one, swapped in at the end: the website and the agents read the old one
        step = min(now - self._held_at, HELD_STEP) if self._held_at else 0.0
        self._held_at = now
        current = self.held_up()
        changed = False
        idle: set[str] = set()
        for gate, found in current.items():
            entry = kept.get(gate)
            if entry is None:
                entry = kept[gate] = {"since": now, "minutes": 0.0, "plan": 0, "planned": 0.0, "told": False}
                changed = True
            entry["minutes"] = float(entry["minutes"]) + len(found["agents"]) * step / 60
            entry.update(tasks=found["tasks"], alone=found["alone"], agents=found["agents"])
            idle.update(found["agents"])
        for gate in [gate for gate in kept if gate not in current]:
            entry = kept.pop(gate)
            changed = True
            if float(entry["minutes"]) >= 1:
                self.log_held(gate, entry)
        self._held_minutes += len(idle) * step / 60
        if self.settings.replan_minutes and not self.wrapping():
            changed = self.replan_held(kept, now) or changed
        self._held = kept
        if changed or now - self._held_saved >= HELD_SAVE:
            self.board.keep("held", json.dumps({str(gate): entry for gate, entry in kept.items()}))
            self.board.keep("held_minutes", f"{self._held_minutes:.2f}")
            self._held_saved = now

    def log_held(self, gate: int, entry: dict[str, Any]) -> None:
        """Log what task `gate` cost while it held work up, with whoever laid the waits on it, for the corpus."""
        laid: dict[str, int] = {}
        for number in entry.get("tasks") or []:
            task = self.board.get_task(int(number))
            if task is not None:
                laid[str(task["created_by"])] = laid.get(str(task["created_by"]), 0) + 1
        found = self.board.get_task(gate)
        who = ", ".join(f"{name} ({count})" for name, count in sorted(laid.items()))
        self.board.log(
            "held", "hub", str(found["assignee"] or "hub") if found is not None else "hub",
            f"Task {task_ref(gate)} held up {numbers_text(entry.get('tasks') or [])} while agents that could take "
            f"them had nothing to do: {float(entry['minutes']):.0f} agent-minutes. The waits were laid by {who or 'none'}.",
        )  # fmt: skip

    def replan_held(self, kept: dict[int, dict[str, Any]], now: float) -> bool:
        """Have the plan re-formed around the tasks of `kept` that held work up long enough, see `check_held`, and
        tell the Admin of those still holding it up after their plan; return whether `kept` changed. The tasks that
        hold the same work up are planned around together.
        """
        window = self.settings.replan_minutes * 60
        due = [
            gate for gate, entry in kept.items()
            if now - float(entry["since"]) >= window and len(entry["agents"]) >= self.settings.replan_agents
        ]  # fmt: skip
        changed = False
        gardener = self.role_of_kind("tend") is not None  # it re-forms the plan as it tends the graph
        for group in held_groups(due, kept):
            if gardener:
                held = max(now - float(kept[gate]["since"]) for gate in group)
                if held < GARDENER_WINDOWS * window or all(kept[gate]["told"] for gate in group):
                    continue
                for gate in group:
                    kept[gate]["told"] = True
                changed = True
                behind = sorted({int(number) for gate in group for number in kept[gate]["tasks"]})
                agents = sorted({str(name) for gate in group for name in kept[gate]["agents"]})
                self.board.raise_item(
                    "admin", "held",
                    f"{numbers_text(group)} still hold up {numbers_text(behind)}, though the gardener tends the graph, "
                    f"while {counted(len(agents), 'agent')} that could take that work have nothing to do: "
                    f"{', '.join(agents)}."[: self.settings.title_chars * 3]
                    + " Split what is left of them into tasks, rewire the waits that keep only an order, or add work "
                    "that needs nothing from them.",
                )  # fmt: skip
                continue
            plans = [self.board.get_task(int(kept[gate]["plan"])) for gate in group if kept[gate]["plan"]]
            if any(plan is not None and plan["status"] in ("open", "assigned", "working") for plan in plans):
                continue  # the plan is on its way
            names = numbers_text(group)
            behind = sorted({int(number) for gate in group for number in kept[gate]["tasks"]})
            agents = sorted({str(name) for gate in group for name in kept[gate]["agents"]})
            minutes = max(float(kept[gate]["minutes"]) for gate in group)  # they hold the same agents up
            if plans or any(kept[gate]["planned"] for gate in group):
                ended = max([float(plan["updated"]) for plan in plans if plan is not None], default=0.0)
                if now - ended < window or all(kept[gate]["told"] for gate in group):
                    continue
                for gate in group:
                    kept[gate]["told"] = True
                changed = True
                self.board.raise_item(
                    "admin", "held",
                    f"{names} still hold up {numbers_text(behind)} after the plan around them, while "
                    f"{counted(len(agents), 'agent')} that could take that work have nothing to do: "
                    f"{', '.join(agents)}; {minutes:.0f} agent-minutes so far."[: self.settings.title_chars * 3]
                    + " Split what is left of them into tasks, rewire the waits that keep only an order, or add work "
                    "that needs nothing from them.",
                )  # fmt: skip
                continue
            areas = set()
            for number in behind:
                found = self.board.get_task(number)
                if found is not None:
                    areas.add(str(found["subforum"]))
            why = self.replan_text(group, behind, agents, minutes)
            title = f"Re-plan around {names}: {len(behind)} tasks wait while {len(agents)} agents idle"
            planned = self.plan_subforum(areas.pop(), why) if len(areas) == 1 and "" not in areas else None
            if planned is None:
                planned = self.dispatch(title[: self.settings.title_chars], why)
            for gate in group:
                kept[gate].update(plan=planned or 0, planned=now, told=planned is None)
            changed = True
            if planned is None:
                self.board.raise_item("admin", "held", why[: self.settings.title_chars * 4])
            else:
                self.board.log("replan", "hub", "swarm", f"{title}: task {task_ref(planned)} re-forms the plan.")
        return changed

    def replan_text(self, group: list[int], behind: list[int], agents: list[str], minutes: float) -> str:
        """Return what a planner reads to re-form the plan around the tasks `group`, which hold up the tasks `behind`
        while `agents` that could take them have nothing to do, at a cost of `minutes` agent-minutes so far.
        """
        lines = []
        for gate in group:
            task = self.board.get_task(gate)
            if task is None:
                continue
            who = task["assignee"] if task["assignee"] and task["status"] != "open" else "no agent yet"
            lines.append(f"- {task_ref(gate)} {task['title']} ({task['status']}, {who})")
        return (
            f"Open work waits for the tasks below, {numbers_text(behind)}, while {counted(len(agents), 'agent')} that "
            f"could take it have nothing to do: {', '.join(agents)}. The waits have cost {minutes:.0f} agent-minutes "
            "so far.\n" + "\n".join(lines) + "\nRe-form the plan so that they work, in this order:\n"
            "1. Split what is left of the tasks above into tasks for them, and tell the agent on each, with message "
            "to its task, such as t12, which part you split off, so that it leaves that part to them; or ask it to "
            "release to the waiting tasks the parts of its result they need as soon as it has them.\n"
            "2. Rewire the waits that only keep an order or keep two tasks off the same things, and use nothing of "
            "the result, such as those of a part whose detail names its own items.\n"
            "3. Create work of the goal that needs nothing from the tasks above.\n"
            "graph_node of each shows what it does and what waits for it. Never make up work to fill idle agents: "
            "when the work truly needs the whole result, plan nothing, and say why."
        )

    def held_hint(self, task: dict[str, Any], turns: int) -> list[str]:
        """Return the news for the agent of `task` that work waits for its task alone while agents that could take
        that work have nothing to do: at its first turn after that began, then every HELD_EVERY turns while it lasts.
        Work that waits for other tasks too, such as a count after all of them, it does not hear of: a part of its
        result starts nothing there.
        """
        entry = self.held().get(int(task["id"]))
        if entry is None or not entry.get("alone"):
            return []
        key = f"held_told:{task['id']}"
        told = self.board.get(key)
        if told and 0 <= turns - int(told) < HELD_EVERY:
            return []
        self.board.keep(key, str(turns))
        agents, alone = entry["agents"], entry["alone"]
        return [
            f"[hub] {counted(len(alone), 'task')} {'waits' if len(alone) == 1 else 'wait'} for your task alone, "
            f"{numbers_text(alone)}, while {counted(len(agents), 'agent')} that could take "
            f"{'it' if len(alone) == 1 else 'them'} {'has' if len(agents) == 1 else 'have'} nothing to do: "
            f"{', '.join(agents)}. Hand them what you can as soon as you can: release to each the part of your result "
            "it needs, such as its list of items, and it starts on it; or split parts of your task off for them with "
            "split_task, each with its own items, for their role."
        ]

    def proposal(self, task_id: int) -> dict[str, Any] | None:
        """Return what the hub keeps of follow-up `task_id`, which an agent proposed: who (`by`), from which task
        (`from`), the task it reads like (`like`, 0 for none) and its `state`: proposed, started at once, accepted or
        dropped. None for a task that no agent proposed.
        """
        kept = self.board.get(f"proposal:{task_id}")
        return json.loads(kept) if kept else None

    def mark_proposal(self, task_id: int, **fields: Any) -> None:
        """Keep `fields` of follow-up `task_id`, which an agent proposed, see `proposal`."""
        self.board.keep(f"proposal:{task_id}", json.dumps({**(self.proposal(task_id) or {}), **fields}))

    def proposal_depth(self, task: dict[str, Any]) -> int:
        """Return how many proposals deep `task` is: 0 for a task no agent proposed, 1 for one proposed from such a
        task, 2 for one proposed from that one, and so on.
        """
        depth, seen = 0, set()
        found: dict[str, Any] | None = task
        while found is not None and found["id"] not in seen and self.proposal(int(found["id"])) is not None:
            seen.add(found["id"])
            depth += 1
            found = self.board.get_task(int(found["parent"])) if found["parent"] else None
        return depth

    def check_proposals(self) -> None:
        """Start at once the follow-ups the agents proposed that an agent with nothing to do can take now, of its role
        or of one it falls back to, the oldest first, one agent each: those that read like no task of the subforum,
        wait for nothing still to come, and are at most `proposal_depth` proposals deep. The rest wait for the
        gardener, or a planner. None while the subforum wraps up, when no new part of the work starts.
        """
        if self.board.get("status") != "running" or self.wrapping() or not self.settings.proposal_depth:
            return
        proposals = self.board.tasks("proposed")
        if not proposals:
            return
        spare = self.spare()
        taken: set[str] = set()
        for task in sorted(proposals, key=lambda found: found["id"]):
            role = self.role_for(task)
            kept = self.proposal(int(task["id"])) or {}
            if role is None or kept.get("like") or not self.ready(task):
                continue
            if self.proposal_depth(task) > self.settings.proposal_depth:
                continue
            able = {role, *self.fallbacks(role)}
            agent = None
            for actor in spare:
                if actor["role"] in able and actor["name"] not in taken:
                    agent = actor
                    break
            if agent is None:
                continue
            taken.add(str(agent["name"]))
            self.board.update_task(task["id"], status="open")
            self.mark_proposal(int(task["id"]), state="started")
            self.board.log(
                "propose", "hub", task_ref(task["id"]),
                f"{task['created_by']} proposed it from {task_ref(task['parent'])}; it starts at once, as "
                f"{agent['name']} ({agent['role']}) has nothing to do.",
            )  # fmt: skip

    def check_tend(self) -> None:
        """Have the gardener, when the crew has one, tend the work graph: at most every `tend_minutes`, when something
        changed since its last look that may call for it, see `tend_text`; one tend at a time, and none while the
        subforum wraps up, when no new part of the work starts.
        """
        if not self.settings.tend_minutes or self.board.get("status") != "running" or self.wrapping():
            return
        role = self.role_of_kind("tend")
        if role is None or self.in_flight("tend"):
            return
        now = time.time()
        last = float(self.board.get("tend_at") or 0)
        if now - last < self.settings.tend_minutes * 60 or now - self._tend_checked < TEND_CHECK_SECONDS:
            return
        self._tend_checked = now  # what changed is counted every TEND_CHECK_SECONDS, not at every round of the hub
        seen = json.loads(self.board.get("tend_seen") or "{}")
        found = self.tend_text(last, seen)
        if found is None:
            return
        text, looked = found
        self.board.set("tend_at", str(now))
        self.board.set("tend_seen", json.dumps(looked))
        self.board.add_task("hub", "Tend the work graph", text, role=role, priority=1, kind="tend")

    def tend_text(self, since: float, seen: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
        """Return what the gardener reads to tend the work graph, and what it then has seen, or None when nothing new
        calls for it since its last look, at `since`, after which it had `seen` these: the follow-ups the agents
        proposed that are not started; news on the board, such as a finding no task took up; work that waits for a
        task under way while agents that could take it have nothing to do; and those agents.
        """
        proposals = sorted(self.board.tasks("proposed"), key=lambda task: task["id"])
        held = {gate: entry for gate, entry in self.held().items() if entry["agents"]}
        idle = self.idle_agents()
        mark = self.news_mark()
        numbers = [int(task["id"]) for task in proposals]
        names = sorted(str(actor["name"]) for actor in idle)
        looked: dict[str, Any] = {"proposals": numbers, "held": sorted(held), "idle": names, "mark": mark}
        new = (
            set(numbers) - set(seen.get("proposals") or [])
            or set(held) - set(seen.get("held") or [])
            or set(names) - set(seen.get("idle") or [])
            or mark > int(seen.get("mark") or 0)
        )
        if not new:
            return None
        graph = self.graph()
        when = f", at {time.strftime('%H:%M', time.localtime(since))}" if since else ""
        parts = [
            f"Tend the work graph: what changed since your last look{when}. Your digest has the frontier of all the "
            "work, and graph_node gives a piece of it with what it builds on and what waits for it."
        ]
        if proposals:
            lines = []
            for task in proposals[:TEND_SHOWN]:
                kept = self.proposal(int(task["id"])) or {}
                parent = graph.tasks.get(int(task["parent"])) if task["parent"] else None
                origin = f", from {task_ref(parent['id'])} {parent['title']}" if parent is not None else ""
                like = graph.tasks.get(int(kept.get("like") or 0))
                twin = f"; it reads like {task_ref(like['id'])} [{like['status']}] {like['title']}" if like else ""
                lines.append(
                    f"- {task_ref(task['id'])} [{task['role']}] {task['title']} (by {task['created_by']}{origin}{twin}): "
                    f"{clipped(task['detail'], TEND_DETAIL)}"
                )
            more = f"\n- and {len(proposals) - TEND_SHOWN} more" if len(proposals) > TEND_SHOWN else ""
            parts.append(
                "Proposed by the agents, not started: take up with accept those the goal needs and no task does yet; "
                "drop the rest with why, and with duplicate_of when another task does it.\n" + "\n".join(lines) + more
            )
        loose = self.loose_findings(since=since)
        if loose:
            parts.append(
                "Findings since your last look that no task took up: create the work one calls for, where the goal "
                "needs it.\n" + "\n".join(loose[:TEND_SHOWN])
            )
        stuck = held_lines(graph, held, time.time())
        if stuck:
            parts.append(
                "Held up: work waits for these tasks while agents that could take it have nothing to do. Cut what is "
                "left of such a task into tasks for them, or rewire the waits that keep only an order.\n"
                + "\n".join(stuck[:TEND_SHOWN])
            )
        if idle:
            who = ", ".join(f"{actor['name']} ({actor['role']})" for actor in idle)
            parts.append(f"Agents with nothing to do and no work coming: {who}. Give them real work of the goal, if "
                         "there is some; never made-up work.")  # fmt: skip
        ended = [piece for piece in graph.pieces.values() if piece.phase == "finished" and (piece.ended or 0) > since]
        if ended:
            latest = sorted(ended, key=lambda piece: -(piece.ended or 0))[:TEND_ENDED]
            lines = [f"- {task_ref(piece.task['id'])} {piece.task['title']}: {piece.state}" for piece in latest]
            parts.append(f"Finished since your last look: {len(ended)}, the latest:\n" + "\n".join(lines))
        parts.append(
            "Do what the graph needs now, in one pass, and finish with what you took up, dropped, created and "
            "rewired, and why. When nothing needs doing, do nothing and say so."
        )
        return "\n\n".join(parts), looked

    def idle_agents(self) -> list[dict[str, Any]]:
        """Return the agents that do work and have nothing to take, less as many of each role as its open work that
        waits for results on their way: they get that work then.
        """
        coming = self.coming()
        idle = []
        for actor in self.unoccupied():
            if coming.get(str(actor["role"]), 0) > 0:
                coming[str(actor["role"])] -= 1
            else:
                idle.append(actor)
        return idle

    def coming(self) -> dict[str, int]:
        """Return how many open tasks of each role wait for tasks under way, and for no task that failed: the agents of
        the role get them as the results come, so no plan is made for as many of them meanwhile.
        """
        found: dict[str, int] = {}
        for task in self.board.tasks("open"):
            states = set(self.input_states(task).values())
            if "waiting" in states and "blocked" not in states:
                found[str(task["role"])] = found.get(str(task["role"]), 0) + 1
        return found

    def backlog(self) -> dict[str, int]:
        """Return how many ready open tasks of each role no agent can take now: none of the role is idle, or the
        models of the idle ones have no free slot, nor is one of a role it falls back to, which takes it once it
        waited. The narrow phase holds work tasks back on purpose.
        """
        waiting: dict[str, int] = {}
        narrow = self.board.get("phase") == "narrow"
        for task in self.board.tasks("open"):
            role = self.role_for(task)
            if (
                role is None
                or task["kind"] in SHORT_KINDS
                or (narrow and task["kind"] == "work")
                or not self.ready(task)
            ):
                continue
            waiting[role] = waiting.get(role, 0) + 1

        def can(actor: dict[str, Any]) -> bool:  # its model has a free slot for the tasks of its role
            base = self.base(str(actor["role"]))
            return self.free(actor["model"], base.kinds[0] if base is not None else "work")

        return self.share(waiting, can)[0]

    def room(self) -> list[str]:
        """Return where the crew has room for more agents that would work at once: the local models with free
        slots, and the Claude and CERN models that can be used now, under their cap; then the free GPUs that
        several local models could start, each once, since it runs one of them.

        A local model's free slots are those of its running servers that no agent fills, and of the free GPUs only
        it could start. The agents its running servers cannot hold take the free GPUs that can start it first.
        """
        local: dict[str, LocalModel] = {}  # by name, in the order of the offers, but those the masters' budget stops
        for offer in self.offers():
            model = self.config.models[offer.model]
            if isinstance(model, LocalModel) and self.unusable(model) is None:
                local[model.name] = model
        gpus = self.free_gpus(list(local.values()))
        spare: dict[str, int] = {}
        for model in local.values():
            share = self.slots_up(model) // self.executor.sharers(model.name)  # the slots of other subforums are theirs
            need = sum(1 for actor in self.agents() if actor["model"] == model.name) - share
            for host in [host for host, names in gpus.items() if model.name in names]:
                if need <= 0:
                    break
                del gpus[host]
                need -= seats(model)
            spare[model.name] = max(-need, 0)
        for host, names in list(gpus.items()):
            if len(names) == 1:
                spare[names[0]] += seats(local[names[0]])
                del gpus[host]
        found = []
        for offer in self.offers():
            model = self.config.models[offer.model]
            if self.unusable(model) is not None:
                continue
            if isinstance(model, ClaudeModel | CernModel):
                if offer.agents is None:
                    found.append(
                        f"{offer.model} (no cap{'; it costs money' if isinstance(model, ClaudeModel) else ''})"
                    )
                elif self.hired(offer) < offer.agents:
                    found.append(f"{offer.model} {offer.agents - self.hired(offer)} more agent(s)")
            else:
                free = spare.pop(offer.model, 0)  # once, though several offers may name the model
                if free:
                    found.append(f"{offer.model} {free} free slot(s)")
        for host, names in gpus.items():
            choices = ", ".join(f"{name} ({seats(local[name])} slots)" for name in names)
            found.append(f"a free GPU on {host}, which runs one of {choices}")
        return found

    def ask_to_hire(self) -> None:
        """Raise an item for the Admin to hire when ready tasks waited `backlog_minutes` for an agent that can take
        them, and the crew has room for more; close it once nothing waits.
        """
        waiting = self.backlog()
        open_items = [item for item in self.board.inbox("admin") if item["kind"] == "hire"]
        if self.picked():  # the hub hires a crew its owner picked agent by agent: nothing for the Admin to hire
            for item in open_items:
                self.board.resolve(item["id"], "The owner picked the crew: the hub hires it.")
            return
        if not waiting:
            self.board.set("backlog_since", "")
            for item in open_items:
                self.board.resolve(item["id"], "No ready task waits for an agent any more.")
            return
        now = time.time()
        if not self.board.get("backlog_since"):
            self.board.set("backlog_since", str(now))
        since = float(self.board.get("backlog_since"))
        if open_items or not self.settings.backlog_minutes or now - since < self.settings.backlog_minutes * 60:
            return
        room = self.room()
        if not room:
            return  # every slot and every agent the crew allows works already
        roles = ", ".join(f"{count} for the {plural(role)}" for role, count in sorted(waiting.items()))
        subject = (
            f"{counted(sum(waiting.values()), 'ready task')} wait with no free agent to take them: {roles}. Room to hire: "
            f"{', '.join(room)}. Hire for the roles that wait, as many as the tasks and the room allow."
        )
        self.board.raise_item("admin", "hire", subject[: self.settings.title_chars * 3], stakes=URGENT)  # at once

    def settled(self, task_id: int) -> bool:
        """Return whether task `task_id` is over and its result decided, accepted or not, or it is gone: a task
        whose conclusion waits for its review or its decision is not.
        """
        found = self.board.get_task(task_id)
        return found is None or found["status"] not in ("open", "assigned", "working", "review")

    def held_for(self) -> list[int]:
        """Return the tasks the Admin holds new work for, those of its hold whose results are not decided yet: the
        rest of the work builds on them as accepted. A hold whose tasks are all settled ends, and the log says so.
        """
        hold = json.loads(self.board.get("hold") or "null")
        if not hold:
            return []
        waiting = [number for number in hold["tasks"] if not self.settled(number)]
        if not waiting:
            self.board.set("hold", "")
            ended = ", ".join(task_ref(number) for number in hold["tasks"])
            self.board.log("hold", "hub", "swarm", f"The hold is over: {ended} settled.")
        return waiting

    def plan_waits(self) -> list[int]:
        """Return the tasks that all the open work waits for, when it does: its plan is laid, and idle agents wait
        for those tasks too. None when some open work waits for nothing, or none is open, or some is blocked by a
        task that failed or was cancelled, which no result ends: that work needs a plan.
        """
        waits: set[int] = set()
        for task in self.board.tasks("open"):
            if task["kind"] not in ("work", "revise"):
                continue
            states = self.input_states(task)
            pending = [earlier for earlier, state in states.items() if state == "waiting"]
            if not pending or "blocked" in states.values():
                return []
            waits.update(pending)
        return sorted(waits)

    def open_work(self) -> str:
        """Return what the open tasks wait for, by role: why idle agents have nothing to take. Work that waits for a
        task that failed or was cancelled is blocked, which no end of another task changes.
        """
        waiting: dict[str, int] = {}
        later = blocked = 0
        for task in self.board.tasks("open"):
            role = self.role_for(task)
            if role is None:
                continue
            states = set(self.input_states(task).values())
            if "blocked" in states:
                blocked += 1
            elif "waiting" in states:
                later += 1
            else:
                waiting[role] = waiting.get(role, 0) + 1
        parts = [f"{count} for the {plural(role)}" for role, count in sorted(waiting.items())]
        if later:
            parts.append(f"{later} waiting for other tasks to end")
        if blocked:
            parts.append(f"{blocked} blocked by a failed or cancelled task")
        return f"the open tasks: {', '.join(parts)}" if parts else "no task is open"

    def flag(self, agent: str, task: dict[str, Any], what: str, calls: list[str]) -> None:
        """Queue a task for the role that moderates about what the hub saw `agent` do, one at a time per agent."""
        seen = (
            f"Agent {agent} {what} on task {task_ref(task['id'])} ({task['title']}). Its last tool calls: "
            f"{'; '.join(calls[-3:]) or 'none'}."
        )
        self.moderate(agent, f"Look into {agent}: {what}", seen)

    def flag_score(self, agent: str, score: float) -> None:
        """Queue a task for the role that moderates about the score of `agent`, which fell low, and what made it fall."""
        lines = []
        for event in self.board.events(agent, limit=8):
            if event["delta"]:
                lines.append(f"- {event['kind']} ({event['delta']:+g}) by {event['actor']}: {event['reason'][:160]}")
        seen = f"Agent {agent}'s score fell to {score:g}. Its latest points:\n" + "\n".join(lines or ["- none"])
        self.moderate(agent, f"Look into {agent}: its score fell to {score:g}", seen)

    def moderate(self, agent: str, title: str, seen: str) -> None:
        """Queue a task for the role that moderates, the deputy, about agent `agent`, one at a time per agent: what the
        hub saw, what it may do, and whom it takes the case to when it needs more. No agent looks into its own
        conduct: without another agent of the role, nobody does, as in a crew that has none.
        """
        role = self.role_of_kind("moderate")
        others = [actor for actor in self.agents() if actor["role"] == role and actor["name"] != agent]
        if role is None or not any(actor["status"] != "retired" for actor in others):
            return
        for open_task in self.in_flight("moderate"):
            if open_task["title"].startswith(f"Look into {agent}:"):
                return
        detail = (
            f"{seen}\n\nRead its posts and its record: the leaderboard tool shows every agent's score and the votes "
            "on its posts. Decide, with a reason: nudge it, hide its noise, or mute it for a while; or nothing, when "
            f"it does its work. When it needs more than you may do, such as retiring the agent, {self.escalation()}"
        )
        self.board.add_task("hub", title[: self.settings.title_chars], detail, role=role, priority=2, kind="moderate")

    def escalation(self) -> str:
        """Return whom the agent that moderates takes a case to: the deputy, which takes it on to the Admin, when
        another role decides; else the Admin, as for the deputy itself.
        """
        role = self.role_of_kind("decide")
        for actor in self.agents():
            if role != self.role_of_kind("moderate") and actor["role"] == role and actor["status"] != "retired":
                return (
                    f"message {actor['name']}, the deputy, with what you saw and what you propose; it takes the case "
                    "to the Admin when it needs the Admin."
                )
        return "message admin with what you saw and what you propose."

    def end_narrow(self) -> None:
        """End the narrow phase once the conclusions that wait for a review or a decision are few, at most one per
        agent that reviews: it holds new work back so that the reviews catch up, and held longer, it only idles the
        crew.
        """
        if self.board.get("phase") != "narrow":
            return
        waiting = 0
        for task in self.board.tasks("review"):
            if task["kind"] in ("work", "revise", "rollup"):
                waiting += 1
        role = self.role_of_kind("review")
        reviewers = 0
        for actor in self.agents():
            if actor["role"] == role and actor["status"] == "active":
                reviewers += 1
        if waiting > max(reviewers, 1):
            return
        self.board.set("phase", "wide")
        self.board.log("phase", "hub", "swarm", f"wide: the reviews caught up, {waiting} conclusion(s) wait")

    def schedule(self) -> list[int]:
        """Give open tasks, highest priority first, to idle agents with a free model slot; return the tasks started."""
        if self.board.get("status") != "running":
            return []
        if self.freehand:
            return self.schedule_freehand()
        self.end_narrow()
        started = []
        busy: set[str] = set()
        ended: set[int] = set()  # rounds on the board ended in this pass, for tasks that wait
        working = 0
        for task in self.board.tasks("working"):
            if task["kind"] == "work":
                working += 1
        for task in self.board.tasks("open") + self.board.tasks("assigned"):
            if task["kind"] == "job":
                continue  # the hub watches a job: no agent takes it
            if not self.ready(task):
                continue  # it starts with the results of the tasks it waits for
            if self.still_running(task):
                continue  # a process still ends that removes the worktree this task would use
            if task["kind"] == "check" and task["status"] == "open" and self.answered(int(task["post"])):
                self.cancel(
                    task["id"], "hub", f"Task {task_ref(task['id'])} is over: #{task['post']} has an answer already."
                )
                continue
            role = self.role_for(task)
            if role is None:
                continue
            if (
                task["kind"] == "work"
                and self.board.get("phase") == "narrow"
                and working >= self.settings.narrow_workers
            ):
                continue  # the narrow phase runs few work tasks, while the swarm converges and reviews
            family = self.family_of_author(task)  # a review goes to another family when it can
            choice = None
            if task["status"] == "assigned":
                actor = self.board.actor(task["assignee"])
                if actor is None or actor["status"] == "retired":
                    self.reassign(task)
                    continue
                if self.hand_on(task, actor):
                    task = {**task, "status": "open", "assignee": None}
            if task["status"] == "assigned":
                if (
                    actor is not None
                    and actor["status"] == "active"
                    and actor["task"] is None
                    and actor["name"] not in busy
                    and self.free(actor["model"], task["kind"])
                ):
                    choice = (str(actor["name"]), str(actor["model"]))
                elif actor is not None and actor["task"] is not None and task["kind"] != "discuss":
                    current = self.board.get_task(actor["task"])  # a round of the agent gives way
                    if current is not None and current["kind"] == "discuss" and current["status"] == "working":
                        self.cancel(
                            current["id"],
                            "hub",
                            f"Round task {task_ref(current['id'])} ends: task {task_ref(task['id'])} waits.",
                        )
            else:
                tools = task.get("tools") or []
                choice = self.pick(role, family, busy | self.excluded(task), task["kind"], tools=tools)
                # A task for a role the crew has no agent of, such as a worker's in a crew of specialists, goes at
                # once to the roles like it; else once it waited for its own.
                staffed = self.staffed(role)
                for like in self.fallbacks(role) if choice is None and (not staffed or self.waited(task)) else []:
                    # A specialist on a Claude model takes no routine work while the crew has agents of its role: it
                    # costs money.
                    unpaid = staffed and role in self.config.roles
                    choice = self.pick(like, family, busy | self.excluded(task), task["kind"], unpaid, tools)
                    if choice is not None:
                        minutes = (time.time() - task["updated"]) / 60
                        why = (
                            f"Task {task_ref(task['id'])} waited {minutes:.0f} minutes for a {role}: {choice[0]}, a "
                            f"{like}, takes it."
                            if staffed
                            else f"Task {task_ref(task['id'])} is for a {role}, and the crew has none: {choice[0]}, a "
                            f"{like}, takes it."
                        )
                        self.board.log("fallback", "hub", choice[0], why)
                        break
                if choice is None and task["kind"] == "dispatch":
                    # The idle agents plan their own next tasks rather than wait for a busy planner.
                    choice = self.planner(busy)
                    if choice is not None:
                        why = f"Task {task_ref(task['id'])} found no free planner: {choice[0]} plans the work instead."
                        self.board.log("fallback", "hub", choice[0], why)
                if choice is None and task["kind"] != "discuss":
                    self.preempt(role, busy | self.excluded(task), ended)
            if choice is None:
                continue
            agent, model = choice
            busy.add(agent)
            if task["kind"] == "work":
                working += 1
            self.start(task, agent, model)
            started.append(task["id"])
        self.keep_busy()  # for the agents left with nothing to take
        self.ask_to_hire()  # and for the tasks left with no agent to take them
        return started

    def hand_on(self, task: dict[str, Any], actor: dict[str, Any]) -> bool:
        """Give work task `task` up to any free agent of its role when `actor`, the agent it was given to, is busy
        with another task and it waited `fallback_minutes`: no agent keeps what it learned between tasks, so another
        of the role does it as well. Return whether it was handed on.
        """
        if task["kind"] not in ("work", "revise", "answer") or actor["task"] is None or not self.waited(task):
            return False
        current = self.board.get_task(int(actor["task"]))
        if current is not None and current["kind"] == "discuss":
            return False  # a round gives way to the task
        self.board.update_task(task["id"], status="open", assignee=None)
        minutes = (time.time() - task["updated"]) / 60
        why = f"Task {task_ref(task['id'])} waited {minutes:.0f} minutes for {actor['name']}, busy: any free {task['role']} takes it."
        self.board.log("reassign", "hub", str(actor["name"]), why)
        return True

    def reassign(self, task: dict[str, Any]) -> None:
        """Take `task` from the agent it was given to, which left the crew: a round on the board, or the answers
        to its messages, end with it; other work goes back to its role.
        """
        if task["kind"] in SHORT_KINDS:
            self.cancel(task["id"], "hub", f"Task {task_ref(task['id'])} ends: {task['assignee']} left the crew.")
        else:
            self.board.update_task(task["id"], status="open", assignee=None)

    def schedule_freehand(self) -> list[int]:
        """Start the task of each agent of a freehand subforum that waits for it, once a slot of its model is free,
        and return the tasks started: its Admin starts each agent for a task of its own.
        """
        started = []
        for task in self.board.tasks("assigned"):
            agent = self.board.actor(task["assignee"]) if task["kind"] == "work" and task["assignee"] else None
            if agent is None or agent["status"] == "retired" or agent["task"] is not None:
                continue
            if self.still_running(task) or not self.free(str(agent["model"]), "work"):
                continue
            self.start(task, str(agent["name"]), str(agent["model"]))
            begun = self.board.get_task(task["id"])
            if begun is not None and begun["status"] == "working":  # its runner took it: a run, for the timeline
                said = f"{agent['name']} starts run {task['attempts'] + 1} of it on {agent['model']}."
                self.board.log("run", "hub", task_ref(task["id"]), said)
                started.append(task["id"])
        return started

    def still_running(self, task: dict[str, Any]) -> bool:
        """Return whether a process still runs that removes, when it ends, the worktree `task` would use: that of
        an earlier attempt at it, such as one that reported its task blocked and now cleans up, or for a fix, that
        of the work it fixes, which reported and cleans up.
        """
        holders = [task["id"]]
        if task["kind"] == "revise" and task["parent"]:
            holders.append(task["parent"])
        return any(self.executor.running(task_key(holder)) for holder in holders)

    def ready(self, task: dict[str, Any]) -> bool:
        """Return whether every task `task` waits for reported, or handed it a part of its result with release, so
        that what it builds on is there, decided or not, or is gone. One that failed or was cancelled blocks it:
        `check_blocked` has the work planned again.
        """
        return all(state == "met" for state in self.input_states(task).values())

    def input_states(self, task: dict[str, Any]) -> dict[int, str]:
        """Return how each task that `task` waits for stands for it, by number: met, waiting or blocked, see
        `edge_state`.
        """
        released = set(self.board.releases()) if task["after"] else set()
        return {
            earlier: edge_state(self.board.get_task(earlier), int(task["id"]), released) for earlier in task["after"]
        }

    def check_blocked(self) -> None:
        """Have the work that waits for a failed or cancelled task planned again, once for each such task: by the lead
        of its area, else by a planner, else by the Admin. That work cannot start, as the result it builds on is not
        there; the planner makes the task again and moves what waits onto it with rewire, or rewires it to other work.
        Not while the subforum wraps up, when no new part of the work starts: the Admin's briefing shows it blocked.
        """
        if self.wrapping():
            return
        graph = self.graph()  # built again only after a write: this runs at every round of the hub
        tasks = graph.tasks
        plans = self.blocked_plans()
        blocking: dict[int, list[dict[str, Any]]] = {}  # a failed or cancelled task, and the open tasks waiting for it
        for task in tasks.values():
            if task["status"] != "open":
                continue
            for earlier in task["after"]:
                found = tasks.get(earlier)
                if found is not None and edge_state(found, task["id"], graph.released) == "blocked":
                    blocking.setdefault(earlier, []).append(task)
        changed = False
        for earlier, waiting in sorted(blocking.items()):
            lost = tasks[earlier]
            names = "; ".join(f"{task_ref(task['id'])} {task['title']}" for task in waiting)
            if earlier in plans:  # planned around once: the Admin hears of it when that plan left the work waiting
                planning = tasks.get(plans[earlier]) if plans[earlier] else None
                if planning is None or planning["status"] not in ("done", "failed", "cancelled"):
                    continue  # the plan is on its way, or the Admin has it
                plans[earlier] = 0
                changed = True
                self.board.raise_item(
                    "admin",
                    "blocked",
                    f"Task {task_ref(earlier)} ({lost['title']}) {lost['status']}, and the plan around it, task "
                    f"{task_ref(planning['id'])}, ended {planning['status']} with the work still waiting for it: "
                    f"{names}"[: self.settings.title_chars * 3]
                    + ". Add the task again and move what waits for it onto the new one with rewire, rewire it to "
                    "other work, or cancel what the goal no longer needs with cancel_task.",
                )
                continue
            why = (
                f"Task {task_ref(earlier)} ({lost['title']}) {lost['status']}: its result is not "
                f"there to build on, so the tasks that wait for it cannot start: {names}. Plan around it: create the "
                "task again, smaller or for another role, and move what waits for it onto the new task with rewire; "
                f"or rewire them to other work. graph_node {task_ref(earlier)} shows what happened and what waits for it."
            )
            areas = {str(task["subforum"]) for task in waiting}
            area = areas.pop() if len(areas) == 1 else ""
            planned = self.plan_subforum(area, why) if area else None
            if planned is None:
                planned = self.dispatch(f"Plan around {task_ref(earlier)}, which {lost['status']}", why)
            if planned is None:
                self.board.raise_item("admin", "blocked", why[: self.settings.title_chars * 4])
            plans[earlier] = planned or 0
            changed = True
        if changed:
            self.board.set("blocked_planned", json.dumps({str(earlier): plan for earlier, plan in plans.items()}))

    def blocked_plans(self) -> dict[int, int]:
        """Return each failed or cancelled task that work waited for and that `check_blocked` handled, with the task
        that plans around it; 0 when the Admin has it. A board before these plans kept the tasks alone.
        """
        kept = json.loads(self.board.get("blocked_planned") or "{}")
        if isinstance(kept, list):
            return {int(earlier): 0 for earlier in kept}
        return {int(earlier): int(plan) for earlier, plan in kept.items()}

    def excluded(self, task: dict[str, Any]) -> set[str]:
        """Return the agents that may not take `task`: the one that asked the question an answer is for, the one
        whose conclusion a review, a second opinion or a decision is about, and for a second opinion, the
        reviewers of that conclusion; the one a moderation is about. Any other agent may, of whatever model.
        """
        if task["kind"] == "moderate":  # nor does the agent a moderation is about, which may be of the role
            return {str(task["title"]).removeprefix("Look into ").split(":", 1)[0]}
        post = self.board.get_post(task["post"]) if task["post"] else None
        if post is None or task["kind"] not in ("answer", "review", "opinion", "decide", "check"):
            return set()
        names = {str(post["author"])}
        if task["kind"] == "opinion":
            for reply in self.board.thread(post["thread"]):
                if reply["type"] == "review" and reply["parent"] == post["id"]:
                    names.add(str(reply["author"]))
        return names

    def start(self, task: dict[str, Any], agent: str, model: str) -> None:
        """Start the process of `agent` on `task` with `model`."""
        now = time.time()
        self.board.update_task(
            task["id"], status="working", assignee=agent, model=model, started=now, heartbeat=now,
            attempts=task["attempts"] + 1, turns=0, tokens=0, usd=0.0, calls=[], warned=0,
        )  # fmt: skip
        self.board.set_task(agent, task["id"])
        for other in self.board.tasks("assigned"):
            if other["assignee"] == agent and other["kind"] == "discuss":  # a round is for an idle agent
                self.cancel(
                    other["id"],
                    "hub",
                    f"Round task {task_ref(other['id'])} ends: {agent} took task {task_ref(task['id'])}.",
                )
        log = self.directory / "logs" / f"t{task['id']}-{agent}.log"
        args = [str(self.directory), str(task["id"]), model, str(self.config_file)]
        scratch = scratch_of(self.directory, task["id"])
        scratch.mkdir(parents=True, exist_ok=True)
        # The token goes in the environment, not on the command line, which other users can read. What the agent
        # runs keeps its temporary files in the scratch directory of the task, which goes when the task ends.
        env = {"F9_AI_TOKEN": self.board.token(agent), "TMPDIR": str(scratch)}
        try:
            self.executor.start(task_key(task["id"]), "f9_ai.swarm.member", args, env, log, model=model)
        except RuntimeError as e:  # no runner takes it after all: it waits for the next round
            self.board.set_task(agent, None)
            if self.freehand:  # for its own agent, which the Admin started for it
                self.board.update_task(task["id"], status="assigned", attempts=task["attempts"])
            else:
                self.board.update_task(task["id"], status="open", assignee=None, attempts=task["attempts"])
            self.board.log("retry", "hub", agent, f"Task {task_ref(task['id'])} waits: {e}")

    # Life signs.

    def check(self) -> None:
        """Release the tasks whose process died without a report, or that showed no sign of life for too long, and
        remove the scratch directories of the tasks that are over, in the background.
        """
        now = time.time()
        scratch = self.directory / "scratch"
        for path in sorted(scratch.iterdir()) if scratch.is_dir() else []:
            if path.name.startswith(GONE):
                discard(path)  # what an earlier hub left half deleted
                continue
            task = self.board.get_task(int(path.name[1:])) if path.name[1:].isdigit() else None
            if task is None or task["status"] not in ("assigned", "working"):
                discard(path)
        for key in self.executor.keys():
            task_id = task_of_key(key)
            if task_id is None:
                continue  # not the process of a task, such as the Admin's wake
            task = self.board.get_task(task_id)
            code = self.executor.poll(key)
            if code is None:
                if task is not None and task["status"] == "working":
                    last = task["heartbeat"] or task["started"] or now
                    if now - last > self.settings.stall_minutes * 60:
                        self.executor.kill(key)
                        self.executor.forget(key)
                        self._release(task, f"it showed no sign of life for {self.settings.stall_minutes:g} minutes")
                continue
            self.executor.forget(key)
            if task is not None and task["status"] == "working" and code == LIMIT_EXIT:
                # Its Claude login met a limit, no fault of the task's: its subscription spent, and Anthropic refused
                # more or the session paid what it might on top. On the pool the login takes agents only on extra
                # usage until the limit resets, and the task waits for one; else each run would meet it, and count.
                self._release(task, "its Claude login met a limit", failed=not self.executor.shared)
            elif task is not None and task["status"] == "working":
                self._release(task, f"its process ended with code {code} before it reported")
            elif task is not None and task["status"] == "cancelled" and task["assignee"]:
                agent = self.board.actor(task["assignee"])
                if agent is not None and agent["task"] == task_id:
                    self.board.set_task(task["assignee"], None)  # it stopped: free for the next task

    def stop_all(self) -> None:
        """Stop every task process, for a stopping swarm."""
        keys = [key for key in self.executor.keys() if task_of_key(key) is not None]
        for key in keys:
            self.executor.terminate(key)
        for key in keys:
            if self.executor.wait(key, 15) is None:
                self.executor.kill(key)
            self.executor.forget(key)
            task = self.board.get_task(int(task_of_key(key) or 0))
            if task is not None and task["status"] == "working":
                self._release(task, "the swarm stopped")

    def _release(self, task: dict[str, Any], reason: str, failed: bool = True) -> None:
        """Give a task up whose run ended without a report: back to open for another run, or failed for good once
        `attempts` of its runs ended so. A run counts as a failed one if `failed`: not one that a restart of the
        hub ended, nor one that reported, such as a run stopped at its turns, which goes on in the next.
        """
        if task["assignee"]:
            self.board.set_task(task["assignee"], None)
        failures = task["failures"] + (1 if failed else 0)
        if failures < self.settings.attempts and reason != "the swarm stopped":
            if self.freehand and task["kind"] == "work":  # its own agent, which the Admin started for it, runs it again
                self.board.update_task(task["id"], status="assigned", failures=failures)
                again = "runs again"
            else:
                self.board.update_task(task["id"], status="open", assignee=None, failures=failures)
                again = "goes back to open"
            self.board.log("retry", "hub", task["assignee"] or "hub", f"Task {task_ref(task['id'])} {again}: {reason}.")
            return
        self.board.update_task(task["id"], status="failed", failures=failures)
        self.reputation.apply(
            "fail", "hub", task["assignee"] or "hub", f"Task {task_ref(task['id'])} failed: {reason}."
        )
        if task["kind"] in ("review", "opinion") and task["post"]:
            # Its conclusion waits for no other review: the Admin decides it, which ends the work's review too.
            self.board.raise_item(
                "admin", "failed",
                f"Task {task_ref(task['id'])} failed: {reason}. Conclusion #{task['post']} has no review now: decide it, or "
                "add a task to check it.",
                stakes=2, post=task["post"],
            )  # fmt: skip
            return
        self.board.raise_item("admin", "failed", f"Task {task_ref(task['id'])} failed: {reason}.", stakes=2)

    # What a working agent hears from the hub.

    def budget(self, name: str, kind: str = "work") -> dict[str, Any]:
        """Return the budget of a task of `kind` of agent `name`: the tokens and minutes of its role, for its kind."""
        spec = self.spec_of(name)
        factor = 4.0 if kind in LONG_KINDS else 1.0
        if kind in SHORT_KINDS:
            factor /= 4
        return {"tokens": int(spec.task_tokens * factor), "minutes": spec.task_minutes * factor}

    def wrapping_up(self, name: str, task: dict[str, Any]) -> bool:
        """Return whether agent `name` was told to wrap up its task `task`, at its last heartbeat: its turns, or
        its tokens, run out.
        """
        spec = self.spec_of(name)
        budget = self.budget(name, task["kind"])
        return task["turns"] >= spec.max_turns - WRAP_UP or task["tokens"] >= budget["tokens"] * LOW_BUDGET

    def own_task(self, actor: Actor, task_id: Any, working: bool = True) -> dict[str, Any]:
        """Return the task `task_id` of `actor`, which must still be working on it if `working`."""
        task = self.board.get_task(int(task_id))
        if task is None or task["assignee"] != actor.name or (working and task["status"] != "working"):
            raise Forbidden(f"{actor.name} is not working on task {task_id}.")
        return task

    def tasks_since(self, name: str, task: dict[str, Any]) -> list[str]:
        """Return the news, for planner `name` on `task`, of the tasks that others created since its last step, as
        its digest has those of before: it plans around them, and never creates them again.
        """
        since = task["heartbeat"] or task["started"] or 0
        fresh = []
        for other in self.board.tasks():
            if other["created"] > since and other["created_by"] != name and other["kind"] in PLANNED_KINDS:
                fresh.append(f"- task {task_ref(other['id'])} {other['title']} ({other['role'] or 'any role'})")
        if not fresh:
            return []
        return ["[hub] Others created tasks since your last step: never create them again.\n" + "\n".join(fresh[:12])]

    def heartbeat(self, actor: Actor, data: dict[str, Any]) -> dict[str, Any]:
        """Record a working agent's progress and answer with its news, and whether it must stop.

        A process whose task is over, since it reported, is told to stop; its last beat, after its closing reply,
        meters it. When its report opened the task again, for another attempt, that beat leaves the task alone.
        """
        found = self.board.get_task(int(data.get("task") or 0))
        attempt = int(data.get("attempt") or (found["attempts"] if found is not None else 0))  # by default the current
        if found is not None and (found["assignee"] != actor.name or attempt != found["attempts"]):
            result = self.board.get_post(found["result"]) if found["result"] else None
            if result is not None and result["author"] == actor.name:
                self.meter(actor, found, attempt, str(data.get("model") or found["model"]), data)
                return {"messages": [], "stop": None, "cancelled": False}
        task = self.own_task(actor, data.get("task"), working=False)
        self.meter(actor, task, attempt, task["model"], data)
        prompt_tokens = int(data.get("prompt_tokens") or 0)
        output_tokens = int(data.get("completion_tokens") or 0)
        dollars = float(data.get("usd") or 0.0)
        calls = [str(call) for call in data.get("calls") or []][-LOOP_STOP:]
        # What the task read and wrote; a local server whose cache another task evicted reads the transcript again,
        # which is not the task's doing. A Claude session, whose cache holds, counts what it processed.
        tokens = int(data.get("work_tokens") or 0) or prompt_tokens + output_tokens
        before = int(task["tokens"] or 0)  # at the last beat, to warn once when the budget runs low
        self.board.update_task(
            task["id"], heartbeat=time.time(), turns=int(data.get("turns") or 0), tokens=tokens, usd=dollars,
            calls=calls, run=str(data.get("run") or task["run"] or ""),
        )  # fmt: skip
        if task["status"] == "cancelled":
            return {"messages": [], "stop": "Your task was cancelled.", "cancelled": True}
        if task["status"] != "working":
            return {"messages": [], "stop": "Your report is in: your task is over.", "cancelled": True}
        news = self.news(actor.name, task)
        if task["kind"] in PLANNING_KINDS:
            news.extend(self.tasks_since(actor.name, task))
        turns = int(data.get("turns") or 0)
        waiting = self.unanswered(actor.name)
        if waiting and turns and turns % ANSWER_EVERY == 0:
            news.append(
                f"[hub] {len(waiting)} message(s) wait for your answer, which you send before you report, with "
                "message and reply_to:\n" + "\n".join(waiting_lines(waiting))
            )
        if task["kind"] in TALKING_KINDS and self.settings.post_every:
            silent = self.silent_turns(actor.name, task, turns)
            if silent and silent % self.settings.post_every == 0:
                news.append(
                    f"[hub] {silent} turns without a post: check in with the team. Post as a finding what you "
                    "established that others may lack, the result in plain words in its title and the evidence in its "
                    "body; and if you need something, say what and from whom, with @name. With nothing new, go on: "
                    "post no notes of progress."
                )
        if task["kind"] == "work" and self.settings.max_splits:
            news.extend(self.split_hint(actor.name, task, turns))
        if task["kind"] in ("work", "revise"):
            news.extend(self.held_hint(task, turns))
        minutes = (time.time() - (task["started"] or time.time())) / 60
        budget = self.budget(actor.name, task["kind"])
        if before < budget["tokens"] * LOW_BUDGET <= tokens < budget["tokens"]:
            news.append(
                f"[hub] You have used {tokens} of your {budget['tokens']} tokens. Finish the step you are on, post "
                "what you found, and report: the task stops when they are spent."
            )
        if task["kind"] in ("dispatch", "lead") and turns >= PLAN_AFTER and (turns - PLAN_AFTER) % PLAN_EVERY == 0:
            made = [found for found in self.board.tasks() if found["created_by"] == actor.name]
            if not any(found["created"] >= (task["started"] or 0) for found in made):
                news.append(
                    f"[hub] You have created no task in {turns} turns. Plan now, from what you know: create the "
                    "tasks with create_task, small and with one goal each. The agents of the tasks read the files; "
                    "you need only enough of them to cut the work."
                )
        stop = None
        if self.board.get("status") != "running":
            stop = "The swarm is pausing."
        elif tokens >= budget["tokens"]:
            stop = f"Your budget of {budget['tokens']} tokens for this task is spent."  # no misconduct: no moderation
        elif minutes >= budget["minutes"]:
            stop = f"Your {budget['minutes']:g} minutes for this task are up."
        elif len(calls) >= LOOP_STOP and len(set(calls[-LOOP_STOP:])) == 1:
            stop = f"You made the same tool call {LOOP_STOP} times in a row."
            self.reputation.apply(
                "loop", "hub", actor.name, f"Task {task_ref(task['id'])} stopped: the same call {LOOP_STOP} times."
            )
            self.flag(actor.name, task, f"made the same tool call {LOOP_STOP} times in a row", calls)
        elif len(calls) >= LOOP_WARN and len(set(calls[-LOOP_WARN:])) == 1 and not task["warned"]:
            self.board.update_task(task["id"], warned=1)
            news.append(
                f"[hub] You made the same tool call {LOOP_WARN} times in a row. Change your approach, or report what blocks you."
            )
        return {"messages": news, "stop": stop, "cancelled": False}

    def meter(self, actor: Actor, task: dict[str, Any], attempt: int, model_name: str, data: dict[str, Any]) -> None:
        """Record what attempt `attempt` at `task` spent on `model_name` since its last heartbeat, its requests to the
        model and its tool calls.
        """
        key = (task["id"], attempt)
        tools = tool_counts(data.get("tools"))
        before = self._tools.get(key, {})
        self.board.record_tools(
            actor.name, {name: count - before.get(name, 0) for name, count in tools.items()}, "board"
        )
        self._tools[key] = {**before, **tools}
        counts = (
            int(data.get("prompt_tokens") or 0),
            int(data.get("cached_tokens") or 0),
            int(data.get("completion_tokens") or 0),
            float(data.get("usd") or 0.0),
            int(data.get("turns") or 0),
            float(data.get("extra_usd") or 0.0),
        )
        last = self._last.get(key, (0, 0, 0, 0.0, 0, 0.0))
        if counts == last:
            return
        model = self.config.models.get(model_name)
        tier = "claude" if isinstance(model, ClaudeModel) else "cern" if isinstance(model, CernModel) else "local"
        self.board.record_usage(
            actor.name, model_name, tier, input_tokens=counts[0] - last[0], cached_tokens=counts[1] - last[1],
            output_tokens=counts[2] - last[2], usd=counts[3] - last[3], role=self.spec_of(actor.name).role,
            task=task["id"], runner=self.executor.where(task_key(task["id"])), requests=max(counts[4] - last[4], 0),
            extra_usd=max(counts[5] - last[5], 0.0),
        )  # fmt: skip
        self._last[key] = counts

    def split_hint(self, name: str, task: dict[str, Any], turns: int) -> list[str]:
        """Return the news that agents that could take a part of `task` have nothing to do, so that agent `name`
        hands them parts of it: agents of its role or of one it falls back to (`fallbacks`), idle or on a round of the
        board. From turn SPLIT_AFTER, at most every SPLIT_EVERY turns, while the task may be split.
        """
        if turns < SPLIT_AFTER:
            return []
        able = {str(task["role"]), *self.fallbacks(str(task["role"]))}
        peers = [actor for actor in self.spare() if actor["role"] in able and actor["name"] != name]
        if not peers:
            return []
        splits = 0
        for other in self.board.tasks():
            if other["parent"] == task["id"] and other["created_by"] == name:
                splits += 1
        key = f"split_hint:{task['id']}"
        told = self.board.get(key)
        if splits >= self.settings.max_splits or (told and 0 <= turns - int(told) < SPLIT_EVERY):
            return []
        self.board.set(key, str(turns))
        roles = sorted({str(actor["role"]) for actor in peers})
        who = f"{counted(len(peers), 'agent')} that could take a part of your task ({', '.join(roles)})"
        return [
            f"[hub] {who} {'has' if len(peers) == 1 else 'have'} nothing to do: hand parts of your task to them "
            "with split_task, each small with one goal and for their role, and go on with your own part."
        ]

    def news(self, name: str, task: dict[str, Any]) -> list[str]:
        """Return what agent `name` has not heard yet, working on `task`: messages to it, posts that mention it,
        answer it or build on its posts, the Admin's guidance, and the posts and tasks of others closest to the
        topic of its task. What came before the task started is in its digest.
        """
        messages, posts = self.board.unseen(name)
        lines = []
        for message in messages:
            lines.append(message_line(message))
        # The tasks it builds on that failed or were cancelled since it started: it hears of each once.
        told = set(json.loads(self.board.get(f"inputs_told:{task['id']}") or "[]"))
        for earlier in task["after"]:
            found = self.board.get_task(earlier)
            if earlier in told or found is None or input_state(found) != "blocked":
                continue
            told.add(earlier)
            self.board.set(f"inputs_told:{task['id']}", json.dumps(sorted(told)))
            lines.append(
                f"[hub] Task {task_ref(earlier)}, which your task builds on, {found['status']} since you started: its "
                "result is not there to build on. Check what you took from it, and say in your report what that changes."
            )
        mine = set()
        for own in self.board.posts_by(name, limit=200):
            mine.add(own["id"])
        # The words of the goal are in every task: only the others tell its topic. By meaning instead, once the board
        # has the task's vector: the posts and tasks closest to it.
        words = topic(f"{task['title']} {task['detail']}") - topic(self.board.get("goal") or "")
        vector = self.board.vector_of("task", task["id"])
        near = dict(self.board.nearest("post", vector, NEWS_NEAR)) if vector is not None else {}
        near_tasks = dict(self.board.nearest("task", vector, NEWS_NEAR)) if vector is not None else {}
        about = self.board.get_post(task["post"]) if task["post"] else None
        related: list[tuple[float, float, str]] = []  # how close, how recent, the line
        heard = before = int(self.board.get(f"mentions_heard:{name}") or 0)
        for post in posts:
            cited = sorted(set(post["refs"]) & mine)
            if name in mentioned(f"{post['title']} {post['body']}"):
                lines.append(
                    f"[{post['author']} mentions you in #{post['id']}] {post['title']} (read it with board_read, and "
                    "answer in its thread what it asks of you)"
                )
                heard = max(heard, int(post["id"]))
            elif post["parent"] in mine:
                lines.append(f"[{post['author']} replied to your #{post['parent']} in #{post['id']}] {post['title']}")
            elif cited:
                lines.append(f"[{post['author']} built on your #{cited[0]} in #{post['id']}] {post['title']}")
            elif post["created"] < (task["started"] or 0.0) or post["type"] in ("action", "review", "goal"):
                continue
            elif post["type"] == "guidance" and post["author"] == "admin":
                lines.append(f"[the Admin's guidance #{post['id']}] {post['title']}")
            else:
                close: float = 0
                if (about is not None and post["thread"] == about["thread"]) or (
                    task["subforum"] and post["subforum"] == task["subforum"]
                ):
                    close = 2  # the thread or the subforum of its task
                if vector is not None:
                    similarity = near.get(post["id"], 0.0)
                    close += 2 + similarity if similarity >= self.settings.news_similarity else 0
                else:
                    close += len(words & topic(f"{post['title']} {post['body']}"))
                if close >= 2:
                    said = " ".join(post["body"].split())
                    said = f": {said[:EXCERPT_CHARS]}{'...' if len(said) > EXCERPT_CHARS else ''}" if said else ""
                    line = (
                        f"[on your topic: #{post['id']} [{post['type']}] {post['title']} (by {post['author']}){said}]"
                    )
                    related.append((close, post["created"], line))
        since = task["heartbeat"] or task["started"] or 0.0
        for other in self.board.tasks("working"):
            if other["assignee"] == name or (other["started"] or 0.0) <= since:
                continue
            if vector is not None:
                similarity = near_tasks.get(other["id"], 0.0)
                close = 2 + similarity if similarity >= self.settings.news_similarity else 0
            else:
                close = len(words & topic(f"{other['title']} {other['detail']}"))
            if close >= 2:
                line = f"[{other['assignee']} started task {task_ref(other['id'])} on your topic] {other['title']}"
                related.append((close, other["started"], line))
        related.sort(key=lambda item: (-item[0], -item[1]))  # the closest, then the newest
        for _, _, line in related[:NEWS_RELATED]:
            lines.append(line)
        if any(line.startswith("[on your topic") for _, _, line in related[:NEWS_RELATED]):
            lines.append(
                "[hub] Does a post on your topic change your work? Then build on it and cite it; where your evidence "
                "differs, reply in its thread."
            )
        if heard > before:
            self.board.set(f"mentions_heard:{name}", str(heard))  # heard here: no task to answer them later
        return lines

    def unanswered(self, name: str) -> list[dict[str, Any]]:
        """Return the messages that wait for the answer of agent `name`, oldest first: those of the Admin and of
        agents of the crew that are not retired.
        """
        waiting = []
        for message in self.board.waiting_messages(name):
            sender = self.board.actor(message["sender"])
            if sender is not None and sender["status"] != "retired":
                waiting.append(message)
        return waiting

    def silent_turns(self, name: str, task: dict[str, Any], turns: int) -> int:
        """Return how many of its `turns` agent `name` worked on `task` since its last post, or since it started."""
        posted = 0
        for post in self.board.posts_by(name, limit=200):
            if post["task"] == task["id"]:
                posted += 1
        key = f"posted:{task['id']}"
        seen, since = (self.board.get(key) or "0:0").split(":")
        if posted != int(seen) or turns < int(since):  # a new post, or a new attempt, which counts from 0
            self.board.set(key, f"{posted}:{turns}")
            return 0
        return turns - int(since)

    def check_replies(self) -> None:
        """Give an idle agent a task to answer what waits for it: the messages to it, which it must answer, and the
        posts that mention it with @ since it last heard of them. So a conversation goes on while the agent has no
        other task. One at a time per agent.
        """
        if self.board.get("status") != "running":
            return
        replying = set()
        for task in self.board.tasks():
            if task["kind"] == "reply" and task["status"] in ("open", "assigned", "working"):
                replying.add(task["assignee"])
        tags: list[tuple[dict[str, Any], set[str]]] = []  # the latest visible posts, with whom each mentions
        for post in self.board.latest_posts(limit=200):
            if post["state"] == "visible":
                names = mentioned(f"{post['title']} {post['body']}")
                if names:
                    tags.append((post, names))
        for actor in self.agents():
            name = actor["name"]
            if actor["task"] or actor["status"] != "active" or name in replying:
                continue
            waiting = self.unanswered(name)
            heard = int(self.board.get(f"mentions_heard:{name}") or 0)
            tagged = sorted(
                (post for post, names in tags if name in names and post["author"] != name and post["id"] > heard),
                key=lambda post: post["id"],
            )
            if not waiting and not tagged:
                continue
            parts = []
            if waiting:
                parts.append(
                    "Messages wait for your answer. Answer each with message, to its sender, with reply_to its id: "
                    "what you know, from the board and the files, or that you do not know.\n"
                    + "\n".join(waiting_lines(waiting))
                )
            if tagged:
                lines = [f"- #{post['id']} [{post['type']}] {post['title']} (by {post['author']})" for post in tagged]
                parts.append(
                    "Posts that mention you: read each with board_read, and answer in its thread, with reply_to, "
                    "what it asks of you. A mention that asks nothing of you needs no reply.\n" + "\n".join(lines)
                )
                self.board.set(f"mentions_heard:{name}", str(tagged[-1]["id"]))
            title = "Answer your messages" if not tagged else "Answer the posts that mention you"
            if waiting and tagged:
                title = "Answer your messages and the posts that mention you"
            detail = "\n\n".join(parts) + "\n\nThen report in a line what you answered."
            self.board.add_task("hub", title, detail, role=str(actor["role"]), priority=1, kind="reply", assignee=name)

    def fresh_posts(self) -> list[dict[str, Any]]:
        """Return the visible posts a round votes on that came since the last round, newest first, besides those of
        the rounds and the answers themselves.
        """
        rounds = {task["id"] for task in self.board.tasks() if task["kind"] in ("discuss", "reply")}
        found = []
        for post in self.board.latest_posts(limit=200, since=int(self.board.get("round_post") or 0)):
            if post["type"] in DISCUSSED_TYPES and post["state"] == "visible" and post["task"] not in rounds:
                if post["author"] == "hub":
                    continue  # its notes, such as how a job is doing, are no agent's to vote on
                found.append(post)
        return found

    def auto_round(self) -> None:
        """Call the next round, as the hub does by itself once `round_posts` posts of others came since the last one,
        whoever called it; the Admin and the deputy may call one at any time. Counted every ROUND_CHECK_SECONDS, so a
        round that no idle agent can take, which counts not, is tried again then.
        """
        if not self.settings.round_posts or time.time() - self._round_checked < ROUND_CHECK_SECONDS:
            return
        self._round_checked = time.time()
        if self.wrapping():
            return  # the swarm wraps up: votes on its new posts only keep the board busy
        fresh = self.fresh_posts()
        if len(fresh) < self.settings.round_posts:
            return
        number, given = self.voting_round()
        if given:
            self.board.log("round", "hub", "swarm", f"Round {number}, after {len(fresh)} new posts: {', '.join(given)}")

    def voting_round(self) -> tuple[int, list[str]]:
        """Call the next round on the board, as the hub does after `round_posts` new posts, or the Admin or the deputy
        asks: idle agents of the work or the reviews get the posts of others since their last round that they have not
        voted on, to vote on and to answer where they add something, those whose last round is oldest first. A post
        goes to at most `round_voters` agents, its votes and the rounds it is in counted, as more votes say little
        more. Return the number of the board's last round and the agents that got this one; a round that no agent
        gets does not count.
        """
        number = int(self.board.get("round") or 0)
        if self.board.get("status") != "running":
            return number, []
        now = time.time()
        cap = self.settings.round_voters
        waiting = set()
        rounds = set()  # the tasks of rounds and answers: what they post is no reason for another round
        handed: dict[int, int] = {}  # a post, and the rounds under way that have it
        for task in self.board.tasks():
            if task["kind"] in ("discuss", "reply"):
                rounds.add(task["id"])
            if task["kind"] == "discuss" and task["status"] in ("open", "assigned", "working"):
                waiting.add(task["assignee"])
                for found in ROUND_LINE.findall(task["detail"] or ""):
                    handed[int(found)] = handed.get(int(found), 0) + 1
        seats: dict[int, int] = {}  # a post, and the voters it may still get

        def free(post: dict[str, Any]) -> int:
            if post["id"] not in seats:
                votes = self.board.votes_on(post["id"])
                seats[post["id"]] = cap - votes["up"] - votes["down"] - handed.get(post["id"], 0)
            return seats[post["id"]]

        recent = []
        for post in self.board.latest_posts(limit=200):
            if post["type"] in DISCUSSED_TYPES and post["state"] == "visible" and post["task"] not in rounds:
                if post["author"] == "hub":
                    continue  # its notes, such as how a job is doing, are no agent's to vote on
                recent.append(post)
        voters = []
        for actor in self.agents():
            base = self.config.roles.get(actor["spec"])
            if base is None or not {"work", "review"} & set(base.kinds) or actor["task"] or actor["status"] != "active":
                continue
            if actor["name"] not in waiting:
                voters.append((float(self.board.get(f"discussed:{actor['name']}") or 0), actor))
        given: list[str] = []
        for last, actor in sorted(voters, key=lambda pair: pair[0]):
            name = actor["name"]
            voted = self.board.voted_on(name)
            chosen: list[dict[str, Any]] = []
            for post in recent:
                if len(chosen) == ROUND_POSTS:
                    break
                if post["author"] == name or post["id"] in voted or post["created"] <= last:
                    continue
                if cap and free(post) <= 0:
                    continue  # it has its voters
                chosen.append(post)
            if not chosen:
                continue
            for post in chosen:
                seats[post["id"]] = seats.get(post["id"], 0) - 1
            lines = [f"- #{post['id']} [{post['type']}] {post['title']} (by {post['author']})" for post in chosen]
            detail = (
                "These posts of other agents are new since your last round. Read each with board_read, and vote on "
                "it: up when it helps the goal, down when it is noise. Reply in its thread, with reply_to, only where "
                "you change or add to it: evidence against it, an answer to its question, or what it missed. A post "
                "that only confirms another is noise: your vote up says it holds. Then report in a line what you "
                "voted and answered.\n\n"
                "Your working directory has the accepted work of the swarm; the work in progress of others is on "
                "the git branches their posts name: read it with `git show BRANCH:PATH` before you judge it. You "
                "cannot run code in a round, so judge a post by its evidence and the files it names, and never vote "
                "down what you could not check.\n\n" + "\n".join(lines)
            )
            self.board.set(f"discussed:{name}", str(now))
            self.board.add_task(
                "hub", f"Round {number + 1}: vote on and answer the new posts of others", detail,
                role=str(actor["role"]), priority=3, kind="discuss", assignee=name,
            )  # fmt: skip
            given.append(name)
        if given:
            number += 1
            self.board.set("round", str(number))
            newest = self.board.latest_posts(limit=1)
            self.board.set("round_post", str(newest[0]["id"] if newest else 0))  # the next round counts from here
        return number, given

    def plain_title(self, name: str, task: Any, title: str) -> None:
        """Send a title that names posts or tasks by their numbers back to agent `name`, once per task: a title says
        the result itself, in words that a reader of the board understands without opening other posts.
        """
        found = TITLE_IDS.search(title)
        key = f"titled:{name}:{task}"
        if found is None or self.board.get(key):
            return
        self.board.set(key, "1")
        raise BoardError(
            f'Your title names {found.group(0)}: say the result itself in plain words, such as "The loader drops the '
            'last batch", and name what it builds on in the body. Send it again.'
        )

    def report(self, actor: Actor, data: dict[str, Any], post: Any, settle: Any = None) -> dict[str, Any]:
        """Finish an agent's task with its report, and return the post that holds it: that of its first report, when
        the agent reports again, as after a call that timed out but went in.

        `post` is the hub's posting function, so a report goes through the same checks as any post, and `settle`
        its function that decides conclusions, for the deputy's acceptances.
        """
        number = int(data.get("task") or 0)
        with self._reports:
            lock = self._reporting.setdefault(number, threading.Lock())
        with lock:
            task = self.board.get_task(number)
            if task is not None and task["assignee"] == actor.name and task["status"] != "working" and task["result"]:
                first = self.board.get_post(int(task["result"]))
                if first is not None and first["author"] == actor.name:
                    return {"post": first["id"], "status": task["status"]}
            return self._report(actor, data, post, settle)

    def _report(self, actor: Actor, data: dict[str, Any], post: Any, settle: Any) -> dict[str, Any]:
        """Finish an agent's task with its report, once, and return the post that holds it."""
        task = self.own_task(actor, data.get("task"))
        if task["kind"] in TITLED_KINDS and not data.get("fallback"):
            self.plain_title(actor.name, task["id"], str(data.get("title", "")))
        outcome = str(data.get("outcome", ""))
        if outcome not in OUTCOMES[task["kind"]]:
            raise BoardError(
                f"A {task['kind']} task reports {', '.join(OUTCOMES[task['kind']])}, not {outcome or 'nothing'}."
            )
        # An agent answers the messages that wait for it before it reports; a report made for it, when its run
        # ended without one, goes in as it is, and the messages wait for its next task.
        waiting = self.unanswered(actor.name)
        if waiting and not data.get("fallback"):
            raise BoardError(
                "Answer the messages that wait for you first, each with message, to its sender, and reply_to its "
                "id; then report.\n" + "\n".join(waiting_lines(waiting))
            )
        title = str(data.get("title", "")).strip() or "Report"
        body = str(data.get("body", ""))
        refs = data.get("refs") or []
        post_id = None
        status = "done"
        if self.freehand and task["kind"] == "work":
            post_id, status = self.freehand_report(actor, task, data, outcome, post)
        elif task["kind"] in ("work", "rollup"):
            # A run stopped at its budget or its turns, or blocked once told to wrap up, goes on in the next run:
            # nothing for the Admin. The last of `max_runs` fails.
            stopped = outcome == "blocked" and (bool(data.get("stopped")) or self.wrapping_up(actor.name, task))
            last = stopped and task["attempts"] >= self.settings.max_runs
            if last:
                outcome = "failed"
            lacking = []  # the tools it lacks for its task, which an agent that has them takes on
            if outcome == "blocked" and not stopped:
                lacking = self.lacking_tools(actor.name, data.get("tools"), f"{title} {body}")
            if outcome in ("done", "failed"):
                self.reputation.apply(
                    "done" if outcome == "done" else "fail",
                    "hub",
                    actor.name,
                    f"Task {task_ref(task['id'])} {outcome}: {title}",
                )
            kind = {"done": "conclusion", "failed": "finding", "blocked": "blocker"}[outcome]
            if outcome == "failed":
                runs = f" in {task['attempts']} runs" if last else ""
                title = f"Could not finish task {task_ref(task['id'])}{runs}: {title}"[: self.settings.title_chars]
            elif stopped:
                kind = "finding"
                title = f"{UNFINISHED}: {title}"[: self.settings.title_chars]
            elif lacking:
                kind = "finding"  # no blocker: no help to ask, nothing for the Admin
                title = f"Needs {', '.join(lacking)}: {title}"[: self.settings.title_chars]
            post_id = post(
                actor,
                {
                    "type": kind,
                    "title": title,
                    "body": body,
                    "refs": refs,
                    "task": task["id"],
                    "subforum": task["subforum"],
                    "topics": data.get("topics"),
                    "checked": True,
                },
            )
            self.said_evidence(post_id, data)
            status = {"done": "review", "failed": "failed", "blocked": "open"}[outcome]
            if outcome == "done":  # its review covers the findings it posted on the way: their checks that wait end
                for check in self.in_flight("check"):
                    finding = self.board.get_post(int(check["post"])) if check["post"] else None
                    if check["status"] == "open" and finding is not None and finding["task"] == task["id"]:
                        self.cancel(
                            check["id"],
                            "hub",
                            f"Task {task_ref(check['id'])} is over: the review of #{post_id} checks it.",
                        )
            if lacking:
                tools = sorted({*task["tools"], *lacking})
                self.board.update_task(task["id"], tools=tools)
                why = f"Task {task_ref(task['id'])} needs {', '.join(lacking)}, which {actor.name} lacks: an agent that has them takes it."
                self.board.log("handoff", "hub", actor.name, why)
                self.need_tools({**task, "tools": tools})
            if outcome == "done" and not hold(self.board, self.directory, task, post_id):
                self.forward(task, post_id)  # else the hub's first check of its work sends it on
        elif task["kind"] == "opinion":
            # A second opinion on a disputed conclusion goes on its thread, and the case on up to the Admin.
            target = int(task["post"])
            post_id = self.board.post(
                actor.name, "review", title, body, reply_to=target, review=outcome, task=task["id"]
            )
            verdict = {"endorse": "holds", "challenge": "fails", "flag": "unsure"}[outcome]
            subject = f"{actor.name}, a second opinion: #{target} {verdict}: {title}"[: self.settings.title_chars * 2]
            if outcome == "flag":
                self.board.raise_item("admin", "contested", subject, stakes=3, post=target)
            else:
                self.board.raise_item("admin", "conclusion", subject, stakes=2, post=target)
        elif task["kind"] == "review":
            target = int(task["post"])
            post_id = self.board.post(
                actor.name, "review", title, body, reply_to=target, review=outcome, task=task["id"]
            )
            if outcome == "endorse":
                self.endorsed(target, f"{actor.name} endorses #{target}: {title}")
            elif outcome == "challenge":
                self.board.update_post(target, verdict="contested")
                why = f"{actor.name} challenged it in #{post_id}: {title}\n{body}\n\nCheck the challenge against the work."
                if not self.revise(target, why, title):
                    self.escalate("contested", f"{actor.name} challenges #{target}: {title}", 3, target)
            elif outcome == "flag":
                self.escalate("flagged", f"{actor.name} flags #{target} for a second opinion: {title}", 2, target)
        elif task["kind"] == "answer":
            question = int(task["post"])
            if outcome == "answered":
                answer = {
                    "type": "finding",
                    "title": title,
                    "body": body,
                    "refs": refs,
                    "reply_to": question,
                    "checked": True,
                }
                post_id = post(actor, {**answer, "task": task["id"], "subforum": task["subforum"]})
                self.reputation.apply("helped", "hub", actor.name, f"Task {task_ref(task['id'])} answered #{question}.")
            else:
                asked = self.board.get_post(question)
                if asked is not None and asked["type"] == "blocker":  # the crew could not help: the Admin, at once
                    subject = f"Nobody could unblock #{question}; {actor.name} tried: {title}"
                    self.board.raise_item("admin", "blocker", subject[:300], stakes=3, post=question)
                else:
                    subject = f"Nobody could answer #{question}; {actor.name} tried: {title}"
                    self.board.raise_item("admin", "question", subject[:300], stakes=2, post=question)
        elif task["kind"] == "revise":
            original = int(task["post"])
            if outcome == "done":
                fix = {
                    "type": "conclusion", "title": title, "body": body, "refs": [*dict.fromkeys([*refs, original])],
                    "checked": True,
                }  # fmt: skip
                post_id = post(actor, {**fix, "task": task["id"], "subforum": task["subforum"]})
                self.said_evidence(post_id, data)
                self.board.update_post(original, verdict="revised")
                self.board.resolve_post(original, f"revised by #{post_id}")
                self.drop_reviews(original, f"#{original} was revised by #{post_id}.")
                self.reputation.apply(
                    "done", "hub", actor.name, f"Task {task_ref(task['id'])} revised #{original}: {title}"
                )
                status = "review"
                if not hold(self.board, self.directory, task, post_id):
                    self.forward(task, post_id)
            else:
                # Defended or given up: the answer goes on the thread, and the challenge goes on up with it.
                said = f"#{original} holds" if outcome == "holds" else f"Could not fix #{original}"
                reply = {
                    "type": "finding", "title": f"{said}: {title}"[: self.settings.title_chars], "body": body,
                    "checked": True,
                }  # fmt: skip
                post_id = post(actor, {**reply, "refs": refs, "reply_to": original, "task": task["id"]})
                verb = "defends" if outcome == "holds" else "could not fix"
                self.escalate("contested", f"{actor.name} {verb} #{original} after its challenge: {title}", 3, original)
                status = "done" if outcome == "holds" else "failed"
        elif task["kind"] == "summary":
            root = int(task["post"])
            size = len(self.board.thread(root))
            self.board.update_post(root, summary=body.strip()[: self.settings.body_chars], summarized=size)
        elif task["kind"] in LONG_KINDS:
            # A draft for the Admin to sign off, or to approve: the swarm continues from a checkpoint.
            heading = "Final report" if task["kind"] == "report" else "Checkpoint"
            post_id = self.board.post(actor.name, task["kind"], heading, body, task=task["id"], long=True)
            what = "the final report" if task["kind"] == "report" else "a checkpoint"
            action = "sign it off, or draft it again" if task["kind"] == "report" else "approve it, or not"
            stakes = 3 if task["kind"] == "report" else 2  # the final report at once: the swarm only idles until then
            self.board.raise_item(
                "admin", task["kind"], f"{actor.name} wrote {what} as #{post_id}: {action}", stakes=stakes, post=post_id
            )
        elif task["kind"] == "brief":
            self.board.set("brief_note", body.strip())  # for the Admin, not the board: whole, as the Admin reads all
        elif task["kind"] == "decide":
            target = int(task["post"])
            if outcome == "accept":
                why = self.not_routine(target) if settle is not None else "only the Admin decides here"
                if why == CHECK_BEHIND:
                    raise BoardError(
                        f"#{target} is not yours to accept yet: {why}. The hub gives it back to you once its work "
                        "passes; report pass now, saying only that it waits for its check."
                    )
                if why:
                    raise BoardError(
                        f"#{target} is not yours to accept: {why}. Report pass, with what the Admin should look at."
                    )
                post_id = settle(actor.name, [target], "accepted", body.strip() or title)[0]
            elif self.not_routine(target) == CHECK_BEHIND:
                # It comes back to the deputy after its next check: neither a flag on it, nor an item for the Admin.
                post_id = self.board.post(
                    actor.name, "action", f"#{target} waits for its check"[: self.settings.title_chars], body,
                    task=task["id"],
                )  # fmt: skip
            else:
                post_id = self.board.post(
                    actor.name, "review", title, body, reply_to=target, review="flag", task=task["id"]
                )
                subject = f"{actor.name} passes #{target} to you: {title}"[: self.settings.title_chars * 2]
                self.board.raise_item("admin", "conclusion", subject, stakes=2, post=target)
        elif task["kind"] == "check":
            target = int(task["post"])
            finding = self.board.get_post(target)
            if outcome != "none" and finding is not None:
                if outcome == "contest":
                    body = f"@{finding['author']}, your evidence against this? {body}".strip()
                answer = {
                    "type": "finding", "title": f"{CHECK_WORDS[outcome]}: {title}"[: self.settings.title_chars],
                    "body": body, "refs": refs, "reply_to": target, "task": task["id"], "subforum": task["subforum"],
                    "checked": True,
                }  # fmt: skip
                post_id = post(actor, answer)
        elif task["kind"] in ("discuss", "reply"):
            pass  # its votes, replies and answers are on the board and in the messages already
        else:
            # What the staff did is on the board, so the swarm sees why.
            post_id = self.board.post(
                actor.name, "action", f"{title}: {task['title']}"[: self.settings.title_chars], body, task=task["id"]
            )
        if status == "open":
            self.board.update_task(task["id"], status="open", assignee=None, result=post_id)
        else:
            self.board.update_task(task["id"], status=status, result=post_id)
        self.board.set_task(actor.name, None)
        return {"post": post_id, "status": status}

    def freehand_report(
        self, actor: Actor, task: dict[str, Any], data: dict[str, Any], outcome: str, post: Any
    ) -> tuple[int, str]:
        """Post the report of a task of a freehand subforum, for its Admin, and return the post and the task's status:
        done; or failed, blocked too, which the Admin decides about; or a run stopped at its turns or budget, which its
        agent goes on with in its next run, the last of `max_runs` failing.
        """
        title = str(data.get("title", "")).strip() or "Report"
        stopped = outcome == "blocked" and (bool(data.get("stopped")) or self.wrapping_up(actor.name, task))
        if stopped and task["attempts"] < self.settings.max_runs:
            kind, status = "finding", "assigned"
            title = f"{UNFINISHED}: {title}"
        elif outcome == "done":
            kind, status = "conclusion", "done"
        elif outcome == "blocked" and not stopped:
            kind, status = "blocker", "failed"
        else:
            runs = f" in {task['attempts']} runs" if stopped else ""
            kind, status = "finding", "failed"
            title = f"Could not finish task {task_ref(task['id'])}{runs}: {title}"
        report = {
            "type": kind, "title": title[: self.settings.title_chars], "body": str(data.get("body", "")),
            "refs": data.get("refs") or [], "task": task["id"], "subforum": task["subforum"],
            "topics": data.get("topics"), "checked": True,
        }  # fmt: skip
        post_id = post(actor, report)
        self.said_evidence(post_id, data)
        if stopped and data.get("failing"):
            self.model_failing(str(data["failing"]), task)
        raised = any(item["post"] == post_id for item in self.board.inbox("admin"))  # such as a blocker to @admin
        if status != "assigned" and not raised:
            what = {"conclusion": "done", "blocker": "blocked", "finding": "failed"}[kind]
            subject = f"{actor.name}, task {task_ref(task['id'])}, {what}: {title}"[: self.settings.title_chars * 2]
            self.board.raise_item("admin", {"done": "conclusion", "blocked": "blocker"}.get(what, "failed"), subject,
                                  stakes=2, post=post_id)  # fmt: skip
        return post_id, status

    def model_failing(self, model: str, task: dict[str, Any]) -> None:
        """Count a run of `task` that stopped as CERN's server of `model` failed its requests, while the gateway
        answered; and tell the Admin of a model that keeps failing, once in FAILING_SECONDS.
        """
        now = time.time()
        stops = [at for at in self._failing.get(model, []) if now - at < FAILING_SECONDS] + [now]
        self._failing[model] = stops
        if len(stops) < 2 or now - self._failing_told.get(model, 0.0) < FAILING_SECONDS:
            return
        self._failing_told[model] = now
        subject = (
            f"{model} keeps failing: {len(stops)} runs stopped in the last hour as CERN's server of the model failed "
            f"their requests, the latest of task {task_ref(task['id'])}. Their agents go on with it in their next runs."
        )
        self.board.raise_item("admin", "crew", subject, stakes=2)

    def lacking_tools(self, name: str, given: Any, text: str) -> list[str]:
        """Return the tools that agent `name` lacks of those its blocked report names: in `given`, its tools field,
        and in `text`, its title and body, by their exact names.
        """
        named = [str(tool) for tool in given or [] if str(tool) in TASK_TOOLS]
        for tool in SKILL_TOOLS:
            if re.search(rf"\b{tool}\b", text) and tool not in named:
                named.append(tool)
        return self.lacks(name, named)

    def escalate(self, kind: str, subject: str, stakes: int, post: int) -> None:
        """Raise a disputed conclusion for a second opinion: of another agent of a reviewing role than its author
        and its reviewers, whose opinion goes on to the Admin; or of the Admin itself, when there is none.
        """
        role = self.role_of_kind("review")
        task = {"kind": "opinion", "post": post}
        if role is not None and any(
            actor["name"] not in self.excluded(task) and actor["status"] != "retired"
            for actor in self.agents()
            if actor["role"] == role
        ):
            title = f"Second opinion on #{post}"[: self.settings.title_chars]
            self.board.add_task("hub", title, subject, role=role, priority=1, kind="opinion", post=post)
            return
        self.board.raise_item("admin", kind, subject, stakes=stakes, post=post)

    def ask_review(self, task: dict[str, Any], conclusion: int) -> bool:
        """Queue a review of `conclusion`, and return whether the swarm has a reviewing role to do it."""
        role = self.role_of_kind("review")
        if role is None:
            return False
        post = self.board.get_post(conclusion)
        title = f"Review #{conclusion}: {post['title'] if post else ''}"[: self.settings.title_chars]
        self.board.add_task("hub", title, role=role, priority=task["priority"], kind="review", post=conclusion)
        return True

    def after_post(self, post_id: int, every: int = SUMMARY_EVERY) -> None:
        """Queue a summary of the thread of `post_id` once it has grown by `every` posts since the last one: not in a
        freehand subforum, whose Admin starts every task.
        """
        role = self.role_of_kind("summary")
        post = self.board.get_post(post_id)
        if role is None or post is None or self.freehand:
            return
        root = self.board.get_post(post["thread"])
        if root is None:
            return
        size = len(self.board.thread(root["id"]))
        if size < SUMMARY_MIN or size - root["summarized"] < every:
            return
        for task in self.board.tasks():
            if (
                task["kind"] == "summary"
                and task["post"] == root["id"]
                and task["status"] in ("open", "assigned", "working")
            ):
                return
        title = f"Summarize thread #{root['id']}: {root['title']}"[: self.settings.title_chars]
        detail = (
            f"Summarize the thread in at most {self.settings.body_chars} characters, the length of a post: as long as "
            "it needs within that, since a longer summary is cut there."
        )
        self.board.add_task("hub", title, detail, role=role, priority=3, kind="summary", post=root["id"])

    # The digest a task starts from.

    def ledger(self) -> str:
        """Return where the swarm stands, from the board as it is now: what is established, what waits for a review
        or a decision, who works on what, what waits to start, and what is blocked or asked with no answer. The hub
        keeps it, item by item; no model writes it.
        """
        board = self.board
        agents = {str(actor["name"]) for actor in self.agents()}

        def short(item: dict[str, Any]) -> str:
            title = str(item["title"])
            return title if len(title) <= LEDGER_TITLE else title[: LEDGER_TITLE - 3] + "..."

        def more(found: list[Any], limit: int = LEDGER_LINES) -> list[str]:
            return [f"- and {len(found) - limit} more"] if len(found) > limit else []

        conclusions = board.latest_posts("conclusion", limit=300)
        accepted = [post for post in conclusions if post["verdict"] == "accepted"]
        merged = ", merged into the integration branch, where new work starts" if board.get("integration") else ""
        lines = [f"Established, accepted{merged} ({len(accepted)}):"]
        for post in accepted[:LEDGER_LINES]:
            lines.append(f"- #{post['id']} {short(post)} ({post['author']})")
        lines += more(accepted) or ([] if accepted else ["- nothing yet"])
        waiting = [post for post in conclusions if post["verdict"] in ("", "contested") and post["state"] == "visible"]
        lines.append(f"Waiting for a review or a decision ({len(waiting)}):")
        for post in waiting[:LEDGER_LINES]:
            if post["verdict"] == "contested":
                state = "challenged"
            else:
                state = "endorsed" if endorsed_post(board, post) else "in review"
            lines.append(f"- #{post['id']} {short(post)} ({post['author']}, {state})")
        lines += more(waiting)
        working = [task for task in board.tasks("working") if task["kind"] not in SHORT_KINDS]
        lines.append(f"Under way ({len(working)}):")
        now = time.time()
        for task in working[: 2 * LEDGER_LINES]:
            if task["kind"] == "job":
                record = json.loads(board.get(f"job:{task['id']}") or "{}")
                lines.append(f"- the hub watches job {task_ref(task['id'])} {short(task)}: {state_line(record, now)}")
            else:
                lines.append(f"- {task['assignee']}: task {task_ref(task['id'])} {short(task)}")
        lines += more(working, 2 * LEDGER_LINES)
        queued = []
        for task in board.tasks("open") + board.tasks("assigned"):
            if task["kind"] in ("work", "revise", "answer"):
                queued.append(task)
        ready = [task for task in queued if self.ready(task)]
        lines.append(f"Waiting to start ({len(ready)} ready, {len(queued) - len(ready)} after other tasks):")
        for task in ready[:LEDGER_LINES]:
            lines.append(f"- task {task_ref(task['id'])} {short(task)} ({task['role'] or 'any role'})")
        lines += more(ready)
        needs = []
        for post in board.latest_posts("blocker", limit=50) + board.latest_posts("question", limit=50):
            if post["state"] == "visible" and post["author"] in agents and not self.answered(int(post["id"])):
                needs.append(post)
        lines.append(f"Blocked or asked, with no answer yet ({len(needs)}):")
        for post in needs[:LEDGER_LINES]:
            lines.append(f"- #{post['id']} [{post['type']}] {short(post)} ({post['author']})")
        lines += more(needs)
        return "\n".join(lines)

    def related(self, task: dict[str, Any], words: list[str]) -> list[dict[str, Any]]:
        """Return the posts closest to `task`, at most 8: by meaning once the board has its vector, else by its
        `words`; not its own posts, nor conclusions, goals and the hub's records.
        """
        found = []
        vector = self.board.vector_of("task", task["id"])
        if vector is not None:
            for ref, _ in self.board.nearest("post", vector, 24):
                post = self.board.get_post(ref)
                if post is not None:
                    found.append(post)
        elif words:
            found = self.board.search(" ".join(words[:12]), limit=24, any_word=True)
        kept = []
        for post in found:
            if post["task"] == task["id"] or post["state"] != "visible":
                continue
            if post["type"] in ("conclusion", "goal", "action", "review", "decision", "report", "checkpoint"):
                continue
            kept.append(post)
        return kept[:8]

    def planning_sections(self, task: dict[str, Any]) -> list[str]:
        """Return what planning task `task` plans from: the frontier of the work, its lead's area alone, which it must
        never create again; for the Admin's planner the open areas; and whether its agents may read ATLAS Search.
        """
        area = task["subforum"] if task["kind"] == "lead" else None
        sections = [
            "The frontier of the work, from the work graph: never create again what it shows ready, waiting, under way "
            "or finished; plan what is missing, what the loose ends call for, the way round what is blocked, and "
            "around what holds work up while agents have nothing to do. "
            f"graph_frontier gives it all, and graph_node a piece of work in full.\n{self.frontier(area, DIGEST_SHOWN)}"
        ]
        forums = [
            f"- {name} (lead {forum['lead']}): {clipped(forum['goal'], AREA_GOAL_CHARS)}"
            for name, forum in self.subforums().items()
            if forum["state"] == "open"
        ]
        if forums and task["kind"] in ("dispatch", "tend"):
            sections.append(
                "The open subforums, one per area of the goal: put each task in the one of its area with "
                "subforum, so that its lead rolls its conclusion up with the others of the area.\n" + "\n".join(forums)
            )
        if self.owner_atlas():
            sections.append(
                "The agents of this subforum may read ATLAS Search, ATLAS's internal notes, meetings, papers, code "
                "and tickets, with the aos_ tools, on the runners of users who added it: say so in a task where "
                "ATLAS's own documents would help."
            )
        return sections

    def digest(self, actor: Actor, task_id: Any) -> str:
        """Return what `actor` needs to know to start its task, in at most DIGEST_CHARS: the goal, where the swarm
        stands, what its task builds on, the related posts and the crew. When they do not all fit, the related posts
        give way first, and the results the task builds on share what is left; the crew is always there.
        """
        task = self.own_task(actor, task_id)
        board = self.board
        head = []  # what the digest always holds, before the results the task builds on
        goal = board.get("goal")
        if len(goal) > self.settings.body_chars:  # the Admin's goal may be long: the digest keeps room for the rest
            goal = f"{goal[: self.settings.body_chars]} ... (the whole goal: board_read #{board.get('goal_post')})"
        if goal:
            head.append(f"Goal of the swarm: {goal}")
        head.append(f"Where the swarm stands, kept by the hub:\n{self.ledger()}")
        if task["kind"] in PLANNING_KINDS:  # first, so that the cut of a long digest spares what a planner plans from
            head += self.planning_sections(task)
        agent = board.actor(actor.name)
        if task["role"] and agent is not None and task["role"] != agent["role"]:
            meant = task["role"]
            job = self.config.specialists[meant].description if meant in self.config.specialists else ""
            job = job or self.made_roles().get(meant, ("", ""))[1]
            head.append(
                f"This task was meant for a {meant}, and none was free, so it is yours: work as one would. "
                f"{job}".strip()
            )
        if task["closes"]:
            texts = {comment["label"]: comment["text"] for comment in board.comments()}
            closes = [f"- {label}: {texts.get(label) or '(no text registered)'}" for label in task["closes"]]
            head.append(
                "Your task closes these review comments: say in your report how, with the change or the evidence.\n"
                + "\n".join(closes)
            )
        waiting = self.unanswered(actor.name)
        if waiting:
            head.append(
                "Messages that wait for your answer: answer each with message, to its sender, with reply_to its "
                "id, before you report.\n" + "\n".join(waiting_lines(waiting))
            )
        name = task_ref(task["id"])
        notes = [message for message in board.messages(name, limit=NOTES) if message["recipient"] == name]
        if notes:
            head.append(
                "Messages to your task before you took it; answer one that asks something with message, to its "
                "sender:\n"
                + "\n".join(
                    f"- #{note['id']} from {note['sender']}: {clipped(note['body'], NOTE_CHARS)}"
                    for note in reversed(notes)
                )
            )
        around = self.neighbours(task)
        if around:
            head.append(around)
        checkpoint = board.get_post(int(board.get("checkpoint_post") or 0))
        if checkpoint is not None:
            body = checkpoint["body"].strip()
            if len(body) > CHECKPOINT_CHARS:
                body = f"{body[:CHECKPOINT_CHARS]} ... (read the rest with board_read #{checkpoint['id']})"
            head.append(f"The checkpoint #{checkpoint['id']} the swarm continues from:\n{body}")
        inputs: list[tuple[str, str]] = []  # the line of each task the task builds on, and its result
        handed = board.releases() if task["after"] else {}
        for earlier in task["after"]:
            found = board.get_task(earlier)
            result = board.get_post(found["result"]) if found is not None and found["result"] else None
            if found is None:
                continue
            part = board.get_post(handed[(earlier, task["id"])]) if (earlier, task["id"]) in handed else None
            if result is None and part is not None:
                inputs.append((
                    f"- task {task_ref(found['id'])} {found['status']}, which handed you this part of its result "
                    f"before its report: #{part['id']} {part['title']} (by {part['author']}):",
                    part["body"],
                ))  # fmt: skip
                continue
            if result is None:
                inputs.append((f"- task {task_ref(found['id'])} {found['status']}, no result: {found['title']}", ""))
                continue
            verdict = f", {result['verdict']}" if result["verdict"] else ""
            inputs.append((
                f"- task {task_ref(found['id'])} {found['status']}: #{result['id']} [{result['type']}{verdict}] "
                f"{result['title']} (by {result['author']}):",
                result["body"],
            ))  # fmt: skip
        tail = []  # what the digest always holds, after them
        earlier = []  # the posts of the attempts before this one: the agent goes on from where they stopped
        for post in board.posts_of_task(task["id"], limit=8):
            if post["state"] == "visible":
                earlier.append(f"- #{post['id']} [{post['type']}] {post['title']} (by {post['author']})")
        if earlier:
            tail.append(
                "An earlier attempt at your task posted these; read them with board_read, and go on from where it "
                "stopped instead of starting over:\n" + "\n".join(earlier)
            )
        pinned = []
        for post in board.latest_posts(limit=200):
            if post["pinned"] and post["type"] not in ("goal", "checkpoint", "report") and post["state"] == "visible":
                pinned.append(f"- #{post['id']} [{post['type']}] {post['title']} (by {post['author']})")
        if pinned:
            tail.append("Pinned:\n" + "\n".join(pinned[:5]))
        words = WORD.findall(f"{task['title']} {task['detail']}")
        rejected = [post for post in board.latest_posts("conclusion", limit=300) if post["verdict"] == "rejected"]
        if rejected:
            lines = [f"- #{post['id']} {post['title']}" for post in rejected[:3]]
            tail.append("Rejected by the Admin; do not repeat it:\n" + "\n".join(lines))
        related: list[tuple[str, str]] = []  # the line of each related post, and its text for the closest
        for post in self.related(task, words):
            verdict = f" [{post['verdict']}]" if post["verdict"] else ""
            line = f"- #{post['id']} [{post['type']}]{verdict} {post['title']} (by {post['author']})"
            said = clipped(post["body"], RELATED_CHARS) if len(related) < RELATED_FULL else ""
            related.append((line, said))
        crew = self.crew_section()
        always = "\n\n".join(part for part in [*head, *tail, crew] if part)
        room = DIGEST_CHARS - len(always) - 4  # for the results the task builds on, then for the related posts
        built = inputs_section(inputs, room)
        near = related_section(related, room - len(built) - 2)
        sections = [part for part in [*head, built, *tail, near] if part]
        text = "\n\n".join([*sections, crew] if crew else sections)
        if len(text) <= DIGEST_CHARS:
            return text
        # What it always holds is longer than the digest: the cut falls before the crew, which it keeps.
        cut = "\n[digest cut short]"
        kept = "\n\n".join(sections)[: max(0, DIGEST_CHARS - len(crew) - len(cut) - 2)]
        return f"{kept}{cut}\n\n{crew}" if crew else kept[: DIGEST_CHARS - len(cut)] + cut

    def neighbours(self, task: dict[str, Any]) -> str:
        """Return the part of a digest on the tasks next to `task` in the work graph, those it waits for and those
        that wait for it, each with its state and agent: whom a message to a task by its number reaches. "" for none.
        """
        graph = self.graph()
        inputs = []
        for earlier in task["after"]:
            found = graph.tasks.get(earlier)
            if found is not None:
                inputs.append(neighbour_text(found))
        waiting = []
        for other in graph.tasks.values():
            if task["id"] in other["after"] and other["status"] not in ("done", "failed", "cancelled"):
                waiting.append(neighbour_text(other))
        parts = []
        if inputs:
            parts.append("it waits for " + "; ".join(capped_list(inputs, NEIGHBOURS)))
        if waiting:
            parts.append("these wait for it: " + "; ".join(capped_list(waiting, NEIGHBOURS)))
        if not parts:
            return ""
        return (
            f"Your task in the work graph: {', and '.join(parts)}. Message any of them by its number, such as t12, "
            "to coordinate: whoever works on it hears it, or whoever takes it later."
        )

    def crew_section(self) -> str:
        """Return the section of a digest on the crew, by role, the agent's own included: who is who, and what the
        agents of each role may do, their files and their skills' tools; "" without agents.
        """
        by_role: dict[str, list[str]] = {}
        abouts: dict[str, str] = {}
        kits: dict[str, list[str]] = {}
        for agent in self.agents():
            by_role.setdefault(str(agent["role"]), []).append(str(agent["name"]))
            abouts.setdefault(str(agent["role"]), self.about(agent))
            kit = kits.setdefault(str(agent["role"]), [MODE_WORDS.get(self.spec_of(str(agent["name"])).mode, "")])
            for tool in self.skill_tools(str(agent["name"])):
                if tool not in kit:
                    kit.append(tool)
        if not by_role:
            return ""
        crew = []
        for role, names in by_role.items():
            said = abouts[role] if len(abouts[role]) <= ABOUT_CHARS else abouts[role][: ABOUT_CHARS - 3] + "..."
            crew.append(f"- {role} ({', '.join(names)}; {', '.join(kits[role])}): {said}")
        return (
            "The crew, by role; read a profile with the profiles tool, and tag an agent with @name or message it "
            "when it should know or can help:\n" + "\n".join(crew)
        )
