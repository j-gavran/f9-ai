"""The distillation of the board into better prompts, which a master starts on the Prompt optimization page.

The daemon exports the board as a corpus; then one pass, or three that do not see each other, each a subagent of the
master on the model they picked, reads the corpus with code before single episodes and writes better prompts for the
roles, the Admin and the specialists, with the evidence of every change; after three passes, a fourth keeps what at
least two of them found. Each pass stops at the master's dollars. What comes out is a candidate: the master reviews
each prompt against the current one, edits it, accepts or rejects it, and adopts the accepted ones as a new version
of the prompts, which new subforums take when their owner asks. The prompts of the config stay where the
optimization starts from, and any version, the config's too, can be made the active one again.
"""

import contextlib
import json
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from f9_swarm.agents.claude import EFFORTS
from f9_swarm.compute.hosts import LocalModel
from f9_swarm.log import logger
from f9_swarm.swarm import corpus
from f9_swarm.swarm.admin import MANUAL
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.copies import BASE, IDENTITY, REPO, copies_of, share_mine
from f9_swarm.swarm.forums import SHARED_DIR
from f9_swarm.swarm.library import CONFIG
from f9_swarm.swarm.subagents import LASTING

if TYPE_CHECKING:
    from f9_swarm.config import Config
    from f9_swarm.swarm.daemon import Swarm
    from f9_swarm.swarm.library import Library

CLIENT = "distill"  # what starts the subagents of a distillation, as its books and the front page name it
UNDER_WAY = ("exporting", "distilling", "reconciling")
PASSES = (1, 3)
KEEP_CORPORA = 2  # the corpora of the latest distillations kept on disk; older ones go
FILE_CHARS = 200_000  # of a file a pass writes, at most
SPECIALIST = re.compile(r"specialists/([A-Za-z][A-Za-z0-9_-]{0,63})\.md")
SKILL = re.compile(r"skills/([A-Za-z][A-Za-z0-9_-]{0,63})\.md")
SKILL_WORDS = 5000  # the words of a skill, at most, for a distillation that set none
SKILLS_WRITE = """- out/skills/<name>.md: the whole new know-how of each skill the evidence says to change, as steps an agent
  follows, such as swarm-architect, which the Admin follows to design the crew at its first wake. A skill's file holds
  its know-how alone."""
SKILLS_KEPT = "- Write no skills/: this distillation leaves the skills as they are."
LIKE = re.compile(r"\A\s*Like:\s*([A-Za-z][A-Za-z0-9_-]*)\s*\n")  # the first line of a new specialist's prompt

DISTILL = """You are improving F9 Swarm, a multi-agent system of the F9 group at the Jožef Stefan Institute that works on
research-code goals. You change no model and no code: you rewrite the instructions its agents follow, from what its
board shows they did. Success: revised prompts under which more work passes its check and holds up the first time,
every change backed by evidence from the corpus, and every prompt judged. Keeping a prompt is a verdict that needs its
evidence, as a change does: where the evidence meets its bar, change the prompt.

HOW THE SWARM WORKS
- A goal opens a subforum with an Admin (a fresh session at every wake, with a briefing), a crew, a budget and a check
  command such as `pytest -q`.
- Roles: Admin (designs and hires the crew, accepts or rejects results, writes the final report); planner (cuts the
  goal into small tasks, leads an area); worker (does one task on its own git worktree and branch); inspector
  (reviews a result against the files, never its own, preferably on another model family); deputy (accepts routine
  results, passes the rest to the Admin); scribe (summarises threads for the Admin). Specialists are workers with
  field or code-base knowledge, e.g. athena-expert, trexfitter-expert; an Admin makes up others, which the role
  library keeps.
- Life of a task: a planner writes it; a worker does it; the swarm merges it with the accepted work and runs the check
  (fail: back to the worker); an inspector endorses, challenges or flags it (challenge: a fix or a second opinion);
  the deputy or the Admin accepts or rejects it; accepted work joins swarm/<name>/integration.
- Agents run on local models, CERN models and Claude; each task and post records the role and model of its agent.
  The smallest local model has 44k of context: every word of a prompt is paid on every turn.

THE CORPUS
corpus/ holds the exported board. Read corpus/README.md first: it defines every file and field; do not guess what a
field means. The prompts the agents run with now, version {version}, are in corpus/prompts/: admin.md, the Admin's
manual; roles/<role>.md, the prompt of each role ({roles}); specialists/<name>.md, the prompt of each specialist and of
each role a user added to the role library; skills/<name>.md, the know-how of each skill (skills/INDEX.md says what
each is for and who has it).

The board is the source of truth: the hub's check of the work, the inspectors' reviews, the decision, and what came
after it. A result is clean when the corpus shows all four: its check passed at the first attempt (in a subforum
without a check command, its work merged cleanly; say so); it was accepted at its first decision; it was never
challenged; it was never fixed, reopened or contested later. Missing data means unknown, not clean. Optimise for clean
work, not for activity, confident reports, or work that merely gets accepted.

HOW TO WORK
1. Survey with code, before you read single episodes. First the coverage: how many subforums, tasks, results,
   reviews, decisions, wakes and transcripts there are, and what is missing or incomplete. Then: clean and first-pass
   rates; challenge rates and how challenges ended; results accepted and later challenged or fixed, by worker model,
   inspector model and decider; failures and cancellations and what they cost; duplicate and near-duplicate tasks;
   tasks too big or too vague (many retries, cancelled, split later); time from result to decision; and absences: a
   role never hired, a skill never given, a kind of evidence missing from accepted results, a test never written.
   Count in the right unit (task, result, review, wake or subforum), and give every rate its count and denominator;
   never add counts of different units, or count the posts of one incident as several cases. Compare like with like:
   a model given the hard tasks is not worse for failing more of them. Say where the numbers are too few.
2. Judge every prompt by its own evidence:
   - each role, by the tasks, reviews and decisions of its agents;
   - each specialist with at least 20 tasks, by its tasks;
   - the Admin's manual, by the Admins' wakes (wakes.jsonl): what each briefing showed, the tools it called and what
     it said, and what followed: the crew it hired, decisions and how long they took, idle agents and waiting tasks,
     contested decisions, the final report. Judge what the Admin knew at the time, from its briefing;
   - each skill, when this distillation writes skills, by the work of the agents who had it, compared with like work
     without it where you can; swarm-architect by the crews it designed at the first wakes and how their subforums
     went. A skill given to work that went well did not make it go well by being given, and a skill used seldom has
     not failed: it is too little evidence.
3. Read the episodes your numbers point to, failures and clean successes alike, in the transcripts, until you
   understand the mechanism behind each pattern. Look for counterexamples, and check a pattern on episodes you did
   not use to find it before you write a rule. Cite only episodes you read, by their exact ids.
4. Separate the model and the system from the instructions. A failure of one model in one role may be a routing
   problem: put it in routing.md, not in a rule for everyone. A failure that comes from a task's definition, its
   tools, its check, its budget or missing context is no prompt's fault: put it in report.md as a proposal.
5. Mind your context; your budget is ample, up to ${pass_usd:g} for this pass, so use it. Let your code print counts
   and a few short samples, never whole files or long listings; write longer results to files under /tmp and read
   them in parts. Finish only when every prompt has its verdict in report.md.

WHAT TO WRITE, in out/, with the layout of corpus/prompts/
- out/admin.md and out/roles/<role>.md: the whole new prompt of each one the evidence says to change: its current
  prompt, revised. Keep what works, change or drop what the evidence shows fails, add the rules it supports.
- out/specialists/<name>.md: the whole new prompt of a specialist or code base with at least 20 tasks: what workers
  there keep getting wrong, and the facts they keep needing (build and test commands, entry points, conventions),
  only as the corpus shows them: never invent a command, a path or an API, and say what the agent must find out for
  itself. A new specialist's file starts with the line "Like: worker", or the role it is like.
{skills_write}
- Write only the files you change; a file you write replaces the prompt whole.
- out/routing.md: which model should take which role, with counts and denominators on comparable tasks, and where the
  evidence is too thin to say.
- out/report.md:
  1. A verdict for every prompt of corpus/prompts/, as a table: the prompt, its verdict and why, with the numbers you
     looked at. A verdict is one of: changed; kept, supported by the evidence; kept, too little evidence; kept, mixed
     evidence.
  2. A ledger of the changes: every rule added, removed or rewritten, with its evidence: count/denominator, the bar it
     meets, and two episode ids, e.g. [41/180 rejected results changed files outside the task; f/seesaw-bug-hunt t33,
     t41]; and the counterexamples, where they matter.
  3. Every pattern you found, with counts and denominators, those that changed no prompt too; the episodes you read.
  4. The limits of your study: missing data, small samples, confounding.
  5. Changes outside the prompts (tools, check, scheduler, thresholds), as proposals only.

RULES FOR THE RULES
- A rule is one or two imperative sentences an agent can act on mid-task, with its trigger: "When X, do Y", "Before X,
  check Y". Never vague advice such as "be careful" or "ensure quality". Its evidence goes in report.md, not in the
  prompt.
- Write a rule only with at least 10 supporting cases, or 3 when each was costly (a false accept, an hour lost). The
  Admin's manual needs 3 distinct wakes that show it, a skill 2 distinct subforums. Count distinct tasks, wakes or
  subforums, and say which bar each rule meets in report.md.
- Before you write a rule, ask: would it have prevented the failures without hindering the clean work, and does a
  current instruction already cover it? With mixed evidence, write no rule; say so in the verdict.
- No facts from a single goal (file names, bug details) outside the specialist files.
- Mark a rule for one model family, e.g. "(qwen only)".
- Keep each role's or specialist's prompt under {role_words} words, each skill under {skill_words}, and the Admin's
  manual under {admin_words}. Fewer, sharper rules win: drop or merge a rule the evidence shows does not help, and cut
  duplicates and contradictions.
- Rules about reporting must make reports more exact, never more confident: what the agent observed, what it inferred,
  and what it could not verify.
- Do not change the architecture, the tools or their names, the check or the reward; put such ideas in report.md.
  Keep every tool name, and every instruction of a current prompt that the swarm's code relies on, as it is.

BEFORE YOU FINISH, check: every prompt of corpus/prompts/ has its verdict; every file in out/ is a whole prompt that
differs from its current one, at its path and under its word limit; every rule meets its bar; every fact about a code
base comes from the corpus; and the report claims no more than the corpus shows. Reread each new prompt as the agent
that will receive it, on the smallest model, and cut anything it could not act on. End with a short summary of what
you changed, what you kept, and the main limits of the evidence."""

RECONCILE = """Three independent passes over the same corpus wrote out-1/, out-2/ and out-3/ (count only those that are
there), each with the layout of corpus/prompts/ (admin.md, roles/<role>.md, specialists/<name>.md, skills/<name>.md),
and routing.md and report.md. corpus/ is the corpus they read, and corpus/prompts/ holds the current prompts. Write
out/ with the same layout. You reconcile their changes: do not analyse the corpus again, or add rules of your own.

- For each prompt, start from the current one in corpus/prompts/, and make a change only if at least two passes made
  it: the same action in the same situation, even in other words. Similar words for a different action, trigger or
  scope are no agreement, and a prompt a pass did not write is no vote either way.
- Where passes agree on part of a prompt and contradict each other on another, keep the agreed part; for the
  contradiction, keep the current wording and list it in out/report.md with both sides' evidence.
- A change made by one pass only goes to out/report.md under "Single-pass rules", unless its pass's report shows a
  false accept or at least 30 cases behind it; then keep it, and mark it "(one pass)" in out/report.md.
- All passes read the same corpus: never add their counts. Keep the larger count with its denominator, and the exact
  episode ids the passes cite.
- A new specialist or a skill needs the same agreement; a new specialist's file keeps its first line, "Like: worker"
  or the role it is like. Add no fact that neither the current prompt nor the agreeing passes give.
- Keep each role's or specialist's prompt under {role_words} words, each skill under {skill_words}, and the Admin's
  manual under {admin_words}.
- out/routing.md: what at least two passes agree on, with counts and denominators.
- out/report.md starts with a verdict for every prompt of corpus/prompts/, as a table: changed or kept, how many
  passes agree, and why; then the changes kept, the single-pass rules, the conflicts, and how many passes there were.
  Never claim that three passes agreed when fewer were there.
- Write a prompt only when it changes. Mind your context: read the passes' files in parts.

Reread every changed prompt as the agent that will receive it, on the smallest model, and cut anything ambiguous or
unsupported. End with a short summary of what you kept."""


def prompts_of(config: "Config", library: "Library", files: dict[str, str]) -> dict[str, str]:
    """Return the prompts the swarm runs with in a version of `files`, by the path of their file: the Admin's manual,
    each role's prompt, and each specialist's and each role a user added; those of the config where the version
    has none.
    """
    found = {"admin.md": files.get("admin.md") or MANUAL}
    for name, role in config.roles.items():
        found[f"roles/{name}.md"] = files.get(f"roles/{name}.md") or role.prompt
    for kept in library.roles():
        found[f"specialists/{kept['name']}.md"] = kept["prompt"]
    for name, specialist in config.specialists.items():
        found[f"specialists/{name}.md"] = specialist.prompt or specialist.description
    for kept in library.skills():
        found[f"skills/{kept['name']}.md"] = kept["instructions"]
    for name, skill in config.skills.items():
        found[f"skills/{name}.md"] = skill.instructions
    for path, text in files.items():
        if SPECIALIST.fullmatch(path) or SKILL.fullmatch(path):
            found[path] = text
    return found


def skill_names(config: "Config", library: "Library") -> set[str]:
    """Return the names of the skills a distillation may change: those of the config and of the skill library."""
    return {*config.skills, *(kept["name"] for kept in library.skills())}


def skills_index(config: "Config", library: "Library") -> str:
    """Return the index of the skills in the corpus: what each is for, and who has it."""
    lines = ["# The skills", ""]
    for kept in sorted(library.skills(), key=lambda kept: str(kept["name"])):
        skill = config.skills.get(kept["name"])
        agents = skill.agents if skill is not None else kept["agents"]
        has = f"the agents of {', '.join(agents)}" if agents else "those the Admin gives it"
        lines.append(f"- {kept['name']}: {kept['description']} For {has}; given {kept['uses']} times.")
    for name, skill in sorted(config.skills.items()):
        if library.get_skill(name) is None:
            has = f"the agents of {', '.join(skill.agents)}" if skill.agents else "those the Admin gives it"
            lines.append(f"- {name}: {skill.description} For {has}.")
    return "\n".join(lines) + "\n"


def words(text: str) -> int:
    """Return how many words `text` has."""
    return len(text.split())


def cap_of(path: str, settings: dict[str, Any]) -> int:
    """Return the words the prompt at `path` may have."""
    if path == "admin.md":
        return int(settings["admin_words"])
    if SKILL.fullmatch(path):
        return int(settings.get("skill_words") or SKILL_WORDS)
    return int(settings["role_words"])


def is_prompt(path: str, config: "Config", skills: set[str] | frozenset[str] = frozenset()) -> bool:
    """Return whether `path` names a prompt of a version: the Admin's, a role's of `config`, a specialist's, or the
    know-how of a skill of `skills`.
    """
    if path == "admin.md" or SPECIALIST.fullmatch(path):
        return True
    skill = SKILL.fullmatch(path)
    if skill is not None:
        return skill.group(1) in skills
    found = re.fullmatch(r"roles/([A-Za-z0-9_-]+)\.md", path)
    return found is not None and found.group(1) in config.roles


def make_work_copy(shared: Path, user: str, source: Path, folders: dict[str, Path]) -> Path:
    """Make a copy for a pass of `user` in the shared folder of copies `shared`, as `make_copy` makes one for a
    subagent: a repository with the corpus at `source` as corpus/, linked, not committed, and `folders` by name, and
    an empty out/. Return it.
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
    try:
        repo.mkdir(mode=SHARED_DIR)
        linked = subprocess.run(["cp", "-al", str(source), str(repo / "corpus")], capture_output=True, check=False)
        if linked.returncode != 0:  # another file system: a link to it
            (repo / "corpus").symlink_to(source)
        for name, folder in folders.items():
            shutil.copytree(folder, repo / name)
        (repo / "out").mkdir()
        (repo / "out" / ".keep").write_text("")
        steps = (
            ["init", "--quiet"],
            ["config", "core.sharedRepository", "group"],
            ["add", "-A", "--", ".", ":(exclude)corpus"],
            [*IDENTITY, "commit", "--quiet", "--no-verify", "-m", "Start"],
            ["update-ref", BASE, "HEAD"],
        )
        for step in steps:
            done = subprocess.run(["git", "-C", str(repo), *step], capture_output=True, text=True, check=False)
            if done.returncode != 0:
                raise BoardError(f"The copy of a pass failed: {done.stderr.strip()[:300]}")
        (repo / ".git" / "info" / "exclude").write_text("/corpus\n")  # read, never changed: no patch of it
        share_mine(copy)
    except (OSError, BoardError):
        subprocess.run(["rm", "-rf", str(copy)], check=False)
        raise
    return copy


def read_out(
    folder: Path, config: "Config", skills: set[str] | frozenset[str] = frozenset()
) -> tuple[dict[str, str], str]:
    """Return the prompts a pass wrote in `folder`, by path, and its report with its routing."""
    found: dict[str, str] = {}
    if folder.is_dir():
        for path in sorted(folder.rglob("*.md")):
            name = path.relative_to(folder).as_posix()
            if is_prompt(name, config, skills) and path.is_file() and not path.is_symlink():
                found[name] = path.read_text(errors="replace")[:FILE_CHARS].strip() + "\n"
    report = []
    for name, title in (("report.md", "Report"), ("routing.md", "Routing")):
        path = folder / name
        if path.is_file() and not path.is_symlink():
            report.append(f"# {title}\n\n{path.read_text(errors='replace')[:FILE_CHARS].strip()}")
    return found, "\n\n".join(report)


class Distillations:
    """The distillations of the swarm of `swarm`, which its masters start, and their passes."""

    def __init__(self, swarm: "Swarm") -> None:
        self.swarm = swarm
        self.library = swarm.library
        self._lock = threading.Lock()
        stopped = self.library.stop_unfinished()
        if stopped:
            logger.info(f"{stopped} distillations under way at the last stop failed with it.")

    def defaults(self) -> dict[str, Any]:
        """Return the settings a distillation starts with, from the config's `optimize` section."""
        found = self.swarm.config.optimize
        return {
            "model": found.distill_model, "effort": found.distill_effort, "passes": 1, "pass_usd": found.pass_usd,
            "role_words": found.role_words, "admin_words": found.admin_words, "since": 0.0, "leave_out": [],
            "transcripts": True, "skills": True, "skill_words": found.skill_words,
        }  # fmt: skip

    def checked(self, data: dict[str, Any], distills: bool = True) -> dict[str, Any]:
        """Return the settings of a distillation, or of an export alone unless it `distills`: the defaults, changed
        by `data`, checked.
        """
        found = self.defaults()
        found["model"] = str(data.get("model") or found["model"])
        model = self.swarm.config.models.get(found["model"])
        if distills and (model is None or (isinstance(model, LocalModel) and model.kind != "chat")):
            raise BoardError(f"{found['model'] or 'No model'} is not a chat model of the swarm.")
        if data.get("effort"):
            if data["effort"] not in EFFORTS:
                raise BoardError(f"The effort is one of {', '.join(EFFORTS)}, not {data['effort']}.")
            found["effort"] = data["effort"]
        for key, kind, top in (("passes", int, 3), ("pass_usd", float, 1000.0), ("role_words", int, 20_000),
                               ("admin_words", int, 50_000), ("skill_words", int, 50_000),
                               ("since", float, time.time())):  # fmt: skip
            if data.get(key) not in (None, ""):
                try:
                    value = kind(data[key])
                except (TypeError, ValueError):
                    raise BoardError(f"{key} must be a number, not {data[key]!r}.") from None
                if not 0 <= value <= top or (key != "since" and value == 0):
                    raise BoardError(f"{key} is from {0 if key == 'since' else 1} to {top:g}, not {value:g}.")
                found[key] = value
        if found["passes"] not in PASSES:
            raise BoardError("A distillation makes one pass, or three and a fourth that keeps what two agree on.")
        if data.get("leave_out"):
            names = data["leave_out"]
            found["leave_out"] = [str(name).strip() for name in (names.split(",") if isinstance(names, str) else names)
                                  if str(name).strip()]  # fmt: skip
        for key in ("transcripts", "skills"):
            if key in data:
                found[key] = bool(data[key])
        return found

    def shared(self) -> Path:
        """Return the shared folder of copies, where the corpus and the passes' copies go."""
        if not self.swarm.config.daemon.subagents:
            raise BoardError("The swarm has no shared folder of copies (daemon.subagents) for its distillations.")
        return Path(self.swarm.config.daemon.subagents)

    def master(self) -> str:
        """Return the master whose subagents distill: the first of the config, else the user the daemon runs as."""
        return self.swarm.optimizer.master()

    def export(self, folder: Path, settings: dict[str, Any]) -> dict[str, Any]:
        """Export the corpus into `folder`, as `settings` say, with the prompts of the active version."""
        version = self.library.active()
        prompts = prompts_of(self.swarm.config, self.library, self.library.version_files(version))
        prompts["skills/INDEX.md"] = skills_index(self.swarm.config, self.library)
        found = corpus.export(
            self.swarm.board, self.swarm.forums_of(), self.swarm.forums, folder, prompts, version,
            since=float(settings["since"]), leave_out=settings["leave_out"], transcripts=bool(settings["transcripts"]),
        )  # fmt: skip
        for path in sorted(folder.rglob("*"), reverse=True):  # read, never written: the passes share it
            with contextlib.suppress(OSError):
                path.chmod(0o2750 if path.is_dir() else 0o440)
        return found

    def export_only(self, master: str, data: dict[str, Any]) -> dict[str, Any]:
        """Export the corpus for master `master`, without a distillation; return where, and what it holds."""
        settings = self.checked(data, distills=False)
        folder = (
            copies_of(self.shared(), self.master()) / f"corpus-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
        )
        found = self.export(folder, settings)
        self.swarm.master.record(master, "exported the corpus of the board", f"to {folder}")
        return found

    def start(self, master: str, data: dict[str, Any]) -> dict[str, Any]:
        """Start a distillation for master `master` with the settings of `data`; return it."""
        settings = self.checked(data)
        why = self.swarm.subagents.unusable(settings["model"])
        if why in LASTING:  # its passes would wait for good
            raise BoardError(f"No pass can run on {settings['model']}: {why}. Pledge it on the Pledges page, or pick "
                             "a model the pool gives now.")  # fmt: skip
        self.shared()
        if any(found["status"] in UNDER_WAY for found in self.library.distillations()):
            raise BoardError("A distillation is under way: one at a time.")
        number = self.library.add_distillation(master, settings)
        self.swarm.master.record(master, f"started distillation {number}", json.dumps(settings))
        threading.Thread(target=self.prepare, args=(number, settings), daemon=True, name=f"distill-{number}").start()
        return dict(self.library.distillation(number) or {})

    def prepare(self, number: int, settings: dict[str, Any]) -> None:
        """Export the corpus of distillation `number`, and start its passes."""
        try:
            self.sweep(number)
            folder = copies_of(self.shared(), self.master()) / f"corpus-{number}"
            if folder.exists():
                shutil.rmtree(folder, ignore_errors=True)
            found = self.export(folder, settings)
            self.library.update_distillation(number, corpus=str(folder), counts=found)
            roles = ", ".join(self.swarm.config.roles)
            task = DISTILL.format(
                version=self.library.active(), roles=roles, role_words=settings["role_words"], pass_usd=settings["pass_usd"],
                admin_words=settings["admin_words"], skill_words=settings.get("skill_words") or SKILL_WORDS,
                skills_write=SKILLS_WRITE if settings.get("skills") else SKILLS_KEPT,
            )  # fmt: skip
            agents = []
            for count in range(1, int(settings["passes"]) + 1):
                agents.append(self.run_pass(folder, {}, task, settings, count))
            self.library.update_distillation(number, status="distilling", agents=agents)
        except Exception as e:  # noqa: BLE001  whatever failed, the distillation fails with it
            logger.warning(f"Distillation {number} did not start: {e}")
            self.library.update_distillation(number, status="failed", error=str(e)[:500], ended=time.time())

    def run_pass(
        self, folder: Path, folders: dict[str, Path], task: str, settings: dict[str, Any], count: int
    ) -> dict[str, Any]:
        """Start pass `count`, 0 for the one that reconciles, on a copy with the corpus at `folder` and `folders`;
        return it.
        """
        copy = make_work_copy(self.shared(), self.master(), folder, folders)
        started = self.swarm.subagents.start(self.master(), {
            "task": task, "model": settings["model"], "mode": "full", "copy": str(copy), "effort": settings["effort"],
            "client": CLIENT, "cap_usd": settings["pass_usd"],
        })  # fmt: skip
        return {"pass": count, "agent": started["id"], "copy": str(copy)}

    def sweep(self, number: int) -> None:
        """Remove the corpora of distillations before the latest KEEP_CORPORA, but that of `number`."""
        kept = 0
        for found in self.library.distillations(limit=200):
            if found["id"] == number or not found["corpus"]:
                continue
            kept += 1
            if kept >= KEEP_CORPORA:
                shutil.rmtree(found["corpus"], ignore_errors=True)

    def step(self) -> None:
        """Go on with the distillations whose passes ended: reconcile three, or collect what they wrote."""
        for found in self.library.distillations(limit=5):
            if found["status"] not in ("distilling", "reconciling"):
                continue
            agents = [self.swarm.subagents.agents.get(entry["agent"]) for entry in found["agents"]]
            usd = sum(agent.used[3] for agent in agents if agent is not None)
            if usd != found["usd"]:
                self.library.update_distillation(found["id"], usd=usd)
            if any(agent is not None and agent.status in ("waiting", "running") for agent in agents):
                continue
            try:
                self.passes_ended(found, agents)
            except Exception as e:  # noqa: BLE001  whatever failed, the distillation fails with it
                logger.warning(f"Distillation {found['id']} failed: {e}")
                self.library.update_distillation(found["id"], status="failed", error=str(e)[:500], ended=time.time())

    def passes_ended(self, found: dict[str, Any], agents: list[Any]) -> None:
        """Go on with distillation `found`, whose passes, `agents`, ended."""
        done = [entry for entry, agent in zip(found["agents"], agents, strict=True)
                if agent is not None and agent.status == "done" and entry["pass"] > 0]  # fmt: skip
        settings = found["settings"]
        if found["status"] == "distilling" and settings["passes"] == 3 and len(done) >= 2:
            folders = {f"out-{index}": Path(entry["copy"]) / REPO / "out" for index, entry in enumerate(done, 1)}
            task = RECONCILE.format(
                role_words=settings["role_words"], admin_words=settings["admin_words"],
                skill_words=settings.get("skill_words") or SKILL_WORDS,
            )  # fmt: skip
            entry = self.run_pass(Path(found["corpus"]), folders, task, settings, 0)
            self.library.update_distillation(found["id"], status="reconciling", agents=[*found["agents"], entry])
            return
        if found["status"] == "reconciling":
            last = found["agents"][-1]
            if agents[-1] is None or agents[-1].status != "done":
                raise BoardError("The pass that reconciles the three ended without its prompts.")
            out = Path(last["copy"]) / REPO / "out"
        elif done:
            out = Path(done[0]["copy"]) / REPO / "out"
        else:
            raise BoardError("Every pass ended without its prompts.")
        skills = skill_names(self.swarm.config, self.library) if settings.get("skills") else set()
        files, report = read_out(out, self.swarm.config, skills)
        current = prompts_of(self.swarm.config, self.library, self.library.version_files(self.library.active()))
        changed = {
            path: (current.get(path, ""), text)
            for path, text in files.items()
            if text.strip() != current.get(path, "").strip()
        }
        self.library.add_candidates(found["id"], changed)
        note = f"{len(done)} of {settings['passes']} passes gave prompts." if settings["passes"] == 3 else ""
        self.library.update_distillation(
            found["id"], status="review", report=f"{report}\n\n{note}".strip() or "(no report)", ended=time.time()
        )
        logger.info(f"Distillation {found['id']} proposes {len(changed)} prompts.")

    def stop(self, master: str, number: int) -> dict[str, Any]:
        """Stop distillation `number`: its passes end."""
        found = self.library.distillation(number)
        if found is None or found["status"] not in UNDER_WAY:
            raise BoardError(f"Distillation {number} is not under way.")
        for entry in found["agents"]:
            with contextlib.suppress(Exception):
                self.swarm.subagents.stop(self.master(), entry["agent"])
        self.library.update_distillation(number, status="stopped", ended=time.time())
        self.swarm.master.record(master, f"stopped distillation {number}", "from the page")
        return dict(self.library.distillation(number) or {})

    # The review of what a distillation proposes, and the versions.

    def judge(self, master: str, number: int, path: str, status: str, text: str | None) -> dict[str, Any]:
        """Accept or reject prompt `path` that distillation `number` proposes, with `text` as master `master` edited
        it; a prompt over its words is not accepted.
        """
        found = self.library.distillation(number)
        if found is None or found["status"] != "review":
            raise BoardError(f"Distillation {number} has nothing to review.")
        candidate = next((item for item in self.library.candidates(number) if item["path"] == path), None)
        if candidate is None:
            raise BoardError(f"Distillation {number} proposes no {path}.")
        final = candidate["text"] if text is None else text.strip() + "\n"
        cap = cap_of(path, found["settings"])
        if status == "accepted" and words(final) > cap:
            raise BoardError(f"{path} has {words(final)} words, over its {cap}: cut it before you accept it.")
        self.library.judge_candidate(number, path, status, final)
        return self.review(number)

    def adopt(self, master: str, number: int, note: str = "") -> dict[str, Any]:
        """Adopt the prompts of distillation `number` that master `master` accepted as a new version: the active
        version's prompts, with those; the new specialists join the role library. Return the version.
        """
        found = self.library.distillation(number)
        if found is None or found["status"] != "review":
            raise BoardError(f"Distillation {number} has nothing to adopt.")
        accepted = {
            item["path"]: item["text"] for item in self.library.candidates(number) if item["status"] == "accepted"
        }
        if not accepted:
            raise BoardError("Accept at least one prompt first, or reject the distillation.")
        for path, text in accepted.items():
            match = SPECIALIST.fullmatch(path)
            role = match.group(1) if match else ""
            if role and role not in self.swarm.config.specialists and self.library.get(role) is None:
                like = LIKE.match(text)
                spec = like.group(1) if like and like.group(1) in self.swarm.config.roles else "worker"
                self.library.add(role, spec, "", LIKE.sub("", text, count=1), source="specialists")
        prompts = {path: LIKE.sub("", text, count=1) if SPECIALIST.fullmatch(path) else text
                   for path, text in accepted.items()}  # fmt: skip  # a specialist's role stays the library's
        files = {**self.library.version_files(self.library.active()), **prompts}
        name = self.library.add_version(files, master, number, note)
        self.library.update_distillation(number, status="adopted")
        self.swarm.master.record(master, f"adopted the prompts of distillation {number} as {name}", note or "reviewed")
        return {"version": name}

    def reject(self, master: str, number: int) -> dict[str, Any]:
        """Reject all that distillation `number` proposes."""
        found = self.library.distillation(number)
        if found is None or found["status"] != "review":
            raise BoardError(f"Distillation {number} has nothing to reject.")
        self.library.update_distillation(number, status="rejected")
        self.swarm.master.record(master, f"rejected distillation {number}", "reviewed")
        return dict(self.library.distillation(number) or {})

    def activate(self, master: str, name: str) -> dict[str, Any]:
        """Make version `name` the one new subforums take when their owner asks; config for the config's."""
        try:
            self.library.activate(name)
        except ValueError as e:
            raise BoardError(str(e)) from e
        self.swarm.master.record(master, f"made {name} the active version of the prompts", "from the page")
        return {"active": self.library.active()}

    def review(self, number: int) -> dict[str, Any]:
        """Return distillation `number` with what it proposes, as a master reviews it."""
        found = self.library.distillation(number)
        if found is None:
            raise BoardError(f"There is no distillation {number}.")
        candidates = [
            {**item, "words": words(item["text"]), "cap": cap_of(item["path"], found["settings"])}
            for item in self.library.candidates(number)
        ]
        return {**found, "candidates": candidates}

    def overview(self) -> dict[str, Any]:
        """Return the distillations and the versions, as the page shows them."""
        return {
            "defaults": self.defaults(), "distillations": self.library.distillations(limit=20),
            "versions": self.library.versions(), "active": self.library.active(), "config": CONFIG,
        }  # fmt: skip
