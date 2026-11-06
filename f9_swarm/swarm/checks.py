"""The hub's checks of the swarm's work, so that what reaches a reviewer and the Admin merges and builds.

For each conclusion whose task left work on its branch, the hub test-merges the branch onto the integration
branch, in a worktree of its own, and runs the swarm's check command there, such as its build and its tests. Work
that conflicts with the accepted work, or fails the check that the integration branch passes, goes back to its role
to be fixed before anyone reviews it; the rest goes on to its review. The result goes with the conclusion: to its
reviewers, on the board, and in the Admin's briefing, which marks the conclusions that are ready to decide. The hub
also checks the integration branch after each merge: when a merge breaks it, fixing it becomes a task of the swarm.

Plain code, no model: one check at a time, in a thread of the hub.
"""

import contextlib
import os
import re
import shlex
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from f9_swarm.config import Config
from f9_swarm.log import logger
from f9_swarm.swarm.board import Board
from f9_swarm.swarm.branches import NO_HOOKS, as_author, branch_of, git, merged, tree_of

if TYPE_CHECKING:
    from f9_swarm.swarm.crew import Crew

TAIL_LINES = 40  # of the output of a check, kept on the board; the whole output is in the swarm's logs
TAIL_CHARS = 3000
IDLE_SECONDS = 10.0  # between looks for work to check, when there was none
WARNING = re.compile(r"warning", re.IGNORECASE)
TREE = re.compile(r"t\d+")
PASSED = ("pass", "merges", "merged")  # the work merges, and passes the check when the swarm has one
NO_FAILURE = (0, 5)  # exit codes of tests that did not fail: all passed, or pytest found none
FIX_TITLE = "Make the integration branch pass its check again"


@dataclass
class Job:
    """One check: of the work of conclusion `post`, or of the integration branch alone when `post` is None."""

    post: dict[str, Any] | None
    base: str  # the commit of the integration branch it starts from
    command: str
    heads: list[tuple[str, str]] = field(default_factory=list)  # each branch of the work, and its commit
    merge: list[tuple[str, str]] = field(default_factory=list)  # those of them the integration branch lacks


def check_tree(directory: Path) -> Path:
    """Return the worktree of the checks of the swarm in `directory`."""
    return directory / "worktrees" / "check"


def command_of(board: Board, config: Config) -> str:
    """Return the check command of the swarm: its own, else that of the config; empty for none."""
    return board.get("check", config.swarm.check)


def before_of(board: Board, config: Config) -> str:
    """Return the command of the swarm that runs the test files {tests} on the code before a piece of work: its own,
    else that of the config; empty for none.
    """
    return board.get("check_before", config.swarm.check_before)


def before_tree(directory: Path) -> Path:
    """Return the worktree in which the hub runs the tests of a piece of work on the code before it."""
    return directory / "worktrees" / "check-before"


def current_base(board: Board) -> str | None:
    """Return the commit of the integration branch, or None when the swarm has none."""
    integration = board.get("integration")
    workdir = board.get("workdir")
    if not integration or not workdir:
        return None
    return git(Path(workdir), "rev-parse", "--verify", "--quiet", integration).stdout.strip() or None


def work_of(board: Board, post: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the tasks whose work accepting conclusion `post` brings onto the integration branch: its own task's,
    or for a roll-up, that of the conclusions of its subforum it cites.
    """
    task = board.get_task(post["task"]) if post["task"] is not None else None
    if task is None:
        return []
    if task["kind"] in ("work", "revise"):
        return [task]
    found = []
    if task["kind"] == "rollup":
        for ref in post["refs"]:
            cited = board.get_post(ref)
            if cited is None or cited["type"] != "conclusion" or cited["subforum"] != post["subforum"]:
                continue
            source = board.get_task(cited["task"]) if cited["task"] is not None else None
            if source is not None and source["kind"] in ("work", "revise"):
                found.append(source)
    return found


def work_branches(workdir: Path, directory: Path) -> dict[str, tuple[str, str]]:
    """Return the branches of the swarm's tasks, with their commits, by the worktree of their work (t<N>)."""
    listed = git(
        workdir, "for-each-ref", "--format=%(refname:short) %(objectname)", f"refs/heads/swarm/{directory.name}"
    )
    found: dict[str, tuple[str, str]] = {}
    for line in listed.stdout.splitlines():
        name, _, head = line.partition(" ")
        tree = name.rsplit("/", 1)[-1].split("-", 1)[0]
        if TREE.fullmatch(tree):
            found.setdefault(tree, (name, head))  # the first, as `branch_of` finds it
    return found


def heads_of(
    board: Board, directory: Path, post: dict[str, Any], branches: dict[str, tuple[str, str]]
) -> list[tuple[str, str]]:
    """Return the branches of the work of conclusion `post`, and their commits, from `branches`."""
    heads = []
    for task in work_of(board, post):
        found = branches.get(tree_of(directory, task).name)
        if found is not None and found not in heads:
            heads.append(found)
    return heads


def hold(board: Board, directory: Path, task: dict[str, Any], post: int) -> bool:
    """Hold conclusion `post` of `task` back for the hub's check, and return whether it is held: the swarm has an
    integration branch, and the branch of the task holds work that it lacks. Its first check sends it on.
    """
    integration = board.get("integration")
    workdir = board.get("workdir")
    if not integration or not workdir or task["kind"] not in ("work", "revise"):
        return False
    branch = branch_of(Path(workdir), directory, task)
    if branch is None or merged(Path(workdir), branch, integration):
        return False
    board.add_check(post, "", [], "", "waiting")
    return True


def last_line(text: str) -> str:
    """Return the last line of `text` that is not blank, cut to 200 characters."""
    for line in reversed(text.splitlines()):
        if line.strip():
            return line.strip()[:200]
    return ""


def describe(check: dict[str, Any], baseline: dict[str, Any] | None, base: str | None) -> str:
    """Return what `check` found, in a sentence: against `baseline`, the check of the integration branch it started
    from, and `base`, the commit of the integration branch now.
    """
    status = check["status"]
    took = f"{check['seconds']:.0f} s"
    if status == "conflict":
        text = f"conflicts with the integration branch in {', '.join(check['conflicts'][:8])}"
    elif status == "merges":
        text = "merges cleanly onto the integration branch; the swarm has no check command"
    elif status == "merged":
        text = "is on the integration branch already"
    elif status == "pass":
        text = f"merges, and passes the check in {took}"
    elif status == "fail":
        text = f"merges, but fails the check (exit {check['code']}) in {took}: {last_line(check['tail'])}"
        if baseline is not None and baseline["status"] != "pass":
            text += "; the integration branch fails it too"
    elif status == "unproven":
        text = "merges, but the tests it changes pass on the code before it too: none fails without the work"
    elif status == "timeout":
        text = "merges, but its check ran out of time"
    else:
        text = f"could not be checked: {last_line(check['tail'])}"
    if check["warnings"] is not None and baseline is not None and baseline["warnings"] is not None:
        added = check["warnings"] - baseline["warnings"]
        text += f"; {check['warnings']} warnings, {added:+d} against the integration branch"
    if base is not None and check["base"] != base:
        text += " (checked before the latest merges into the integration branch)"
    return text


def check_text(board: Board, post: dict[str, Any], base: str | None) -> str:
    """Return what the latest check of the work of conclusion `post` found, in a sentence, against `base`, the
    commit of the integration branch now; empty when it was not checked.
    """
    check = board.last_check(post["id"]) if post["type"] == "conclusion" else None
    if check is None or check["status"] == "waiting":
        return ""
    baseline = board.baseline(check["base"], check["command"]) if check["command"] else None
    return describe(check, baseline, base)


def endorsed(board: Board, post: dict[str, Any]) -> bool:
    """Return whether a reviewer endorsed conclusion `post`."""
    for reply in board.thread(post["thread"]):
        if reply["type"] == "review" and reply["parent"] == post["id"] and reply["review"] == "endorse":
            return True
    return False


def facts(board: Board, directory: Path, post: dict[str, Any]) -> dict[str, Any]:
    """Return what deciding conclusion `post` needs, besides the post and its reviews: lines on its task, its work
    and the hub's check of it; a short word on the check; and whether it is ready: endorsed, and its work merges and
    passes the check against the integration branch as it is now, or it has no work to merge.
    """
    lines = []
    task = board.get_task(post["task"]) if post["task"] is not None else None
    if task is not None:
        by = f" by {task['assignee']}" if task["assignee"] else ""
        on = f" on {task['model']}" if task["model"] else ""
        closes = f"; it closes {', '.join(task['closes'])}" if task["closes"] else ""
        lines.append(f"task #{task['id']} ({task['kind']}){by}{on}{closes}")
    base = current_base(board)
    workdir = Path(board.get("workdir")) if board.get("workdir") else None
    heads = heads_of(board, directory, post, work_branches(workdir, directory)) if workdir and base else []
    unmerged = [(branch, head) for branch, head in heads if workdir and not merged(workdir, head, base or "HEAD")]
    check = board.last_check(post["id"])
    if not unmerged:
        word = "no work to merge"
        passed = True
    else:
        changes = []
        for branch, head in unmerged:
            stat = git(workdir or directory, "diff", "--shortstat", f"{base}...{head}").stdout.strip()
            changes.append(f"{branch}, {stat or 'no changes'}")
        lines.append(f"its work: {'; '.join(changes)}")
        current = check is not None and check["heads"] == [f"{branch} {head}" for branch, head in heads]
        current = current and check is not None and check["status"] != "waiting"
        if check is None or not current:
            lines.append("check: the hub checks it next")
            word = "checking"
            passed = False
        else:
            baseline = board.baseline(check["base"], check["command"]) if check["command"] else None
            lines.append(f"check: {describe(check, baseline, base)}")
            word = {"conflict": "conflicts", "merges": "merges", "pass": "passes its check"}.get(
                check["status"], "fails its check"
            )
            passed = check["status"] in PASSED and check["base"] == base
    ready = post["verdict"] == "" and passed and endorsed(board, post)
    if ready:
        lines.append("READY: endorsed by a reviewer" + (", and its work merges and passes" if unmerged else ""))
    return {"lines": lines, "check": word, "ready": ready}


def integration_line(board: Board, config: Config) -> str | None:
    """Return a line on the check of the integration branch, for the Admin's briefing, or None without a check."""
    command = command_of(board, config)
    if not command or not board.get("integration"):
        return None
    latest = board.baselines(command, limit=1)
    if not latest:
        return f"The check `{command}`: the integration branch is not checked yet."
    check = latest[0]
    if check["status"] == "pass":
        warnings = f", {check['warnings']} warnings" if check["warnings"] is not None else ""
        return f"The check `{command}`: the integration branch at {check['base'][:10]} passes it{warnings}."
    return (
        f"The check `{command}`: the integration branch at {check['base'][:10]} does not pass it ({check['status']}): "
        f"{last_line(check['tail'])}"
    )


def checks_lines(found: dict[str, Any], how_to_set: str) -> list[str]:
    """Return the hub's checks, as `Hub.checks` gives them, in lines: the command, the integration branch, and the
    work of each conclusion that waits for a decision. `how_to_set` says how to set a command, when there is none.
    """
    lines = [
        f"Check: `{found['command']}`"
        if found["command"]
        else f"Check: none; the hub test-merges the work only. {how_to_set}"
    ]
    if found.get("before"):
        lines.append(f"Before the work: `{found['before']}` runs the tests it changes, which must fail there")
    latest = found["integration"]
    if latest is not None:
        warnings = f", {latest['warnings']} warnings" if latest["warnings"] is not None else ""
        lines.append(f"The integration branch at {latest['base'][:10]}: {latest['status']}{warnings}")
    for conclusion in found["conclusions"]:
        state = "READY" if conclusion["ready"] else conclusion["check"]
        lines.append(f"#{conclusion['post']:<5} {state:<17} {conclusion['author']}: {conclusion['title']}")
        if conclusion["text"]:
            lines.append(f"       {conclusion['text']}")
    return lines


def prepare(workdir: Path, tree: Path, base: str) -> None:
    """Make the worktree of the checks at `tree` a clean checkout of commit `base` of the repository of `workdir`.
    Ignored files stay, such as the builds of earlier checks, so that a build only redoes what changed.
    """
    if not tree.is_dir():
        tree.parent.mkdir(parents=True, exist_ok=True)
        git(workdir, "worktree", "prune")
        added = git(workdir, "worktree", "add", "-q", "--detach", str(tree), base)
        if added.returncode != 0:
            raise RuntimeError(f"Cannot make the worktree of the checks: {added.stderr.strip()[:300]}")
        return
    git(tree, "merge", "--abort")
    git(tree, "reset", "-q", "--hard")
    moved = git(tree, "checkout", "-q", "--detach", base)
    if moved.returncode != 0:
        raise RuntimeError(f"Cannot check out {base[:10]} for a check: {moved.stderr.strip()[:300]}")
    git(tree, "clean", "-ffdq")


class Checker:
    """Check the work of each conclusion, and the integration branch after each merge, and act on what it finds."""

    def __init__(self, config: Config, board: Board, directory: Path, crew: "Crew") -> None:
        self.config = config
        self.settings = config.swarm
        self.board = board
        self.directory = directory
        self.crew = crew
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen[str] | None = None

    def start(self) -> None:
        """Check in a thread of its own, until stopped."""
        self._thread = threading.Thread(target=self._loop, name="checks", daemon=True)
        self._thread.start()

    def stop(self, timeout: float) -> None:
        """Stop the checks, and the check that runs, within `timeout` seconds."""
        self._stopping.set()
        process = self._process
        if process is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
        if self._thread is not None:
            self._thread.join(timeout)

    def _loop(self) -> None:
        while not self._stopping.is_set():
            try:
                done = self.step()
            except Exception as e:  # noqa: BLE001  one failed check must not stop the others
                logger.warning(f"A check failed: {type(e).__name__}: {e}")
                done = False
            if not done:
                self._stopping.wait(IDLE_SECONDS)

    def step(self) -> bool:
        """Do the next check, if any, and return whether there was one."""
        if self.board.get("status") not in ("running", "paused"):
            return False
        job = self.next_job()
        if job is None:
            return False
        self.run(job)
        return True

    def next_job(self) -> Job | None:
        """Return the next check to do: of the integration branch after a merge, then of the work of conclusions
        never checked, oldest first, then of those checked before the integration branch or their work changed.
        """
        base = current_base(self.board)
        if base is None:
            return None
        command = command_of(self.board, self.config)
        if command and self.board.baseline(base, command) is None:
            return Job(None, base, command)  # first, to tell the work's failures from those of the branch
        workdir = Path(self.board.get("workdir"))
        branches = work_branches(workdir, self.directory)
        new: list[Job] = []
        again: list[Job] = []
        for post in self.board.undecided():
            heads = heads_of(self.board, self.directory, post, branches)
            if not heads:
                continue
            last = self.board.last_check(post["id"])
            listed = [f"{branch} {head}" for branch, head in heads]
            if last is not None and (last["base"], last["heads"], last["command"]) == (base, listed, command):
                continue
            unmerged = [(branch, head) for branch, head in heads if not merged(workdir, head, base)]
            if unmerged:
                checked = last is not None and last["status"] != "waiting"
                (again if checked else new).append(Job(post, base, command, heads, unmerged))
            elif last is not None and last["status"] == "waiting":
                # Its work reached the integration branch another way, such as with a roll-up: nothing to check.
                self.board.add_check(post["id"], base, listed, command, "merged")
                task = self.board.get_task(post["task"]) if post["task"] is not None else None
                if task is not None:
                    self.crew.forward(task, post["id"])
        waiting = new or again
        return waiting[0] if waiting else None

    def run(self, job: Job) -> int | None:
        """Do `job`, record what it found, act on it, and return the check; None when the hub stopped it."""
        workdir = Path(self.board.get("workdir"))
        tree = check_tree(self.directory)
        started = time.monotonic()
        conflicts: list[str] = []
        files: list[str] = []
        stat = ""
        code = None
        output = ""
        try:
            prepare(workdir, tree, job.base)
            for branch, head in job.merge:
                done = git(
                    tree,
                    *as_author("f9-swarm"),
                    "merge",
                    *NO_HOOKS,
                    "--no-ff",
                    "--no-edit",
                    "-m",
                    f"Check {branch}",
                    head,
                )
                if done.returncode != 0:
                    conflicts += git(tree, "diff", "--name-only", "--diff-filter=U").stdout.split() or [branch]
                    git(tree, "merge", "--abort")
            stat = git(tree, "diff", "--shortstat", job.base, "HEAD").stdout.strip()
            files = git(tree, "diff", "--name-only", job.base, "HEAD").stdout.split()
            proof = self.prove(workdir, tree, job) if job.post is not None and not conflicts else None
            if conflicts:
                status = "conflict"
            elif proof is not None and proof[0] == "unproven":
                status, code, output = proof
            elif not job.command:
                status = "merges"
            else:
                status, code, output = self.execute(tree, job.command)
            if proof is not None and proof[0] != "unproven":
                output = f"{proof[2]}\n{output}"
        except (OSError, RuntimeError) as e:
            status, output = "error", str(e)
        if self._stopping.is_set():
            return None  # done again when the swarm goes on
        warnings = None
        if status in ("pass", "fail"):
            warnings = sum(1 for line in output.splitlines() if WARNING.search(line))
        tail = "\n".join(output.splitlines()[-TAIL_LINES:])[-TAIL_CHARS:]
        previous = self.board.last_check(job.post["id"]) if job.post is not None else None
        held = previous is not None and previous["status"] == "waiting"
        listed = [f"{branch} {head}" for branch, head in job.heads]
        post = job.post["id"] if job.post is not None else None
        check = self.board.add_check(
            post, job.base, listed, job.command, status, conflicts, files, stat, code, warnings, tail,
            time.monotonic() - started,
        )  # fmt: skip
        if output:
            log = self.directory / "logs" / "checks" / f"c{check}.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(output)
        if job.post is None:
            self.after_baseline(job, check, status, code, tail)
        elif held:
            self.after_first(job, status, code, conflicts, tail)
        else:
            self.crew.rechecked(job.post["id"])  # an endorsed conclusion that waited for this check goes on
        return check

    def prove(self, workdir: Path, tree: Path, job: Job) -> tuple[str, int | None, str] | None:
        """Run the test files that the work merged in `tree` adds or changes on the code before it, with the swarm's
        command for that, and return how it went: proven when they fail there, unproven when they pass, so that no
        test of the work fails without it. None when there is nothing to prove: no such command, or work that
        changes no test, or nothing but tests.
        """
        command = before_of(self.board, self.config)
        if not command:
            return None
        pattern = re.compile(self.settings.test_files)
        changed = git(tree, "diff", "--name-only", "--diff-filter=AMR", job.base, "HEAD").stdout.split()
        tests = [name for name in changed if pattern.search(name)]
        if not tests or len(tests) == len(changed):
            return None
        head = git(tree, "rev-parse", "HEAD").stdout.strip()
        before = before_tree(self.directory)
        prepare(workdir, before, job.base)
        taken = git(before, "checkout", head, "--", *tests)
        if taken.returncode != 0:
            raise RuntimeError(f"Cannot take the tests of the work: {taken.stderr.strip()[:300]}")
        status, code, output = self.execute(before, command.replace("{tests}", " ".join(map(shlex.quote, tests))))
        listed = ", ".join(tests)
        if status == "timeout":
            return "timeout", None, f"The tests of the work ({listed}) ran out of time on the code before it.\n{output}"
        if code in NO_FAILURE:
            why = (
                f"The tests the work changes ({listed}) pass on the code before it (exit {code}): none of them fails "
                "without the work, so none shows what it fixes."
            )
            return "unproven", code, f"{output}\n{why}"
        return (
            "proven",
            code,
            f"The tests the work changes ({listed}) fail on the code before it (exit {code}), as they should.",
        )

    def execute(self, tree: Path, command: str) -> tuple[str, int | None, str]:
        """Run `command` in `tree`, and return how it ended: pass, fail or timeout, its exit code and its output."""
        process = subprocess.Popen(
            ["/bin/sh", "-c", command], cwd=tree, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, errors="replace", start_new_session=True,
        )  # fmt: skip
        self._process = process
        try:
            output, _ = process.communicate(timeout=self.settings.check_minutes * 60)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)  # the whole build, not just its shell
            output, _ = process.communicate()
            return "timeout", None, output
        finally:
            self._process = None
        return ("pass" if process.returncode == 0 else "fail"), process.returncode, output

    def after_first(self, job: Job, status: str, code: int | None, conflicts: list[str], tail: str) -> None:
        """Act on the first check of the work of a conclusion held back for it: work that conflicts with the
        accepted work, or fails the check that the integration branch passes, goes back to its role to be fixed;
        the rest goes on to its review.
        """
        post = self.board.get_post(job.post["id"]) if job.post is not None else None
        task = self.board.get_task(post["task"]) if post is not None and post["task"] is not None else None
        if post is None or task is None or post["verdict"]:
            return  # decided while it was checked: nothing to send on
        integration = self.board.get("integration")
        why = ""
        if status == "conflict":
            why = (
                f"The hub's check: the work of conclusion #{post['id']} conflicts with the integration branch, the "
                f"accepted work of the swarm, in {', '.join(conflicts[:8])}. Merge it into your branch with `git merge "
                f"{integration}`, and resolve the conflicts so that the work of both sides holds."
            )
        elif status == "fail" and self.passes(job.base, job.command):
            output = "\n".join(tail.splitlines()[-15:])
            why = (
                f"The hub's check: with the work of conclusion #{post['id']} merged onto the integration branch, the "
                f"check `{job.command}` fails (exit {code}), while the integration branch alone passes it. The end of "
                f"its output:\n{output}\n\nFind the cause in your work, fix it, and run the check yourself."
            )
        elif status == "unproven":
            why = (
                f"The hub's check: the tests that the work of conclusion #{post['id']} adds or changes pass on the code "
                f"before the work as well, so none of them fails without it, and none shows what it fixes:\n"
                f"{last_line(tail)}\n\nChange a test so that it fails on the code before your change and passes "
                "with it, and run it both ways yourself."
            )
        summary = {
            "conflict": "it conflicts with the accepted work",
            "unproven": "no test of it fails without it",
        }.get(status, "it fails the check")
        if why and self.crew.revise(post["id"], why, summary):
            return
        self.crew.forward(task, post["id"])

    def passes(self, base: str, command: str) -> bool:
        """Return whether the integration branch at commit `base` passed `command`."""
        baseline = self.board.baseline(base, command)
        return baseline is not None and baseline["status"] == "pass"

    def after_baseline(self, job: Job, check: int, status: str, code: int | None, tail: str) -> None:
        """Act on a check of the integration branch: when a merge broke the check it passed, fixing it becomes a
        task of the swarm; when it fails from the start, the Admin hears of it once.
        """
        if status == "pass":
            return
        earlier = [found for found in self.board.baselines(job.command, limit=2) if found["id"] != check]
        if earlier and earlier[0]["status"] != "pass":
            return  # it failed before this merge too, and was dealt with then
        if not earlier:
            subject = (
                f"The check `{job.command}` fails on the integration branch itself ({status}), before any work of the "
                f"swarm: {last_line(tail)}. Fix the command with `f9-swarm checks --command`, or have the swarm fix "
                "the branch."
            )
            self.board.raise_item("admin", "check", subject[: self.settings.title_chars * 2], stakes=2)
            return
        role = self.crew.role_of_kind("work")
        if role is None or any(task["title"] == FIX_TITLE for task in self.crew.in_flight("work")):
            return
        workdir = Path(self.board.get("workdir"))
        merges = git(workdir, "log", "--oneline", "--first-parent", f"{earlier[0]['base']}..{job.base}").stdout
        output = "\n".join(tail.splitlines()[-20:])
        detail = (
            f"The swarm's check `{job.command}` passed on the integration branch at {earlier[0]['base'][:10]}, but "
            f"fails at {job.base[:10]} ({status}, exit {code}), after these merges:\n{merges.strip()[:1500]}\n\n"
            f"The end of its output:\n{output}\n\nYour working directory starts from the integration branch. Find "
            "which merge broke the check, fix it, run the check, and report done with what you fixed."
        )
        task = self.board.add_task("hub", FIX_TITLE, detail, role=role, priority=1)
        self.board.log("check", "hub", "swarm", f"The integration branch fails its check since a merge: task #{task}.")
