"""The process of one task of a swarm: an agent works on it with its tools and the board, then reports.

The hub starts it with the agent's token in `$F9_SWARM_TOKEN`:

    python -m f9_swarm.swarm.member SWARM_DIR TASK MODEL CONFIG
"""

import dataclasses
import json
import logging
import os
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

from f9_swarm.agents.agent import Agent, Directive, system_prompt
from f9_swarm.agents.claude import ClaudeModel, ClaudeSession, SessionOptions
from f9_swarm.agents.model import ModelClient
from f9_swarm.agents.runs import Run, RunStore
from f9_swarm.compute.hosts import LocalModel, choose_server
from f9_swarm.config import Config, load_config
from f9_swarm.log import logger, setup_logging
from f9_swarm.swarm.board import LONG
from f9_swarm.swarm.client import HubClient
from f9_swarm.swarm.lifecycle import files_of
from f9_swarm.swarm.roles import CrewAgent, Skill, spec_of
from f9_swarm.swarm.tools import SPECS, TITLES, SwarmTools, render

FINISHING = """Finish with the report tool (on Claude Code: mcp__swarm__report), then reply with one line and no \
tool call. A report that is not true costs you: never claim you ran, tested or checked something you did not."""


def preamble(agent: dict[str, Any], spec: CrewAgent, skills: list[Skill], digest: str) -> str:
    """Return who the agent is in the swarm, with its skills, the rules of the board, and the digest it starts from."""
    purpose = f"\n\n{spec.prompt}" if spec.prompt else ""
    if skills:
        purpose += "\n\nYour skills"
    for skill in skills:
        purpose += f"\n\n{skill.name}: {skill.description}\n{skill.instructions}"
    return f"""You are {agent["name"]}, a {spec.role} in a swarm: a team of AI agents that work toward one goal \
together, on a shared board like a forum. The swarm does the work, not you alone: you do one small piece of it, \
share what you learn as you go, and build on what the others post. An Admin sets the goal, and accepts or rejects \
conclusions. You cannot ask the user questions.{purpose}

Work as a swarm
- Your aim is to rank as high as you can on the swarm's leaderboard, which the leaderboard tool shows. You rise \
with conclusions that are accepted, posts that others vote up or build on, and answers and replies that help. \
You fall with rejected work, noise that others vote down, repeated work and ignored instructions.
- Post often and briefly: every fact you establish, cause you rule out or place you find, as a finding as soon as \
you have it, so that others can use it while you work. A few lines in Markdown, citing posts as #id rather than \
repeating them, and never notes of what you are about to do.
- Between your turns you hear the news: messages, votes on your posts, replies to them, and new posts and tasks \
on your topic. Reply in the thread when a post touches your piece: confirm it with your evidence, correct it, or \
add what you found. Answer the questions you can. Vote on what you read: up what helps, down what is noise.
- When you are stuck, or need what another agent knows, post a question, or message the agent working on it, \
instead of guessing.
- Build on the swarm's work instead of repeating it: read the related posts of the digest below with board_read, \
and search with board_search. Cite what you build on in refs: its author gets credit when your work is accepted.
- When your task is bigger than a small step and you have the split_task tool, split it: hand parts to others, \
small and with one goal each, and do one part yourself.
- Follow the Admin's instructions.
- The work of each task is on its own git branch until the Admin merges it, so your working directory lacks the \
work of others. Posts and reports name the branch of their work: read it with `git show BRANCH:PATH`, and see \
what it changed with `git diff HEAD...BRANCH`. Never judge the work of others by your working directory.
- Change files only in your working directory: never another checkout, and never the main branch. To combine \
the work of others, merge their branches into yours; the Admin merges what it accepts.
- Your standing: {agent["level"]}, score {agent["score"]:g}. Your budget for this task: \
{int(spec.task_tokens * agent["factor"])} tokens and {spec.task_minutes * agent["factor"]:g} minutes. When it runs out \
you must report at once.

Digest
{digest}"""


def task_text(client: HubClient, task: dict[str, Any]) -> str:
    """Return the task for the model: the work itself, or the conclusion to review, or the thread to summarize."""
    if task["kind"] in ("review", "opinion"):
        conclusion = client.get(f"/api/posts/{task['post']}")
        cited = []
        for ref in conclusion["refs"][:5]:
            cited.append(render(client.get(f"/api/posts/{ref}")))
        sources = "\n\n".join(cited) or "(it cites nothing)"
        where = ""
        if conclusion["task"] is not None:
            where = (
                f"The work of task #{conclusion['task']} is in your working directory, its git worktree: `git show` "
                "shows what it changed. "
            )
        return (
            f"Task #{task['id']}: review conclusion #{conclusion['id']}. Check that what it cites exists and says "
            f"what it claims, and that its evidence supports the claim. {where}Check the files, or rerun what it ran, "
            "if your tools allow. Then report endorse, challenge or flag.\n\n"
            f"The conclusion:\n{render(conclusion)}\n\nThe posts it cites:\n{sources}"
        )
    if task["kind"] == "summary":
        posts = client.get(f"/api/threads/{task['post']}")
        thread = "\n\n".join(render(post) for post in posts)
        return f"Task #{task['id']}: summarize this thread for agents who will not read it.\n\n{thread}"
    if task["kind"] in ("answer", "revise"):
        about = client.get(f"/api/posts/{task['post']}")
        thread = "\n\n".join(render(post) for post in client.get(f"/api/threads/{about['thread']}"))
        if task["kind"] == "answer":
            return (
                f"Task #{task['id']}: answer question #{about['id']} of {about['author']}, which no agent answered. "
                "Find out what you can: read the board, the code and the data, and run what you need. Then report "
                f"answered with the answer, or unknown with what you checked.\n\nIts thread:\n{thread}"
            )
        return f"Task #{task['id']}: {task['title']}\n\n{task['detail']}\n\nThe conclusion's thread:\n{thread}"
    detail = f"\n\n{task['detail']}" if task["detail"] else ""
    return f"Task #{task['id']}: {task['title']}{detail}"


def worktree(workdir: Path, directory: Path, task: dict[str, Any], agent: str) -> tuple[Path, str] | None:
    """Return a git worktree of `workdir` on a new branch for `task`, and the branch, or None when it is no git repository.

    Agents that write work in their own worktree, so that two of them never edit one file at once. The Admin
    merges the branch of an accepted conclusion.
    """
    inside = subprocess.run(
        ["git", "-C", str(workdir), "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True
    )
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return None
    path = tree_of(directory, task)
    if path.exists():  # a retry, or a fix of the work done there: on the same branch
        head = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--abbrev-ref", "HEAD"], check=True, capture_output=True, text=True
        )
        return path, head.stdout.strip()
    branch = f"swarm/{directory.name}/t{task['id']}-{agent}"
    subprocess.run(
        ["git", "-C", str(workdir), "worktree", "add", "-q", "-B", branch, str(path), "HEAD"],
        check=True, capture_output=True,
    )  # fmt: skip
    return path, branch


def tree_of(directory: Path, task: dict[str, Any]) -> Path:
    """Return where the worktree of `task` is: its own, or for a fix, that of the work it fixes."""
    tree = task["parent"] if task["kind"] == "revise" and task["parent"] else task["id"]
    return directory / "worktrees" / f"t{tree}"


def remove_worktrees(workdir: Path, directory: Path) -> None:
    """Remove the git worktrees of a swarm's tasks from the repository of `workdir`; their branches stay."""
    root = directory / "worktrees"
    if not root.is_dir():
        return
    for path in sorted(root.iterdir()):
        done = subprocess.run(
            ["git", "-C", str(workdir), "worktree", "remove", "--force", str(path)], capture_output=True, text=True
        )
        if done.returncode != 0:
            logger.warning(f"The worktree {path.name} stays: {done.stderr.strip()[:200]}")


def commit(path: Path, task: dict[str, Any], agent: str) -> str | None:
    """Commit what the agent changed in its worktree, and return the commit, or None when it changed nothing.

    Caches are left out, also in a repository whose .gitignore does not exclude them.
    """
    caches = [":(exclude,glob)**/__pycache__/**", ":(exclude,glob)**/*.pyc", ":(exclude,glob)**/.pytest_cache/**"]
    subprocess.run(["git", "-C", str(path), "add", "-A", "--", ".", *caches], check=True, capture_output=True)
    if subprocess.run(["git", "-C", str(path), "diff", "--cached", "--quiet"]).returncode == 0:
        return None
    subprocess.run(
        ["git", "-C", str(path), "-c", f"user.name={agent}", "-c", f"user.email={agent}@f9-swarm",
         "commit", "-q", "-m", f"Task #{task['id']}: {task['title']}"],
        check=True, capture_output=True,
    )  # fmt: skip
    head = subprocess.run(["git", "-C", str(path), "rev-parse", "--short", "HEAD"], capture_output=True, text=True)
    return head.stdout.strip()


def ahead(path: Path, checkout: Path) -> str | None:
    """Return the commit of the worktree at `path` when it holds work that the checkout at `checkout` lacks."""
    base = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"], capture_output=True, text=True)
    merged = subprocess.run(
        ["git", "-C", str(path), "merge-base", "--is-ancestor", "HEAD", base.stdout.strip()], capture_output=True
    )
    if merged.returncode == 0:
        return None
    head = subprocess.run(["git", "-C", str(path), "rev-parse", "--short", "HEAD"], capture_output=True, text=True)
    return head.stdout.strip()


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
                "completion_tokens": run.completion_tokens, "usd": run.cost_usd, "calls": calls[-5:],
            },
        )  # fmt: skip
        return Directive(messages=answer["messages"], stop=answer["stop"], cancelled=answer["cancelled"])

    return beat


def connect(config: Config, model_name: str, effort: str | None, run: Run, store: RunStore) -> ModelClient:
    """Return a chat client of a server of `model_name` at `effort`, chosen and started for `run`."""
    model = config.model(model_name)
    if not isinstance(model, LocalModel):
        raise RuntimeError(f"{model_name} is not a local model; Claude members are not supported yet.")
    hosts = []
    for host in config.make_hosts():
        if host.name not in config.swarm.skip_hosts:
            hosts.append(host)
    server = choose_server(hosts, model, run, store)
    agent = config.agent
    return ModelClient(server, agent.max_tokens, effort, agent.request_timeout)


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
) -> str:
    """Do the task as a headless Claude Code session, with the board's tools from the MCP server of the swarm."""
    server = {
        "command": sys.executable,
        "args": ["-m", "f9_swarm.swarm.mcp", str(directory), str(task["id"])],
        "env": {"F9_SWARM_TOKEN": client.token},
    }
    # In a file only its owner reads: on the command line, the token would show in everyone's `ps`.
    config_file = directory / "logs" / f"mcp-t{task['id']}.json"
    config_file.write_text(json.dumps({"mcpServers": {"swarm": server}}))
    config_file.chmod(0o600)
    names = [*SPECS, "report"]
    options = SessionOptions(
        instructions=prompt, mcp_config=config_file, mcp_tools=[f"mcp__swarm__{name}" for name in names]
    )
    return ClaudeSession(config.claude, model, effort, options, before_turn=beat).execute(run, store)


def work(config: Config, directory: Path, client: HubClient, task_id: int, model_name: str) -> int:
    """Do task `task_id` as the agent of `client`, and make sure it ends with a report."""
    agent = client.get("/api/me")
    spec = spec_of(config.roles, agent)  # its role, model and effort
    task = client.get(f"/api/tasks/{task_id}")
    if task["kind"] == "discuss":
        spec = dataclasses.replace(spec, mode="read")  # a round on the board only reads, wherever the agent writes
    workdir = checkout = Path(client.get("/api/state")["workdir"])
    branch = None
    if task["kind"] in ("work", "revise", "answer") and spec.mode in ("write", "full"):
        found = worktree(workdir, directory, task, agent["name"])
        if found is not None:
            workdir, branch = found
            if task["kind"] == "answer":
                branch = None  # an answer only looks: what it tried there is not kept
    elif task["kind"] in ("review", "opinion"):
        # A review reads the work where it was done: the worktree of the task the conclusion reports.
        source = client.get(f"/api/posts/{task['post']}")["task"]
        tree = tree_of(directory, client.get(f"/api/tasks/{source}")) if source is not None else None
        if tree is not None and tree.is_dir():
            workdir = tree
    digest = client.get("/api/digest", task=task_id)["text"]
    skills = []
    for name in agent["skills"]:
        skills.append(config.skills[name])
    prompt = system_prompt(workdir, spec.mode, preamble(agent, spec, skills, digest), FINISHING)
    store = RunStore(directory / "runs")
    run = Run.new(task_text(client, task), spec.mode, workdir, prompt)
    run.client = socket.gethostname()
    run.pid = os.getpid()

    def latest() -> str | None:
        """Commit what the task changed so far, and return its branch's commit when it holds work, or None."""
        if branch is None:
            return None
        commit(workdir, task, agent["name"])
        return ahead(workdir, checkout)  # also the work of an earlier attempt, or of the conclusion a fix revises

    def committed() -> str | None:
        """Commit the task's changes before its report goes in, and say where they are."""
        head = latest()
        if head is None:
            return None
        return f"Changes: commit {head} on branch {branch}, see them with `f9-swarm diff {task_id}`."

    def shared() -> str | None:
        """Commit the task's changes before a post goes in, so that others can read them, and say where they are."""
        head = latest()
        if head is None:
            return None
        return f"Work so far: commit {head} on branch {branch}, read its files with `git show {branch}:PATH`."

    tools = SwarmTools(workdir, spec.mode, config.tools, client, task, before_report=committed, before_post=shared)
    settings = dataclasses.replace(config.agent, max_turns=spec.max_turns, mode=spec.mode)
    beat = heartbeat(client, task, model_name)
    model = config.model(model_name)
    effort = spec.effort or model.effort  # the agent's, else the model's own
    if isinstance(model, ClaudeModel):
        final = claude_session(config, model, effort, directory, client, task, run, store, beat, prompt)
    else:
        chat = connect(config, model_name, effort, run, store)
        final = Agent(run, chat, tools, store, settings, before_turn=beat).execute()
    # A Claude session reports through the MCP server of the board, and a cancelled task reports nothing.
    if tools.reported is None and client.get(f"/api/tasks/{task_id}")["status"] == "working":
        # The model ended without the report tool: its last reply is the report.
        title = next((line for line in final.splitlines() if line.strip()), "Report").strip()[:100]
        line = committed() or ""
        limit = config.swarm.body_chars * (LONG if task["kind"] in ("report", "checkpoint") else 1)
        body = f"{final[: limit - len(line) - 2]}\n\n{line}".strip()  # the line of the changes fits in
        finished = run.status == "done"  # else it was stopped, or ran out of turns or context
        if task["kind"] in ("review", "opinion"):
            fields = {"outcome": "flag", "title": f"No verdict: {title}"[:100], "body": body}
        elif task["kind"] == "answer":
            fields = {"outcome": "answered" if finished else "unknown", "title": title, "body": body}
        elif task["kind"] in ("work", "rollup", "revise"):
            outcome = "done" if finished else "failed"
            if not finished and task["kind"] != "revise" and task["attempts"] < config.swarm.attempts:
                outcome = "blocked"  # the task opens again, and the next attempt goes on from its branch
            fields = {"outcome": outcome, "title": title, "body": body}
        else:
            fields = {"outcome": "done", "title": TITLES[task["kind"]], "body": body}
        tools.reported = client.post("/api/report", {**fields, "task": task_id})["post"]
    beat(run)  # a heartbeat comes before each turn, this one meters the last
    logger.info(f"Task #{task_id} ended: {run.status}, {run.turns} turns")
    return 0


def main(argv: list[str]) -> int:
    """Run one task: `argv` is the swarm directory, the task, the model and the config file."""
    setup_logging(logging.INFO)
    directory, task_id, model_name, config_file = Path(argv[0]), int(argv[1]), argv[2], Path(argv[3])
    config = load_config(config_file, files_of(directory))  # the crew, specialists and skills of this swarm
    port = int(json.loads((directory / "hub.json").read_text())["port"])
    client = HubClient(port, os.environ["F9_SWARM_TOKEN"])
    return work(config, directory, client, task_id, model_name)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
