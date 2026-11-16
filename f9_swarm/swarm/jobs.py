"""Long jobs that agents start and hand to the hub to watch, such as a training of many hours.

An agent starts a job so that it outlives its task, hands its pc, process id and log to the hub with `watch_job`, and
ends its task instead of waiting for the job turn after turn. The job is then a task of its own, of kind job, under
way from its start, which no agent takes: its process is not the hub's, so a restart of the hub leaves it be. The hub
looks at it every JOB_SECONDS through the runner of the subforum's owner, on its pc or over ssh, and ends its task
when the process ends: done, with the end of its log as its result, or failed when the text that marks its success
is missing from the log. The tasks that wait for the job start then, or are planned again as blocked.
"""

import json
import logging
import shlex
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from f9_swarm.config import Config
from f9_swarm.swarm.board import Board, BoardError, task_ref

if TYPE_CHECKING:
    from f9_swarm.swarm.crew import Crew

logger = logging.getLogger(__name__)

JOB_KINDS = ("work", "revise", "answer")  # the tasks whose agents start jobs: those of the work
JOB_SECONDS = 60.0  # how often the hub looks at each job
PROBE_SECONDS = 60.0  # how long one look may take, over ssh
TAIL_BYTES = 3000  # the end of a job's log that its task's result shows
BLIND_MINUTES = 30.0  # how long the hub fails to look at a job before the Admin hears of it
SAME_START = 10.0  # seconds within which a process started when the job's did: else another process took its id
DONE_CHARS = 200  # the text that marks a job's success, at most
SEPARATOR = "@@f9-swarm-log@@"  # between the age of a job's process and the end of its log, in a look's output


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
    that marks its success, once it ended and has one; and the end of its log.
    """

    age: float | None
    marked: bool
    log: str


def probe_command(ssh: str, pid: int, log: str, done: str = "") -> str:
    """Return the shell command that tells how job `pid` on pc `ssh` stands, for `parse_probe`: the seconds its
    process has run, or, once it ended, how often its log holds `done`; then SEPARATOR and the end of its log. It runs
    on that pc when it is the one it runs on, else over ssh.
    """
    marked = f"grep -c -F -e {shlex.quote(done)} {shlex.quote(log)} 2>/dev/null" if done else "echo 0"
    look = (
        f"age=$(ps -o etimes= -p {int(pid)} | tr -d ' '); echo PS:$age; "
        f'[ -n "$age" ] || echo DONE:$({marked}); echo {SEPARATOR}; tail -c {TAIL_BYTES} {shlex.quote(log)} 2>&1'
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
    marked = False
    seen = False
    for line in head.splitlines():
        if line.startswith("PS:"):
            seen = True
            value = line[3:].strip()
            age = float(value) if value.isdigit() else None
        elif line.startswith("DONE:"):
            value = line[5:].strip()
            marked = value.isdigit() and int(value) > 0
    return Look(age, marked, log.strip("\n")) if seen else None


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

    def add(self, agent: str, task: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
        """Watch the job that `agent` started in its task `task`, as `data` says: `title`, the pc as `host`, `pid`, the
        `log` file, and optionally the text `done` that its log holds once it succeeded, the `hours` it should take
        at most, and when its process `started`, as the agent's tool saw it. The tasks that wait for `task` and have
        not started wait for the job too. Return the job's task, and those tasks.
        """
        title = " ".join(str(data.get("title") or "").split())
        host = str(data.get("host") or "").strip()
        log = str(data.get("log") or "").strip()
        done = str(data.get("done") or "").strip()
        try:
            pid = int(data.get("pid") or 0)
            hours = float(data.get("hours") or 0)
            started = float(data["started"]) if data.get("started") else None
        except (TypeError, ValueError):
            raise BoardError("pid is a number, hours and started numbers too.") from None
        if not title or not host:
            raise BoardError("A job needs a title, and the pc it runs on as host.")
        if pid <= 0:
            raise BoardError(f"{pid} is no process id: give $! of the command that started the job.")
        if not log.startswith("/"):
            raise BoardError("Give the log of the job by its whole path, on the pc it runs on.")
        if len(done) > DONE_CHARS or hours < 0:
            raise BoardError(f"done is a text of at most {DONE_CHARS} characters, and hours 0 or more.")
        ssh = ssh_name(self.hosts, host)
        detail = (
            f"A job that {agent} started in task {task_ref(task['id'])}, which the hub watches: process {pid} on {ssh}, "
            f"its log {log}. It ends when its process ends"
            + (f", and succeeded when its log then holds: {done}." if done else ".")
            + " Its result is the end of its log; read the whole log on that pc."
        )
        job = self.board.add_task(
            agent, title[: self.config.swarm.title_chars], detail, role=task["role"], priority=task["priority"],
            parent=task["id"], subforum=task["subforum"], kind="job",
        )  # fmt: skip
        now = time.time()
        self.board.update_task(job, status="working", started=now, heartbeat=now)
        record = {"host": ssh, "pid": pid, "log": log, "done": done, "hours": hours, "started": started, "told": []}
        self.board.set(f"job:{job}", json.dumps(record))
        rewired = []
        for other in self.board.tasks():
            if other["status"] in ("open", "assigned") and task["id"] in other["after"] and other["id"] != job:
                self.board.set_after(other["id"], [*other["after"], job])
                rewired.append(other["id"])
        waits = f"; {', '.join(task_ref(number) for number in rewired)} wait for it too" if rewired else ""
        self.board.log("job", agent, task_ref(job), f"Job {pid} on {ssh} of {task_ref(task['id'])}{waits}.")
        return {"id": job, "host": ssh, "rewired": rewired}

    def look(self, task: dict[str, Any]) -> None:
        """Look at the job of task `task` once: note that it runs, or end its task once its process ended."""
        key = f"job:{task['id']}"
        record = json.loads(self.board.get(key) or "{}")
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
        if age is not None:
            hours = float(record.get("hours") or 0)
            if hours and age > hours * 3600 and "long" not in record["told"]:
                record["told"].append("long")
                self.board.raise_item(
                    "admin",
                    "job",
                    f"Job {task_ref(task['id'])} ({task['title']}) on {record['host']} has run {age / 3600:.1f} hours, "
                    f"longer than the {hours:g} its agent said: let it run, or cancel its task, which stops the watch "
                    "and not the job.",
                    stakes=1,
                )
            self.board.set(key, json.dumps(record))
            return
        self.end(task, record, found)

    def end(self, task: dict[str, Any], record: dict[str, Any], found: Look) -> None:
        """End the task of a job whose process ended: done with the end of its log, or failed when its log lacks the
        text that marks its success. The Admin hears of a failed job that no task waits for, as nothing else would
        take it up.
        """
        current = self.board.get_task(task["id"])
        if current is None or current["status"] != "working":
            return  # cancelled meanwhile
        done = str(record.get("done") or "")
        failed = bool(done) and not found.marked and done not in found.log
        head = "Job failed" if failed else "Job ended"
        title = f"{head}: {task['title']}"[: self.config.swarm.title_chars]
        why = f"Its log lacks `{done}`, the text that marks its success." if failed else ""
        body = (
            f"Process {record['pid']} on {record['host']} ended. {why} The end of its log, {record['log']}:\n\n"
            f"```\n{found.log[-TAIL_BYTES:]}\n```"
        )
        post = self.board.post("hub", "finding", title, body, task=task["id"], subforum=task["subforum"], whole=True)
        self.board.update_task(task["id"], status="failed" if failed else "done", result=post)
        self.board.log("job", "hub", task_ref(task["id"]), f"{head}: process {record['pid']} on {record['host']}.")
        waited = any(task["id"] in other["after"] and other["status"] != "cancelled" for other in self.board.tasks())
        if failed and not waited:
            self.board.raise_item(
                "admin",
                "job",
                f"Job {task_ref(task['id'])} ({task['title']}) failed: its log lacks `{done}`. See #{post}; no task "
                "waits for it, so plan what it was for again, or let it be.",
                stakes=2,
                post=post,
            )
