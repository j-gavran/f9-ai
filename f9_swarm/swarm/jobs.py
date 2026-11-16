"""Long jobs that agents start and hand to the hub to watch, such as a training of many hours.

An agent starts a job so that it outlives its task, hands its pc, process id and log to the hub with `watch_job`, and
ends its task instead of waiting for the job turn after turn. The job is then a task of its own, of kind job, under
way from its start, which no agent takes: its process is not the hub's, so a restart of the hub leaves it be. The hub
looks at it every JOB_SECONDS through the runner of the subforum's owner, on its pc or over ssh, and keeps what it saw
for the agents: how long it has run, when its log last grew, and how its log ends. When the log stays quiet for the
job's `quiet` minutes, or the job runs longer than its agent said, an agent of its role is asked to look into it: to
let it run, start it again in its place, or end it. Else the hub ends its task when the process ends: done, with the
end of its log as its result, or failed when the text that marks its success is missing from the log. The tasks
that wait for the job start then, or are planned again as blocked.
"""

import json
import logging
import shlex
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from f9_swarm.config import Config
from f9_swarm.swarm.board import Board, BoardError, task_number, task_ref

if TYPE_CHECKING:
    from f9_swarm.swarm.crew import Crew

logger = logging.getLogger(__name__)

JOB_KINDS = ("work", "revise", "answer")  # the tasks whose agents start jobs: those of the work
JOB_SECONDS = 60.0  # how often the hub looks at each job
PROBE_SECONDS = 60.0  # how long one look may take, over ssh
TAIL_BYTES = 3000  # the end of a job's log that its task's result shows
TAIL_KEPT = 1500  # the end of its log that the hub keeps from its latest look, for the agents to read
QUIET_MINUTES = 30.0  # how long a job's log may stay quiet, by default, before an agent looks into it
BLIND_MINUTES = 30.0  # how long the hub fails to look at a job before the Admin hears of it
SAME_START = 10.0  # seconds within which a process started when the job's did: else another process took its id
DONE_CHARS = 200  # the text that marks a job's success, at most
SEPARATOR = "@@f9-swarm-log@@"  # between the age of a job's process and the end of its log, in a look's output
LIVE = ("open", "assigned", "working")


def ssh_name(hosts: dict[str, str], host: str) -> str:
    """Return where to ssh to for pc `host`, as an agent names it: by its name in the config, such as pc18, by its
    ssh destination, such as f9pc18.ijs.si, or by the first part of it; `hosts` maps the names to the destinations.
    A pc the config lacks is its own destination.
    """
    wanted = host.strip()
    for name, ssh in hosts.items():
        address = ssh.split("@")[-1]
        if wanted.lower() in {name.lower(), ssh.lower(), address.lower(), address.split(".")[0].lower()}:
            return ssh
    return wanted


class Look(NamedTuple):
    """How a job stood at a look: the seconds its process had run, None once it ended; whether its log holds the text
    that marks its success, once it ended and has one; the end of its log; and the size of its log, None without one.
    """

    age: float | None
    marked: bool
    log: str
    size: int | None = None


def probe_command(ssh: str, pid: int, log: str, done: str = "") -> str:
    """Return the shell command that tells how job `pid` on pc `ssh` stands, for `parse_probe`: the seconds its
    process has run, or, once it ended, how often its log holds `done`; the size of its log; then SEPARATOR and the
    end of its log. It runs on that pc when it is the one it runs on, else over ssh.
    """
    marked = f"grep -c -F -e {shlex.quote(done)} {shlex.quote(log)} 2>/dev/null" if done else "echo 0"
    file = shlex.quote(log)
    look = (
        f"age=$(ps -o etimes= -p {int(pid)} | tr -d ' '); echo PS:$age; [ -n \"$age\" ] || echo DONE:$({marked}); "
        f"echo SIZE:$(stat -c %s {file} 2>/dev/null); echo {SEPARATOR}; tail -c {TAIL_BYTES} {file} 2>&1"
    )
    short = ssh.split("@")[-1].split(".")[0]
    over = (
        f"ssh -o BatchMode=yes -o ConnectTimeout=20 -o GSSAPIAuthentication=yes {shlex.quote(ssh)} {shlex.quote(look)}"
    )
    return f'if [ "$(hostname -s)" = {shlex.quote(short)} ]; then {look}; else {over}; fi'


def parse_probe(output: str) -> Look | None:
    """Return how the job stood, from the output of `probe_command`; None when the look failed, such as an ssh that
    did not get through.
    """
    head, found, log = output.partition(SEPARATOR)
    if not found:
        return None
    age: float | None = None
    size: int | None = None
    marked = False
    seen = False
    for line in head.splitlines():
        value = line.partition(":")[2].strip()
        if line.startswith("PS:"):
            seen = True
            age = float(value) if value.isdigit() else None
        elif line.startswith("DONE:"):
            marked = value.isdigit() and int(value) > 0
        elif line.startswith("SIZE:"):
            size = int(value) if value.isdigit() else None
    return Look(age, marked, log.strip("\n"), size) if seen else None


def duration(seconds: float) -> str:
    """Return `seconds` in words: 40 s, 12 min or 2.3 h."""
    if seconds < 90:
        return f"{max(seconds, 0):.0f} s"
    if seconds < 90 * 60:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


def state_line(record: dict[str, Any], now: float) -> str:
    """Return how a job stands, in a line, as the hub saw it at its latest look."""
    parts = [f"process {record.get('pid')} on {record.get('host')}"]
    looked = record.get("looked")
    if not looked:
        return f"{parts[0]}, not looked at yet"
    if record.get("gone"):
        parts.append("its process ended while an agent looks into it")
    elif record.get("age") is not None:
        parts.append(f"running {duration(float(record['age']) + now - float(looked))}")
    if record.get("grew"):
        size = record.get("size")
        bytes_said = f" ({size / 1e6:.1f} MB)" if isinstance(size, int) and size >= 1e5 else ""
        parts.append(f"its log last grew {duration(now - float(record['grew']))} ago{bytes_said}")
    parts.append(f"looked at {duration(now - float(looked))} ago")
    if record.get("blind"):
        parts.append(f"not seen for {duration(now - float(record['blind']))}, as the hub cannot look at it")
    return ", ".join(parts)


def state_text(record: dict[str, Any], now: float) -> str:
    """Return how a job stands, with how its log ended at the hub's latest look."""
    line = f"{state_line(record, now)}. Its log is {record.get('log')}"
    tail = str(record.get("tail") or "")
    return f"{line}, which ended so then:\n```\n{tail}\n```" if tail else f"{line}."


class Jobs:
    """Watch the jobs of a subforum, in a thread of its own, and end each job's task when its process ends."""

    def __init__(self, config: Config, board: Board, directory: Path, crew: "Crew") -> None:
        self.config = config
        self.board = board
        self.directory = directory
        self.crew = crew
        self.hosts = {host.name: host.ssh for host in config.hosts}
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Watch in a thread of its own, until stopped."""
        self._thread = threading.Thread(target=self._loop, name="jobs", daemon=True)
        self._thread.start()

    def stop(self, timeout: float) -> None:
        """Stop watching within `timeout` seconds; the jobs go on, and a later hub watches them again."""
        self._stopping.set()
        if self._thread is not None:
            self._thread.join(timeout)

    def _loop(self) -> None:
        while not self._stopping.is_set():
            try:
                self.step()
            except Exception as e:  # noqa: BLE001  a look that fails must not end the watch
                logger.warning(f"A look at the jobs failed: {type(e).__name__}: {e}")
            self._stopping.wait(JOB_SECONDS)

    def step(self) -> None:
        """Look at every job of the subforum once, on the runner of its owner, while it runs."""
        if self.board.get("status") not in ("running", "paused") or not self.crew.executor.can_run():
            return
        for task in self.board.tasks("working"):
            if task["kind"] == "job" and not self._stopping.is_set():
                self.look(task)

    def record(self, job: int) -> dict[str, Any]:
        """Return what the hub keeps of job `job`: where it runs, and what it saw at its latest look."""
        found = json.loads(self.board.get(f"job:{job}") or "{}")
        return found if isinstance(found, dict) else {}

    def add(self, agent: str, task: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        """Watch the job that `agent` started in its task `task`, as `data` says: `title`, the pc as `host`, `pid`, the
        `log` file, and optionally the text `done` that its log holds once it succeeded, the `hours` it should take
        at most, the minutes its log may stay `quiet`, when its process `started`, as the agent's tool saw it, and the
        job it `replaces`, which it starts again. The tasks that wait for `task` and have not started wait for the job
        too, and those that waited for the job it replaces wait for it instead. Return the job's task, and those tasks.
        """
        title = " ".join(str(data.get("title") or "").split())
        host = str(data.get("host") or "").strip()
        log = str(data.get("log") or "").strip()
        done = str(data.get("done") or "").strip()
        try:
            pid = int(data.get("pid") or 0)
            hours = float(data.get("hours") or 0)
            quiet = float(QUIET_MINUTES if data.get("quiet") is None else data["quiet"])
            started = float(data["started"]) if data.get("started") else None
        except (TypeError, ValueError):
            raise BoardError("pid is a number; hours, quiet and started numbers too.") from None
        if not title or not host:
            raise BoardError("A job needs a title, and the pc it runs on as host.")
        if pid <= 0:
            raise BoardError(f"{pid} is no process id: give $! of the command that started the job.")
        if not log.startswith("/"):
            raise BoardError("Give the log of the job by its whole path, on the pc it runs on.")
        if len(done) > DONE_CHARS or hours < 0 or quiet < 0:
            raise BoardError(f"done is a text of at most {DONE_CHARS} characters, and hours and quiet 0 or more.")
        old = None
        if data.get("replaces") not in (None, "", 0):
            number = task_number(data["replaces"])
            old = self.board.get_task(number) if number is not None else None
            if old is None or old["kind"] != "job":
                raise BoardError(f"{data['replaces']} is no job of this subforum: name the job it replaces as t12.")
            if old["status"] not in ("working", "failed"):
                raise BoardError(
                    f"Job {task_ref(old['id'])} is {old['status']}: a job replaces one that runs or failed."
                )
        ssh = ssh_name(self.hosts, host)
        detail = (
            f"A job that {agent} started in task {task_ref(task['id'])}, which the hub watches: process {pid} on {ssh}, "
            f"its log {log}. It ends when its process ends"
            + (f", and succeeded when its log then holds: {done}." if done else ".")
            + " Its result is the end of its log; graph_node shows how it is doing."
        )
        job = self.board.add_task(
            agent, title[: self.config.swarm.title_chars], detail, role=task["role"], priority=task["priority"],
            parent=task["id"], subforum=task["subforum"], kind="job",
        )  # fmt: skip
        now = time.time()
        self.board.update_task(job, status="working", started=now, heartbeat=now)
        record = {
            "host": ssh, "pid": pid, "log": log, "done": done, "hours": hours, "quiet": quiet, "started": started,
            "told": [],
        }  # fmt: skip
        self.board.set(f"job:{job}", json.dumps(record))
        rewired = []
        for other in self.board.tasks():
            if other["status"] in ("open", "assigned") and task["id"] in other["after"] and other["id"] != job:
                self.board.set_after(other["id"], [*other["after"], job])
                rewired.append(other["id"])
        moved = []
        if old is not None:
            for other in self.board.tasks():
                if other["status"] in ("open", "assigned") and old["id"] in other["after"]:
                    self.board.set_after(
                        other["id"], [job if number == old["id"] else number for number in other["after"]]
                    )
                    moved.append(other["id"])
            self.board.set(f"job:{old['id']}", json.dumps({**self.record(old["id"]), "replaced_by": job}))
            if old["status"] == "working":
                self.crew.cancel(
                    old["id"],
                    agent,
                    f"Job {task_ref(old['id'])} is replaced by job {task_ref(job)}: {agent} started it again.",
                )
        waits = f"; {', '.join(task_ref(number) for number in rewired)} wait for it too" if rewired else ""
        instead = f"; {', '.join(task_ref(number) for number in moved)} wait for it instead" if moved else ""
        self.board.log("job", agent, task_ref(job), f"Job {pid} on {ssh} of {task_ref(task['id'])}{waits}{instead}.")
        return {"id": job, "host": ssh, "rewired": rewired, "moved": moved}

    def look(self, task: dict[str, Any]) -> None:
        """Look at the job of task `task` once: keep what it saw, have an agent look into it when its log stays quiet
        or it runs too long, and end its task once its process ended, unless an agent looks into it then.
        """
        key = f"job:{task['id']}"
        record = self.record(task["id"])
        if not record:
            return  # a job of no record has nothing to look at
        record.setdefault("told", [])
        command = probe_command(record["host"], int(record["pid"]), record["log"], str(record.get("done") or ""))
        _, _, output = self.crew.executor.run(command, self.directory, PROBE_SECONDS)
        found = parse_probe(output)
        now = time.time()
        if found is None:
            record["blind"] = record.get("blind") or now
            if now - record["blind"] >= BLIND_MINUTES * 60 and "blind" not in record["told"]:
                record["told"].append("blind")
                said = " ".join(output.split())[-300:] or "no answer"
                self.board.raise_item(
                    "admin",
                    "job",
                    f"The hub cannot look at job {task_ref(task['id'])} ({task['title']}) on {record['host']} for "
                    f"{BLIND_MINUTES:g} minutes, through the runner of the subforum's owner: {said}. It goes on trying; "
                    "cancel the task to stop watching it.",
                    stakes=2,
                )
            self.board.set(key, json.dumps(record))
            return
        age = found.age
        record["blind"] = 0.0
        if age is not None:
            began = now - age
            if record.get("started") is None:
                record["started"] = began
            elif abs(began - float(record["started"])) > SAME_START:
                age = None  # another process took its id: the job's ended
        record["looked"] = now
        record["tail"] = found.log[-TAIL_KEPT:]
        if found.size is not None and found.size != record.get("size"):
            record["size"] = found.size
            record["grew"] = now
        record.setdefault("grew", now)  # counted from the first look
        if age is not None:
            record["age"] = age
            self.tend(task, record, age, now)
            self.board.set(key, json.dumps(record))
            return
        record["age"] = None
        if self.tended(record):  # an agent looks into it, and may start it again in its place, or end it
            record["gone"] = record.get("gone") or now
            self.board.set(key, json.dumps(record))
            return
        self.board.set(key, json.dumps(record))
        self.end(task, record, found)

    def tended(self, record: dict[str, Any]) -> bool:
        """Return whether an agent looks into the job of `record` now."""
        number = record.get("tended")
        found = self.board.get_task(int(number)) if number else None
        return found is not None and found["status"] in LIVE

    def tend(self, task: dict[str, Any], record: dict[str, Any], age: float, now: float) -> None:
        """Have an agent look into job `task`, which runs, when its log has not grown for its `quiet` minutes, once
        for each quiet spell, or when it runs longer than its agent said, once; one look at a time.
        """
        if self.tended(record):
            return
        reason = None
        quiet = float(record.get("quiet", QUIET_MINUTES) or 0)
        grew = float(record.get("grew") or now)
        if quiet and now - grew >= quiet * 60 and record.get("quiet_told") != grew:
            record["quiet_told"] = grew
            reason = f"its log has not grown for {duration(now - grew)}"
        hours = float(record.get("hours") or 0)
        if reason is None and hours and age > hours * 3600 and "long" not in record["told"]:
            record["told"].append("long")
            reason = f"it has run {duration(age)}, longer than the {hours:g} h its agent said"
        if reason is not None:
            record["tended"] = self.ask_look(task, record, reason, now)

    def ask_look(self, task: dict[str, Any], record: dict[str, Any], reason: str, now: float) -> int:
        """Ask how job `task` is doing, for `reason`, and give an agent of its role, with bash, the task to look into
        it; return that task. The hub does not end the job while it runs.
        """
        ref = task_ref(task["id"])
        chars = self.config.swarm.title_chars
        question = self.board.post(
            "hub", "question", f"How is job {ref} doing? {reason[0].upper()}{reason[1:]}"[:chars],
            f"Job {ref} ({task['title']}): {state_text(record, now)}", task=task["id"], subforum=task["subforum"],
            whole=True,
        )  # fmt: skip
        detail = (
            f"The hub watches job {ref}, {task['title']}, and {reason}. Find out how it is doing: read its log, and "
            "look at its process on its pc, such as with ps and nvidia-smi. Then act:\n"
            "- it works, only slowly: report answered, saying so, and it runs on;\n"
            "- it is stuck or broken: stop it, start it again so that it outlives your task, and hand the new one to "
            f"the hub with watch_job, with replaces {ref}, so that what waits for {ref} waits for it;\n"
            "- it did what it was for, such as a training that converged, or it cannot work: stop it if it still "
            f"runs, and end it with end_job, done or failed, saying why.\n"
            f"While this task runs, the hub does not end {ref} by itself. Report answered with what you found and did, "
            "or unknown with what you checked.\n\n"
            f"How it stood at the hub's latest look: {state_text(record, now)}"
        )
        look = self.board.add_task(
            "hub", f"Look into job {ref}: {reason}"[:chars], detail, role=task["role"], priority=1, parent=task["id"],
            subforum=task["subforum"], kind="answer", post=question, tools=["bash"],
        )  # fmt: skip
        self.board.log("job", "hub", ref, f"Job {ref}: {reason}; {task_ref(look)} looks into it.")
        return look

    def end_by(self, agent: str, number: int, outcome: str, why: str) -> int:
        """End job `number` as agent `agent` says, `outcome` done or failed for `why`, such as after it stopped a
        training that converged; return its result.
        """
        task = self.board.get_task(number)
        if task is None or task["kind"] != "job":
            raise BoardError(f"{task_ref(number)} is no job of this subforum.")
        if task["status"] != "working":
            raise BoardError(f"Job {task_ref(number)} is {task['status']} already.")
        if outcome not in ("done", "failed"):
            raise BoardError(f"A job ends done or failed, not {outcome}.")
        if not why.strip():
            raise BoardError("Say why you end it.")
        record = self.record(number)
        post = self.end(task, record, Look(None, False, str(record.get("tail") or "")), outcome, why, agent)
        if post is None:
            raise BoardError(f"Job {task_ref(number)} ended meanwhile.")
        return post

    def end(
        self, task: dict[str, Any], record: dict[str, Any], found: Look, outcome: str = "", why: str = "", by: str = ""
    ) -> int | None:
        """End the task of a job: done with the end of its log, or failed when its log lacks the text that marks its
        success, once its process ended; or as agent `by` says, `outcome` for `why`. Return its result, None when it
        was over already. The Admin hears of a failed job that no task waits for, as nothing else would take it up.
        """
        current = self.board.get_task(task["id"])
        if current is None or current["status"] != "working":
            return None  # cancelled meanwhile
        done = str(record.get("done") or "")
        if outcome:
            failed = outcome == "failed"
            said = f"{by} ended it: {why.strip()}"
        else:
            failed = bool(done) and not found.marked and done not in found.log
            lacks = f" Its log lacks `{done}`, the text that marks its success." if failed else ""
            said = f"Process {record['pid']} on {record['host']} ended.{lacks}"
        head = "Job failed" if failed else "Job ended"
        title = f"{head}: {task['title']}"[: self.config.swarm.title_chars]
        log = found.log[-TAIL_BYTES:]
        body = f"{said} The end of its log, {record['log']}:\n\n```\n{log}\n```" if log else said
        post = self.board.post("hub", "finding", title, body, task=task["id"], subforum=task["subforum"], whole=True)
        self.board.update_task(task["id"], status="failed" if failed else "done", result=post)
        self.board.log("job", by or "hub", task_ref(task["id"]), f"{head}: {said}")
        waited = any(task["id"] in other["after"] and other["status"] != "cancelled" for other in self.board.tasks())
        if failed and not waited:
            self.board.raise_item(
                "admin",
                "job",
                f"Job {task_ref(task['id'])} ({task['title']}) failed: {said} See #{post}; no task waits for it, so "
                "plan what it was for again, or let it be."[:600],
                stakes=2,
                post=post,
            )
        return post
