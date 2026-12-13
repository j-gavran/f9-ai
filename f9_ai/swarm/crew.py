"""The agents of a swarm: the Admin starts each on a task of its own, on a model of its crew; the hub runs the
process of each task, holds it to its limits, and tells its agent between turns what concerns it.

Plain code, no model: budgets, loops and stalls are all mechanical.
"""

import re
import threading
import time
from pathlib import Path
from typing import Any

from f9_ai.agents.agent import WRAP_UP
from f9_ai.agents.claude import EFFORTS, ClaudeModel
from f9_ai.cern.gateway import CernModel, ready
from f9_ai.compute.hosts import LocalModel
from f9_ai.config import Config, check_effort
from f9_ai.swarm.allocations import taken_out
from f9_ai.swarm.board import Board, BoardError, mentioned, task_ref, tool_counts
from f9_ai.swarm.executor import Executor, LocalExecutor, task_key, task_of_key
from f9_ai.swarm.lifecycle import GONE, discard, scratch_of
from f9_ai.swarm.powers import Actor, Forbidden
from f9_ai.swarm.quota import LIMIT_EXIT
from f9_ai.swarm.specs import NAME, RESERVED, AgentSpec, CrewFile, CrewModel, seats

LOOP_WARN = 3  # the same tool call this many times in a row earns a warning
LOOP_STOP = 5  # and this many ends the task
WORD = re.compile(r"[A-Za-z0-9_]{4,}")
NEWS_RELATED = 3  # posts and tasks of others on its topic that a working agent hears of per turn
NEWS_NEAR = 100  # the posts, and the tasks, closest in meaning to an agent's task, among which its news are
COMMON = frozenset(
    "about after also been before both check could does done each find from have into just make more most must "
    "need only other over same should some such than that their them then there these they this those through "
    "under until what when where which while will with without would your task tasks".split()
)  # too common to tie a post to the topic of a task
OUTCOMES = ("done", "failed", "blocked")  # what a task reports
# The evidence of a result: what its agent said, and what its process measured, each this long at most.
EVIDENCE_CHARS = 500
EVIDENCE_FILES = 200
EVIDENCE_COMMANDS = 20
EVIDENCE_OUTPUT = 600
REPORTED = ("conclusion", "finding", "blocker")  # the posts a task's report makes
UNFINISHED = "Unfinished, its next run goes on"  # the title of the report of a run that stopped unfinished
FAILING_SECONDS = 3600.0  # a model whose runs stop twice in this time keeps failing: the Admin hears so once in it
LOW_BUDGET = 0.8  # the share of its token budget at which an agent is told to wrap up
ANSWER_EVERY = 5  # turns between the reminders of the messages that wait for an agent's answer
TITLE_IDS = re.compile(r"(?:task\s+)?#\d+|\bf/[a-z0-9_-]+/\d+|(?-i:\bt\d+\b)", re.IGNORECASE)  # posts, tasks by number
DIGEST_CHARS = 24000  # about 6000 tokens: the goal, the agents at work, the latest results and the related posts fit
DIGEST_SHOWN = 8  # results, guidance and earlier posts of each kind that a digest names
TITLE_CHARS = 90  # of a title in a digest's lists
RELATED_FULL = 3  # related posts whose text a digest carries in full, besides the titles of the rest
RELATED_CHARS = 400  # of each
EXCERPT_CHARS = 160  # of a post on an agent's topic, in its news
QUIET_TYPES = ("goal", "decision", "report")  # posts that are no news on an agent's topic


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


def topic(text: str) -> set[str]:
    """Return the words of `text` that tie a post or a task to it: four letters or more, and not too common."""
    words = set()
    for word in WORD.findall(text):
        if word.lower() not in COMMON:
            words.add(word.lower())
    return words


def post_line(post: dict[str, Any]) -> str:
    """Return a post as a digest lists it: its number, type, verdict, title and author."""
    verdict = f", {post['verdict']}" if post["verdict"] else ""
    return f"- #{post['id']} [{post['type']}{verdict}] {clipped(post['title'], TITLE_CHARS)} (by {post['author']})"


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


class Crew:
    """Start the agents the Admin names on their tasks, run each task in its own process, and answer the agents
    between turns.
    """

    def __init__(
        self, config: Config, board: Board, directory: Path, config_file: Path, executor: Executor | None = None
    ) -> None:
        self.config = config
        self.settings = config.swarm
        self.board = board
        self.directory = directory
        self.config_file = config_file
        self.hosts_report: list[dict[str, Any]] = []  # the hub's last probe, for the free slots
        self.executor = executor or LocalExecutor()  # where the processes of the tasks run
        # Per attempt at a task: its tokens and dollars at its last heartbeat.
        self._last: dict[tuple[int, int], tuple[int, int, int, float, int, float]] = {}
        self._tools: dict[tuple[int, int], dict[str, int]] = {}  # each attempt's tool calls, as it last told
        # Of each model of the gateway whose server failed runs: when they stopped, in the last FAILING_SECONDS, and
        # when the Admin last heard of it.
        self._failing: dict[str, list[float]] = {}
        self._failing_told: dict[str, float] = {}
        # A lock per task for its report: one sent again while its first waits, such as on a slow board, gets its post.
        self._reports = threading.Lock()
        self._reporting: dict[int, threading.Lock] = {}
        (directory / "logs").mkdir(exist_ok=True)

    # The agents the Admin started, on the crew's models.

    def spec_of(self, name: str) -> AgentSpec:
        """Return the settings of agent `name`: its model and effort, and the limits of its task, the config's but
        those its Admin gave it.
        """
        actor = self.board.actor(name)
        if actor is None or actor["rank"] != "agent":
            raise BoardError(f"There is no agent {name}.")
        limits = actor["limits"] or {}
        return AgentSpec(
            name=name, model=actor["model"], effort=actor["effort"], mode=self.settings.agent_mode,
            max_turns=int(limits.get("max_turns", self.settings.agent_turns)),
            task_tokens=int(limits.get("task_tokens", self.settings.agent_tokens)),
            task_minutes=float(limits.get("task_minutes", self.settings.agent_minutes)),
        )  # fmt: skip

    def owner_atlas(self) -> bool:
        """Return whether the owner of the swarm added ATLAS Search: as its runner says, or on a swarm of your own,
        whose hub runs as its owner, by the token.
        """
        found = self.executor.atlas()
        return self.config.atlas.token(self.config.cern.private()) is not None if found is None else found

    def agents(self) -> list[dict[str, Any]]:
        """Return the agents the Admin started and that did not retire, in the order of their start."""
        return [actor for actor in self.board.agents() if actor["status"] != "retired"]

    def set_crew(self, crew: CrewFile) -> None:
        """Take `crew` as the crew of the swarm: the Admin's model and the models it may start agents on."""
        self.config.crew = crew

    def offers(self) -> list[CrewModel]:
        """Return the models the Admin may start agents on: of the config, since one that left it has no pc any more."""
        return [offer for offer in self.config.crew.models if offer.model in self.config.models]

    def offer(self, model: str, effort: str | None) -> CrewModel:
        """Return the entry of the crew's models that starts agents on `model` at `effort`."""
        found = []
        names: list[str] = []
        for offer in self.offers():
            if offer.model == model:
                found.append(offer)
            if offer.model not in names:
                names.append(offer.model)
        if not names:
            raise BoardError(
                "The subforum has no crew yet: its owner picks the models the Admin may start agents on, on its "
                "website, under Crew."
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

    def seat(self, model: str, effort: str | None) -> str | None:
        """Return the effort of one more agent on `model` at `effort`, if the crew's models allow it."""
        if model not in self.config.models:
            raise BoardError(f"There is no model {model}.")
        offer = self.offer(model, effort)
        effort = offer.effort or effort
        try:
            check_effort(effort, [model], self.config.models, "start")
        except ValueError as e:
            raise BoardError(str(e)) from e
        hired = self.hired(offer)
        if offer.agents is not None and hired + 1 > offer.agents:
            at = f" at {offer.effort} effort" if offer.effort else ""
            raise BoardError(
                f"The crew may have {offer.agents} agent(s) on {model}{at}, and has {hired}: start one once one of "
                "them is done, or stop one."
            )
        return effort

    def hire(
        self,
        by: str,
        name: str,
        model: str,
        effort: str | None = None,
        limits: dict[str, float] | None = None,
        skills: list[str] | None = None,
    ) -> str:
        """Add agent `name` on `model` at `effort` to the crew, with the `limits` its Admin gave its task, its turns,
        tokens and minutes, and the `skills` of the library it gave it; and return its name.
        """
        if not NAME.match(name) or name in RESERVED or self.board.actor(name) is not None:
            raise BoardError(f"An agent needs a new name of up to 32 letters, digits, - and _, not {name!r}.")
        for skill in skills or []:
            if self.board.skill(skill) is None:
                known = ", ".join(found["name"] for found in self.board.skills()) or "no skill yet"
                raise BoardError(f"No skill {skill!r} in the library, which has {known}.")
        effort = self.seat(model, effort)
        self.board.add_actor(name, "agent", model=model, effort=effort, limits=limits, skills=skills)
        at = f" at {effort} effort" if effort else ""
        self.board.log("hire", by, name, f"Started on {model}{at}.")
        return name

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

    def recover(self) -> None:
        """Run again the tasks a previous hub left working, since their processes are gone: no fault of theirs, so the
        run does not count as a failed one.
        """
        for task in self.board.tasks("working"):
            self._release(task, "the hub restarted", failed=False)

    # Where the agents' work runs.

    def capacity(self, model: LocalModel) -> int:
        """Return how many requests the servers of `model` can take at once, from the last probe; not on the pcs F9
        AI's masters took out of it.
        """
        return capacity_of(model, self.hosts_report, self.executor.taken_out(), self.settings.skip_hosts)

    def running(self, model: str) -> int:
        """Return how many tasks run on `model` now."""
        count = 0
        for task in self.board.tasks("working"):
            if task["model"] == model:
                count += 1
        return count

    def free(self, model: str) -> bool:
        """Return whether a task may start on `model` now: a Claude model, a CERN one with its key and the way to the
        gateway, or a local one with a free slot.
        """
        found = self.config.models.get(model)
        if found is None:
            return False  # it left the config: its agents retire once their task is over
        room = self.capacity(found) if isinstance(found, LocalModel) else None
        verdict = self.executor.admits(model, room)  # the daemon's pool, shared fairly with the other users
        if verdict is not None:
            return verdict
        if isinstance(found, CernModel):
            return ready(self.config.cern, found) is None
        if isinstance(found, ClaudeModel):
            return True
        return self.running(model) < (room or 0)

    def cancel(self, task_id: int, by: str, reason: str) -> None:
        """Cancel a task that is not over: its agent stops before its next turn."""
        task = self.board.get_task(task_id)
        if task is None:
            raise BoardError(f"There is no task {task_id}.")
        if task["status"] in ("done", "failed", "cancelled"):
            raise BoardError(f"Task {task_ref(task_id)} is {task['status']} already.")
        self.board.update_task(task_id, status="cancelled")
        self.board.log("cancel", by, task["assignee"] or "hub", reason or f"Task {task_ref(task_id)} cancelled")

    def schedule(self) -> list[int]:
        """Start the task of each agent that waits for it, once a slot of its model is free, and return the tasks
        started. Not while a process of an earlier run of the task still runs, such as one that reported and cleans up
        the worktree the next run takes. Nothing starts while the swarm is paused.
        """
        if self.board.get("status") != "running":
            return []
        started = []
        for task in self.board.tasks("assigned"):
            agent = self.board.actor(task["assignee"]) if task["assignee"] else None
            if agent is None or agent["status"] == "retired" or agent["task"] is not None:
                continue
            if self.executor.running(task_key(task["id"])) or not self.free(str(agent["model"])):
                continue
            self.start(task, str(agent["name"]), str(agent["model"]))
            begun = self.board.get_task(task["id"])
            if begun is not None and begun["status"] == "working":  # its runner took it: a run, for the timeline
                said = f"{agent['name']} starts run {task['attempts'] + 1} of it on {agent['model']}."
                self.board.log("run", "hub", task_ref(task["id"]), said)
                started.append(task["id"])
        return started

    def start(self, task: dict[str, Any], agent: str, model: str) -> None:
        """Start the process of `agent` on `task` with `model`."""
        now = time.time()
        self.board.update_task(
            task["id"], status="working", model=model, started=now, heartbeat=now, attempts=task["attempts"] + 1,
            turns=0, tokens=0, usd=0.0, calls=[], warned=0,
        )  # fmt: skip
        self.board.set_task(agent, task["id"])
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
            self.board.update_task(task["id"], status="assigned", attempts=task["attempts"])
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
                continue  # not the process of a task, such as the Admin's session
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
        """Give up a run of a task that ended without a report: its agent runs it again, or it fails for good once
        `attempts` of its runs ended so. A run counts as a failed one if `failed`: not one that a restart of the hub
        ended, nor one that reported, such as a run stopped at its turns, which goes on in the next.
        """
        if task["assignee"]:
            self.board.set_task(task["assignee"], None)
        failures = task["failures"] + (1 if failed else 0)
        if failures < self.settings.attempts and reason != "the swarm stopped":
            self.board.update_task(task["id"], status="assigned", failures=failures)
            self.board.log(
                "retry", "hub", task["assignee"] or "hub", f"Task {task_ref(task['id'])} runs again: {reason}."
            )
            return
        self.board.update_task(task["id"], status="failed", failures=failures)
        self.board.raise_item("failed", f"Task {task_ref(task['id'])} failed: {reason}.", agent=task["assignee"])

    # What a working agent hears from the hub.

    def budget(self, name: str) -> dict[str, Any]:
        """Return the budget of the task of agent `name`: its turns, tokens and minutes, and the mode of its tools."""
        spec = self.spec_of(name)
        return {"turns": spec.max_turns, "tokens": spec.task_tokens, "minutes": spec.task_minutes, "mode": spec.mode}

    def wrapping_up(self, name: str, task: dict[str, Any]) -> bool:
        """Return whether agent `name` was told to wrap up its task `task`, at its last heartbeat: its turns, or
        its tokens, run out.
        """
        spec = self.spec_of(name)
        return task["turns"] >= spec.max_turns - WRAP_UP or task["tokens"] >= spec.task_tokens * LOW_BUDGET

    def own_task(self, actor: Actor, task_id: Any, working: bool = True) -> dict[str, Any]:
        """Return the task `task_id` of `actor`, which must still be working on it if `working`."""
        task = self.board.get_task(int(task_id))
        if task is None or task["assignee"] != actor.name or (working and task["status"] != "working"):
            raise Forbidden(f"{actor.name} is not working on task {task_id}.")
        return task

    def heartbeat(self, actor: Actor, data: dict[str, Any]) -> dict[str, Any]:
        """Record a working agent's progress and answer with its news, and whether it must stop.

        A process whose task is over, or whose report opened it again for its next run, is told to stop; its last
        beat, after its closing reply, meters it. A beat of an earlier run, once the next began, meters that run alone
        and leaves the task to the next.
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
        turns = int(data.get("turns") or 0)
        waiting = self.unanswered(actor.name)
        if waiting and turns and turns % ANSWER_EVERY == 0:
            news.append(
                f"[hub] {len(waiting)} message(s) wait for your answer, which you send before you report, with "
                "message and reply_to:\n" + "\n".join(waiting_lines(waiting))
            )
        if self.settings.post_every:
            silent = self.silent_turns(actor.name, task, turns)
            if silent and silent % self.settings.post_every == 0:
                news.append(
                    f"[hub] {silent} turns without a post: check in with the others. Post as a finding what you "
                    "established that others may lack, the result in plain words in its title and the evidence in its "
                    "body; and if you need something, say what and from whom, with @name. With nothing new, go on: "
                    "post no notes of progress."
                )
        minutes = (time.time() - (task["started"] or time.time())) / 60
        budget = self.budget(actor.name)
        if before < budget["tokens"] * LOW_BUDGET <= tokens < budget["tokens"]:
            news.append(
                f"[hub] You have used {tokens} of your {budget['tokens']} tokens. Finish the step you are on, post "
                "what you found, and report: the task stops when they are spent."
            )
        stop = None
        if self.board.get("status") != "running":
            stop = "The swarm is pausing."
        elif tokens >= budget["tokens"]:
            stop = f"Your budget of {budget['tokens']} tokens for this task is spent."
        elif minutes >= budget["minutes"]:
            stop = f"Your {budget['minutes']:g} minutes for this task are up."
        elif len(calls) >= LOOP_STOP and len(set(calls[-LOOP_STOP:])) == 1:
            stop = f"You made the same tool call {LOOP_STOP} times in a row."
            self.board.log("loop", "hub", actor.name, f"Task {task_ref(task['id'])} stopped: {stop}")
        elif len(calls) >= LOOP_WARN and len(set(calls[-LOOP_WARN:])) == 1 and not task["warned"]:
            self.board.update_task(task["id"], warned=1)
            news.append(
                f"[hub] You made the same tool call {LOOP_WARN} times in a row. Change your approach, or report what "
                "blocks you."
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
            output_tokens=counts[2] - last[2], usd=counts[3] - last[3], task=task["id"],
            runner=self.executor.where(task_key(task["id"])), requests=max(counts[4] - last[4], 0),
            extra_usd=max(counts[5] - last[5], 0.0),
        )  # fmt: skip
        self._last[key] = counts

    def news(self, name: str, task: dict[str, Any]) -> list[str]:
        """Return what agent `name` has not heard yet, working on `task`: messages to it, posts that mention it,
        answer it or build on its posts, the Admin's guidance, and the posts and tasks of others closest to the
        topic of its task. What came before the task started is in its digest.
        """
        messages, posts = self.board.unseen(name)
        lines = []
        for message in messages:
            lines.append(message_line(message))
        mine = set()
        for own in self.board.posts_by(name, limit=200):
            mine.add(own["id"])
        # The words of the goal are in every task: only the others tell its topic. By meaning instead, once the board
        # has the task's vector: the posts and tasks closest to it.
        words = topic(f"{task['title']} {task['detail']}") - topic(self.board.get("goal") or "")
        vector = self.board.vector_of("task", task["id"])
        near = dict(self.board.nearest("post", vector, NEWS_NEAR)) if vector is not None else {}
        near_tasks = dict(self.board.nearest("task", vector, NEWS_NEAR)) if vector is not None else {}
        related: list[tuple[float, float, str]] = []  # how close, how recent, the line
        for post in posts:
            cited = sorted(set(post["refs"]) & mine)
            if name in mentioned(f"{post['title']} {post['body']}"):
                lines.append(
                    f"[{post['author']} mentions you in #{post['id']}] {post['title']} (read it with board_read, and "
                    "answer in its thread what it asks of you)"
                )
            elif post["parent"] in mine:
                lines.append(f"[{post['author']} replied to your #{post['parent']} in #{post['id']}] {post['title']}")
            elif cited:
                lines.append(f"[{post['author']} built on your #{cited[0]} in #{post['id']}] {post['title']}")
            elif post["created"] < (task["started"] or 0.0) or post["type"] in QUIET_TYPES:
                continue
            elif post["type"] == "guidance" and post["author"] == "admin":
                lines.append(f"[the Admin's guidance #{post['id']}] {post['title']}")
            else:
                close: float = 0
                if vector is not None:
                    similarity = near.get(post["id"], 0.0)
                    close = 2 + similarity if similarity >= self.settings.news_similarity else 0
                else:
                    close = len(words & topic(f"{post['title']} {post['body']}"))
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
        return lines

    def unanswered(self, name: str) -> list[dict[str, Any]]:
        """Return the messages that wait for the answer of agent `name`, oldest first: those of the Admin and of
        agents that are not retired.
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

    def report(self, actor: Actor, data: dict[str, Any], post: Any) -> dict[str, Any]:
        """Finish an agent's task with its report, and return the post that holds it: that of its first report, when
        the agent reports again, as after a call that timed out but went in. `post` is the hub's posting function,
        so a report goes through the same checks as any post.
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
            return self._report(actor, data, post)

    def _report(self, actor: Actor, data: dict[str, Any], post: Any) -> dict[str, Any]:
        """Post the report of an agent's task, for its Admin, once, and return the post and the task's status: done;
        or failed, blocked too, which the Admin decides about; or a run stopped at its turns or budget, which its agent
        goes on with in its next run, the last of `max_runs` failing.
        """
        task = self.own_task(actor, data.get("task"))
        if not data.get("fallback"):
            self.plain_title(actor.name, task["id"], str(data.get("title", "")))
        outcome = str(data.get("outcome", ""))
        if outcome not in OUTCOMES:
            raise BoardError(f"A task reports {', '.join(OUTCOMES)}, not {outcome or 'nothing'}.")
        # An agent answers the messages that wait for it before it reports; a report made for it, when its run
        # ended without one, goes in as it is.
        waiting = self.unanswered(actor.name)
        if waiting and not data.get("fallback"):
            raise BoardError(
                "Answer the messages that wait for you first, each with message, to its sender, and reply_to its "
                "id; then report.\n" + "\n".join(waiting_lines(waiting))
            )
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
            "refs": data.get("refs") or [], "task": task["id"], "topics": data.get("topics"),
        }  # fmt: skip
        post_id = int(post(actor, report))
        self.said_evidence(post_id, data)
        if stopped and data.get("failing"):
            self.model_failing(str(data["failing"]), task)
        raised = any(item["post"] == post_id for item in self.board.inbox())  # such as a blocker that tags the Admin
        if status != "assigned" and not raised:
            what = {"conclusion": "done", "blocker": "blocked", "finding": "failed"}[kind]
            subject = f"{actor.name}, task {task_ref(task['id'])}, {what}: {title}"[: self.settings.title_chars * 2]
            item = {"done": "conclusion", "blocked": "blocker"}.get(what, "failed")
            self.board.raise_item(item, subject, post=post_id, agent=actor.name)
        self.board.update_task(task["id"], status=status, result=post_id)
        self.board.set_task(actor.name, None)
        return {"post": post_id, "status": status}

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
        self.board.raise_item("model", subject)

    # The digest an agent starts its task from.

    def related(self, task: dict[str, Any]) -> list[dict[str, Any]]:
        """Return the posts closest to `task`, at most 8: by meaning once the board has its vector, else by its words;
        not its own posts, nor results, goals and the hub's records, which the digest lists apart.
        """
        found = []
        vector = self.board.vector_of("task", task["id"])
        if vector is not None:
            for ref, _ in self.board.nearest("post", vector, 24):
                post = self.board.get_post(ref)
                if post is not None:
                    found.append(post)
        else:
            words = WORD.findall(f"{task['title']} {task['detail']}")
            found = self.board.search(" ".join(words[:12]), limit=24, any_word=True) if words else []
        kept = []
        for post in found:
            if post["task"] != task["id"] and post["type"] not in ("conclusion", *QUIET_TYPES):
                kept.append(post)
        return kept[:8]

    def digest(self, actor: Actor, task_id: Any) -> str:
        """Return what `actor` needs to know to start its task, in at most DIGEST_CHARS: the goal, the other agents at
        work, what waits for its answer, what an earlier run of its task posted, the Admin's guidance, the latest
        results, and the posts related to its task, which give way first when they do not all fit.
        """
        task = self.own_task(actor, task_id)
        board = self.board
        sections = []
        goal = board.get("goal")
        if len(goal) > self.settings.body_chars:  # the Admin's goal may be long: the digest keeps room for the rest
            goal = f"{goal[: self.settings.body_chars]} ... (the whole goal: board_read #{board.get('goal_post')})"
        if goal:
            sections.append(f"Goal of the swarm: {goal}")
        others = []
        for other in board.tasks("working"):
            if other["assignee"] != actor.name:
                title = clipped(other["title"], TITLE_CHARS)
                others.append(f"- {other['assignee']} ({other['model']}): task {task_ref(other['id'])} {title}")
        if others:
            sections.append(
                "The other agents at work, each on its task: message one, or tag it with @name in a post, when it "
                "should know or can help:\n" + "\n".join(others[: 3 * DIGEST_SHOWN])
            )
        waiting = self.unanswered(actor.name)
        if waiting:
            sections.append(
                "Messages that wait for your answer: answer each with message, to its sender, with reply_to its "
                "id, before you report.\n" + "\n".join(waiting_lines(waiting))
            )
        earlier = [post_line(post) for post in board.posts_of_task(task["id"], limit=DIGEST_SHOWN)]
        if earlier:
            sections.append(
                "An earlier run of your task posted these; read them with board_read, and go on from where it "
                "stopped instead of starting over:\n" + "\n".join(earlier)
            )
        guidance = [post_line(post) for post in board.latest_posts("guidance", limit=DIGEST_SHOWN)]
        if guidance:
            sections.append("The guidance of the Admin and the owner, the latest first:\n" + "\n".join(guidance))
        results = []
        for post in board.latest_posts("conclusion", limit=DIGEST_SHOWN):
            if post["task"] != task["id"]:
                results.append(post_line(post))
        if results:
            sections.append(
                "The latest results of the swarm; do not repeat one the Admin rejected:\n" + "\n".join(results)
            )
        related: list[tuple[str, str]] = []  # the line of each related post, and its text for the closest
        for post in self.related(task):
            said = clipped(post["body"], RELATED_CHARS) if len(related) < RELATED_FULL else ""
            related.append((post_line(post), said))
        text = "\n\n".join(sections)
        near = related_section(related, DIGEST_CHARS - len(text) - 2)
        text = f"{text}\n\n{near}" if near else text
        return text if len(text) <= DIGEST_CHARS else text[: DIGEST_CHARS - 20] + "\n[digest cut short]"
