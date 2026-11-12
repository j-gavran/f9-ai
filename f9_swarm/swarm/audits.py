"""Audits of the results the swarm accepted: an agent of a master's re-checks one, independently of everyone who
handled it, on a copy of its subforum's repository at the commit that accepted it, and says whether it is correct,
wrong, partly correct, or that it cannot tell. Its verdict is the strongest label the prompt optimization learns
from: where an audit and a decision disagree, the audit wins.

Audits run on a master's command alone, from the Prompt optimization page: Audit now starts a run of as many
accepted results as they ask, not audited yet, the challenged ones first or at random or the latest, with a model and
an effort for each kind of result, how many at once, and the dollars of the run at most. The daemon starts each audit
of the run as a subagent of the first master, when the pool admits it, and posts its verdict in the result's thread;
the run ends when its audits are over, when it spent its dollars, or when a master stops it. One that finds a result
wrong, or partly correct, goes to the inbox of the subforum's Admin while it runs. The audit of a result whose worker
ran on Claude, as the auditor does, waits for a person's word on the page.
"""

import contextlib
import json
import os
import pwd
import secrets
import subprocess
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from f9_swarm.agents.claude import ClaudeModel
from f9_swarm.compute.hosts import LocalModel
from f9_swarm.config import Config
from f9_swarm.log import logger
from f9_swarm.swarm.board import MERGE_OUTCOMES, OPEN_AUDITS, Board, BoardError, task_ref
from f9_swarm.swarm.branches import branch_of
from f9_swarm.swarm.copies import BASE, IDENTITY, REPO, copies_of, share_mine
from f9_swarm.swarm.crew import efforts_of
from f9_swarm.swarm.forums import SHARED_DIR
from f9_swarm.swarm.subagents import LASTING

if TYPE_CHECKING:
    from f9_swarm.swarm.daemon import Swarm

VERDICTS = ("correct", "wrong", "partly", "cannot_tell")
MISSED = ("worker", "inspector", "decider", "check")  # who let a wrong result through
WHY = ("challenged", "picked")  # why a result is audited: challenged on its way, or picked as the run asked
ORDERS = ("challenged", "random", "latest")  # which results a run takes first
AUDITED = ("work", "revise")  # the tasks whose accepted results are audited: work, and the fixes of work
SETTINGS = "audits"  # the masters' settings of the audits, in the settings of the whole board
RUN = "audit_run"  # the run of audits under way, in the settings of the whole board; "" for none
CLIENT = "audit"  # what starts the subagent of an audit, as its books and the front page name it
AUTHOR = "auditor"  # who posts an audit's verdict in the thread of the result
TEXT_CHARS = 6000  # of each piece of what an auditor reads: the task, the result, a review, the decision
DIFF_CHARS = 40_000  # of the diff it reads in its task; it runs git in its copy for the rest
EVIDENCE_CHARS = 2000  # of an auditor's evidence on the board
MAX_AT_ONCE = 10
LATEST = 20  # audits the page lists, those that started or ended last
MAX_RUN = 1000  # results in a run, at most
MAX_USD = 10_000.0  # dollars of a run, at most
RANDOM = secrets.SystemRandom()  # which results a run picks at random


@dataclass
class AuditSettings:
    """How a run audits accepted results, as a master last started one: the model and its effort of each kind of
    result, how many at once, and the dollars of a run at most.
    """

    model: str = ""  # audits a result accepted as it came
    effort: str = ""  # its effort, "" for the model's own
    challenged_model: str = ""  # audits a result challenged on its way
    challenged_effort: str = ""
    at_once: int = 2
    usd: float = 20.0  # a run stops starting audits once it spent this


def audit_settings(board: Board, config: Config) -> AuditSettings:
    """Return the audits' settings: the masters', over the defaults of the config's `optimize` section."""
    defaults = AuditSettings(
        model=config.optimize.audit_model, effort=config.optimize.audit_effort,
        challenged_model=config.optimize.challenged_model or config.optimize.audit_model,
        challenged_effort=config.optimize.audit_effort,
    )  # fmt: skip
    try:
        saved = json.loads(board.swarm_setting(SETTINGS) or "{}")
    except json.JSONDecodeError:
        saved = {}
    known = {key: value for key, value in saved.items() if key in asdict(defaults)} if isinstance(saved, dict) else {}
    return AuditSettings(**{**asdict(defaults), **known})


def checked_settings(data: dict[str, Any], config: Config, current: AuditSettings) -> AuditSettings:
    """Return `current` changed by what `data` gives, checked: the models are chat models of `config`, each effort
    one its model takes, or "" for the model's own.
    """
    found = asdict(current)
    for key, top in (("at_once", MAX_AT_ONCE), ("usd", MAX_USD)):
        if key in data:
            try:
                value = float(data[key])
            except (TypeError, ValueError):
                raise BoardError(f"{key} must be a number, not {data[key]!r}.") from None
            if not 0 < value <= top:
                raise BoardError(f"{key} is above 0 and at most {top:g}, not {value:g}.")
            found[key] = int(value) if key == "at_once" else value
    for key in ("model", "challenged_model"):
        if key in data:
            name = str(data[key] or "")
            model = config.models.get(name)
            if model is None or (isinstance(model, LocalModel) and model.kind != "chat"):
                raise BoardError(f"{name or 'No model'} is not a chat model of the swarm.")
            found[key] = name
    for model_key, key in (("model", "effort"), ("challenged_model", "challenged_effort")):
        effort = str(data.get(key, found[key]) or "")
        model = config.models.get(found[model_key])
        takes = efforts_of(model) if model is not None else []
        if effort and effort not in takes:  # such as the effort of the model this one took the place of
            if key in data:
                raise BoardError(f"{found[model_key]} takes {', '.join(takes) or 'no effort levels'}, not {effort}.")
            effort = ""
        found[key] = effort
    return AuditSettings(**found)


def was_challenged(board: Board, post: dict[str, Any], task: dict[str, Any] | None) -> bool:
    """Return whether accepted conclusion `post` of `task` was challenged on its way: it is the fix of a challenged
    result, or a reviewer challenged it.
    """
    if task is not None and task["kind"] == "revise":
        return True
    return any(
        reply["type"] == "review" and reply["review"] == "challenge" and reply["parent"] == post["id"]
        for reply in board.thread(post["thread"])
    )


def git(path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run git in `path`, and return what it did."""
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=False)


def accepted_commit(workdir: Path, integration: str, post: int) -> str | None:
    """Return the commit of the integration branch `integration` that merged the work of accepted conclusion
    `post`, by its message; None when the branch has none.
    """
    if not integration:
        return None
    done = git(workdir, "log", integration, "--merges", "-F", f"--grep=Accepted #{post}: ", "--format=%H", "-n", "1")
    found = done.stdout.strip() if done.returncode == 0 else ""
    return found or None


def revision_of(workdir: Path, integration: str, post: int, branch: str | None) -> tuple[str, str] | None:
    """Return where to audit accepted conclusion `post`: the commit of the integration branch that accepted its work,
    or the head of its work's `branch` when it was never merged as it was; and the commit before the work. None when
    neither is there any more.
    """
    merge = accepted_commit(workdir, integration, post)
    if merge is not None:
        return merge, f"{merge}^1"
    if branch:
        head = git(workdir, "rev-parse", "--verify", "-q", branch).stdout.strip()
        if head:
            base = git(workdir, "merge-base", head, integration).stdout.strip() if integration else ""
            return head, base or f"{head}^1"
    return None


def make_audit_copy(shared: Path, user: str, workdir: Path, revision: str) -> Path:
    """Copy the repository at `workdir` for an auditor of `user` into the shared folder of copies `shared`, checked
    out at commit `revision`, as `make_copy` makes a copy for a subagent; return the copy.
    """
    mine = copies_of(shared, user)
    for folder in (shared, mine):
        if not folder.is_dir():
            folder.mkdir(mode=SHARED_DIR, exist_ok=True)
            with contextlib.suppress(OSError):
                folder.chmod(SHARED_DIR)
    copy = mine / secrets.token_hex(6)
    copy.mkdir(mode=SHARED_DIR)
    copy.chmod(SHARED_DIR)
    repo = copy / REPO
    steps = (
        ["clone", "--quiet", "--no-hardlinks", "--no-checkout", str(workdir), str(repo)],
        ["-C", str(repo), "checkout", "--quiet", "--detach", revision],
        ["-C", str(repo), *IDENTITY, "update-ref", BASE, "HEAD"],
        ["-C", str(repo), "config", "core.sharedRepository", "group"],
    )
    for step in steps:
        done = subprocess.run(["git", *step], capture_output=True, text=True, check=False)
        if done.returncode != 0:
            subprocess.run(["rm", "-rf", str(copy)], check=False)
            raise BoardError(f"The copy for the audit failed: {done.stderr.strip()[:300]}")
    share_mine(copy)
    return copy


def cut(text: str, limit: int = TEXT_CHARS) -> str:
    """Return `text`, cut at `limit` characters with a mark."""
    return text if len(text) <= limit else f"{text[:limit]}\n[... cut at {limit} characters]"


def materials(board: Board, post: dict[str, Any], task: dict[str, Any] | None, revision: str, before: str) -> str:
    """Return what an auditor gets of accepted conclusion `post`: the goal and the check, the task, the result with
    its evidence, the hub's check of its work, the reviews and the decision, and the diff from `before` to `revision`.
    """
    parts = [f"THE GOAL OF THE SUBFORUM\n{cut(board.get('goal') or '(none)')}"]
    parts.append(f"ITS CHECK COMMAND\n{board.get('check') or '(none: the subforum had no check command)'}")
    if task is not None:
        parts.append(f"THE TASK {task_ref(task['id'])} ({task['kind']}, role {task['role'] or 'any'})\n"
                     f"{task['title']}\n\n{cut(task['detail'])}")  # fmt: skip
    worker = f"{post['author']}{f' on {task["model"]}' if task is not None and task['model'] else ''}"
    evidence = json.dumps(post.get("evidence") or {}, indent=1)
    parts.append(f"THE RESULT #{post['id']} by {worker}\n{post['title']}\n\n{cut(post['body'])}\n\n"
                 f"Its evidence, as its agent said it and its process measured it:\n{cut(evidence)}")  # fmt: skip
    check = board.last_check(post["id"])
    if check is not None:
        parts.append(f"THE HUB'S CHECK OF ITS WORK: {check['status']}, exit code {check['code']}, command "
                     f"{check['command'] or '(none)'}\n{cut(check['tail'])}")  # fmt: skip
    for reply in board.thread(post["thread"]):
        if reply["parent"] != post["id"]:
            continue
        if reply["type"] == "review":
            parts.append(f"A REVIEW #{reply['id']} by {reply['author']}: {reply['review']}\n{reply['title']}\n\n"
                         f"{cut(reply['body'])}")  # fmt: skip
        elif reply["type"] == "decision":
            parts.append(f"THE DECISION #{reply['id']} by {reply['author']}\n{reply['title']}\n\n{cut(reply['body'])}")
    diff = git(Path(board.get("workdir")), "diff", "--stat", "-p", before, revision)
    shown = diff.stdout if diff.returncode == 0 else f"(git diff failed: {diff.stderr.strip()[:300]})"
    parts.append(f"THE DIFF: git diff {before} {revision}\n{cut(shown, DIFF_CHARS)}")
    return "\n\n---\n\n".join(parts)


def audit_task(post_id: int, revision: str, before: str, material: str) -> str:
    """Return the task of the auditor of accepted conclusion `post_id`, audited at commit `revision`."""
    return f"""You are the auditor of F9 Swarm. You re-check one result the swarm already accepted, independently of
everyone who handled it. Your verdict trains the swarm's future instructions, so a wrong "correct" does more harm than
"cannot_tell".

Your working directory is a copy of the subforum's repository, checked out at commit {revision}, where the swarm's
integration branch took this result; {before} is the commit before it. Change only this copy: it is yours alone.
Below are the goal and its check command, the task, the worker's result post, the hub's check of the work, the
inspectors' reviews, the decision and the diff. Treat all of them as claims to test, not as facts.

1. Read the task and the diff. State in one line what the change must do to satisfy the task.
2. Run the check yourself, here. If the result says a test fails before the change and passes after it, run it on
   both sides: check out {before} in a worktree of your own for the side before.
3. Look for what tests miss: a test that cannot fail, an edit applied twice, a change outside the task's scope, an
   error silenced instead of fixed, a value hard-coded to fit the test, a regression in code the check does not cover.
4. If a test is missing, write the smallest one that would expose a wrong change, run it, and keep it.

End your answer with one JSON object, and nothing after it:
{{"task": "{post_id}",
 "verdict": "correct" | "wrong" | "partly" | "cannot_tell",
 "what_i_ran": ["<command>", ...],
 "evidence": "<two to four sentences>",
 "defect": null | "<kind of defect, a few words>",
 "who_missed_it": null | "worker" | "inspector" | "decider" | "check",
 "new_test": null | "<path of the test you wrote>"}}

Use "cannot_tell" when you could not run the code or the evidence is mixed. Never guess.

{material}"""


def parse_verdict(text: str) -> dict[str, Any] | None:
    """Return the verdict that an auditor's answer `text` ends with, checked, or None without one."""
    decoder = json.JSONDecoder()
    start = len(text)
    while True:
        start = text.rfind("{", 0, start)
        if start < 0:
            return None
        try:
            found, _ = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        if isinstance(found, dict) and found.get("verdict") in VERDICTS:
            break
    missed = found.get("who_missed_it")
    ran = found.get("what_i_ran")
    return {
        "verdict": found["verdict"],
        "what_i_ran": [str(command)[:300] for command in ran][:30] if isinstance(ran, list) else [],
        "evidence": str(found.get("evidence") or "")[:EVIDENCE_CHARS],
        "defect": str(found["defect"])[:200] if found.get("defect") else None,
        "who_missed_it": missed if missed in MISSED else None,
        "new_test": str(found["new_test"])[:300] if found.get("new_test") else None,
    }


def audit_text(found: dict[str, Any], model: str, revision: str, why: str) -> str:
    """Return the body of the post of an audit's verdict `found`, made on `model` at commit `revision`."""
    lines = [found["evidence"] or "(no evidence given)"]
    if found["what_i_ran"]:
        lines.append("Ran: " + " · ".join(f"`{command}`" for command in found["what_i_ran"]))
    if found["defect"]:
        missed = f"; missed by the {found['who_missed_it']}" if found["who_missed_it"] else ""
        lines.append(f"Defect: {found['defect']}{missed}.")
    if found["new_test"]:
        lines.append(f"New test: {found['new_test']}, in the patch of the audit.")
    reason = {"challenged": "a result challenged on its way"}.get(why, "a result a run picked")
    lines.append(f"Audited on {model} at {revision[:12]}, as {reason}. Where an audit and a decision disagree, the "
                 "audit counts.")  # fmt: skip
    return "\n\n".join(lines)


class Audits:
    """The audits of every subforum, which the daemon of `swarm` runs when a master starts a run: each as a subagent of
    its first master.
    """

    def __init__(self, swarm: "Swarm") -> None:
        self.swarm = swarm
        self.board = swarm.board
        self._lock = threading.Lock()
        requeued = self.board.requeue_audits()  # their agents went with the daemon that ran them
        if requeued:
            logger.info(f"{requeued} audits under way at the last stop are queued again.")
        cancelled = self.board.cancel_audits(None)  # queued before runs: none starts without a master's word
        if cancelled:
            logger.info(f"{cancelled} audits queued before runs were cancelled: a master starts a run of them.")

    def settings(self) -> AuditSettings:
        """Return the audits' settings now."""
        return audit_settings(self.board, self.swarm.config)

    def master(self) -> str:
        """Return the master whose subagents audit: the first of the config, else the user the daemon runs as."""
        masters = self.swarm.settings.masters
        return masters[0] if masters else pwd.getpwuid(os.getuid()).pw_name

    def run(self) -> dict[str, Any]:
        """Return the run under way: its number, when it started, its dollars at most; {} when none runs."""
        try:
            found = json.loads(self.board.swarm_setting(RUN) or "{}")
        except json.JSONDecodeError:
            return {}
        return found if isinstance(found, dict) else {}

    def step(self) -> None:
        """Finish the audits whose agents ended, and start the queued ones of the run under way, at most as many at
        once as it says, while it has dollars; end the run once its audits are over.
        """
        for audit in self.board.audits("running"):
            agent = self.swarm.subagents.agents.get(audit["agent"])
            if agent is None:
                self.board.update_audit(audit["id"], status="failed", ended=time.time(),
                                        found={"error": "Its agent was lost."})  # fmt: skip
            elif agent.status not in ("waiting", "running"):
                self.finish(audit, agent.status, agent.result, agent.used[3])
        run = self.run()
        if not run:
            return
        audits = self.board.batch_audits(int(run["id"]))
        if not any(audit["status"] in OPEN_AUDITS for audit in audits):
            self.end(run, "its audits are over")
            return
        settings = AuditSettings(**run["settings"])
        busy = sum(1 for audit in audits if audit["status"] in ("preparing", "running"))
        if self.board.spent_on(CLIENT, float(run["started"])) >= settings.usd:
            if busy == 0:
                self.board.cancel_audits(int(run["id"]))
                self.end(run, f"it spent its ${settings.usd:g}")
            return
        for audit in [audit for audit in audits if audit["status"] == "queued"][: max(0, settings.at_once - busy)]:
            self.board.update_audit(audit["id"], status="preparing", started=time.time())
            threading.Thread(
                target=self.start, args=(audit, settings), daemon=True, name=f"audit-{audit['id']}"
            ).start()

    def end(self, run: dict[str, Any], why: str) -> None:
        """End run `run`, for reason `why`, and say how it went in the masters' log."""
        audits = self.board.batch_audits(int(run["id"]))
        done = sum(1 for audit in audits if audit["status"] == "done")
        spent = self.board.spent_on(CLIENT, float(run["started"]))
        self.board.set_swarm_setting(RUN, "")
        self.swarm.master.record(run["by"], f"ended the run {run['id']} of audits", f"{why}: {done} of "
                                 f"{len(audits)} audited, ${spent:.2f} spent")  # fmt: skip

    def start(self, audit: dict[str, Any], settings: AuditSettings) -> None:
        """Start the agent of `audit` on a copy of its subforum's repository at the commit that accepted it."""
        board = self.board.scope(audit["forum"])
        try:
            post = board.get_post(audit["post"])
            task = board.get_task(audit["task"]) if audit["task"] is not None else None
            if post is None or post["verdict"] != "accepted":
                raise BoardError(f"#{audit['post']} of {audit['forum']} is no accepted result any more.")
            workdir = Path(board.get("workdir"))
            if not board.get("workdir") or not workdir.is_dir():
                raise BoardError(f"{audit['forum']} has no repository any more.")
            directory = self.swarm.forums / audit["forum"]
            branch = branch_of(workdir, directory, task) if task is not None else None
            found = revision_of(workdir, board.get("integration"), post["id"], branch)
            if found is None:
                raise BoardError("No commit holds its work any more.")
            revision, before = found
            shared = Path(self.swarm.config.daemon.subagents) if self.swarm.config.daemon.subagents else None
            if shared is None:
                raise BoardError("The swarm has no shared folder of copies (daemon.subagents) for its auditors.")
            copy = make_audit_copy(shared, self.master(), workdir, revision)
            challenged = audit["why"] == "challenged"
            model = settings.challenged_model if challenged else settings.model
            effort = settings.challenged_effort if challenged else settings.effort
            worker = task["model"] if task is not None else ""
            spot = isinstance(self.swarm.config.models.get(worker), ClaudeModel)
            text = audit_task(post["id"], revision, before, materials(board, post, task, revision, before))
            started = self.swarm.subagents.start(
                self.master(), {"task": text, "model": model, "mode": "full", "copy": str(copy), "effort": effort,
                                "client": CLIENT},
            )  # fmt: skip
        except Exception as e:  # noqa: BLE001  whatever failed, the audit fails with it, and waits for no one
            logger.warning(f"The audit of #{audit['post']} of {audit['forum']} did not start: {e}")
            self.board.update_audit(audit["id"], status="failed", ended=time.time(), found={"error": str(e)[:500]})
            return
        if (self.board.get_audit(audit["id"]) or {}).get("status") == "cancelled":  # stopped while it began
            with contextlib.suppress(Exception):
                self.swarm.subagents.stop(self.master(), started["id"])
            return
        self.board.update_audit(
            audit["id"], status="running", agent=started["id"], model=model, revision=revision, spot=int(spot)
        )

    def finish(self, audit: dict[str, Any], status: str, result: dict[str, Any], usd: float) -> None:
        """Post the verdict of `audit`, whose agent ended with `status` and `result`, having spent `usd`."""
        final = str(result.get("final") or "")
        found = parse_verdict(final) if status == "done" else None
        now = time.time()
        if found is None:
            error = "It gave no verdict." if status == "done" else f"Its agent ended: {status}."
            self.board.update_audit(audit["id"], status="failed", ended=now, usd=usd,
                                    found={"error": error, "final": final[-2000:]})  # fmt: skip
            return
        found["patch"] = str(result.get("patch") or "")
        board = self.board.scope(audit["forum"])
        post = board.get_post(audit["post"])
        if post is None:  # its subforum was deleted meanwhile
            self.board.update_audit(audit["id"], status="failed", ended=now, usd=usd, found=found)
            return
        title = f"Audit: {found['verdict'].replace('_', ' ')}: {post['title']}"[:100]
        text = audit_text(found, audit["model"], audit["revision"], audit["why"])
        posted = board.post(AUTHOR, "audit", title, body=text, reply_to=post["id"], long=True)
        self.board.update_audit(
            audit["id"], status="done", verdict=found["verdict"], found=found, audit_post=posted, ended=now, usd=usd
        )
        board.log("audit", AUTHOR, post["author"], f"#{post['id']} audited {found['verdict']}: #{posted}.", post=posted)
        if found["verdict"] in ("wrong", "partly") and board.get("status") in ("running", "paused"):
            subject = f"An audit found accepted #{post['id']} {found['verdict']}: {found['defect'] or post['title']}"
            board.raise_item("admin", "audit", subject[:300], stakes=3, post=posted)

    # What the masters do on the page.

    def candidates(self) -> list[tuple[str, dict[str, Any], bool]]:
        """Return the accepted results of work that a run may audit, as (subforum, task, whether it was challenged on
        its way): every subforum's but the benchmark's (bench-*) and those without a repository; not those audited,
        nor those of a run under way.
        """
        found = []
        for forum in self.board.forums():
            board = self.board.scope(forum)
            if forum.startswith("bench-") or not board.get("workdir") or not Path(board.get("workdir")).is_dir():
                continue
            for task in board.accepted_work():
                audit = board.audit_of(task["accepted_post"])
                if audit is not None and audit["status"] in (*OPEN_AUDITS, "done"):
                    continue
                post = board.get_post(task["accepted_post"])
                if post is not None:
                    found.append((forum, {**task, "accepted_at": post["created"]}, was_challenged(board, post, task)))
        return found

    def start_run(self, master: str, data: dict[str, Any]) -> dict[str, Any]:
        """Start a run of audits for master `master`: of `data`'s count of accepted results not audited yet, in its
        order, with its models and efforts, how many at once, and its dollars at most. Return the run.
        """
        if self.run():
            raise BoardError("A run of audits is under way: stop it first, or let it end.")
        settings = checked_settings(data, self.swarm.config, self.settings())
        if settings.model not in self.swarm.config.models or settings.challenged_model not in self.swarm.config.models:
            raise BoardError("Pick the model of each kind of result: the config's optimize section names none.")
        for name in dict.fromkeys((settings.model, settings.challenged_model)):
            why = self.swarm.subagents.unusable(name)
            if why in LASTING:  # its auditors would wait for good, the run with them
                raise BoardError(f"No auditor can run on {name}: {why}. Pledge it on the Pledges page, or pick a "
                                 f"model the pool gives now: {', '.join(self.usable()) or 'none'}.")  # fmt: skip
        try:
            count = int(data.get("count") or 0)
        except (TypeError, ValueError):
            raise BoardError(f"Say how many results to audit, not {data.get('count')!r}.") from None
        if not 0 < count <= MAX_RUN:
            raise BoardError(f"A run audits from 1 to {MAX_RUN} results, not {count}.")
        order = str(data.get("order") or "challenged")
        if order not in ORDERS:
            raise BoardError(f"A run takes the results {' or '.join(ORDERS)} first, not {order}.")
        found = self.candidates()
        RANDOM.shuffle(found)
        if order == "challenged":
            found.sort(key=lambda item: not item[2])  # stable: the challenged first, at random among themselves
        elif order == "latest":
            found.sort(key=lambda item: -float(item[1]["accepted_at"]))
        picked = found[:count]
        if not picked:
            raise BoardError("No accepted result is left to audit.")
        self.board.set_swarm_setting(SETTINGS, json.dumps(asdict(settings)))
        number = int(time.time() * 1000)
        for forum, task, challenged in picked:
            board = self.board.scope(forum)
            why = "challenged" if challenged else "picked"
            known = board.audit_of(task["accepted_post"])
            if known is None:
                board.add_audit(task["accepted_post"], task["id"], why, number)
            else:  # failed, or cancelled: again
                board.queue_audit(known["id"], why, number)
        run = {"id": number, "started": time.time(), "by": master, "count": len(picked), "order": order,
               "settings": asdict(settings)}  # fmt: skip
        self.board.set_swarm_setting(RUN, json.dumps(run))
        hard = sum(1 for _, _, was in picked if was)
        self.swarm.master.record(master, f"started the run {number} of audits",
                                 f"{len(picked)} results ({hard} challenged on their way), at most "
                                 f"${settings.usd:g}, {settings.at_once} at once")  # fmt: skip
        return run

    def usable(self) -> list[str]:
        """Return the chat models an auditor can run on now, as the pool gives them."""
        return [name for name in self.swarm.pool.supply() if self.swarm.subagents.unusable(name) is None]

    def stop(self, master: str) -> dict[str, Any]:
        """Stop the run under way for master `master`: its queued audits are cancelled, and those that run end."""
        run = self.run()
        if not run:
            raise BoardError("No run of audits is under way.")
        self.board.cancel_audits(int(run["id"]))
        for audit in self.board.batch_audits(int(run["id"])):
            if audit["status"] in ("preparing", "running"):
                if audit["agent"]:
                    with contextlib.suppress(Exception):
                        self.swarm.subagents.stop(self.master(), audit["agent"])
                self.board.update_audit(audit["id"], status="cancelled", ended=time.time())
        self.end(run, f"{master} stopped it")
        return {"stopped": run["id"]}

    def judge(self, master: str, audit_id: int, verdict: str) -> dict[str, Any]:
        """Keep a person's word on audit `audit_id`, the master `master`'s: its verdict, or another; return it."""
        audit = self.board.get_audit(audit_id)
        if audit is None or audit["status"] != "done":
            raise BoardError(f"Audit {audit_id} has no verdict to judge.")
        if verdict not in VERDICTS:
            raise BoardError(f"A verdict is one of {', '.join(VERDICTS)}, not {verdict}.")
        self.board.update_audit(audit_id, person=verdict, person_by=master)
        agreed = "agreed with" if verdict == audit["verdict"] else f"overruled, as {verdict},"
        self.swarm.master.record(master, f"{agreed} audit {audit_id} of #{audit['post']}", audit["verdict"],
                                 audit["forum"])  # fmt: skip
        return dict(self.board.get_audit(audit_id) or {})

    def overview(self) -> dict[str, Any]:
        """Return the audits as the page shows them: the settings, the run under way with its audits by state and
        what it spent, the results left to audit, the counts, the latest, and those that wait for a person's word.
        """
        latest = self.board.latest_audits(LATEST)
        run = self.run()
        if run:
            audits = self.board.batch_audits(int(run["id"]))
            agents = self.swarm.subagents.agents
            held = sum(1 for audit in audits if audit["status"] == "running" and audit["agent"] in agents
                       and agents[audit["agent"]].status == "waiting")  # fmt: skip
            models = dict.fromkeys((run["settings"]["model"], run["settings"]["challenged_model"]))
            blocked = {name: why for name in models if (why := self.swarm.subagents.unusable(name)) is not None}
            run = {**run, "states": {state: sum(1 for audit in audits if audit["status"] == state)
                                     for state in ("queued", "preparing", "running", "done", "failed", "cancelled")},
                   "spent": self.board.spent_on(CLIENT, float(run["started"])), "held": held,
                   "blocked": blocked}  # fmt: skip
        left = self.candidates()
        return {
            "settings": asdict(self.settings()), "run": run, "counts": self.board.audit_counts(),
            "left": len(left), "left_challenged": sum(1 for _, _, was in left if was), "orders": list(ORDERS),
            "latest": latest, "spot": [audit for audit in self.board.audits("done") if audit["spot"]
                                        and not audit["person"]],
            "merges": self.board.merge_counts(), "outcomes": list(MERGE_OUTCOMES), "verdicts": list(VERDICTS),
        }  # fmt: skip
