import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_crew import ROLES, add_task, end_processes, make_swarm
from test_teamwork import Direct

from f9_ai.agents.model import Reply, ToolCall
from f9_ai.agents.runs import Run
from f9_ai.agents.sandbox import RUN_VARIABLE, SANDBOX_VARIABLE
from f9_ai.agents.tools import ToolsConfig
from f9_ai.cli.swarm import show_diff
from f9_ai.compute import hosts
from f9_ai.config import load_config
from f9_ai.swarm import member
from f9_ai.swarm.branches import GUARDED, branch_of, commit, merge, tree_of, worktree
from f9_ai.swarm.cds import SPECS as CDS_SPECS
from f9_ai.swarm.indico import SPECS as INDICO_SPECS
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.quota import EXTRA_VARIABLE
from f9_ai.swarm.tools import SwarmTools


def git(repo, *args):
    """Run git in `repo` and return what it printed."""
    command = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def team(config_file, tmp_path, monkeypatch):
    """Return a hub whose workers change files in a git repository, its working directory."""
    roles = {**ROLES, "worker": {"mode": "write", "task_tokens": 100_000, "task_minutes": 30, "max_turns": 4}}
    hub = make_swarm(config_file, tmp_path, monkeypatch, roles, {"worker": ("m", 2), "reviewer": ("small", 1)})
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "calc.py").write_text("x = 1\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "Start")
    hub.board.set("workdir", str(repo))
    yield hub
    hub.board.close()


class Script:
    """A model that gives scripted replies, then says it is done."""

    n_ctx = 32768

    def __init__(self, *replies):
        self.replies = list(replies)

    def chat(self, messages, tools, think=True, max_tokens=None):
        return self.replies.pop(0) if self.replies else Reply(content="Done.", prompt_tokens=10)


def call(name, **arguments):
    return Reply(tool_calls=[ToolCall(f"c-{name}", name, json.dumps(arguments))], prompt_tokens=10)


def work(hub, monkeypatch, task, *replies):
    """Do `task` as its agent with a model that gives `replies`, and return the agent."""
    hub.crew.schedule()
    agent = hub.board.get_task(task)["assignee"]
    monkeypatch.setattr(member, "connect", lambda *args: Script(*replies))
    assert member.work(hub.config, hub.directory, Direct(hub, Actor(agent, "member")), task, "m") == 0
    end_processes()  # the member ends after its work
    return agent


def test_a_post_shares_the_work_so_far_on_the_task_branch(team, monkeypatch, capsys):
    hub = team
    repo = Path(hub.board.get("workdir"))
    task = add_task(hub, "Make x two")
    agent = work(
        hub, monkeypatch, task,
        call("write_file", path="calc.py", content="x = 2\n"),
        call("post", type="finding", title="x was 1 in calc.py", body="Set it to 2."),
        call("report", outcome="done", title="x is two", body="calc.py sets x = 2."),
        call("post", type="finding", title="More after the report", body="The task is over."),
    )  # fmt: skip
    assert [post["title"] for post in hub.board.posts_by(agent)] == ["x is two", "x was 1 in calc.py"]  # no more
    answer = hub.crew.heartbeat(Actor(agent, "member"), {"task": task, "attempt": 1})
    assert (answer["stop"], answer["cancelled"]) == ("Your report is in: your task is over.", True)
    branch = f"swarm/{hub.directory.name}/t{task}-{agent}"
    finding = hub.board.posts_by(agent)[1]
    head = git(repo, "rev-parse", "--short", branch).strip()
    assert finding["body"] == (
        f"Set it to 2.\n\nWork so far: commit {head} on branch {branch}, read its files with `git show {branch}:PATH`."
    )
    assert git(repo, "show", f"{branch}:calc.py") == "x = 2\n"  # committed when it posted, for all to read
    assert (repo / "calc.py").read_text() == "x = 1\n"  # the checkout of the user stays as it was
    # Nothing changed after the post: the report still names the commit of the work.
    conclusion = hub.board.get_post(hub.board.get_task(task)["result"])
    assert conclusion["body"].endswith(f"Changes: commit {head} on branch {branch}, see them with `f9-ai diff {task}`.")
    hub.board.update_task(task, assignee="worker-9")  # as after a retry: the branch keeps the first agent's name
    assert show_diff(Direct(hub, Actor("admin", "admin")), hub.directory, task) == 0
    assert "+x = 2" in capsys.readouterr().out


def test_unfinished_work_opens_again_and_the_next_run_goes_on_from_it_up_to_max_runs(team, monkeypatch):
    hub = team
    task = add_task(hub, "Make x two")
    looking = [call("list_dir") for _ in range(4)]
    agent = work(hub, monkeypatch, task, *looking, Reply(content="Half done: x is next.", prompt_tokens=10))
    found = hub.board.get_task(task)
    assert (found["status"], found["assignee"]) == ("open", None)  # its turns ran out on the first attempt
    unfinished = hub.board.get_post(found["result"])
    title = "Unfinished, its next run goes on: Half done: x is next."
    assert (unfinished["type"], unfinished["title"], unfinished["author"]) == ("finding", title, agent)
    assert [item for item in hub.board.inbox("admin") if item["kind"] == "blocker"] == []  # nothing for the Admin
    hub.crew.schedule()
    second = hub.board.get_task(task)["assignee"]
    digest = hub.crew.digest(Actor(second, "member"), task)
    assert "An earlier attempt at your task posted these" in digest
    assert f"#{unfinished['id']} [finding] {title} (by {agent})" in digest
    # On its last run, of max_runs, unfinished work fails: the third, after the one given up above.
    hub.settings.max_runs = 3
    hub.board.update_task(task, status="open", assignee=None)
    hub.board.set_task(second, None)
    end_processes()  # the second run's, given up above
    work(hub, monkeypatch, task, *looking, Reply(content="Still not done.", prompt_tokens=10))
    found = hub.board.get_task(task)
    assert (found["status"], found["attempts"], found["failures"]) == ("failed", 3, 0)
    assert hub.board.get_post(found["result"])["title"] == f"Could not finish task t{task} in 3 runs: Still not done."


def test_an_agent_hears_of_the_scratch_directory_its_runner_gave_it(team, monkeypatch, tmp_path):
    local = tmp_path / "local-scratch"  # what the runner of a shared swarm makes on its own disk
    local.mkdir()
    monkeypatch.setenv("TMPDIR", str(local))
    heard = []
    preamble = member.preamble
    monkeypatch.setattr(member, "preamble", lambda *args, **kw: heard.append((args[4], kw)) or preamble(*args, **kw))
    monkeypatch.setattr(team.config.swarm, "knowledge_dir", str(tmp_path))  # a swarm with a knowledge base
    indico = SimpleNamespace(specs=INDICO_SPECS)  # the owner of the subforum added an Indico token
    cds = SimpleNamespace(specs=CDS_SPECS)  # and their CERN login
    monkeypatch.setattr(member, "relayed", lambda client: (None, indico, None, cds))
    task = add_task(team, "Make x two")
    work(team, monkeypatch, task, call("report", outcome="done", title="x is two", body="Nothing changed."))
    said = {
        "knowledge": True, "code": False, "indico": list(INDICO_SPECS), "gitlab": [], "cds": list(CDS_SPECS),
        "freehand": False,
    }  # fmt: skip
    assert heard == [(local, said)]  # and that it has a knowledge base, Indico and CDS: a rule says so of each


def test_a_review_reads_the_work_in_a_checkout_of_its_own(team, monkeypatch):
    hub = team
    repo = Path(hub.board.get("workdir"))
    task = add_task(hub, "Make x two")
    report = call("report", outcome="done", title="x is two", body="calc.py sets x = 2.")
    agent = work(hub, monkeypatch, task, call("write_file", path="calc.py", content="x = 2\n"), report)
    conclusion = hub.board.get_task(task)["result"]
    tree, _ = worktree(repo, hub.directory, hub.board.get_task(task), agent) or (None, None)
    assert tree == tree_of(hub.directory, hub.board.get_task(task)) and tree.is_dir()  # as while its process ends
    hub.crew.schedule()
    reviews = [found for found in hub.board.tasks() if found["kind"] == "review" and found["post"] == conclusion]
    review = (
        reviews[0]
        if reviews
        else hub.board.get_task(
            hub.board.add_task("hub", f"Review #{conclusion}", role="reviewer", kind="review", post=conclusion)
        )
    )
    spec = hub.crew.spec_of("reviewer-1")
    client = Direct(hub, Actor("reviewer-1", "member"))
    path, _, _, _, temporary = member.workplace(client, hub.directory, review, "reviewer-1", spec)
    assert path == temporary == hub.directory / "worktrees" / f"r{review['id']}"  # never the work's worktree
    assert (path / "calc.py").read_text() == "x = 2\n"


def test_a_worktree_that_is_a_plain_directory_now_is_made_again_from_its_branch(team, monkeypatch):
    hub = team
    repo = Path(hub.board.get("workdir"))
    task = hub.board.get_task(add_task(hub, "Make x two"))
    path, branch = worktree(repo, hub.directory, task, "worker-1") or (None, None)
    (path / "calc.py").write_text("x = 2\n")
    commit(path, task, "worker-1")
    git(repo, "worktree", "remove", "--force", str(path))
    path.mkdir()
    (path / ".scratch-marker").write_text("an agent made this in place of its worktree\n")  # as in a live run
    again, known = worktree(repo, hub.directory, task, "worker-2") or (None, None)
    assert (again, known) == (path, branch)
    assert (
        git(path, "rev-parse", "--show-toplevel").strip() == str(path) and (path / "calc.py").read_text() == "x = 2\n"
    )


def test_a_commit_leaves_out_the_empty_files_that_claude_codes_sandbox_made(team):
    hub = team
    repo = Path(hub.board.get("workdir"))
    task = hub.board.get_task(add_task(hub, "Make x two"))
    path, _ = worktree(repo, hub.directory, task, "worker-1") or (None, None)
    for name in GUARDED:
        (path / name).touch()  # as the sandbox makes them, to mount over
    (path / "pkg").mkdir()
    (path / "pkg" / ".npmrc").touch()
    (path / "pkg" / "package.json").write_text('{"name": "pkg"}\n')  # a real one
    (path / "pkg" / "__init__.py").touch()  # empty, and work all the same
    assert commit(path, task, "worker-1") is not None
    kept = git(path, "ls-tree", "-r", "--name-only", "HEAD").split()
    assert sorted(kept) == ["calc.py", "pkg/__init__.py", "pkg/package.json"]
    task2 = hub.board.get_task(add_task(hub, "Look only"))
    path2, _ = worktree(repo, hub.directory, task2, "worker-2") or (None, None)
    (path2 / ".env").touch()
    assert commit(path2, task2, "worker-2") is None  # nothing but what the sandbox made: no work to commit


def test_the_swarm_commits_and_merges_past_the_hooks_of_the_repository(team):
    hub = team
    repo = Path(hub.board.get("workdir"))
    for hook in ("pre-commit", "pre-merge-commit", "commit-msg"):
        script = repo / ".git" / "hooks" / hook
        script.write_text("#!/bin/sh\necho 'pre-commit not found' >&2\nexit 1\n")
        script.chmod(0o755)
    task = hub.board.get_task(add_task(hub, "Make x two"))
    path, branch = worktree(repo, hub.directory, task, "worker-1") or (None, None)
    (path / "calc.py").write_text("x = 2\n")
    assert commit(path, task, "worker-1") is not None  # the hub's check holds the work to the rules instead
    git(repo, "checkout", "-q", "-b", "other")
    assert branch == branch_of(repo, hub.directory, task) and merge(repo, branch, "Take x = 2") is None
    assert (repo / "calc.py").read_text() == "x = 2\n"


def test_the_report_goes_in_when_the_turns_run_out(team, monkeypatch):
    hub = team
    task = add_task(hub, "Make x two")
    looking = [call("list_dir") for _ in range(4)]
    report = call("report", outcome="done", title="x is two", body="Checked calc.py.")
    work(hub, monkeypatch, task, *looking, report, Reply(content="Reported.", prompt_tokens=10))
    found = hub.board.get_task(task)
    assert found["status"] == "review"  # the report of the model, not one made from its last reply
    assert hub.board.get_post(found["result"])["title"] == "x is two"


def test_a_second_opinion_without_a_verdict_flags_the_conclusion(team, monkeypatch):
    hub = team
    conclusion = hub.board.post("worker-2", "conclusion", "x is two", "calc.py sets it.")
    task = hub.board.add_task(
        "hub", f"Second opinion on #{conclusion}", role="reviewer", kind="opinion", post=conclusion
    )
    hub.crew.schedule()
    agent = hub.board.get_task(task)["assignee"]
    asked = hub.board.message("worker-1", agent, "Which file did you read?")
    monkeypatch.setattr(member, "connect", lambda *args: Script(Reply(content="I cannot tell.", prompt_tokens=10)))
    assert member.work(hub.config, hub.directory, Direct(hub, Actor(agent, "member")), task, "small") == 0
    review = hub.board.get_post(hub.board.get_task(task)["result"])
    assert (review["review"], review["title"]) == ("flag", "No verdict: I cannot tell.")  # made for it all the same
    assert [message["id"] for message in hub.crew.unanswered(agent)] == [asked]  # for its next task


def test_the_digest_lists_the_work_that_waits_for_a_decision(team):
    hub = team
    waiting = hub.board.post("worker-2", "conclusion", "x is two", "Changes: commit abc on branch swarm/s/t1-w")
    accepted = hub.board.post("worker-2", "conclusion", "y is three")
    hub.board.update_post(accepted, verdict="accepted")
    task = add_task(hub, "Make x two")
    hub.crew.schedule()
    digest = hub.crew.digest(Actor(hub.board.get_task(task)["assignee"], "member"), task)
    done = digest.split("Waiting for a review or a decision")[1].split("Under way")[0]
    assert f"#{waiting} x is two (worker-2, in review)" in done and "y is three" not in done


def test_the_closing_beat_after_a_report_that_opened_the_task_again_leaves_the_next_attempt_alone(team):
    hub = team
    task = add_task(hub, "Make x two")
    hub.crew.schedule()
    first = Actor(hub.board.get_task(task)["assignee"], "member")
    beat = {"task": task, "attempt": 1, "model": "m", "run": "r1", "turns": 3, "prompt_tokens": 100}
    hub.crew.heartbeat(first, beat)
    blocked = {"task": task, "outcome": "blocked", "title": "Half done", "body": "x is next."}
    hub.crew.report(first, blocked, hub.post)
    hub.crew.schedule()
    assert hub.board.get_task(task)["attempts"] == 1  # the first attempt's process still ends: nothing starts yet
    answer = hub.crew.heartbeat(first, {**beat, "turns": 4, "prompt_tokens": 150})  # its closing beat
    assert answer == {"messages": [], "stop": None, "cancelled": False}
    end_processes()
    hub.crew.schedule()  # the next attempt starts, maybe with the same agent
    assert hub.board.get_task(task)["attempts"] == 2
    assert hub.board.get_task(task)["turns"] == 0  # the next attempt's
    assert hub.board.spend()["by_tier"][0]["input_tokens"] == 150  # each token once


def test_a_long_last_reply_still_reports_with_its_changes(team, monkeypatch):
    hub = team
    task = add_task(hub, "Make x two")
    long_reply = Reply(content="x is two. " + "y" * 5000, prompt_tokens=10)
    work(hub, monkeypatch, task, call("write_file", path="calc.py", content="x = 2\n"), long_reply)
    conclusion = hub.board.get_post(hub.board.get_task(task)["result"])
    assert len(conclusion["body"]) <= hub.settings.body_chars and "\n\nChanges: commit " in conclusion["body"]


@pytest.mark.parametrize(
    ("kind", "role_kinds", "staff"),
    [
        ("dispatch", ["dispatch", "lead"], "create_task"), ("lead", ["dispatch", "lead"], "create_task"),
        ("work", ["work"], "split_task"), ("moderate", ["decide", "moderate"], "mute"),
        ("decide", ["decide", "moderate"], "leaderboard"), ("decide", ["decide", "moderate"], "round"),
        ("reply", ["decide", "moderate"], "mute"), ("reply", ["decide", "moderate"], "leaderboard"),
    ],
)  # fmt: skip
def test_an_agent_on_claude_may_call_every_tool_its_mcp_server_offers(
    config_file, tmp_path, monkeypatch, kind, role_kinds, staff
):
    sessions = []
    servers = []

    class Session:
        def __init__(self, claude, model, effort, options, before_turn=None):
            sessions.append(options)
            servers.append(json.loads(options.mcp_config.read_text())["mcpServers"]["swarm"]["env"])

        def execute(self, run, store):
            return "Done."

    monkeypatch.setattr(member, "ClaudeSession", Session)
    monkeypatch.setenv(EXTRA_VARIABLE, "0.5")  # what the pool gave it to pay on top of the Claude subscription
    config = load_config(config_file())
    (tmp_path / "logs").mkdir()
    task = {"id": 3, "kind": kind, "role_kinds": role_kinds}  # as the hub gives it
    client = SimpleNamespace(token="not-a-token", get=lambda path: {})  # noqa: S106  the session never starts
    run = Run.new("Work.", "full", tmp_path, "Work.")
    member.claude_session(config, config.model("claude"), None, tmp_path, client, task, run, None, None, "Work.")
    offered = SwarmTools(tmp_path, "none", ToolsConfig(), client, task).schemas()  # what its MCP server serves
    assert sessions[0].mcp_tools == [f"mcp__swarm__{schema['function']['name']}" for schema in offered]
    assert f"mcp__swarm__{staff}" in sessions[0].mcp_tools and RUN_VARIABLE not in servers[0]  # its Bash runs them
    assert sessions[0].write_dirs == []  # no scratch here: it writes in its working directory alone
    assert sessions[0].extra_usd == 0.5  # and it stops itself there
    assert sessions[0].settings is None and sessions[0].sandbox is None  # a task of its own user's: unconfined
    read = Run.new("Check it.", "read", tmp_path, "Check it.")  # a review, say: its server gives it run
    member.claude_session(config, config.model("claude"), None, tmp_path, client, task, read, None, None, "Check it.")
    assert sessions[1].mcp_tools[-1] == "mcp__swarm__run" and servers[1][RUN_VARIABLE] == str(tmp_path)
    monkeypatch.setenv(SANDBOX_VARIABLE, str(tmp_path))  # on the runner of another user: its subforum's folder
    scratch = tmp_path / "scratch"
    member.claude_session(
        config, config.model("claude"), None, tmp_path, client, task, run, None, None, "Work.", None, scratch
    )
    assert sessions[2].settings is not None and sessions[2].sandbox == [str(tmp_path), str(scratch)]


def test_a_task_cancelled_while_its_server_loads_frees_its_agent_at_once(team, monkeypatch):
    hub = team
    task = add_task(hub, "Make x two")
    hub.crew.schedule()
    agent = hub.board.get_task(task)["assignee"]

    def loading(config, model_name, effort, run, store, abort, out):
        assert abort() is False  # still needed while the task works
        hub.crew.cancel(task, "hub", "A review waits for its agent.")
        assert abort() is True
        raise hosts.Aborted("Stopped waiting for m on a: the run no longer needs it.")

    monkeypatch.setattr(member, "connect", loading)
    assert member.work(hub.config, hub.directory, Direct(hub, Actor(agent, "member")), task, "m") == 0
    found = hub.board.get_task(task)
    assert (found["status"], found["result"]) == ("cancelled", None)  # nothing reported
    assert not tree_of(hub.directory, found).exists()  # its worktree is gone, as after any task
