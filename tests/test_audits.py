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
from f9_swarm.swarm import audits as audits_module
from f9_swarm.swarm.audits import (
    AuditSettings,
    accepted_commit,
    audit_settings,
    checked_settings,
    parse_verdict,
    revision_of,
    was_challenged,
)
from f9_swarm.swarm.board import Board, BoardError
from f9_swarm.swarm.hub import route
from f9_swarm.swarm.powers import Actor, Forbidden
from f9_swarm.swarm.subagents import Subagent

VERDICT = {"task": "1", "verdict": "wrong", "what_i_ran": ["pytest -q"], "evidence": "x is two, but y broke.",
           "defect": "a regression", "who_missed_it": "inspector", "new_test": "tests/test_y.py"}  # fmt: skip


def test_an_accepted_result_waits_for_a_run_and_is_audited_where_its_work_was_merged(team, monkeypatch):  # noqa: F811
    hub = team
    _, plain = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    hub.board.post("reviewer-1", "review", "It has no test", reply_to=plain, review="challenge")
    accept(hub, plain)
    assert hub.board.audit_of(plain) is None  # nothing is audited but by a master's run, challenged or not
    task = hub.board.get_task(hub.board.get_post(plain)["task"])
    assert was_challenged(hub.board, hub.board.get_post(plain), task)
    _, fourth = change(hub, monkeypatch, "Add w", "w.py", "w = 1\n")
    accept(hub, fourth)
    assert not was_challenged(
        hub.board, hub.board.get_post(fourth), hub.board.get_task(hub.board.get_post(fourth)["task"])
    )
    assert hub.board.add_audit(fourth, None, "picked", 1) is not None
    assert hub.board.add_audit(fourth, None, "picked", 2) is None  # once a result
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


def test_a_run_has_a_model_and_an_effort_for_each_kind_of_result_over_the_config(config_file, tmp_path):
    config = load_config(config_file(optimize={"audit_model": "claude", "audit_effort": "max"}))
    board = Board(tmp_path / "board.db")
    found = audit_settings(board, config)
    assert found == AuditSettings(model="claude", effort="max", challenged_model="claude", challenged_effort="max")
    changed = checked_settings({"at_once": 3, "usd": 5, "challenged_model": "m"}, config, found)
    assert (changed.at_once, changed.usd, changed.challenged_model) == (3, 5.0, "m")
    assert changed.challenged_effort == "" and changed.effort == "max"  # m takes no levels: its own, then
    both = checked_settings(
        {"effort": "low", "challenged_model": "claude", "challenged_effort": "xhigh"}, config, found
    )
    assert (both.effort, both.challenged_effort) == ("low", "xhigh")
    for wrong in ({"model": "nope"}, {"usd": 0}, {"effort": "huge"}, {"at_once": "many"}, {"at_once": 11},
                  {"challenged_model": "m", "challenged_effort": "high"}):  # fmt: skip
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
    forum = join(daemon, config, runner.token, repository(tmp_path / "a"))
    board = daemon.board.scope(forum)
    _, post = accepted_result(daemon, forum, tmp_path)
    time.sleep(0.3)
    assert board.audit_of(post) is None and not started  # accepted, and audited only on a master's word
    run = daemon.optimizer.act(ME, ["audits", "run"], {"count": 1, "order": "latest", "model": "claude",
                                                        "effort": "high", "challenged_model": "m", "usd": 5})  # fmt: skip
    assert run["count"] == 1 and run["settings"]["usd"] == 5.0
    wait_for(lambda: started and board.audit_of(post)["status"] == "running")
    data = started[0]
    assert (data["model"], data["mode"], data["client"], data["effort"]) == ("claude", "full", "audit", "high")
    assert board.audit_of(post)["why"] == "picked" and board.audit_of(post)["batch"] == run["id"]
    with pytest.raises(BoardError, match="under way"):
        daemon.optimizer.act(ME, ["audits", "run"], {"count": 1})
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
    wait_for(lambda: not daemon.optimizer.audits.run())  # its audits over, the run ends
    assert any("ended the run" in event["reason"] and "1 of 1 audited" in event["reason"]
               for event in daemon.board.events(limit=20))  # fmt: skip
    seen = daemon.optimizer.overview()["audits"]
    assert [found["post"] for found in seen["spot"]] == [post]  # its worker ran on Claude: a person checks it
    daemon.optimizer.act(ME, ["audits", str(audit["id"]), "judge"], {"verdict": "partly"})
    assert board.audit_of(post)["person"] == "partly" and daemon.optimizer.overview()["audits"]["spot"] == []
    assert daemon.optimizer.overview()["audits"]["counts"]["verdicts"] == {"partly": 1}  # a person's word counts


def test_a_run_takes_the_results_not_audited_yet_in_its_order_and_a_master_stops_it(
    swarm,  # noqa: F811
    runner,  # noqa: F811
    tmp_path,
    monkeypatch,
):
    daemon, config, _ = swarm
    forum = join(daemon, config, runner.token, repository(tmp_path / "a"))
    bench = join(daemon, config, runner.token, repository(tmp_path / "b"), goal="Bench the loader")
    assert bench.startswith("bench-")
    _, first = accepted_result(daemon, forum, tmp_path)
    _, second = accepted_result(daemon, forum, tmp_path, "Make y two")
    _, third = accepted_result(daemon, forum, tmp_path, "Make z two")
    accepted_result(daemon, bench, tmp_path)
    board = daemon.board.scope(forum)
    board.post("inspector-1", "review", "No test", reply_to=second, review="challenge")
    audits = daemon.optimizer.audits
    monkeypatch.setattr(audits, "step", lambda: None)  # the run waits, as the test looks at it
    monkeypatch.setattr(audits_module.RANDOM, "shuffle", lambda items: None)  # in the order they came: first first
    assert {(forum, task["accepted_post"]) for forum, task, _ in audits.candidates()} == {
        (forum, first), (forum, second), (forum, third),
    }  # fmt: skip  # never the benchmark's
    run = audits.start_run(ME, {"count": 1, "order": "challenged", "model": "claude", "challenged_model": "claude"})
    assert board.audit_of(second)["why"] == "challenged"  # the challenged first
    assert board.audit_of(first) is None and board.audit_of(third) is None
    overview = daemon.optimizer.overview()["audits"]
    assert overview["run"]["states"]["queued"] == 1 and overview["left"] == 2
    assert overview["run"]["held"] == 0 and overview["run"]["blocked"] == {}
    # An audit whose agent waits for a runner says so, and why no runner takes it: nobody pledges its model now.
    queued = board.audit_of(second)
    daemon.subagents.agents["waits"] = Subagent(
        "waits", ME, "claude", "full", "", "high", "Audit it.", status="waiting"
    )
    daemon.board.update_audit(queued["id"], status="running", agent="waits", started=time.time())
    daemon.board.set_pledge(ME, {}, 0.0)
    never = board.add_audit(9999, None, "picked")  # queued in no run: it never started
    overview = daemon.optimizer.overview()
    daemon.board.update_audit(never, status="cancelled")
    assert overview["audits"]["run"]["held"] == 1 and overview["audits"]["run"]["states"]["running"] == 1
    assert overview["audits"]["run"]["blocked"] == {"claude": "nobody pledges it"}
    assert {model["name"]: model["why"] for model in overview["models"]}["claude"] == "nobody pledges it"
    assert [audit["id"] for audit in overview["audits"]["latest"]] == [queued["id"]]  # the one that started alone
    daemon.board.update_audit(queued["id"], status="queued", agent="", started=None)
    del daemon.subagents.agents["waits"]
    assert audits.stop(ME) == {"stopped": run["id"]} and not audits.run()
    with pytest.raises(BoardError, match=r"No auditor can run on claude: nobody pledges it\. Pledge it"):
        audits.start_run(ME, {"count": 1, "model": "claude", "challenged_model": "claude"})  # it would wait for good
    daemon.board.set_pledge(ME, {"claude": 2}, 0.0)
    assert board.audit_of(second)["status"] == "cancelled"  # it waited: it never starts
    with pytest.raises(BoardError, match="No run"):
        audits.stop(ME)
    again = audits.start_run(ME, {"count": 1, "order": "latest", "model": "claude", "challenged_model": "claude"})
    assert again["count"] == 1 and board.audit_of(third)["status"] == "queued"  # the latest accepted
    assert board.audit_of(second)["status"] == "cancelled" and board.audit_of(first) is None
    audits.stop(ME)
    for wrong in ({"count": 0}, {"count": 1, "order": "best"}):
        with pytest.raises(BoardError):
            audits.start_run(ME, {"model": "claude", "challenged_model": "claude", **wrong})
    # A run stops starting audits once it spent its dollars, and ends when none runs.
    monkeypatch.undo()
    run = audits.start_run(ME, {"count": 1, "model": "claude", "challenged_model": "claude", "usd": 1})
    assert board.audit_of(second)["status"] == "queued"  # a cancelled one again, the challenged first
    daemon.board.scope("~" + ME).record_usage("audit-1", "claude", "claude", usd=2.0, client="audit")
    wait_for(lambda: not audits.run())
    assert board.audit_of(second)["status"] == "cancelled"
    # The audits queued before runs never start: the daemon cancels them.
    found = board.audit_of(second)
    daemon.board.update_audit(found["id"], status="queued", batch=None)
    daemon.board.cancel_audits(None)
    assert board.audit_of(second)["status"] == "cancelled"
    daemon.board.update_audit(found["id"], status="running")
    assert daemon.board.requeue_audits() == 1 and board.audit_of(second)["status"] == "queued"  # after a restart
    with pytest.raises(BoardError):
        audits.judge(ME, found["id"], "correct")  # no verdict yet


def test_the_latest_audits_are_those_that_started_or_ended_last(tmp_path):
    board = Board(tmp_path / "board.db").scope("f")
    ended, running, never = (board.add_audit(post, post, "picked", 1) for post in (1, 2, 3))
    board.update_audit(ended, status="done", started=100.0, ended=300.0)
    board.update_audit(running, status="running", started=200.0)
    board.update_audit(never, status="cancelled", ended=400.0)  # cancelled before it started
    assert [audit["id"] for audit in board.latest_audits(10)] == [ended, running]
    assert [audit["id"] for audit in board.latest_audits(1)] == [ended]


def test_only_a_master_sees_and_runs_the_audits(master):  # noqa: F811
    assert call(master, master.bob, "/api/optimize").status_code == 403
    assert call(master, master.bob, "/api/optimize/audits/run", {"count": 1}).status_code == 403
    seen = call(master, master.mine, "/api/optimize").json()
    assert seen["audits"]["run"] == {} and seen["audits"]["left"] == 0
    claude = next(model for model in seen["models"] if model["name"] == "claude")
    assert claude["tier"] == "claude" and "max" in claude["efforts"]  # the efforts each model takes
    assert call(master, master.mine, "/api/optimize/audits/run", {"count": 1}).status_code == 400  # none to audit
    assert call(master, master.mine, "/api/optimize/audits/stop", {}).status_code == 400  # no run
    assert call(master, master.mine, "/api/optimize/nothing", {}).status_code == 404
