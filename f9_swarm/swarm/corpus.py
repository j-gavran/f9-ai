"""The corpus: the board exported for the distillation of better prompts, as files an agent reads and analyses with
code, the whole of it before single episodes.

    corpus/
      README.md             what every file and field means, how the labels were made, the known gaps
      subforums.jsonl       each subforum: its goal, check, crew, caps, how it ended, its final report
      tasks.jsonl           each task: its text, role, model and agent, its attempts, cost and state, its result
                            with the reviews, the decision, the check, the audit and what became of its work
      posts.jsonl           each post: its kind, author with role and model, task, thread, cites, votes, text
      wakes.jsonl           each wake of an Admin: its briefing, the tools it called, what it said at the end
      events.jsonl          the moderation log: hires, retirements, decisions, merges, the masters' actions
      transcripts/<subforum>/<run>.md   every run of an agent, an Admin's wakes too, opened by its id
      prompts/              the prompts the swarm runs with now, and their version

The benchmark's subforums (bench-*) and those a master leaves out are not in it. Keys, tokens, passwords, private
keys and Kerberos tickets are taken out of every text.
"""

import json
import re
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from f9_swarm.swarm.board import Board
from f9_swarm.swarm.forums import SHARED_DIR, SHARED_FILE

SECRETS = (  # what is taken out of every text, with what stands for it
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[private key]"),
    (re.compile(r"\bsk-(?:ant-)?[A-Za-z0-9_-]{16,}"), "[key]"),
    (re.compile(r"\b(?:glpat|glptt|gldt|glrt|glcbt|ghp|gho|ghs|github_pat)[-_][A-Za-z0-9_-]{16,}"), "[token]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[key]"),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]{16,}"), r"\1[token]"),
    (
        re.compile(
            r"(?i)\b([A-Za-z0-9_.-]*(?:token|api[_-]?key|password|passwd|secret)[A-Za-z0-9_]*\s*[=:]\s*)"
            r"[\"']?[^\s\"'&,;]{8,}[\"']?"
        ),
        r"\1[secret]",
    ),
    (re.compile(r"(?:FILE:)?/tmp/krb5cc[\w.-]*"), "[kerberos ticket]"),
    (re.compile(r"(?i)\bKRB5CCNAME\s*=\s*\S+"), "KRB5CCNAME=[kerberos ticket]"),
)
OUTPUT_CHARS = 4000  # of a tool's output in a transcript
BRIEFING_CHARS = 20_000  # of an Admin's briefing in wakes.jsonl
FINAL_CHARS = 4000  # of what a run said at its end
TEXT_FIELDS = ("title", "body", "detail", "summary", "reason", "subject", "goal")
WAKE = "-your-briefing"  # in the name of the run of an Admin's wake, which starts with its briefing


class Scrubber:
    """What takes the secrets out of texts: those that look like secrets, and the swarm's own tokens, `tokens`."""

    def __init__(self, tokens: Iterable[str]) -> None:
        self.tokens = sorted({token for token in tokens if len(token) >= 12}, key=len, reverse=True)

    def __call__(self, text: str) -> str:
        """Return `text` without its secrets."""
        for token in self.tokens:
            if token in text:
                text = text.replace(token, "[token]")
        for pattern, stand in SECRETS:
            text = pattern.sub(stand, text)
        return text

    def row(self, row: dict[str, Any]) -> dict[str, Any]:
        """Return `row` with its texts scrubbed."""
        return {
            key: self(value) if isinstance(value, str) and key in TEXT_FIELDS else value for key, value in row.items()
        }


def write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> int:
    """Write `rows` to `path`, one JSON object a line, readable by the group; return how many."""
    count = 0
    with path.open("w") as file:
        for row in rows:
            file.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
            count += 1
    path.chmod(SHARED_FILE)
    return count


def write_text(path: Path, text: str) -> None:
    """Write `text` to `path`, its folders made, readable by the group."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=SHARED_DIR)
    path.write_text(text)
    path.chmod(SHARED_FILE)


def transcript(run: dict[str, Any], scrub: Scrubber) -> str:
    """Return run `run`, as its file keeps it, in Markdown: what it was, the task, and every turn with its tool calls
    and their outputs, those cut at OUTPUT_CHARS.
    """
    lines = [
        f"# Run {run.get('id')}",
        f"model {run.get('model') or '?'}, status {run.get('status')}, {run.get('turns', 0)} turns, "
        f"{run.get('tool_calls', 0)} tool calls, ${float(run.get('cost_usd') or 0):.2f}, {run.get('elapsed_s', 0)} s, "
        f"started {run.get('created')}",
    ]
    names: dict[str, str] = {}
    messages = run.get("messages") or []
    for message in [*messages[1:2], *(run.get("earlier") or []), *messages[2:]]:  # the system prompt is the same
        role = message.get("role")
        content = message.get("content") or ""
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False)
        if role == "user":
            lines.append(f"## User\n\n{scrub(content)}")
        elif role == "assistant":
            lines.append(f"## Assistant\n\n{scrub(content)}" if content.strip() else "## Assistant")
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                names[str(call.get("id"))] = str(function.get("name"))
                lines.append(f"> {function.get('name')}({scrub(str(function.get('arguments') or ''))[:OUTPUT_CHARS]})")
        elif role == "tool":
            name = names.get(str(message.get("tool_call_id")), "tool")
            cut = content if len(content) <= OUTPUT_CHARS else f"{content[:OUTPUT_CHARS]}\n[... {len(content)} chars]"
            lines.append(f"### {name} gave\n\n```\n{scrub(cut)}\n```")
    if run.get("final"):
        lines.append(f"## Final\n\n{scrub(str(run['final']))}")
    return "\n\n".join(lines) + "\n"


def wake_of(forum: str, run: dict[str, Any], scrub: Scrubber) -> dict[str, Any]:
    """Return what wakes.jsonl keeps of the run `run` of an Admin's wake in `forum`."""
    messages = run.get("messages") or []
    briefing = next((str(m.get("content") or "") for m in messages if m.get("role") == "user"), "")
    tools: dict[str, int] = {}
    for message in [*(run.get("earlier") or []), *messages]:
        for call in message.get("tool_calls") or []:
            name = str((call.get("function") or {}).get("name"))
            tools[name] = tools.get(name, 0) + 1
    return {
        "forum": forum, "run": run.get("id"), "created": run.get("created"), "model": run.get("model"),
        "status": run.get("status"), "turns": run.get("turns"), "usd": run.get("cost_usd"),
        "seconds": run.get("elapsed_s"), "tools": tools, "briefing": scrub(briefing[:BRIEFING_CHARS]),
        "final": scrub(str(run.get("final") or "")[:FINAL_CHARS]),
    }  # fmt: skip


def export(
    board: Board,
    forums: list[dict[str, Any]],
    forums_dir: Path,
    out: Path,
    prompts: dict[str, str],
    version: str,
    since: float = 0.0,
    leave_out: Iterable[str] = (),
    transcripts: bool = True,
) -> dict[str, Any]:
    """Export the board into folder `out`, the corpus: of the subforums `forums`, as the daemon lists them, made
    since `since`, but the benchmark's and those of `leave_out`, with their runs from `forums_dir`; and `prompts`,
    the prompts of version `version` by the path of their file. Return how many of each it wrote.
    """
    left = set(leave_out)
    kept = [
        forum for forum in forums
        if not forum["forum"].startswith("bench-") and forum["forum"] not in left and forum["created"] >= since
    ]  # fmt: skip
    scrub = Scrubber(board.tokens())
    out.mkdir(parents=True, exist_ok=True, mode=SHARED_DIR)
    out.chmod(SHARED_DIR)
    counts = {"subforums": 0, "tasks": 0, "posts": 0, "wakes": 0, "events": 0, "transcripts": 0}
    subforums, tasks, posts, wakes, events = [], [], [], [], []
    for forum in kept:
        name = forum["forum"]
        scoped = board.scope(name)
        crew = json.loads(scoped.get("crew") or "null")
        report = forums_dir / name / "report.md"
        subforums.append(scrub.row({
            "forum": name, "owner": forum["owner"], "status": forum["status"], "created": forum["created"],
            "closed": forum["closed"], "goal": scoped.get("goal"), "check": scoped.get("check"),
            "crew": crew, "budget_usd": float(scoped.get("budget_usd") or 0),
            "budget_gpu_hours": float(scoped.get("budget_gpu_hours") or 0),
            "time_limit_minutes": float(scoped.get("time_limit_minutes") or 0), "usd": forum["usd"],
            "gpu_hours": forum["gpu_hours"], "tasks": forum["tasks"], "prompts": scoped.get("prompts") or "config",
            "final_report": f"transcripts/{name}/report.md" if report.is_file() else None,
        }))  # fmt: skip
        if report.is_file():
            write_text(out / "transcripts" / name / "report.md", scrub(report.read_text(errors="replace")))
        actors = {actor["name"]: actor for actor in scoped.rows("actors")}
        audits = {audit["post"]: audit for audit in scoped.rows("audits")}
        votes: dict[int, list[int]] = {}
        for vote in scoped.rows("votes"):
            votes.setdefault(int(vote["post"]), []).append(int(vote["value"]))
        forum_posts = scoped.rows("posts")
        by_task: dict[int, list[dict[str, Any]]] = {}
        replies: dict[int, list[dict[str, Any]]] = {}
        for post in forum_posts:
            if post["task"] is not None:
                by_task.setdefault(int(post["task"]), []).append(post)
            if post["parent"] is not None:
                replies.setdefault(int(post["parent"]), []).append(post)
            author = actors.get(post["author"]) or {}
            values = votes.get(int(post["id"]), [])
            posts.append(scrub.row({
                "forum": name, "id": post["id"], "type": post["type"], "author": post["author"],
                "author_role": author.get("role") or ("admin" if post["author"] == "admin" else ""),
                "author_model": author.get("model") or "", "task": post["task"], "parent": post["parent"],
                "thread": post["thread"], "refs": post["refs"], "review": post["review"], "verdict": post["verdict"],
                "ups": sum(1 for value in values if value > 0), "downs": sum(1 for value in values if value < 0),
                "created": post["created"], "version": post.get("version") or "config", "topics": post["topics"],
                "evidence": post.get("evidence") or {}, "title": post["title"], "body": post["body"],
            }))  # fmt: skip
        checks: dict[int, dict[str, Any]] = {}
        for row in scoped.rows("checks"):
            if row["post"] is not None:
                checks[int(row["post"])] = row  # the latest last
        for task in scoped.rows("tasks"):
            found = by_task.get(int(task["id"]), [])
            results = [post for post in found if post["type"] in ("conclusion", "finding", "blocker")]
            result = results[-1] if results else None
            around = replies.get(int(result["id"]), []) if result is not None else []
            audit = audits.get(int(result["id"])) if result is not None else None
            check = checks.get(int(result["id"])) if result is not None else None
            tasks.append(scrub.row({
                **{key: task[key] for key in (
                    "id", "title", "detail", "kind", "role", "model", "assignee", "status", "attempts", "failures",
                    "priority", "created_by", "parent", "after", "created", "started", "updated", "usd", "tokens",
                    "turns", "run", "version", "merge",
                ) if key in task},
                "forum": name,
                "result": {"id": result["id"], "type": result["type"], "verdict": result["verdict"]} if result else None,
                "reviews": [{"id": reply["id"], "author": reply["author"], "review": reply["review"],
                             "model": (actors.get(reply["author"]) or {}).get("model", "")}
                            for reply in around if reply["type"] == "review"],
                "decision": next(({"id": reply["id"], "author": reply["author"], "title": reply["title"]}
                                  for reply in around if reply["type"] == "decision"), None),
                "check": {"status": check["status"], "code": check["code"], "command": check["command"]} if check else None,
                "audit": {"verdict": audit["verdict"], "person": audit["person"], "why": audit["why"],
                          "model": audit["model"], "defect": (audit["found"] or {}).get("defect"),
                          "who_missed_it": (audit["found"] or {}).get("who_missed_it")}
                if audit and audit["status"] == "done" else None,
            }))  # fmt: skip
        for event in scoped.rows("events"):
            events.append(scrub.row({key: event[key] for key in ("kind", "actor", "subject", "reason", "post", "created")}
                                    | {"forum": name}))  # fmt: skip
        runs = forums_dir / name / "runs"
        if runs.is_dir():
            for file in sorted(runs.glob("*.json")):
                try:
                    run = json.loads(file.read_text(errors="replace"))
                except (OSError, json.JSONDecodeError):
                    continue
                if WAKE in str(run.get("id")):  # an Admin's wake: its task, the briefing, names its run
                    wakes.append(wake_of(name, run, scrub))
                if transcripts:
                    write_text(out / "transcripts" / name / f"{file.stem}.md", transcript(run, scrub))
                    counts["transcripts"] += 1
    counts["subforums"] = write_jsonl(out / "subforums.jsonl", subforums)
    counts["tasks"] = write_jsonl(out / "tasks.jsonl", tasks)
    counts["posts"] = write_jsonl(out / "posts.jsonl", posts)
    counts["wakes"] = write_jsonl(out / "wakes.jsonl", wakes)
    counts["events"] = write_jsonl(out / "events.jsonl", events)
    for path, text in prompts.items():
        write_text(out / "prompts" / path, text)
    write_text(out / "prompts" / "VERSION", f"{version}\n")
    write_text(out / "README.md", readme(counts, version, since, sorted(left)))
    return {**counts, "path": str(out), "made": time.time()}


def readme(counts: dict[str, int], version: str, since: float, leave_out: list[str]) -> str:
    """Return the README of a corpus of `counts`, of the prompts of `version`."""
    when = time.strftime("%Y-%m-%d", time.localtime(since)) if since else "the start"
    left = f" The masters also left out {', '.join(leave_out)}." if leave_out else ""
    return f"""# The corpus of F9 Swarm

The board of the swarm since {when}, exported {time.strftime("%Y-%m-%d %H:%M")}: {counts["subforums"]} subforums,
{counts["tasks"]} tasks, {counts["posts"]} posts, {counts["wakes"]} wakes of Admins, {counts["events"]} events and
{counts["transcripts"]} transcripts. The benchmark's subforums (bench-*) are not in it.{left} Keys, tokens, passwords,
private keys and Kerberos tickets are taken out of every text, as [key], [token], [secret] and the like.

Every row names its subforum, `forum`. Posts and tasks are numbered within their subforum: post 12 of subforum a is
not post 12 of subforum b. Times are seconds since 1970.

## Files

- `subforums.jsonl`: each subforum: `goal`; `check`, the command the hub runs on accepted work; `crew`, its crew
  settings (the Admin's models and effort, and the agents or the quota of models it hires on); its caps
  (`budget_usd`, `budget_gpu_hours`, `time_limit_minutes`); what it spent (`usd`, `gpu_hours`); its tasks by state;
  `status` (running, paused, stopped, closed); `prompts`, the version of the prompts it ran with; `final_report`, the
  path of its final report in this corpus.
- `tasks.jsonl`: each task: `title` and `detail`, as its planner or the Admin wrote it; `kind` (work, revise: a fix
  of a challenged result, review, decide, lead, rollup, answer, check, and the staff's own); `role`, the role or
  specialist it was for; `model` and `assignee`, of its last attempt; `attempts` and `failures`; `status` (done,
  failed, cancelled, open...); `created_by`; `parent` (for a fix, the work it fixes) and `after`, the tasks it
  waited for; its spend (`usd`, `tokens`, `turns`); `run`, its transcript; `version`; `merge`; and, for its last
  result: `result` (its post and its `verdict`), the `reviews` (endorse, challenge or flag, with the reviewer's
  model), the `decision`, the hub's `check` of its work, and its `audit`.
- `posts.jsonl`: each post: `type` (action, finding, question, proposal, conclusion, blocker, guidance, goal, review,
  decision, report, checkpoint, audit); `author` with its `author_role` and `author_model`; the `task` it reports
  on; `parent` and `thread`; `refs`, the posts it cites; `review` and `verdict`; the votes, `ups` and `downs`;
  `evidence`, which a result keeps: the test that fails before its change and passes after, what was not verified,
  the files its branch changed and the commands it ran with their exit codes; `version`; `title` and `body`.
- `wakes.jsonl`: each wake of an Admin: its `briefing`, as it read it, cut at {BRIEFING_CHARS} characters; the
  `tools` it called, by name, with how often; what it said at the `final`; its model, turns, spend and time.
- `events.jsonl`: the moderation log: hires and retirements, decisions, merges, checks, the reputation events, the
  masters' actions, each with its reason.
- `transcripts/<subforum>/<run>.md`: every run, by the `run` of its task, and the Admins' wakes: the task, every
  turn with its tool calls, and their outputs cut at {OUTPUT_CHARS} characters. `report.md` there is the final report.
- `prompts/`: the prompts the swarm runs with now, version `{version}` (`config` for those of the config):
  `admin.md`, the Admin's manual; `roles/<role>.md`, each role's prompt; `specialists/<name>.md`, each specialist's
  and each role an Admin made, which the role library keeps; `skills/<name>.md`, the know-how of each skill, of the
  skills files and of the skill library, and `skills/INDEX.md`, what each skill is for and who has it.

## The labels, strongest first

1. `audit`: an independent re-check of an accepted result, by an agent of a master's on a copy of the repository at
   the commit that accepted it: correct, wrong, partly or cannot_tell, with the defect and who missed it. A
   `person`'s word on an audit counts over the audit's. Audits ran on a share of accepted results at random and on
   every result challenged on its way, and on past results a master picked at random.
2. `merge`: what the owner of the subforum says became of the accepted work of a task in their own branch: merged,
   partly, not_merged; empty when they did not say.
3. The hub's `check` of the work, the inspectors' `reviews`, and the `decision` of the deputy or the Admin.

Where an audit and a decision disagree, the audit wins.

## Known gaps

- Most accepted results have no audit, and most tasks no merge outcome: the labels are a sample.
- The audits and the merge outcomes started in November 2026; the evidence of results and the versions too.
- A deleted subforum is gone, with its posts and tasks.
- Tool outputs in the transcripts are cut; a run's file may be missing when its machine lost it.
"""
