"""The labels the swarm learns from: audits of accepted results, which a master's subagent makes on a copy of the
repository at the commit that accepted each, and what became of the accepted work in its owner's own branch.
"""

import json
import time
from pathlib import Path

import pytest
from test_daemon import ME, join, repository, runner, swarm, wait_for  # noqa: F401  the fixtures
from test_integration import ADMIN, accept, change, repo_of, team  # noqa: F401  the fixture
from test_master import call, master  # noqa: F401  the fixture
from test_shared_work import git

from f9_swarm.config import load_config
from f9_swarm.swarm.audits import (
    SETTINGS,
    AuditSettings,
    accepted_commit,
    audit_settings,
    checked_settings,
    parse_verdict,
    revision_of,
)
from f9_swarm.swarm.board import Board, BoardError
from f9_swarm.swarm.hub import route
from f9_swarm.swarm.powers import Actor, Forbidden
from f9_swarm.swarm.subagents import Subagent

VERDICT = {"task": "1", "verdict": "wrong", "what_i_ran": ["pytest -q"], "evidence": "x is two, but y broke.",
           "defect": "a regression", "who_missed_it": "inspector", "new_test": "tests/test_y.py"}  # fmt: skip


def test_an_accepted_result_is_audited_when_challenged_and_a_share_of_the_others(team, monkeypatch):  # noqa: F811
    hub = team
    hub.board.set_swarm_setting(SETTINGS, json.dumps({"on": False, "rate": 1.0}))
    _, plain = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    accept(hub, plain)
    assert hub.board.audit_of(plain) is None  # nothing is audited until the masters say
    hub.board.set_swarm_setting(SETTINGS, json.dumps({"on": True, "rate": 0.0}))
    _, second = change(hub, monkeypatch, "Make y two", "calc.py", "x = 2\ny = 2\n")
    accept(hub, second)
    assert hub.board.audit_of(second) is None  # a share of none
    _, third = change(hub, monkeypatch, "Add z", "z.py", "z = 1\n")
    hub.board.post("reviewer-1", "review", "It has no test", reply_to=third, review="challenge")
    accept(hub, third)
    assert hub.board.audit_of(third)["why"] == "challenged"  # every challenged one
    hub.board.set_swarm_setting(SETTINGS, json.dumps({"on": True, "rate": 1.0}))
    _, fourth = change(hub, monkeypatch, "Add w", "w.py", "w = 1\n")
    accept(hub, fourth)
    audit = hub.board.audit_of(fourth)
    assert (audit["why"], audit["status"], audit["forum"]) == ("sampled", "queued", hub.board.forum)
    assert hub.board.add_audit(fourth, None, "backfill") is None  # once a result
    # It is audited where the integration branch took it.
    repo, integration = repo_of(hub), hub.board.get("integration")
    merge = git(repo, "rev-parse", integration).strip()
    assert accepted_commit(repo, integration, fourth) == merge and accepted_commit(repo, integration, 99) is None
    assert revision_of(repo, integration, fourth, None) == (merge, f"{merge}^1")
    git(repo, "branch", "unmerged", integration)
    git(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "Elsewhere")
    head = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "update-ref", "refs/heads/unmerged", head)
    assert revision_of(repo, integration, 99, "unmerged")[0] == head  # never merged as it was: its branch
    assert revision_of(repo, integration, 99, None) is None


def test_an_auditors_verdict_is_the_json_its_answer_ends_with_and_checked():
    text = (
        "I ran it {twice}.\n```json\n"
        '{"task": "3", "verdict": "partly", "what_i_ran": ["pytest -q", 5], "evidence": "Half {of it}.",'
        ' "defect": "an edge case", "who_missed_it": "nobody", "new_test": null}\n```'
    )
    assert parse_verdict(text) == {
        "verdict": "partly", "what_i_ran": ["pytest -q", "5"], "evidence": "Half {of it}.", "defect": "an edge case",
        "who_missed_it": None, "new_test": None,
    }  # fmt: skip
    assert parse_verdict('{"verdict": "maybe"}') is None and parse_verdict("No verdict.") is None


def test_the_masters_set_the_audits_over_the_defaults_of_the_config(config_file, tmp_path):
    config = load_config(config_file(optimize={"audit_model": "claude", "audit_effort": "max"}))
    board = Board(tmp_path / "board.db")
    found = audit_settings(board, config)
    assert found == AuditSettings(model="claude", challenged_model="claude", effort="max")  # off until they say
    changed = checked_settings({"on": True, "rate": 0.25, "at_once": 3, "challenged_model": "m"}, config, found)
    assert (changed.on, changed.rate, changed.at_once, changed.challenged_model) == (True, 0.25, 3, "m")
    for wrong in ({"model": "nope"}, {"rate": 2}, {"on": "yes"}, {"effort": "huge"}, {"at_once": "many"}):
        with pytest.raises(BoardError):
            checked_settings(wrong, config, found)
    with pytest.raises(ValueError, match=r"optimize\.audit_model"):
        load_config(config_file(optimize={"audit_model": "nope"}))
    board.close()


def test_the_owner_says_what_became_of_the_accepted_work_in_their_own_branch(team, monkeypatch):  # noqa: F811
    hub = team
    first, post = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    accept(hub, post)
    second, other = change(hub, monkeypatch, "Add z", "z.py", "z = 1\n")
    accept(hub, other)
    change(hub, monkeypatch, "Add w", "w.py", "w = 1\n")  # not accepted: nothing to merge
    owner = Actor("ann", "user")
    seen = route(hub, owner, "GET", "/api/merges", {}, {})
    assert [(task["id"], task["accepted_post"], task["merge"]) for task in seen["tasks"]] == [
        (first, post, ""), (second, other, ""),
    ]  # fmt: skip
    assert seen["editable"] and not route(hub, Actor("viewer", "viewer"), "GET", "/api/merges", {}, {})["editable"]
    said = route(hub, owner, "POST", "/api/merges", {}, {"outcomes": {str(first): "merged", f"t{second}": "partly"}})
    assert [task["merge"] for task in said["tasks"]] == ["merged", "partly"]
    assert hub.board.merge_counts() == {"merged": 1, "partly": 1}
    with pytest.raises(Forbidden):  # the Admin, of all, does not label the work it accepted
        route(hub, ADMIN, "POST", "/api/merges", {}, {"outcomes": {str(first): "not_merged"}})
    for wrong in ({str(first): "kept"}, {"99": "merged"}, {"x": "merged"}):
        with pytest.raises(BoardError):
            route(hub, owner, "POST", "/api/merges", {}, {"outcomes": wrong})
    assert hub.board.get_task(first)["merge"] == "merged"
    with pytest.raises(BoardError):
        hub.board.update_task(first, merge="kept")


def accepted_result(daemon, forum, tmp_path, title="Make x two"):
    """Have worker-1, on Claude, do task `title` of `forum` on a branch of its own, and accept its conclusion; return
    the task and the conclusion.
    """
    board = daemon.board.scope(forum)
    hub = daemon.hubs[forum]
    repo = Path(board.get("workdir"))
    task = board.add_task("admin", title, "Make x two in calc.py.", role="worker")
    board.update_task(task, model="claude", assignee="worker-1", status="working")
    branch = f"swarm/{hub.directory.name}/t{task}-worker-1"
    tree = tmp_path / f"tree-{task}"
    git(repo, "worktree", "add", "-q", "-b", branch, str(tree), board.get("integration"))
    (tree / "calc.py").write_text(f"x = {task + 1}\n")  # x = 2 for the first task
    git(tree, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-am", title)
    git(repo, "worktree", "remove", "--force", str(tree))
    post = board.post("worker-1", "conclusion", title, body="x is two now.", task=task)
    hub.decide(ADMIN, {"posts": [post], "verdict": "accepted", "reason": "Checked."})
    return task, post


def test_the_daemon_audits_a_result_on_a_copy_at_its_commit_and_posts_its_verdict(
    swarm,  # noqa: F811
    runner,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    daemon, config, _ = swarm
    daemon.config.daemon.subagents = str(tmp_path / "copies")
    started = []

    def start(user, data):
        agent = Subagent("abcd1234", user, data["model"], data["mode"], "", data["effort"], data["task"],
                         copy=data["copy"], status="running", client=data["client"])  # fmt: skip
        daemon.subagents.agents[agent.id] = agent
        started.append(data)
        return agent.shown()

    monkeypatch.setattr(daemon.subagents, "start", start)
    daemon.optimizer.audits.save_settings(ME, {"on": True, "rate": 1.0, "model": "claude", "challenged_model": "m"})
    forum = join(daemon, config, runner.token, repository(tmp_path / "a"))
    board = daemon.board.scope(forum)
    _, post = accepted_result(daemon, forum, tmp_path)
    wait_for(lambda: started and board.audit_of(post)["status"] == "running")
    data = started[0]
    assert (data["model"], data["mode"], data["client"], data["effort"]) == ("claude", "full", "audit", "high")
    repo = Path(board.get("workdir"))
    merge = git(repo, "rev-parse", board.get("integration")).strip()
    copy = Path(data["copy"]) / "repo"
    assert git(copy, "rev-parse", "HEAD").strip() == merge and (copy / "calc.py").read_text() == "x = 2\n"
    assert copy.parent.parent == tmp_path / "copies" / ME  # a copy of the master's, as a subagent's
    for part in (f"THE RESULT #{post} by worker-1 on claude", "+x = 2", "THE DECISION", "Checked.", merge,
                 '"verdict": "correct" | "wrong" | "partly" | "cannot_tell"'):  # fmt: skip
        assert part in data["task"]
    # Its agent ends with its verdict: the thread has it, and the Admin, for a wrong one.
    agent = daemon.subagents.agents["abcd1234"]
    agent.result = {"final": f"Done.\n{json.dumps(VERDICT)}", "patch": "/copies/changes.patch"}
    agent.used = (10, 0, 5, 1.5, 3)
    agent.status, agent.ended = "done", time.time()  # as its report leaves it
    wait_for(lambda: board.audit_of(post)["status"] == "done")
    audit = board.audit_of(post)
    assert (audit["verdict"], audit["usd"], audit["spot"], audit["revision"]) == ("wrong", 1.5, 1, merge)
    posted = board.get_post(audit["audit_post"])
    assert (posted["type"], posted["parent"], posted["author"]) == ("audit", post, "auditor")
    assert "Defect: a regression; missed by the inspector." in posted["body"] and "`pytest -q`" in posted["body"]
    assert any(item["kind"] == "audit" and item["post"] == posted["id"] for item in board.inbox("admin"))
    seen = daemon.optimizer.overview()["audits"]
    assert [found["post"] for found in seen["spot"]] == [post]  # its worker ran on Claude: a person checks it
    daemon.optimizer.act(ME, ["audits", str(audit["id"]), "judge"], {"verdict": "partly"})
    assert board.audit_of(post)["person"] == "partly" and daemon.optimizer.overview()["audits"]["spot"] == []
    assert daemon.optimizer.overview()["audits"]["counts"]["verdicts"] == {"partly": 1}  # a person's word counts


def test_past_results_are_audited_on_a_masters_word_and_failed_ones_again(swarm, runner, tmp_path):  # noqa: F811
    daemon, config, _ = swarm
    forum = join(daemon, config, runner.token, repository(tmp_path / "a"))
    bench = join(daemon, config, runner.token, repository(tmp_path / "b"), goal="Bench the loader")
    assert bench.startswith("bench-")
    _, first = accepted_result(daemon, forum, tmp_path)
    _, second = accepted_result(daemon, forum, tmp_path, "Make y two")
    accepted_result(daemon, bench, tmp_path)
    audits = daemon.optimizer.audits
    assert audits.backfill(ME, 5) == 2 and audits.backfill(ME, 5) == 0  # once each, and never the benchmark's
    board = daemon.board.scope(forum)
    assert {board.audit_of(first)["why"], board.audit_of(second)["why"]} == {"backfill"}
    assert daemon.board.scope(bench).audit_of(1) is None
    with pytest.raises(BoardError):
        audits.backfill(ME, 0)
    audits.save_settings(ME, {"model": "claude"})
    audits.step()
    assert board.audit_of(first)["status"] == "queued"  # the audits are off: they wait
    audits.save_settings(ME, {"on": True, "daily_usd": 0, "model": "claude"})
    audits.step()
    assert board.audit_of(first)["status"] == "queued"  # no dollars left today
    found = board.audit_of(first)
    daemon.board.update_audit(found["id"], status="running")
    assert daemon.board.requeue_audits() == 1 and board.audit_of(first)["status"] == "queued"  # after a restart
    daemon.board.update_audit(found["id"], status="failed", found={"error": "no copy"})
    assert audits.retry(ME, found["id"])["status"] == "queued"
    with pytest.raises(BoardError):
        audits.retry(ME, found["id"])
    with pytest.raises(BoardError):
        audits.judge(ME, found["id"], "correct")  # no verdict yet


def test_only_a_master_sees_and_sets_the_prompt_optimization(master):  # noqa: F811
    assert call(master, master.bob, "/api/optimize").status_code == 403
    assert call(master, master.bob, "/api/optimize/audits/settings", {"on": True}).status_code == 403
    seen = call(master, master.mine, "/api/optimize").json()
    assert not seen["audits"]["settings"]["on"] and {"name": "claude", "tier": "claude"} in seen["models"]
    saved = call(master, master.mine, "/api/optimize/audits/settings", {"on": True, "model": "claude"}).json()
    assert saved["on"] and saved["model"] == "claude"
    assert any("changed the audits' settings" in event["reason"] for event in master.daemon.board.events(limit=20))
    assert call(master, master.mine, "/api/optimize/nothing", {}).status_code == 404
