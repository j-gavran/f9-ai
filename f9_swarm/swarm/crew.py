"""The members of a swarm: who takes which task on which model, the process of each task, and what the hub
tells a working agent between its turns.

Plain code, no model: assignment by priority, budgets, loops and stalls are all mechanical.
"""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from f9_swarm.agents.claude import ClaudeModel
from f9_swarm.compute.hosts import LocalModel
from f9_swarm.config import Config, check_effort
from f9_swarm.swarm.board import Board, BoardError
from f9_swarm.swarm.ladder import Ladder
from f9_swarm.swarm.powers import Actor, Forbidden
from f9_swarm.swarm.reputation import LEVELS, Reputation
from f9_swarm.swarm.roles import TASK_KINDS, CrewAgent, slots, spec_of

LOOP_WARN = 3  # the same tool call this many times in a row earns a warning
LOOP_STOP = 5  # and this many ends the task
SUMMARY_EVERY = 3  # new posts in a thread before the scribe summarizes it again
DIGEST_CHARS = 8000  # about 2000 tokens
WORD = re.compile(r"[A-Za-z0-9_]{4,}")
OUTCOMES = {
    "work": ("done", "failed", "blocked"),
    "review": ("endorse", "challenge", "flag"),
    "summary": ("done",),
    "dispatch": ("done",),
    "moderate": ("done",),
    "brief": ("done",),
    "opinion": ("endorse", "challenge", "flag"),  # a second opinion on a disputed conclusion
    "lead": ("done",),  # a lead broke its subforum's sub-goal into tasks
    "rollup": ("done", "failed", "blocked"),  # a lead rolled its team's conclusions up into one
    "report": ("done",),  # the scribe's draft of the final report
    "checkpoint": ("done",),  # the scribe's checkpoint, which the swarm continues from
}
LONG_KINDS = ("report", "checkpoint")  # drafts that read the whole knowledge base: four times the budget
MATERIAL_CHARS = 12000
DISPATCH_EVERY = 600.0  # seconds between proposals of new tasks when the queue runs dry


class Crew:
    """Assign tasks to agents, run each task in its own process, and answer the agents between turns."""

    def __init__(
        self, config: Config, board: Board, directory: Path, config_file: Path, reputation: Reputation
    ) -> None:
        self.config = config
        self.reputation = reputation
        self.ladder = Ladder(config, board, reputation.records)
        self.settings = config.swarm
        self.board = board
        self.directory = directory
        self.config_file = config_file
        self.hosts_report: list[dict[str, Any]] = []  # the hub's last probe, for the free slots
        self._processes: dict[int, subprocess.Popen[bytes]] = {}
        self._last: dict[int, tuple[int, int, int, float]] = {}  # per task: tokens and dollars at the last heartbeat
        (directory / "logs").mkdir(exist_ok=True)

    # The crew.

    def spec_of(self, name: str) -> CrewAgent:
        """Return the settings of agent `name`: its entry in the crew, with its own models and effort."""
        actor = self.board.actor(name)
        if actor is None:
            raise BoardError(f"There is no agent {name}.")
        try:
            return spec_of(self.config.crew, actor)
        except ValueError as e:
            raise BoardError(str(e)) from e

    def enlist(self, agent: CrewAgent) -> None:
        """Add an agent of the crew file."""
        self.board.add_actor(
            agent.name, agent.rank, role=agent.role, model=agent.models[0], models=agent.models,
            effort=agent.effort, spec=agent.name,
        )  # fmt: skip
        self.reputation.start(agent.name)

    def replace(self, name: str) -> str:
        """Add a fresh agent like retired agent `name`: its role, models and effort, a new name and a new score."""
        actor = self.board.actor(name)
        if actor is None:
            raise BoardError(f"There is no agent {name}.")
        spec = self.spec_of(name)
        return self._add(spec, str(actor["spec"] or name), 1, spec.models, spec.effort)[0]

    def spawn(self, role: str, count: int, model: str | None = None, effort: str | None = None) -> list[str]:
        """Add `count` agents like the first agent of `role` in the crew, on `model` and at `effort` if given.

        Return their names.
        """
        like = None
        for agent in self.config.crew.values():
            if agent.role == role and agent.kind in TASK_KINDS:
                like = agent
                break
        if like is None:
            roles = sorted({agent.role for agent in self.config.crew.values() if agent.kind in TASK_KINDS})
            raise BoardError(f"No agent of the crew plays {role}; the roles are {', '.join(roles) or 'none'}.")
        if model is not None and model not in self.config.models:
            raise BoardError(f"There is no model {model}.")
        models = [model] if model else like.models
        try:
            check_effort(effort, models, self.config.models, f"The new {role}")
        except ValueError as e:
            raise BoardError(str(e)) from e
        return self._add(like, like.name, count, models, effort or like.effort)

    def _add(self, like: CrewAgent, spec: str, count: int, models: list[str], effort: str | None) -> list[str]:
        """Add `count` agents like `like`, named after its role, and return their names."""
        role = like.role
        taken = set()
        for actor in self.board.actors():
            taken.add(actor["name"])
        names: list[str] = []
        number = 0
        while len(names) < count:
            number += 1
            name = f"{role}-{number}"
            if name not in taken:
                self.board.add_actor(
                    name, like.rank, role=role, model=models[0], models=models, effort=effort, spec=spec
                )
                self.reputation.start(name)
                names.append(name)
        return names

    def recover(self) -> None:
        """Reopen the tasks a previous hub left working, since their processes are gone."""
        for task in self.board.tasks("working"):
            self._release(task, "the hub restarted")

    # Assignment.

    def role_for(self, task: dict[str, Any]) -> str | None:
        """Return the role that does `task`: the one it names, else the role of the first agent of its kind."""
        roles = set()
        for agent in self.config.crew.values():
            roles.add(agent.role)
        if task["role"] and task["role"] in roles:
            return str(task["role"])
        first = self.config.of_kind(task["kind"])
        return first.role if first is not None else None

    def capacity(self, model: LocalModel) -> int:
        """Return how many requests the servers of `model` can take at once, from the last probe."""
        per_server = slots(model.args)
        total = 0
        if not self.hosts_report:  # not probed yet: trust the config
            for host_name in model.hosts:
                if host_name not in self.settings.skip_hosts:
                    total += per_server
            return total
        for host in self.hosts_report:
            for server in host["servers"]:
                if server["name"] != model.name or host["error"]:
                    continue
                if server["healthy"]:
                    total += server["capacity"]
                elif server["usable"]:
                    total += per_server
        return total

    def running(self, model: str) -> int:
        """Return how many tasks run on `model` now."""
        count = 0
        for task in self.board.tasks("working"):
            if task["model"] == model:
                count += 1
        return count

    def models_of(self, actor: dict[str, Any]) -> list[str]:
        """Return the models of agent `actor`."""
        return list(actor["models"])

    def usable(self, names: list[str]) -> list[str]:
        """Return the models of `names` an agent may use in this swarm.

        On Claude alone, only the Claude ones. An agent of Claude models alone uses them; one with local models
        falls back to its Claude ones only when `claude_fallback` allows it.
        """
        claude = [name for name in names if isinstance(self.config.models[name], ClaudeModel)]
        if self.board.get("claude_only") or len(claude) == len(names):
            return claude
        if self.settings.claude_fallback:
            return list(names)
        return [name for name in names if name not in claude]

    def choose_model(self, names: list[str], avoid_family: str | None) -> str | None:
        """Return the first usable model of `names` with a free slot that is not of `avoid_family`, or None."""
        for name in self.usable(names):
            model = self.config.models[name]
            if model.family == avoid_family:
                continue  # models of one family do not review each other
            if isinstance(model, ClaudeModel) or self.running(name) < self.capacity(model):
                return name
        return None

    def idle(self, role: str) -> list[dict[str, Any]]:
        """Return the idle agents of `role` that may work, in the order of the crew."""
        found = []
        for actor in self.board.actors():
            if actor["role"] == role and actor["status"] in ("active", "probation") and actor["task"] is None:
                found.append(actor)
        return found

    def pick(self, role: str, avoid_family: str | None, busy: set[str]) -> tuple[str, str] | None:
        """Return the agent of `role` idle the longest whose model can take a task now, and that model.

        Every agent of the crew works, whatever its model: a local one needs a free slot, a Claude one none.
        When no agent of the role has a usable model of another family, as on Claude alone, a review goes to the
        same family rather than nowhere.
        """
        families = set()
        for actor in self.board.actors():
            if actor["role"] == role:
                for name in self.usable(self.models_of(actor)):
                    families.add(self.config.models[name].family)
        if families <= {avoid_family}:
            avoid_family = None
        last = self.board.busy_times()

        # A higher level first, as a reward. Then never busy, in the order of the crew, then idle the longest.
        def rank(actor: dict[str, Any]) -> tuple[int, float]:
            return -LEVELS.index(self.reputation.level(float(actor["score"]))), last.get(actor["name"], 0.0)

        for actor in sorted(self.idle(role), key=rank):
            if actor["name"] in busy:
                continue
            model = self.choose_model(self.models_of(actor), avoid_family)
            if model is not None:
                return str(actor["name"]), model
        return None

    def family_of_author(self, task: dict[str, Any]) -> str | None:
        """Return the model family behind the post a review task is about."""
        if task["kind"] != "review" or task["post"] is None:
            return None
        post = self.board.get_post(task["post"])
        if post is None or post["task"] is None:
            return None
        source = self.board.get_task(post["task"])
        if source is None or source["model"] not in self.config.models:
            return None
        return self.config.models[source["model"]].family

    # Subforums: a sub-goal each, led by a lead agent that rolls its team's conclusions up into one.

    def subforums(self) -> dict[str, Any]:
        """Return the subforums of the swarm by name: their sub-goal, lead and state."""
        found: dict[str, Any] = json.loads(self.board.get("subforums") or "{}")
        return found

    def family_of_lead(self, task: dict[str, Any]) -> str | None:
        """Return the model family of the lead of the subforum of work task `task`, which its team avoids."""
        forum = self.subforums().get(task["subforum"]) if task["kind"] == "work" and task["subforum"] else None
        lead = self.board.actor(forum["lead"]) if forum else None
        if lead is None or not lead["models"] or lead["models"][0] not in self.config.models:
            return None
        return self.config.models[lead["models"][0]].family

    def awaits_rollup(self, post_id: int) -> bool:
        """Return whether conclusion `post_id` belongs to an open subforum, whose lead rolls it up."""
        post = self.board.get_post(post_id)
        task = self.board.get_task(post["task"]) if post is not None and post["task"] else None
        if task is None or task["kind"] != "work" or not task["subforum"]:
            return False
        forum = self.subforums().get(task["subforum"])
        return forum is not None and forum["state"] == "open"

    def check_subforums(self) -> None:
        """Ask the lead of a subforum whose work is over to roll its team's conclusions up into one."""
        forums = self.subforums()
        for name, forum in forums.items():
            if forum["state"] != "open":
                continue
            tasks = self.board.tasks()
            work = [task for task in tasks if task["subforum"] == name and task["kind"] == "work"]
            planned = any(
                task["subforum"] == name and task["kind"] == "lead" and task["status"] == "done" for task in tasks
            )
            concluded = {
                post["id"] for post in self.board.latest_posts("conclusion", limit=300) if post["subforum"] == name
            }
            # The roll-up waits for the team's work, and for the reviews of its conclusions, not for decisions:
            # the Admin decides the roll-up, not each conclusion of the team.
            busy = False
            for task in tasks:
                running = task["status"] in ("open", "assigned", "working")
                if running and (task in work or (task["kind"] in ("review", "opinion") and task["post"] in concluded)):
                    busy = True
            if not planned or busy or not work:
                continue
            lines = []
            for post in self.board.latest_posts("conclusion", limit=300):
                if post["subforum"] == name and post["author"] != forum["lead"]:
                    lines.append(f"- #{post['id']} {post['title']} ({post['author']})")
            detail = (
                f"Your sub-goal: {forum['goal']}\nThe conclusions of your team:\n" + ("\n".join(lines) or "- none")
                + "\nPost one conclusion for the sub-goal with the report tool: the claim, and the evidence of your "
                "team, citing their conclusions in refs. Report failed if the sub-goal was not met."
            )  # fmt: skip
            lead = self.board.actor(forum["lead"])
            role = lead["role"] if lead is not None else ""
            self.board.add_task(
                "hub", f"Roll up subforum {name}", detail, role=role, priority=1, assignee=forum["lead"],
                kind="rollup", subforum=name,
            )  # fmt: skip
            forum["state"] = "rolling up"
            self.board.set("subforums", json.dumps(forums))

    def in_flight(self, kind: str) -> list[dict[str, Any]]:
        """Return the tasks of `kind` that are open or being worked on."""
        found = []
        for task in self.board.tasks():
            if task["kind"] == kind and task["status"] in ("open", "assigned", "working"):
                found.append(task)
        return found

    def dispatch(self, title: str, detail: str = "", post: int | None = None) -> int | None:
        """Queue a task for the dispatcher, when the swarm has one, and return it."""
        role = self.config.of_kind("dispatch")
        if role is None:
            return None
        self.board.set("last_dispatch", str(time.time()))
        return self.board.add_task("hub", title, detail, role=role.role, priority=1, kind="dispatch", post=post)

    def brief(self, detail: str) -> int | None:
        """Queue the Admin's briefing for the Clerk, when the swarm has one, and return the task."""
        role = self.config.of_kind("brief")
        if role is None:
            return None
        return self.board.add_task("hub", "Brief the Admin", detail, role=role.role, priority=1, kind="brief")

    def cancel(self, task_id: int, by: str, reason: str) -> None:
        """Cancel a task that is not over: its agent stops before its next turn."""
        task = self.board.get_task(task_id)
        if task is None:
            raise BoardError(f"There is no task {task_id}.")
        if task["status"] in ("done", "failed", "cancelled"):
            raise BoardError(f"Task #{task_id} is {task['status']} already.")
        self.board.update_task(task_id, status="cancelled")
        self.board.log("cancel", by, task["assignee"] or "hub", reason or f"Task #{task_id} cancelled")

    def draft(self, kind: str, guidance: str = "") -> int | None:
        """Queue the scribe's draft of the final report or of a checkpoint, and return it; one at a time."""
        scribe = self.config.of_kind("summary")
        if scribe is None:
            return None
        for task in self.in_flight(kind):
            return int(task["id"])
        board = self.board
        accepted = []
        rejected = []
        for post in reversed(board.latest_posts("conclusion", limit=500)):
            if post["verdict"] == "accepted":
                accepted.append(
                    f"- #{post['id']} {post['title']} ({post['author']}): {' '.join(post['body'].split())[:400]}"
                )
            elif post["verdict"] == "rejected":
                rejected.append(f"- #{post['id']} {post['title']}")
        open_tasks = []
        for task in board.tasks():
            if task["kind"] == "work" and task["status"] in ("open", "assigned", "working", "review"):
                open_tasks.append(f"- #{task['id']} {task['status']}: {task['title']}")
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
        if guidance.strip():
            ask += f"\nThe Admin asks: {guidance.strip()}"
        material = [
            f"The goal: {board.get('goal')}",
            "",
            "Accepted conclusions, the knowledge base:",
            *(accepted or ["- none"]),
        ]
        material += [
            "",
            "Rejected conclusions:",
            *(rejected or ["- none"]),
            "",
            "Work still open:",
            *(open_tasks or ["- none"]),
        ]
        detail = f"{ask}\n\n" + "\n".join(material)
        return board.add_task("hub", title, detail[:MATERIAL_CHARS], role=scribe.role, priority=1, kind=kind)

    def keep_busy(self) -> None:
        """Ask the dispatcher for the next tasks when there is no work left and agents are idle."""
        if self.in_flight("work") or self.in_flight("dispatch"):
            return
        if time.time() - float(self.board.get("last_dispatch", "0")) < DISPATCH_EVERY:
            return
        work = self.config.of_kind("work")
        if work is None or not self.idle(work.role):
            return
        self.dispatch("Propose the next tasks toward the goal")

    def flag(self, agent: str, task: dict[str, Any], what: str, calls: list[str]) -> None:
        """Queue a task for the moderator about what the hub saw `agent` do, one at a time per agent."""
        role = self.config.of_kind("moderate")
        if role is None:
            return
        for open_task in self.in_flight("moderate"):
            if open_task["detail"].startswith(f"Agent {agent} "):
                return
        title = f"Look into {agent}: {what}"[: self.settings.title_chars]
        detail = (
            f"Agent {agent} {what} on task #{task['id']} ({task['title']}). Its last tool calls: "
            f"{'; '.join(calls[-3:]) or 'none'}. Decide: nudge it, hide its noise, or mute it for a while."
        )
        self.board.add_task("hub", title, detail, role=role.role, priority=2, kind="moderate")

    def schedule(self) -> list[int]:
        """Give open tasks, highest priority first, to idle agents with a free model slot; return the tasks started."""
        if self.board.get("status") != "running":
            return []
        self.keep_busy()
        started = []
        busy: set[str] = set()
        working = 0
        for task in self.board.tasks("working"):
            if task["kind"] == "work":
                working += 1
        for task in self.board.tasks("open") + self.board.tasks("assigned"):
            role = self.role_for(task)
            if role is None:
                continue
            if (
                task["kind"] == "work"
                and self.board.get("phase") == "narrow"
                and working >= self.settings.narrow_workers
            ):
                continue  # the narrow phase runs few work tasks, while the swarm converges and reviews
            family = self.family_of_author(task) or self.family_of_lead(task)
            choice = None
            if task["status"] == "assigned":
                actor = self.board.actor(task["assignee"])
                if actor is not None and actor["task"] is None and actor["name"] not in busy:
                    model = self.choose_model(self.models_of(actor), family)
                    choice = (str(actor["name"]), model) if model is not None else None
            else:
                choice = self.pick(role, family, busy)
            if choice is None:
                continue
            agent, model = choice
            busy.add(agent)
            if task["kind"] == "work":
                working += 1
            self.start(task, agent, model)
            started.append(task["id"])
        return started

    def start(self, task: dict[str, Any], agent: str, model: str) -> None:
        """Start the process of `agent` on `task` with `model`."""
        now = time.time()
        self.board.update_task(
            task["id"], status="working", assignee=agent, model=model, started=now, heartbeat=now,
            attempts=task["attempts"] + 1, turns=0, tokens=0, usd=0.0, calls=[], warned=0,
        )  # fmt: skip
        self.board.set_task(agent, task["id"])
        self._last[task["id"]] = (0, 0, 0, 0.0)
        self.reputation.count({**task, "assignee": agent, "model": model}, "tasks")
        log = (self.directory / "logs" / f"t{task['id']}-{agent}.log").open("ab")
        command = [
            sys.executable,
            "-m",
            "f9_swarm.swarm.member",
            str(self.directory),
            str(task["id"]),
            model,
            str(self.config_file),
        ]
        # The token goes in the environment, not on the command line, which other users can read.
        env = {**os.environ, "F9_SWARM_TOKEN": self.board.token(agent)}
        self._processes[task["id"]] = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env, start_new_session=True
        )

    # Life signs.

    def check(self) -> None:
        """Release the tasks whose process died without a report, or that showed no sign of life for too long."""
        now = time.time()
        for task_id, process in list(self._processes.items()):
            task = self.board.get_task(task_id)
            code = process.poll()
            if code is None:
                if task is not None and task["status"] == "working":
                    last = task["heartbeat"] or task["started"] or now
                    if now - last > self.settings.stall_minutes * 60:
                        process.kill()
                        process.wait()
                        del self._processes[task_id]
                        self._release(task, f"it showed no sign of life for {self.settings.stall_minutes:g} minutes")
                continue
            del self._processes[task_id]
            if task is not None and task["status"] == "working":
                self._release(task, f"its process ended with code {code} before it reported")
            elif task is not None and task["status"] == "cancelled" and task["assignee"]:
                agent = self.board.actor(task["assignee"])
                if agent is not None and agent["task"] == task_id:
                    self.board.set_task(task["assignee"], None)  # it stopped: free for the next task

    def stop_all(self) -> None:
        """Stop every task process, for a stopping swarm."""
        for process in self._processes.values():
            process.terminate()
        for task_id, process in list(self._processes.items()):
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
            task = self.board.get_task(task_id)
            if task is not None and task["status"] == "working":
                self._release(task, "the swarm stopped")
        self._processes.clear()

    def _release(self, task: dict[str, Any], reason: str) -> None:
        """Give a task up: back to open for another try, or failed after its last attempt."""
        if task["assignee"]:
            self.board.set_task(task["assignee"], None)
        if task["attempts"] < self.settings.attempts and reason != "the swarm stopped":
            self.board.update_task(task["id"], status="open", assignee=None)
            self.board.log(
                "retry", "hub", task["assignee"] or "hub", f"Task #{task['id']} goes back to open: {reason}."
            )
            return
        self.board.update_task(task["id"], status="failed")
        self.reputation.apply("fail", "hub", task["assignee"] or "hub", f"Task #{task['id']} failed: {reason}.")
        self.reputation.count(task, "failed")
        self.board.raise_item("admin", "failed", f"Task #{task['id']} failed: {reason}.", stakes=2)

    # What a working agent hears from the hub.

    def budget(self, name: str, kind: str = "work") -> dict[str, Any]:
        """Return the budget of a task of `kind` of agent `name`: its tokens and minutes, as its level scales them."""
        spec = self.spec_of(name)
        factor = self.reputation.standing(name)["factor"] * (4 if kind in LONG_KINDS else 1)
        return {"tokens": int(spec.task_tokens * factor), "minutes": spec.task_minutes * factor}

    def own_task(self, actor: Actor, task_id: Any, working: bool = True) -> dict[str, Any]:
        """Return the task `task_id` of `actor`, which must still be working on it if `working`."""
        task = self.board.get_task(int(task_id))
        if task is None or task["assignee"] != actor.name or (working and task["status"] != "working"):
            raise Forbidden(f"{actor.name} is not working on task {task_id}.")
        return task

    def heartbeat(self, actor: Actor, data: dict[str, Any]) -> dict[str, Any]:
        """Record a working agent's progress and answer with its news, and whether it must stop.

        An agent that already reported still beats once, before its closing reply, to meter it.
        """
        task = self.own_task(actor, data.get("task"), working=False)
        spec = self.spec_of(actor.name)
        prompt_tokens = int(data.get("prompt_tokens") or 0)
        cached_tokens = int(data.get("cached_tokens") or 0)
        output_tokens = int(data.get("completion_tokens") or 0)
        dollars = float(data.get("usd") or 0.0)
        last = self._last.get(task["id"], (0, 0, 0, 0.0))
        model = self.config.models.get(task["model"])
        tier = "claude" if isinstance(model, ClaudeModel) else "local"
        if (prompt_tokens, cached_tokens, output_tokens, dollars) != last:
            self.board.record_usage(
                actor.name, task["model"], tier, input_tokens=prompt_tokens - last[0], cached_tokens=cached_tokens - last[1],
                output_tokens=output_tokens - last[2], usd=dollars - last[3], role=spec.role, task=task["id"],
            )  # fmt: skip
            self._last[task["id"]] = (prompt_tokens, cached_tokens, output_tokens, dollars)
        calls = [str(call) for call in data.get("calls") or []][-LOOP_STOP:]
        tokens = prompt_tokens + output_tokens
        self.board.update_task(
            task["id"], heartbeat=time.time(), turns=int(data.get("turns") or 0), tokens=tokens, usd=dollars,
            calls=calls, run=str(data.get("run") or task["run"] or ""),
        )  # fmt: skip
        if task["status"] == "cancelled":
            return {"messages": [], "stop": "Your task was cancelled."}
        if task["status"] != "working":
            return {"messages": [], "stop": None}
        news = self.board.news(actor.name)
        minutes = (time.time() - (task["started"] or time.time())) / 60
        budget = self.budget(actor.name, task["kind"])
        stop = None
        if self.board.get("status") != "running":
            stop = "The swarm is pausing."
        elif tokens >= budget["tokens"]:
            stop = f"Your budget of {budget['tokens']} tokens for this task is spent."
            self.flag(actor.name, task, f"spent its {budget['tokens']} tokens", calls)
        elif minutes >= budget["minutes"]:
            stop = f"Your {budget['minutes']:g} minutes for this task are up."
        elif len(calls) >= LOOP_STOP and len(set(calls[-LOOP_STOP:])) == 1:
            stop = f"You made the same tool call {LOOP_STOP} times in a row."
            self.reputation.apply(
                "loop", "hub", actor.name, f"Task #{task['id']} stopped: the same call {LOOP_STOP} times."
            )
            self.flag(actor.name, task, f"made the same tool call {LOOP_STOP} times in a row", calls)
        elif len(calls) >= LOOP_WARN and len(set(calls[-LOOP_WARN:])) == 1 and not task["warned"]:
            self.board.update_task(task["id"], warned=1)
            news.append(
                f"[hub] You made the same tool call {LOOP_WARN} times in a row. Change your approach, or report what blocks you."
            )
        return {"messages": news, "stop": stop}

    def report(self, actor: Actor, data: dict[str, Any], post: Any) -> dict[str, Any]:
        """Finish an agent's task with its report, and return the post that holds it.

        `post` is the hub's posting function, so a report goes through the same checks as any post.
        """
        task = self.own_task(actor, data.get("task"))
        outcome = str(data.get("outcome", ""))
        if outcome not in OUTCOMES[task["kind"]]:
            raise BoardError(
                f"A {task['kind']} task reports {', '.join(OUTCOMES[task['kind']])}, not {outcome or 'nothing'}."
            )
        title = str(data.get("title", "")).strip() or "Report"
        body = str(data.get("body", ""))
        refs = data.get("refs") or []
        post_id = None
        status = "done"
        if task["kind"] in ("work", "rollup"):
            if outcome in ("done", "failed"):
                self.reputation.apply(
                    "done" if outcome == "done" else "fail", "hub", actor.name, f"Task #{task['id']} {outcome}: {title}"
                )
                self.reputation.count(task, outcome)
            kind = {"done": "conclusion", "failed": "finding", "blocked": "blocker"}[outcome]
            if outcome == "failed":
                title = f"Could not finish #{task['id']}: {title}"[: self.settings.title_chars]
            post_id = post(
                actor,
                {
                    "type": kind,
                    "title": title,
                    "body": body,
                    "refs": refs,
                    "task": task["id"],
                    "subforum": task["subforum"],
                },
            )
            status = {"done": "review", "failed": "failed", "blocked": "open"}[outcome]
            if outcome == "done" and not self.ask_review(task, post_id) and not self.awaits_rollup(post_id):
                self.board.raise_item("admin", "conclusion", f"{actor.name}: {title}", stakes=2, post=post_id)
        elif task["kind"] == "opinion":
            target = int(task["post"])
            local = self.ladder.local()
            post_id = self.board.post(
                actor.name, "review", title, body, reply_to=target, review=outcome, task=task["id"],
                state="visible" if local else "hidden",
            )  # fmt: skip
            if local:
                # The local holder of the job passes the case up to the Admin, as a helper would.
                verdict = {"endorse": "holds", "challenge": "fails", "flag": "unsure"}[outcome]
                subject = f"{actor.name}: #{target} {verdict}: {title}"[: self.settings.title_chars * 2]
                if outcome == "flag":
                    self.board.raise_item("admin", "contested", subject, stakes=3, post=target)
                else:
                    self.board.raise_item("admin", "conclusion", subject, stakes=2, post=target)
            else:
                self.ladder.compare(target)
        elif task["kind"] == "review":
            target = int(task["post"])
            post_id = self.board.post(
                actor.name, "review", title, body, reply_to=target, review=outcome, task=task["id"]
            )
            if outcome == "endorse" and self.awaits_rollup(target):
                self.board.log("endorse", actor.name, "swarm", f"#{target} waits for its lead's roll-up.", post=target)
            elif outcome == "endorse":
                self.board.raise_item(
                    "admin", "conclusion", f"{actor.name} endorses #{target}: {title}", stakes=2, post=target
                )
            elif outcome == "challenge":
                self.board.update_post(target, verdict="contested")
                self.escalate("contested", f"{actor.name} challenges #{target}: {title}", 3, target)
            elif outcome == "flag":
                self.escalate("flagged", f"{actor.name} flags #{target} for a second opinion: {title}", 2, target)
        elif task["kind"] == "summary":
            root = int(task["post"])
            size = len(self.board.thread(root))
            self.board.update_post(root, summary=body.strip()[: self.settings.body_chars // 3], summarized=size)
        elif task["kind"] in LONG_KINDS:
            # A draft for the Admin to sign off, or to approve: the swarm continues from a checkpoint.
            heading = "Final report" if task["kind"] == "report" else "Checkpoint"
            post_id = self.board.post(actor.name, task["kind"], heading, body, task=task["id"], long=True)
            what = "the final report" if task["kind"] == "report" else "a checkpoint"
            action = "sign it off, or draft it again" if task["kind"] == "report" else "approve it, or not"
            self.board.raise_item(
                "admin", task["kind"], f"{actor.name} wrote {what} as #{post_id}: {action}", stakes=2, post=post_id
            )
        elif task["kind"] == "brief":
            self.board.set("clerk_note", body.strip()[: self.settings.body_chars])  # for the Admin, not the board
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

    def escalate(self, kind: str, subject: str, stakes: int, post: int) -> None:
        """Raise a disputed conclusion for a second opinion: of the helpers, of the local configuration that
        earned their job, or of the Admin when there are no helpers.
        """
        if self.ladder.local():
            self.ladder.queue(post, subject)  # the local holder of the job gives the second opinion
            return
        tier = "helper" if self.config.of_kind("helper") is not None else "admin"
        self.board.raise_item(tier, kind, subject, stakes=stakes, post=post)
        if tier == "helper":
            self.ladder.queue(post, subject)  # its shadow, to earn the job

    def ask_review(self, task: dict[str, Any], conclusion: int) -> bool:
        """Queue a review of `conclusion`, and return whether the swarm has a reviewing role to do it."""
        role = self.config.of_kind("review")
        if role is None:
            return False
        post = self.board.get_post(conclusion)
        title = f"Review #{conclusion}: {post['title'] if post else ''}"[: self.settings.title_chars]
        self.board.add_task("hub", title, role=role.role, priority=task["priority"], kind="review", post=conclusion)
        return True

    def after_post(self, post_id: int, every: int = SUMMARY_EVERY) -> None:
        """Queue a summary of the thread of `post_id` once it has grown by `every` posts since the last one."""
        role = self.config.of_kind("summary")
        post = self.board.get_post(post_id)
        if role is None or post is None:
            return
        root = self.board.get_post(post["thread"])
        if root is None or len(self.board.thread(root["id"])) - root["summarized"] < every:
            return
        for task in self.board.tasks():
            if (
                task["kind"] == "summary"
                and task["post"] == root["id"]
                and task["status"] in ("open", "assigned", "working")
            ):
                return
        title = f"Summarize thread #{root['id']}: {root['title']}"[: self.settings.title_chars]
        self.board.add_task("hub", title, role=role.role, priority=3, kind="summary", post=root["id"])

    # The digest a task starts from.

    def digest(self, actor: Actor, task_id: Any) -> str:
        """Return what `actor` needs to know to start its task, in about 2000 tokens: goal, guidance, related posts."""
        task = self.own_task(actor, task_id)
        board = self.board
        sections = []
        goal = board.get("goal")
        if goal:
            sections.append(f"Goal of the swarm: {goal}")
        checkpoint = board.get_post(int(board.get("checkpoint_post") or 0))
        if checkpoint is not None:
            sections.append(
                f"The checkpoint #{checkpoint['id']} the swarm continues from:\n{checkpoint['body'][:1500]}"
            )
        pinned = []
        for post in board.latest_posts(limit=200):
            if post["pinned"] and post["type"] not in ("goal", "checkpoint", "report") and post["state"] == "visible":
                pinned.append(f"- #{post['id']} [{post['type']}] {post['title']} (by {post['author']})")
        if pinned:
            sections.append("Pinned:\n" + "\n".join(pinned[:5]))
        words = WORD.findall(f"{task['title']} {task['detail']}")
        # The knowledge base: what the Admin accepted, the most relevant first, stands for the threads behind it.
        relevant = set()
        if words:
            for post in board.search(" ".join(words[:12]), limit=50, any_word=True):
                relevant.add(post["id"])
        accepted = []
        rejected = []
        for post in board.latest_posts("conclusion", limit=300):
            if post["verdict"] == "accepted":
                accepted.append(post)
            elif post["verdict"] == "rejected":
                rejected.append(post)
        accepted.sort(key=lambda post: post["id"] not in relevant)  # stable: the relevant first, newest first
        if accepted:
            lines = [f"- #{post['id']} {post['title']}" for post in accepted[:8]]
            sections.append("Established, accepted by the Admin; build on it:\n" + "\n".join(lines))
        if rejected:
            lines = [f"- #{post['id']} {post['title']}" for post in rejected[:3]]
            sections.append("Rejected by the Admin; do not repeat it:\n" + "\n".join(lines))
        related = []
        if words:
            for post in board.search(" ".join(words[:12]), limit=8, any_word=True):
                if post["task"] != task["id"] and post["type"] != "conclusion":
                    verdict = f" [{post['verdict']}]" if post["verdict"] else ""
                    related.append(f"- #{post['id']} [{post['type']}]{verdict} {post['title']} (by {post['author']})")
        if related:
            sections.append(
                "Related posts on the board, read them with board_read before you repeat work:\n" + "\n".join(related)
            )
        threads = []
        for thread in board.threads(limit=30):
            if thread["type"] in ("goal", "checkpoint", "report") or board.closed(thread["id"]):
                continue  # a closed thread lives on in its summary and in the knowledge base
            about = thread["summary"] or f"{thread['replies']} replies"
            threads.append(f"- #{thread['id']} [{thread['type']}] {thread['title']}: {about}")
        if threads:
            sections.append("Active threads:\n" + "\n".join(threads[:5]))
        if self.reputation.spec(actor.name) is not None:
            standing = self.reputation.standing(actor.name)
            lines = [f"Your standing: {standing['level']}, score {standing['score']:g}."]
            for event in self.reputation.penalties(actor.name):
                lines.append(
                    f"- [event {event['id']}] {event['kind']} by {event['actor']} ({event['delta']:g}): {event['reason'][:160]}"
                )
            if len(lines) > 1:
                lines.insert(1, "Penalties you may appeal with the appeal tool, if you think them unfair:")
            sections.append("\n".join(lines))
        others = []
        for other in board.tasks("working"):
            if other["id"] != task["id"]:
                others.append(f"- #{other['id']} {other['title']} ({other['assignee']})")
        if others:
            sections.append("Tasks others are working on now, do not duplicate them:\n" + "\n".join(others[:8]))
        text = "\n\n".join(sections)
        return text if len(text) <= DIGEST_CHARS else text[: DIGEST_CHARS - 20] + "\n[digest cut short]"
