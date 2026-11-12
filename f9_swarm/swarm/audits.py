"""Audits of the results the swarm accepted: an agent of a master's re-checks one, independently of everyone who
handled it, on a copy of its subforum's repository at the commit that accepted it, and says whether it is correct,
wrong, partly correct, or that it cannot tell. Its verdict is the strongest label the prompt optimization learns
from: where an audit and a decision disagree, the audit wins.

The masters turn the audits on and set them on the Prompt optimization page: the share of accepted results audited
at random, beside every one challenged on its way; the models of each; the dollars a day; how many at once. The hub
queues an audit as it accepts a result, and a master queues past ones; the daemon starts each as a subagent of the
first master, when the pool admits it, and posts its verdict in the result's thread. One that finds a result wrong,
or partly correct, goes to the inbox of the subforum's Admin while it runs. The audit of a result whose worker ran on
Claude, as the auditor does, waits for a person's word on the page.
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

from f9_swarm.agents.claude import EFFORTS, ClaudeModel
from f9_swarm.compute.hosts import LocalModel
from f9_swarm.config import Config
from f9_swarm.log import logger
from f9_swarm.swarm.board import MERGE_OUTCOMES, Board, BoardError, task_ref
from f9_swarm.swarm.branches import branch_of
from f9_swarm.swarm.copies import BASE, IDENTITY, REPO, copies_of, share_mine
from f9_swarm.swarm.forums import SHARED_DIR

if TYPE_CHECKING:
    from f9_swarm.swarm.daemon import Swarm

VERDICTS = ("correct", "wrong", "partly", "cannot_tell")
MISSED = ("worker", "inspector", "decider", "check")  # who let a wrong result through
WHY = ("sampled", "challenged", "backfill")  # why a result is audited
AUDITED = ("work", "revise")  # the tasks whose accepted results are audited: work, and the fixes of work
SETTINGS = "audits"  # the masters' settings of the audits, in the settings of the whole board
CLIENT = "audit"  # what starts the subagent of an audit, as its books and the front page name it
AUTHOR = "auditor"  # who posts an audit's verdict in the thread of the result
DAY = 24 * 3600.0
TEXT_CHARS = 6000  # of each piece of what an auditor reads: the task, the result, a review, the decision
DIFF_CHARS = 40_000  # of the diff it reads in its task; it runs git in its copy for the rest
EVIDENCE_CHARS = 2000  # of an auditor's evidence on the board
MAX_RATE = 1.0
MAX_AT_ONCE = 10
MAX_BACKFILL = 1000
RANDOM = secrets.SystemRandom()  # which results are audited, and which past ones


@dataclass
class AuditSettings:
    """How the swarm audits accepted results: whether at all, the share of them at random, the models and effort, the
    dollars a day, and how many at once.
    """

    on: bool = False
    rate: float = 0.1  # the share of results accepted as they came that are audited, at random
    model: str = ""  # audits a result accepted as it came
    challenged_model: str = ""  # audits a result challenged on its way
    effort: str = "high"
    daily_usd: float = 20.0  # the audits stop starting once they spent this in the last day
    at_once: int = 2


def audit_settings(board: Board, config: Config) -> AuditSettings:
    """Return the audits' settings: the masters', over the defaults of the config's `optimize` section."""
    defaults = AuditSettings(
        model=config.optimize.audit_model,
        challenged_model=config.optimize.challenged_model or config.optimize.audit_model,
        effort=config.optimize.audit_effort,
    )
    try:
        saved = json.loads(board.swarm_setting(SETTINGS) or "{}")
    except json.JSONDecodeError:
        saved = {}
    known = {key: value for key, value in saved.items() if key in asdict(defaults)} if isinstance(saved, dict) else {}
    return AuditSettings(**{**asdict(defaults), **known})


def checked_settings(data: dict[str, Any], config: Config, current: AuditSettings) -> AuditSettings:
    """Return `current` changed by what `data` gives, checked: the models are chat models of `config`."""
    found = asdict(current)
    for key in ("on",):
        if key in data:
            if not isinstance(data[key], bool):
                raise BoardError("Say on as true or false: whether the swarm audits accepted results.")
            found[key] = data[key]
    for key, top in (("rate", MAX_RATE), ("daily_usd", 10_000.0), ("at_once", MAX_AT_ONCE)):
        if key in data:
            try:
                value = float(data[key])
            except (TypeError, ValueError):
                raise BoardError(f"{key} must be a number, not {data[key]!r}.") from None
            if not 0 <= value <= top:
                raise BoardError(f"{key} is from 0 to {top:g}, not {value:g}.")
            found[key] = int(value) if key == "at_once" else value
    for key in ("model", "challenged_model"):
        if key in data:
            name = str(data[key] or "")
            model = config.models.get(name)
            if model is None or (isinstance(model, LocalModel) and model.kind != "chat"):
                raise BoardError(f"{name or 'No model'} is not a chat model of the swarm.")
            found[key] = name
    if "effort" in data:
        if data["effort"] not in EFFORTS:
            raise BoardError(f"The effort is one of {', '.join(EFFORTS)}, not {data['effort']}.")
        found["effort"] = data["effort"]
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
    reason = {"sampled": "a sample of the accepted results", "challenged": "a result challenged on its way",
              "backfill": "a past result"}[why]  # fmt: skip
    lines.append(f"Audited on {model} at {revision[:12]}, as {reason}. Where an audit and a decision disagree, the "
                 "audit counts.")  # fmt: skip
    return "\n\n".join(lines)


class Audits:
    """The audits of every subforum, which the daemon of `swarm` runs: each as a subagent of its first master."""

    def __init__(self, swarm: "Swarm") -> None:
        self.swarm = swarm
        self.board = swarm.board
        self._lock = threading.Lock()
        requeued = self.board.requeue_audits()  # their agents went with the daemon that ran them
        if requeued:
            logger.info(f"{requeued} audits under way at the last stop are queued again.")

    def settings(self) -> AuditSettings:
        """Return the audits' settings now."""
        return audit_settings(self.board, self.swarm.config)

    def master(self) -> str:
        """Return the master whose subagents audit: the first of the config, else the user the daemon runs as."""
        masters = self.swarm.settings.masters
        return masters[0] if masters else pwd.getpwuid(os.getuid()).pw_name

    def spent(self) -> float:
        """Return the dollars the audits spent in the last day, those under way too."""
        return self.board.spent_on(CLIENT, time.time() - DAY)

    def step(self) -> None:
        """Finish the audits whose agents ended, and start queued ones while the settings let them."""
        for audit in self.board.audits("running"):
            agent = self.swarm.subagents.agents.get(audit["agent"])
            if agent is None:
                self.board.update_audit(audit["id"], status="failed", ended=time.time(),
                                        found={"error": "Its agent was lost."})  # fmt: skip
            elif agent.status not in ("waiting", "running"):
                self.finish(audit, agent.status, agent.result, agent.used[3])
        settings = self.settings()
        if not settings.on:
            return
        busy = len(self.board.audits("running")) + len(self.board.audits("preparing"))
        if busy >= settings.at_once or self.spent() >= settings.daily_usd:
            return
        for audit in self.board.audits("queued", limit=settings.at_once - busy):
            self.board.update_audit(audit["id"], status="preparing", started=time.time())
            threading.Thread(
                target=self.start, args=(audit, settings), daemon=True, name=f"audit-{audit['id']}"
            ).start()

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
            model = settings.challenged_model if audit["why"] == "challenged" else settings.model
            worker = task["model"] if task is not None else ""
            spot = isinstance(self.swarm.config.models.get(worker), ClaudeModel)
            text = audit_task(post["id"], revision, before, materials(board, post, task, revision, before))
            started = self.swarm.subagents.start(
                self.master(), {"task": text, "model": model, "mode": "full", "copy": str(copy),
                                "effort": settings.effort, "client": CLIENT},
            )  # fmt: skip
        except Exception as e:  # noqa: BLE001  whatever failed, the audit fails with it, and waits for no one
            logger.warning(f"The audit of #{audit['post']} of {audit['forum']} did not start: {e}")
            self.board.update_audit(audit["id"], status="failed", ended=time.time(), found={"error": str(e)[:500]})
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

    def save_settings(self, master: str, data: dict[str, Any]) -> AuditSettings:
        """Change the audits' settings as master `master` says in `data`; return them."""
        found = checked_settings(data, self.swarm.config, self.settings())
        self.board.set_swarm_setting(SETTINGS, json.dumps(asdict(found)))
        self.swarm.master.record(master, "changed the audits' settings", json.dumps(asdict(found)))
        return found

    def backfill(self, master: str, count: int) -> int:
        """Queue audits of up to `count` past results, picked at random from those accepted and not audited yet, of
        every subforum but the benchmark's (bench-*) and those without a repository; return how many.
        """
        if not 0 < count <= MAX_BACKFILL:
            raise BoardError(f"Audit from 1 to {MAX_BACKFILL} past results at once, not {count}.")
        found = []
        for forum in self.board.forums():
            board = self.board.scope(forum)
            if forum.startswith("bench-") or not board.get("workdir") or not Path(board.get("workdir")).is_dir():
                continue
            for task in board.accepted_work():
                if board.audit_of(task["accepted_post"]) is None:
                    found.append((forum, task))
        picked = RANDOM.sample(found, min(count, len(found)))
        for forum, task in picked:
            board = self.board.scope(forum)
            post = board.get_post(task["accepted_post"])
            if post is not None:
                why = "challenged" if was_challenged(board, post, task) else "backfill"
                board.add_audit(post["id"], task["id"], why)
        self.swarm.master.record(master, f"queued audits of {len(picked)} past results", f"{count} asked")
        return len(picked)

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

    def retry(self, master: str, audit_id: int) -> dict[str, Any]:
        """Queue failed audit `audit_id` again."""
        audit = self.board.get_audit(audit_id)
        if audit is None or audit["status"] != "failed":
            raise BoardError(f"Audit {audit_id} did not fail.")
        self.board.update_audit(audit_id, status="queued", agent="", found={}, started=None, ended=None)
        self.swarm.master.record(master, f"queued audit {audit_id} of #{audit['post']} again", "it failed",
                                 audit["forum"])  # fmt: skip
        return dict(self.board.get_audit(audit_id) or {})

    def overview(self) -> dict[str, Any]:
        """Return the audits as the page shows them: the settings, the counts, the latest, and those that wait for a
        person's word.
        """
        latest = self.board.audits(limit=200)
        return {
            "settings": asdict(self.settings()), "counts": self.board.audit_counts(), "spent": self.spent(),
            "latest": latest, "spot": [audit for audit in latest if audit["spot"] and not audit["person"]
                                        and audit["status"] == "done"],
            "merges": self.board.merge_counts(), "outcomes": list(MERGE_OUTCOMES), "verdicts": list(VERDICTS),
        }  # fmt: skip


def queue_audit(board: Board, config: Config, post: dict[str, Any], task: dict[str, Any] | None) -> int | None:
    """Queue an audit of conclusion `post` of `task`, just accepted, when the masters audit results: every one
    challenged on its way, and a share of the others at random. Return it, or None.
    """
    if task is None or task["kind"] not in AUDITED:
        return None
    settings = audit_settings(board, config)
    if not settings.on:
        return None
    challenged = was_challenged(board, post, task)
    if not challenged and RANDOM.random() >= settings.rate:
        return None
    return board.add_audit(post["id"], task["id"], "challenged" if challenged else "sampled")
