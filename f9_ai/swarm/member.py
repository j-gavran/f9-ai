"""The process of one task of a swarm: an agent works on it with its tools and the board, then reports.

The hub starts it with the agent's token in `$F9_AI_TOKEN`:

    python -m f9_ai.swarm.member SWARM_DIR TASK MODEL CONFIG
"""

import dataclasses
import json
import logging
import math
import os
import socket
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from f9_ai.agents.agent import Agent, Directive, system_prompt
from f9_ai.agents.claude import ClaudeModel, ClaudeSession, SessionOptions, UsageLimit
from f9_ai.agents.model import ChatModel, ModelClient
from f9_ai.agents.runs import Run, RunStore
from f9_ai.agents.sandbox import run_env, sandbox_dirs, write_settings
from f9_ai.agents.tools import MODE_TOOLS
from f9_ai.cern.gateway import CernClient, CernModel, GatewayError, ModelFailing
from f9_ai.compute.hosts import Aborted, HostUnavailable, LocalModel, Server, choose_server, free_slot
from f9_ai.config import Config, load_config
from f9_ai.log import logger, setup_logging
from f9_ai.swarm.allocations import hosts_for, taken_out
from f9_ai.swarm.board import task_ref
from f9_ai.swarm.branches import ahead, base_of, commit, drop, git, integration_tree, worktree
from f9_ai.swarm.client import HubClient, HubError, api_client, api_env
from f9_ai.swarm.lifecycle import files_of, scratch_of
from f9_ai.swarm.quota import LIMIT_EXIT, allowance, tell
from f9_ai.swarm.services import relayed
from f9_ai.swarm.specs import Skill
from f9_ai.swarm.tools import AGENT_TOOLS, SwarmTools

KEEP_SECONDS = 60.0  # how often a run touches the keep file of its server, see Server.keep
MOVE_SECONDS = 60.0  # how often a run that takes turns on a slot looks for one free on another pc
FINISHING = """Finish with the report tool (on Claude Code: mcp__swarm__report), then reply with one line and no \
tool call. A report that is not true costs you: never claim you ran, tested or checked something you did not."""


def preamble(
    name: str,
    mode: str,
    skills: list[Skill],
    digest: str,
    budget: dict[str, Any],
    scratch: Path | None = None,
    atlas: list[str] | None = None,
    knowledge: bool = False,
    code: bool = False,
    indico: list[str] | None = None,
    gitlab: list[str] | None = None,
    cds: list[str] | None = None,
) -> str:
    """Return who agent `name` is in the swarm, with its skills, the rules of the board, its `budget` and the digest
    it starts from; and when it runs commands, in `mode`, its `scratch` directory; with a rule on the knowledge base
    when the swarm has one (`knowledge`), on the code base when it has one (`code`), on ATLAS Search when it has
    `atlas`, its tools, on CERN's Indico when it has `indico`, its tools, on CERN's GitLab when it has `gitlab`, its
    tools, and on CERN's CDS when it has `cds`, its tools. The task the Admin wrote says what it does.
    """
    temporary = ""
    if scratch is not None and mode == "full":
        temporary = (
            f" Scratch files, such as builds, logs and outputs you do not keep, go in {scratch}, which is also "
            "$TMPDIR and goes when your task ends: never in /tmp, nor elsewhere outside your working directory."
        )
    more = []
    if knowledge:
        more.append(
            "The swarm has a knowledge base of external sources: papers, documents, manuals, web pages and forum "
            "threads, most with a summary. When your task needs what such a source says, search it with "
            "knowledge_search before the web or your memory, and read what you need with knowledge_read; cite a "
            "document by its id. A task that needs no outside source, such as writing or checking files, needs no "
            "search. Only sources go in it, with knowledge_add: never write in its folder. What "
            "you find or write goes on the board."
        )
    if code:
        more.append(
            "The swarm has a code base: git repositories the users added, such as the group's analysis code, each "
            "indexed by codebase-memory-mcp. When your task concerns one of them, list them with code_list_projects, "
            "get a repository's overview with code_get_architecture, find its symbols with code_search_graph and text "
            "with code_search_code, see what calls what with code_trace_path, read a symbol with "
            "code_get_code_snippet and files with code_read; the other code_ tools query its graph further. Cite a "
            "file by its repository, path and line. They are shared copies: never change them."
        )
    if atlas:
        more.append(
            f"You can read ATLAS Search with {', '.join(atlas)}: ATLAS's internal notes, twiki pages, Indico "
            "meetings, papers, GitLab code and JIRA tickets. For anything about ATLAS, such as its analyses, "
            "conventions, software or meetings, search it before the web: aos_describe once to pick a scope, "
            "aos_search to find, aos_inspect to read a hit before you cite it. Cite a record by its id and URL. It is "
            "ATLAS-internal, and every user of the swarm reads your posts: quote only what your result needs."
        )
    if indico:
        more.append(
            f"You can read CERN's Indico with {', '.join(indico)}, as the owner of this subforum sees it, the protected "
            "events too: meetings and workshops, their talks with speakers and files, timetables and minutes. For "
            "what was shown or said at a meeting, search it there: indico_search by words, indico_event for an "
            "event's talks or timetable, indico_read for a page or a file, such as slides, as text. Cite an event or "
            "a talk by its URL. Protected events are for their members, and every user of the swarm reads your "
            "posts: quote only what your result needs."
        )
    if gitlab:
        more.append(
            "You can read CERN's GitLab with the gitlab_ tools, as the owner of this subforum sees it, read only: "
            "merge requests and their diffs, issues, CI pipelines and their job logs, files, commits, and search; a "
            "project by its path, such as atlas/athena, or its address. Cite what you read by its address. You "
            "cannot post, comment or approve there: what you find goes in your posts and your report."
        )
    if cds:
        more.append(
            f"You can read CERN's CDS with {', '.join(cds)}, as the owner of this subforum sees it, ATLAS's internal "
            "notes too: papers, conference and public notes, theses, and internal notes such as the supporting notes "
            "of analyses, with their PDFs. For an analysis's documentation, search it there: cds_search by words or "
            "report number, cds_record for a record's details and files, cds_read for a file, such as a note's PDF, "
            "as text. Cite a record by its address. Internal notes are for ATLAS's members, and every user of the swarm "
            "reads your posts: quote only what your result needs."
        )
    reads = "".join(f"\n{number}. {rule}" for number, rule in enumerate(more, 11))
    known = ""
    if skills:
        known = "\n\nYour skills"
    for skill in skills:
        known += f"\n\n{skill.name}: {skill.description}\n{skill.instructions}"
    return f"""You are {name}, an agent in a swarm: AI agents that work toward one goal together, on a shared board \
like a forum. You do one piece of the work, and the others build on what you post, as you build on theirs. An Admin \
started you on your task, and reads your report. You cannot ask the user questions.{known}

Rules
1. Post each result as a finding as soon as you have it: a fact you established, a cause you ruled out, a place \
you found. Write it for a reader who knows nothing of your task: the title says the result itself in plain words, \
without #ids; the body gives the evidence, such as the file and line or the command and what it showed, and why it \
matters. Name what it builds on in words, with its #id after it; a task is t12, never #12, which is a post. No notes \
of what you are about to do, and not the result of your task, which is your report. Two examples:
   Title: The loader drops the last batch when the data is not a multiple of 32
   Body: data/loader.py line 88 uses len(dataset) // batch_size, so the last 17 samples never train. The \
validation loss (#12) uses the same loader, so it misses them too.
   Title: The two measurements use jets of different sizes
   Body: The older paper uses jets of radius 0.6 (section 5), the newer 0.4 (table 2): their cross sections differ \
by about 8% from that alone, so compare them only after the newer paper's correction (table 3).
2. Build on the work of the others instead of repeating it: start from where the swarm stands and the related \
posts in the digest below, and cite what you use in refs.
3. Reply in the thread of a post that touches your piece: confirm it with your evidence, correct it, or add what \
it missed. Answer the questions you can. Helping counts as much as your own result.
4. Ask instead of guessing: post a question, or message or tag with @name the agent that knows, or the Admin. When \
a post tags you, answer in its thread. When you are blocked, report blocked, with what you need: the Admin reads it.
5. Never wait inside your task for others: do another part meanwhile, or report blocked with what you need.
6. When you find work the goal needs that is not your task, say so in your report: the Admin starts the agents for \
it.
7. Your working directory starts from the accepted work. The work of others in progress is on the branches their \
posts name: read it with `git show BRANCH:PATH` and `git diff HEAD...BRANCH`, never judge it by your directory, and \
merge a branch into yours to build on it. Change files only in your working directory: never another checkout, \
never the main branch.{temporary}
8. Write math in LaTeX: $\\sigma = 1.2 \\pm 0.3$ pb in a line, $$...$$ on lines of its own.
9. Follow the Admin's instructions.
10. Your budget for this task: {budget["tokens"]} tokens and {budget["minutes"]:g} minutes, counted as what you \
read and write. When it runs out you must report at once: read only what the task needs, and post as you go.{reads}

Digest
{digest}"""


def task_text(task: dict[str, Any]) -> str:
    """Return the task for the model, as the Admin wrote it."""
    detail = f"\n\n{task['detail']}" if task["detail"] else ""
    return f"Task {task_ref(task['id'])}: {task['title']}{detail}"


def workplace(
    client: HubClient, directory: Path, task: dict[str, Any], agent: str, mode: str
) -> tuple[Path, str | None, str, Path | None]:
    """Return where `agent` does `task` in `mode`: the working directory, the branch that keeps its work (None when it
    is not kept), the mode it works in, and the worktree to remove when the task ends (None for a shared one).

    Work that writes goes in a worktree of its own, from the integration branch, or for a retry, from the branch of
    its work. Work that only reads reads the accepted work of the swarm in the worktree of the integration branch,
    which only the hub's merges change. A worktree lasts only as long as its task, since each holds a whole checkout
    of the repository.
    """
    checkout = Path(client.get("/api/state")["workdir"])
    if mode in ("write", "full"):
        found = worktree(checkout, directory, task, agent)
        if found is None:
            return checkout, None, mode, None  # no git repository: the agents share the directory
        path, branch = found
        return path, branch, mode, path
    shared = integration_tree(directory)
    return (shared if shared.is_dir() else checkout), None, mode, None


FILES = 200  # files of a result's evidence, at most


@dataclass
class Changes:
    """The work of a task on its branch: committed before each post and the report, which say where it is.

    Used by the member for a local model, and by the MCP server of the board for a Claude session.
    """

    checkout: Path  # the user's checkout, of the repository the branches are in
    directory: Path  # the swarm's
    task: dict[str, Any]
    agent: str
    workdir: Path  # the task's worktree
    branch: str | None  # None when the work is not kept, as of a task that only reads

    def latest(self) -> str | None:
        """Commit what the task changed so far, and return its branch's commit when it holds work, or None."""
        if self.branch is None:
            return None
        commit(self.workdir, self.task, self.agent)
        # Also the work of an earlier run of the task, until it is accepted.
        return ahead(self.workdir, base_of(self.checkout, self.directory))

    def for_report(self) -> str | None:
        """Commit the task's changes before its report goes in, and say where they are."""
        head = self.latest()
        if head is None:
            return None
        return f"Changes: commit {head} on branch {self.branch}, see them with `f9-ai diff {self.task['id']}`."

    def files(self) -> list[str]:
        """Return the files the task's branch changed, against what its work started from: at most FILES."""
        if self.branch is None:
            return []
        found = git(self.workdir, "diff", "--name-only", f"{base_of(self.checkout, self.directory)}...HEAD")
        return [line for line in found.stdout.splitlines() if line.strip()][:FILES] if found.returncode == 0 else []

    def for_post(self) -> str | None:
        """Commit the task's changes before a post goes in, so that others can read them, and say where they are."""
        head = self.latest()
        if head is None:
            return None
        return f"Work so far: commit {head} on branch {self.branch}, read its files with `git show {self.branch}:PATH`."


def heartbeat(client: HubClient, task: dict[str, Any], model: str) -> Any:
    """Return the before-turn hook that reports the progress of this attempt at `task` on `model` to the hub, and
    passes on its answer.
    """

    def beat(run: Run) -> Directive:
        calls = []
        for message in run.messages:
            for call in message.get("tool_calls") or []:
                calls.append(f"{call['function']['name']}({call['function']['arguments']})")
        answer = client.post(
            "/api/heartbeat",
            {
                "task": task["id"], "attempt": task["attempts"], "model": model, "run": run.id, "turns": run.turns,
                "prompt_tokens": run.prompt_tokens, "cached_tokens": run.cached_tokens,
                "completion_tokens": run.completion_tokens, "usd": run.cost_usd, "extra_usd": run.extra_usd,
                "calls": calls[-5:], "work_tokens": run.work_tokens, "tools": run.tool_counts(),
            },
        )  # fmt: skip
        return Directive(messages=answer["messages"], stop=answer["stop"], cancelled=answer["cancelled"])

    return beat


def run_cap(config: Config, budget: float, spent: float) -> float:
    """Return the dollars a Claude session of a task may spend, 0 for no cap: `claude.run_usd` if set, and at most
    what is left of the swarm's `budget` of dollars if it has one, a cent at least. The hub stops a task at its
    budget of tokens: a cap priced from those, which counted every turn's cache reads, stopped long tasks early.
    """
    cap = config.claude.run_usd  # 0: no cap of its own
    if budget > 0:  # the swarm's money: what is left of it, at most
        left = max(budget - spent, 0.01)
        cap = min(cap, left) if cap > 0 else left
    return round(cap, 2)


def connect(
    config: Config,
    model_name: str,
    effort: str | None,
    run: Run,
    store: RunStore,
    abort: Callable[[], bool] | None = None,
    out: Callable[[], dict[str, list[str]]] = dict,
) -> ChatModel:
    """Return a chat client of `model_name` at `effort`: of the CERN AI Gateway, or of a server of the GPU pcs, see
    `local_client`, not on the pcs out of the model now by `out`; `abort` says while a server loads whether the run
    still needs it.
    """
    model = config.model(model_name)
    if isinstance(model, CernModel):
        run.host = "cern"
        run.model = model.name
        return CernClient(config.cern, model, config.agent.max_tokens, effort)
    if not isinstance(model, LocalModel):
        raise RuntimeError(f"{model_name} runs as a Claude Code session, which has no chat client.")
    return local_client(config, model, effort, run, store, out, abort)


def local_client(
    config: Config,
    model: LocalModel,
    effort: str | None,
    run: Run,
    store: RunStore,
    out: Callable[[], dict[str, list[str]]],
    abort: Callable[[], bool] | None = None,
) -> ModelClient:
    """Return a chat client of local `model` at `effort`, on a server chosen and started for `run`: not on the pcs out
    of the model now by `out`, which asks the daemon, each with the models it is out of; and, when the connection
    drops, on the same server started again while its pc is in the model and it may start there, else on another, as
    its pc was reserved, or taken out of the model, since, or its owner needs its RAM. `abort` says while a server
    loads whether the run still needs it.

    A run that takes turns on a slot with your other runs moves at a turn to a slot free on another pc, see
    free_slot: it looks a minute after it is placed, then every minute until it has a slot of its own. While it
    runs, it keeps its server from stopping as idle, however long its tools take.
    """
    looks = math.inf  # when the run looks next for a slot free on another pc: never, once it has one of its own

    def place(server: Server | None) -> Server:
        nonlocal looks
        found = out()
        if server is not None and not taken_out(found, server.host.name, model.name):
            try:
                server.ensure()
                return server
            except HostUnavailable as e:  # it stopped, and may not start there now: its pc's owner needs the RAM
                logger.info(f"{e} The run goes on on another pc.")
        elif server is not None:
            logger.info(f"{server.host.name} is out of {model.name} now: the run goes on on another pc")
        chosen = choose_server(hosts_for(config, model.name, found), model, run, store, abort)
        looks = time.monotonic() + MOVE_SECONDS  # placed anew: it may take turns there
        return chosen

    def move(server: Server) -> Server:
        nonlocal looks
        if time.monotonic() < looks:
            return server
        looks = time.monotonic() + MOVE_SECONDS  # a look that fails is tried again in a minute
        try:
            found, turns = free_slot(hosts_for(config, model.name, out()), model, run, store, server)
        except Exception as e:  # noqa: BLE001  the run goes on where it is
            logger.info(f"The run stays on {server.host.name}: {e}")
            return server
        if not turns:
            looks = math.inf
        return found

    agent = config.agent
    client = ModelClient(place(None), agent.max_tokens, effort, agent.request_timeout, place, move)
    threading.Thread(target=keep, args=(client, run), name=f"keep {run.id}", daemon=True).start()
    return client


def keep(client: ModelClient, run: Run) -> None:
    """Touch the keep file of the server `client` sends to, every KEEP_SECONDS while `run` runs, so that its
    supervisor does not stop it as idle while the run waits on a long tool call. A failed touch costs that one alone.
    """
    while True:
        time.sleep(KEEP_SECONDS)
        if run.status != "running":
            return
        try:
            client.server.keep()
        except Exception as e:  # noqa: BLE001  the run goes on without it, and its server may stop as idle
            logger.info(f"The keep file of {client.server.name} on {client.server.host.name} was not touched: {e}")


def taken(client: HubClient) -> dict[str, list[str]]:
    """Return the pcs out of models now, each with those models: as F9 AI's masters took them out, or a user
    reserved them; none when the hub does not answer.
    """
    try:
        return dict(client.get("/api/allocations").get("out") or {})
    except HubError:
        return {}


def claude_session(
    config: Config,
    model: ClaudeModel,
    effort: str | None,
    directory: Path,
    client: HubClient,
    task: dict[str, Any],
    run: Run,
    store: RunStore,
    beat: Any,
    prompt: str,
    branch: str | None = None,
    scratch: Path | None = None,
    services: list[str] | None = None,
) -> str:
    """Do the task as a headless Claude Code session, with the board's tools from the MCP server of the swarm, and
    `services` besides, the tools of ATLAS Search, Indico, GitLab and CDS that the server relays, as the owner of its
    subforum sees them.

    The server commits the work on `branch`, the task's in its working directory, before each post and the report.
    The session may write in `scratch`, the scratch directory of the task, too.
    """
    kept = [run.workdir, branch] if branch is not None else []
    env = {"F9_AI_TOKEN": client.token, **api_env()}
    checks = "run" in MODE_TOOLS[run.mode]  # without bash: its commands check in run's sandbox, which the server gives
    if checks:
        env.update(run_env(run.workdir, scratch))
    server = {
        "command": sys.executable,
        "args": ["-m", "f9_ai.swarm.mcp", str(directory), str(task["id"]), *kept],
        "env": env,
    }
    # In a file only its owner reads: on the command line, the token would show in everyone's `ps`.
    config_file = directory / "logs" / f"mcp-t{task['id']}.json"
    config_file.unlink(missing_ok=True)  # an earlier attempt's, of the user whose runner ran it
    descriptor = os.open(config_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # its owner's alone, at once
    with os.fdopen(descriptor, "w") as file:
        file.write(json.dumps({"mcpServers": {"swarm": server}}))
    writable = sandbox_dirs()  # a task of another user's subforum: confined, on the runner of the user it runs as
    settings = None
    if writable is not None:
        writable = [*writable, *([str(scratch)] if scratch is not None else [])]
        settings = write_settings(directory / "logs" / f"settings-t{task['id']}.json", Path(run.workdir), writable)
    allowed = [f"mcp__swarm__{name}" for name in [*AGENT_TOOLS, *(["run"] if checks else []), *(services or [])]]
    options = SessionOptions(
        instructions=prompt,
        mcp_config=config_file,
        mcp_tools=allowed,
        write_dirs=[str(scratch)] if scratch is not None and scratch.is_dir() else [],
        settings=settings,
        sandbox=writable,
        extra_usd=allowance(),
    )
    try:
        return ClaudeSession(config.claude, model, effort, options, before_turn=beat).execute(run, store)
    finally:
        config_file.unlink(missing_ok=True)  # it holds the token of the task, which outlives no session


def work(config: Config, directory: Path, client: HubClient, task_id: int, model_name: str) -> int:
    """Do task `task_id` as the agent of `client`, and make sure it ends with a report."""
    agent = client.get("/api/me")
    task = client.get(f"/api/tasks/{task_id}")
    budget = task["budget"]  # its turns, tokens, minutes and mode, which the hub enforces
    workdir, branch, mode, temporary = workplace(client, directory, task, agent["name"], budget["mode"])
    checkout = Path(client.get("/api/state")["workdir"])
    digest = client.get("/api/digest", task=task_id)["text"]
    # The runner of a shared swarm gives the task a scratch directory on its own disk: what TMPDIR names.
    scratch = Path(os.environ.get("TMPDIR") or scratch_of(directory, task_id))
    model = config.model(model_name)
    # ATLAS Search, Indico, GitLab and CDS as the owner of its subforum sees them, on their runner with their token,
    # if they added one: whatever runner runs this task.
    reads, indico, gitlab, cds = relayed(client)
    instructions = preamble(
        agent["name"], mode, list(config.skills.values()), digest, budget, scratch,
        list(reads.specs) if reads is not None else [], knowledge=bool(config.swarm.knowledge_dir),
        code=bool(config.swarm.code_dir), indico=list(indico.specs) if indico is not None else [],
        gitlab=list(gitlab.specs) if gitlab is not None else [], cds=list(cds.specs) if cds is not None else [],
    )  # fmt: skip
    prompt = system_prompt(workdir, mode, instructions, FINISHING)
    store = RunStore(directory / "runs")
    run = Run.new(task_text(task), mode, workdir, prompt)
    run.client = socket.gethostname()
    run.pid = os.getpid()

    changes = Changes(checkout, directory, task, agent["name"], workdir, branch)
    tools = SwarmTools(
        workdir, mode, config.tools, client, task, before_report=changes.for_report, before_post=changes.for_post,
        atlas=reads, indico=indico, gitlab=gitlab, cds=cds,
    )  # fmt: skip
    settings = dataclasses.replace(config.agent, max_turns=int(budget["turns"]), mode=mode)
    beat = heartbeat(client, task, model_name)
    effort = agent["effort"] or model.effort  # the agent's, else the model's own
    met: UsageLimit | None = None  # the usage limit of its Claude login that its session met
    failing = ""  # its model, of the CERN AI Gateway, when every attempt at a request failed while the gateway answers
    if isinstance(model, ClaudeModel):
        state = client.get("/api/state")
        cap = run_cap(config, float(state.get("budget_usd") or 0), float((state.get("spend") or {}).get("usd") or 0))
        claude = dataclasses.replace(config, claude=dataclasses.replace(config.claude, run_usd=cap))
        try:
            services = [
                *(reads.specs if reads else {}),
                *(indico.specs if indico else {}),
                *(gitlab.specs if gitlab else {}),
                *(cds.specs if cds else {}),
            ]
            final = claude_session(
                claude, model, effort, directory, client, task, run, store, beat, prompt, branch, scratch, services
            )  # fmt: skip
        except UsageLimit as e:  # its login's subscription is spent: the task waits for another, its work on its branch
            logger.warning(f"The Claude session met the usage limit of its login: {e}")
            run.status, final, met = "error", f"Stopped: {e}", e
        except RuntimeError as e:  # its cost is metered and its work kept below, and the task goes on or fails
            logger.warning(f"The Claude session ended badly: {e}")
            run.status = "error"
            final = f"Stopped: {e}"
        changes.latest()  # what it changed after its report, or when it was stopped, stays on its branch too
    else:
        # A task cancelled while its server loads frees its agent at once, rather than when the server is up.
        def cancelled() -> bool:
            return bool(client.get(f"/api/tasks/{task_id}")["status"] != "working")

        try:
            chat = connect(config, model_name, effort, run, store, cancelled, lambda: taken(client))
            final = Agent(run, chat, tools, store, settings, before_turn=beat).execute()
        except Aborted as e:  # nothing to report: it goes on to the cleanup below
            logger.info(f"Task {task_ref(task_id)} ended before its first turn: {e}")
            final = ""
        except GatewayError as e:  # no key, no tunnel, or no answer: the task goes on or fails, as a stopped one
            logger.warning(f"The CERN AI Gateway cannot be used: {e}")
            run.status = "error"
            final = f"Stopped: {e}"
            failing = model_name if isinstance(e, ModelFailing) else ""
    if met is not None:  # no report: its runner tells the daemon, which keeps the login off until the limit resets
        beat(run)  # meters its last turn
        if temporary is not None:
            drop(checkout, temporary)
        tell(met)
        logger.info(f"Task {task_ref(task_id)} ended at the usage limit of its Claude login: it starts again later")
        return LIMIT_EXIT
    # A Claude session reports through the MCP server of the board, and a cancelled task reports nothing.
    if tools.reported is None and client.get(f"/api/tasks/{task_id}")["status"] == "working":
        # The model ended without the report tool: its last reply is the report.
        title = next((line for line in final.splitlines() if line.strip()), "Report").strip()[:100]
        line = changes.for_report() or ""
        limit = config.swarm.body_chars
        body = f"{final[: limit - len(line) - 2]}\n\n{line}".strip()  # the line of the changes fits in
        finished = run.status == "done"  # else it was stopped, or ran out of turns, context, budget or money
        # Unfinished, the next run goes on from its branch, up to max_runs.
        fields: dict[str, Any] = {
            "outcome": "done" if finished else "blocked", "title": title, "body": body, "stopped": not finished,
        }  # fmt: skip
        if failing:  # the hub tells the Admin of a model that keeps failing
            fields["failing"] = failing
        # Made for it, the report goes in even while messages wait for its answer.
        tools.reported = client.post("/api/report", {**fields, "task": task_id, "fallback": True})["post"]
    try:  # what its result rests on, measured: the files changed and the commands run
        client.post("/api/evidence", {"task": task_id, "files": changes.files(), "commands": run.commands()})
    except HubError as e:
        logger.info(f"The evidence of task {task_ref(task_id)} did not go in: {e}")
    beat(run)  # a heartbeat comes before each turn, this one meters the last
    if temporary is not None:
        changes.latest()  # its work stays on its branch, where a retry finds it
        drop(checkout, temporary)
    logger.info(f"Task {task_ref(task_id)} ended: {run.status}, {run.turns} turns")
    return 0


def main(argv: list[str]) -> int:
    """Run one task: `argv` is the swarm directory, the task, the model and the config file."""
    setup_logging(logging.INFO)
    directory, task_id, model_name, config_file = Path(argv[0]), int(argv[1]), argv[2], Path(argv[3])
    config = load_config(config_file, files_of(directory))  # the crew and skills of this swarm
    client = api_client(directory, os.environ["F9_AI_TOKEN"])
    return work(config, directory, client, task_id, model_name)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
