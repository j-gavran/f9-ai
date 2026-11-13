import json
import subprocess
from pathlib import Path

import pytest
from test_crew import ROLES, make_swarm
from test_shared_work import Script, call, git, work
from test_teamwork import Direct

from f9_swarm.cli.swarm import show_diff
from f9_swarm.swarm import member
from f9_swarm.swarm.admin import briefing
from f9_swarm.swarm.branches import (
    CONFLICT,
    branch_of,
    integration_tree,
    merge,
    merged,
    remove_worktrees,
    tree_of,
    worktree,
)
from f9_swarm.swarm.powers import Actor

ADMIN = Actor("admin", "admin")
START = "x = 1\ny = 1\n"


@pytest.fixture
def team(config_file, tmp_path, monkeypatch):
    """Return a hub whose workers change files in a git repository, with its integration branch."""
    hub = make_team(config_file, tmp_path, monkeypatch)
    yield hub
    hub.board.close()


def make_team(config_file, tmp_path, monkeypatch, roles=None, roster=None):
    """Return a hub whose workers change files in a git repository, with its integration branch, and the agents
    of `roles` and `roster` besides.
    """
    worker = {"mode": "write", "task_tokens": 100_000, "task_minutes": 30, "max_turns": 6}
    roles = {**ROLES, "worker": worker, **(roles or {})}
    hub = make_swarm(
        config_file, tmp_path, monkeypatch, roles, {"worker": ("m", 2), "reviewer": ("small", 1), **(roster or {})}
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "calc.py").write_text(START)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "Start")
    hub.board.set("workdir", str(repo))
    hub.start_integration()
    return hub


def repo_of(hub):
    return Path(hub.board.get("workdir"))


def change(hub, monkeypatch, title, path, content, after=()):
    """Have a worker do a task that writes `content` to `path`; return the task and its conclusion."""
    task = hub.add_task(ADMIN, {"title": title, "role": "worker", "after": list(after)})
    work(
        hub, monkeypatch, task,
        call("write_file", path=path, content=content),
        call("report", outcome="done", title=title, body="Done."),
    )  # fmt: skip
    return task, hub.board.get_task(task)["result"]


def accept(hub, post):
    hub.decide(ADMIN, {"posts": [post], "verdict": "accepted", "reason": "Checked."})


def run_of(hub, task):
    return json.loads((hub.directory / "runs" / f"{hub.board.get_task(task)['run']}.json").read_text())


def test_accepted_work_goes_on_the_integration_branch_where_new_work_starts(team, monkeypatch, capsys):
    hub = team
    repo = repo_of(hub)
    integration = hub.board.get("integration")
    assert integration == f"swarm/{hub.directory.name}/integration" == hub.state()["integration"]
    first, conclusion = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    assert git(repo, "show", f"{integration}:calc.py") == START  # not before the Admin accepts it
    accept(hub, conclusion)
    assert git(repo, "show", f"{integration}:calc.py") == "x = 2\ny = 1\n"
    assert git(repo, "log", "-1", "--format=%s", integration).strip() == f"Accepted #{conclusion}: Make x two"
    assert (repo / "calc.py").read_text() == START and git(repo, "branch", "--show-current").strip() == "main"
    # New work starts from the accepted work, and a task that only reads reads it.
    second, _ = change(hub, monkeypatch, "Add z", "z.py", "z = 1\n")
    second_branch = branch_of(repo, hub.directory, hub.board.get_task(second))
    assert git(repo, "show", f"{second_branch}:calc.py") == "x = 2\ny = 1\n"  # it started from the accepted work
    assert not tree_of(hub.directory, hub.board.get_task(second)).exists()  # its worktree went with its task
    accept(hub, hub.board.get_task(second)["result"])
    assert git(repo, "show", f"{integration}:z.py") == "z = 1\n"
    assert (integration_tree(hub.directory) / "z.py").read_text() == "z = 1\n"  # its worktree follows
    assert f"The accepted work is on the branch `{integration}` of {repo}." in hub.report()
    assert f"Accepted work: on the integration branch {integration}, checked out in" in briefing(hub.crew)
    ground = f"The crew works on {repo}: 2 file(s), at its top calc.py, z.py. The files tool lists its folders."
    assert ground in briefing(hub.crew)  # the accepted work, as the first wake reads it
    # Once merged, the diff of a task is still what it changed.
    assert show_diff(Direct(hub, ADMIN), hub.directory, first) == 0
    out = capsys.readouterr().out
    assert "+x = 2" in out and "z.py" not in out


def test_the_tasks_that_only_read_work_on_the_integration_branch(team, monkeypatch):
    hub = team
    hub.crew.hire("admin", "worker", "m", name="busy-1")
    round_task = hub.board.add_task(
        "hub", "Vote on and answer the new posts of others", "- #1", role="worker", priority=3, kind="discuss",
        assignee="busy-1",
    )  # fmt: skip
    hub.crew.schedule()
    monkeypatch.setattr(member, "connect", lambda *args: Script(call("report", body="Nothing to vote on.")))
    assert member.work(hub.config, hub.directory, Direct(hub, Actor("busy-1", "member")), round_task, "m") == 0
    run = run_of(hub, round_task)
    assert (run["workdir"], run["mode"]) == (str(integration_tree(hub.directory)), "read")
    # An agent that writes reads there too, on a task that is not its own work.
    rollup = hub.board.add_task("hub", "Roll up s1", role="worker", kind="rollup", subforum="s1")
    hub.crew.schedule()
    agent = Actor(hub.board.get_task(rollup)["assignee"], "member")
    report = call("report", outcome="done", title="Rolled up", body="Nothing yet.")
    monkeypatch.setattr(member, "connect", lambda *args: Script(report))
    assert member.work(hub.config, hub.directory, Direct(hub, agent), rollup, "m") == 0
    run = run_of(hub, rollup)
    assert (run["workdir"], run["mode"]) == (str(integration_tree(hub.directory)), "read")


def test_work_that_conflicts_becomes_a_task_that_merges_it(team, monkeypatch):
    hub = team
    repo = repo_of(hub)
    integration = hub.board.get("integration")
    _, two = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    three_task, three = change(hub, monkeypatch, "Make x three", "calc.py", "x = 3\ny = 1\n")
    accept(hub, two)
    accept(hub, three)  # its branch conflicts with the accepted two
    assert git(repo, "show", f"{integration}:calc.py") == "x = 2\ny = 1\n"
    assert git(integration_tree(hub.directory), "status", "--porcelain") == ""  # no merge left half done
    branch = branch_of(repo, hub.directory, hub.board.get_task(three_task))
    found = [task for task in hub.board.tasks("open") if task["title"].startswith(f"Merge the work of #{three}")]
    assert len(found) == 1 and found[0]["priority"] == 1 and f"`git merge {branch}`" in found[0]["detail"]
    # Its agent merges in a worktree that starts from the integration branch, resolves, and reports.
    hub.crew.schedule()
    task = hub.board.get_task(found[0]["id"])
    path, _ = worktree(repo, hub.directory, task, task["assignee"])
    assert (path / "calc.py").read_text() == "x = 2\ny = 1\n"
    clash = subprocess.run(["git", "-C", str(path), "merge", branch], capture_output=True, text=True)
    assert clash.returncode != 0 and "CONFLICT" in clash.stdout
    (path / "calc.py").write_text("x = 5\ny = 1\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "--no-edit")
    done = hub.crew.report(
        Actor(task["assignee"], "member"), {"task": task["id"], "outcome": "done", "title": "Merged", "body": "x = 5"},
        hub.post,
    )  # fmt: skip
    accept(hub, done["post"])
    assert git(repo, "show", f"{integration}:calc.py") == "x = 5\ny = 1\n"
    assert merged(repo, branch, integration)


def test_a_task_that_builds_on_others_starts_with_their_work(team, monkeypatch):
    hub = team
    two_task, _ = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    z_task, _ = change(hub, monkeypatch, "Add z", "z.py", "z = 1\n")
    both = hub.add_task(ADMIN, {"title": "Check x and z", "role": "worker", "after": [two_task, z_task]})
    work(hub, monkeypatch, both, call("report", outcome="done", title="Both there", body="Read them."))
    both_branch = branch_of(repo_of(hub), hub.directory, hub.board.get_task(both))
    assert git(repo_of(hub), "show", f"{both_branch}:calc.py") == "x = 2\ny = 1\n"
    assert git(repo_of(hub), "show", f"{both_branch}:z.py") == "z = 1\n"
    assert (
        f"Task t{both}: Check x and z\n\nYour working directory has the work of task t{two_task}, t{z_task} merged in."
        in run_of(hub, both)["messages"][1]["content"]
    )
    # Work that conflicts is left to the agent, with what to run.
    seven_task, _ = change(hub, monkeypatch, "Make x seven", "calc.py", "x = 7\ny = 1\n")
    clash = hub.add_task(ADMIN, {"title": "Check x", "role": "worker", "after": [two_task, seven_task]})
    work(hub, monkeypatch, clash, call("report", outcome="done", title="Checked", body="x"))
    seven = branch_of(repo_of(hub), hub.directory, hub.board.get_task(seven_task))
    assert (
        f"Your working directory has the work of task t{two_task} merged in. Merging the work of others "
        f"conflicted: run `git merge {seven}` (task t{seven_task}) and resolve the conflicts."
    ) in run_of(hub, clash)["messages"][1]["content"]


def test_an_accepted_roll_up_brings_in_the_work_of_its_subforum(team, monkeypatch):
    hub = team
    repo = repo_of(hub)
    parts = []
    for title, path, content in (("Make x two", "calc.py", "x = 2\ny = 1\n"), ("Add z", "z.py", "z = 1\n")):
        task = hub.board.add_task("admin", title, role="worker", subforum="s1")
        work(hub, monkeypatch, task, call("write_file", path=path, content=content),
             call("report", outcome="done", title=title, body="Done."))  # fmt: skip
        parts.append(hub.board.get_task(task)["result"])
    rollup = hub.board.add_task("hub", "Roll up s1", role="worker", kind="rollup", subforum="s1")
    hub.crew.schedule()
    lead = Actor(hub.board.get_task(rollup)["assignee"], "member")
    done = hub.crew.report(
        lead, {"task": rollup, "outcome": "done", "title": "x is two, z is one", "body": "Both.", "refs": parts},
        hub.post,
    )  # fmt: skip
    accept(hub, done["post"])
    integration = hub.board.get("integration")
    assert git(repo, "show", f"{integration}:calc.py") == "x = 2\ny = 1\n"
    assert git(repo, "show", f"{integration}:z.py") == "z = 1\n"


def test_a_resumed_swarm_goes_on_with_its_integration_branch(team, monkeypatch):
    hub = team
    _, conclusion = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    accept(hub, conclusion)
    remove_worktrees(repo_of(hub), hub.directory)  # as when the swarm stopped
    assert not integration_tree(hub.directory).exists()
    hub.start_integration()
    assert (integration_tree(hub.directory) / "calc.py").read_text() == "x = 2\ny = 1\n"


def test_a_swarm_outside_git_has_no_integration_branch(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("m", 1)})
    try:
        hub.start_integration()
        assert hub.state()["integration"] == "" and not integration_tree(hub.directory).exists()
    finally:
        hub.board.close()


def test_a_worktree_lasts_as_long_as_its_task(team, monkeypatch):
    hub = team
    repo = repo_of(hub)
    task, conclusion = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    work = hub.board.get_task(task)
    assert not tree_of(hub.directory, work).exists()  # its work is on its branch
    # The review reads that work in a checkout of its own, gone when the review ends.
    assert hub.checker.step()  # the hub's check of the work comes first
    review = next(t for t in hub.board.tasks() if t["kind"] == "review" and t["post"] == conclusion)
    hub.crew.schedule()
    reviewer = hub.board.get_task(review["id"])["assignee"]
    verdict = call("report", verdict="endorse", title="Holds", body="calc.py sets x = 2.")
    monkeypatch.setattr(member, "connect", lambda *args: Script(verdict))
    assert member.work(hub.config, hub.directory, Direct(hub, Actor(reviewer, "member")), review["id"], "small") == 0
    run = run_of(hub, review["id"])
    assert run["workdir"] == str(hub.directory / "worktrees" / f"r{review['id']}")
    assert not (hub.directory / "worktrees" / f"r{review['id']}").exists()
    # A fix of the work goes on with its branch, in a worktree made again from it.
    fix = {"id": 99, "kind": "revise", "parent": task, "title": "Fix x"}
    path, branch = worktree(repo, hub.directory, fix, "worker-2")
    assert branch == branch_of(repo, hub.directory, work) and (path / "calc.py").read_text() == "x = 2\ny = 1\n"


def test_what_a_worktree_holds_when_the_swarm_stops_stays_on_its_branch(team):
    hub = team
    repo = repo_of(hub)
    task = {"id": 7, "kind": "work", "title": "Make y two", "parent": None}
    path, branch = worktree(repo, hub.directory, task, "worker-1")
    (path / "calc.py").write_text("x = 1\ny = 2\n")  # its agent was stopped before it reported
    remove_worktrees(repo, hub.directory)
    assert not path.exists()
    assert git(repo, "show", f"{branch}:calc.py") == "x = 1\ny = 2\n"
    assert git(repo, "log", "-1", "--format=%s", branch).strip() == "Task t7: unfinished when the swarm stopped"


def test_changes_made_in_the_worktree_of_the_integration_branch_are_kept_and_undone_before_a_merge(team, monkeypatch):
    hub = team
    repo = repo_of(hub)
    tree = integration_tree(hub.directory)
    _, two = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    _, three = change(hub, monkeypatch, "Make x three", "calc.py", "x = 3\ny = 1\n")  # from the same start
    (tree / "calc.py").write_text("x = 9\ny = 1\n")  # as a script that an agent that reads ran there
    (tree / "scratch.txt").write_text("a note\n")
    branch = branch_of(repo, hub.directory, hub.board.get_task(hub.board.get_post(two)["task"]))
    said = merge(tree, branch, "x")
    assert said is not None and said != CONFLICT and "would be overwritten" in said  # no conflict: changes in the way
    accept(hub, two)
    integration = hub.board.get("integration")
    assert git(repo, "show", f"{integration}:calc.py") == "x = 2\ny = 1\n"  # merged all the same
    assert git(tree, "status", "--porcelain") == ""
    [saved] = (hub.directory / "integration-changes").glob("*.patch")
    assert "x = 9" in saved.read_text() and "scratch.txt" in saved.read_text()  # kept
    assert not [task for task in hub.board.tasks("open") if task["title"].startswith("Merge the work of")]
    three_branch = branch_of(repo, hub.directory, hub.board.get_task(hub.board.get_post(three)["task"]))
    assert merge(tree, three_branch, "x") == CONFLICT and git(tree, "status", "--porcelain") == ""  # undone
