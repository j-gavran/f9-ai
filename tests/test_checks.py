import dataclasses
import shutil
import sys
import threading
import time

import pytest
from test_crew import ROLES, FakeProcess, make_swarm
from test_integration import ADMIN, accept, change, make_team
from test_shared_work import call, git, work
from test_teamwork import Direct

from f9_swarm.agents.claude import ClaudeModel, SessionOptions, session_command
from f9_swarm.cli.swarm import _print_checks, wait
from f9_swarm.config import ClaudeConfig
from f9_swarm.swarm import lifecycle, member
from f9_swarm.swarm.admin import briefing
from f9_swarm.swarm.checks import FIX_TITLE, facts
from f9_swarm.swarm.lifecycle import scratch_of
from f9_swarm.swarm.powers import Actor
from f9_swarm.swarm.roles import CrewAgent

IMPORTS = f"{sys.executable} -B -c 'import calc'"  # the check: calc.py must be valid Python


@pytest.fixture
def team(config_file, tmp_path, monkeypatch):
    """Return a hub whose workers change files in a git repository, with its integration branch."""
    hub = make_team(config_file, tmp_path, monkeypatch)
    yield hub
    hub.board.close()


def tasks_of(hub, kind, post):
    """Return the tasks of `kind` about post `post`."""
    return [task for task in hub.board.tasks() if task["kind"] == kind and task["post"] == post]


def endorse(hub, review):
    """Have the reviewer of task `review` endorse its conclusion."""
    hub.crew.schedule()
    reviewer = hub.board.get_task(review)["assignee"]
    data = {"task": review, "outcome": "endorse", "title": "Holds", "body": "calc.py sets x = 2."}
    hub.crew.report(Actor(reviewer, "member"), data, hub.post)


def test_the_hub_checks_the_work_of_a_conclusion_before_its_review(team, monkeypatch, capsys):
    hub = team
    hub.set_check(ADMIN, f"{IMPORTS}; echo 'Warning: calc is small'")
    assert "The swarm's check command is `" in briefing(hub.crew, 10)  # set, and not run yet: say so, not "no check"
    assert "it has not run on the integration branch yet." in briefing(hub.crew, 10)
    task, conclusion = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    assert tasks_of(hub, "review", conclusion) == []  # held for its check
    assert facts(hub.board, hub.directory, hub.board.get_post(conclusion))["check"] == "checking"
    assert hub.checker.step()  # the integration branch first, to tell its failures from those of the work
    baseline = hub.board.baselines(hub.state()["check"])[0]
    assert (baseline["status"], baseline["warnings"], baseline["post"]) == ("pass", 1, None)
    assert hub.checker.step()
    check = hub.board.last_check(conclusion)
    assert (check["status"], check["files"], check["warnings"]) == ("pass", ["calc.py"], 1)
    assert "1 file changed, 1 insertion(+), 1 deletion(-)" in check["stat"]
    assert (hub.directory / "logs" / "checks" / f"c{check['id']}.log").read_text() == "Warning: calc is small\n"
    assert not hub.checker.step()  # nothing changed since
    reviews = tasks_of(hub, "review", conclusion)
    assert len(reviews) == 1  # on to its review, which reads what the check found
    text = Direct(hub, ADMIN).get(f"/api/posts/{conclusion}")["check"]
    assert text.startswith("merges, and passes the check in ")
    assert text.endswith("; 1 warnings, +0 against the integration branch")
    assert f"The hub's check of its work: it {text}." in member.task_text(Direct(hub, ADMIN), reviews[0])
    # Endorsed, it is ready: the briefing and the inbox say so, with the facts of its work.
    endorse(hub, reviews[0]["id"])
    item = Direct(hub, ADMIN).get("/api/inbox", tier="admin", facts=1)[0]
    assert (item["post"], item["check"], item["ready"]) == (conclusion, "passes its check", True)
    text = briefing(hub.crew, 10)
    assert "stakes 2 conclusion (ready): " in text
    assert f"  task #{task} (work) by worker-1 on m" in text
    assert "  its work: swarm/" in text and "1 file changed" in text
    assert "  READY: endorsed by a reviewer, and its work merges and passes" in text
    assert "  #" in text and "endorse by reviewer-1 on small: Holds" in text
    assert "the integration branch at" in text and "passes it, 1 warnings." in text
    _print_checks(hub.checks())
    out = capsys.readouterr().out
    assert f"#{conclusion:<5} READY" in out and "The integration branch at" in out
    # Once the integration branch moves on, the check is old: checked again, it is ready again.
    _, other = change(hub, monkeypatch, "Add z", "z.py", "z = 1\n")
    assert hub.checker.step() and not hub.checker.step()
    accept(hub, other)
    known = facts(hub.board, hub.directory, hub.board.get_post(conclusion))
    assert not known["ready"] and "(checked before the latest merges into the integration branch)" in known["lines"][2]
    assert hub.checker.step() and hub.checker.step()  # the integration branch, then the work on it
    assert facts(hub.board, hub.directory, hub.board.get_post(conclusion))["ready"]


def test_work_that_fails_the_check_goes_back_to_be_fixed(team, monkeypatch):
    hub = team
    hub.set_check(ADMIN, IMPORTS)
    task, conclusion = change(hub, monkeypatch, "Make x two", "calc.py", "x = (\n")
    assert hub.checker.step() and hub.checker.step()
    check = hub.board.last_check(conclusion)
    assert (check["status"], check["code"]) == ("fail", 1) and "SyntaxError" in check["tail"]
    assert tasks_of(hub, "review", conclusion) == []  # nobody reviews what fails
    [fix] = tasks_of(hub, "revise", conclusion)
    assert fix["parent"] == task and fix["priority"] == 1
    assert "fails (exit 1), while the integration branch alone passes it" in fix["detail"]
    assert "SyntaxError" in fix["detail"]
    assert "goes back to be fixed: it fails the check" in hub.board.events()[0]["reason"]
    # The fix goes on with the branch of the work; its conclusion is checked in turn, and goes on to its review.
    work(
        hub, monkeypatch, fix["id"],
        call("write_file", path="calc.py", content="x = 2\ny = 1\n"),
        call("report", outcome="done", title="x is two again", body="Fixed the syntax."),
    )  # fmt: skip
    fixed = hub.board.get_task(fix["id"])["result"]
    assert hub.board.get_post(conclusion)["verdict"] == "revised"
    assert tasks_of(hub, "review", fixed) == [] and hub.checker.step()
    assert hub.board.last_check(fixed)["status"] == "pass"
    assert len(tasks_of(hub, "review", fixed)) == 1


def test_work_that_conflicts_with_accepted_work_goes_back_to_be_merged(team, monkeypatch):
    hub = team  # without a check command, the hub only test-merges the work
    _, first = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    _, second = change(hub, monkeypatch, "Make x three", "calc.py", "x = 3\ny = 1\n")
    accept(hub, first)
    assert hub.checker.step()
    check = hub.board.last_check(second)
    assert (check["status"], check["conflicts"]) == ("conflict", ["calc.py"])
    [fix] = tasks_of(hub, "revise", second)
    assert "conflicts with the integration branch, the accepted work of the swarm, in calc.py" in fix["detail"]
    assert f"`git merge {hub.board.get('integration')}`" in fix["detail"]
    assert not hub.checker.step()
    # The work that merges goes on, without a check command too.
    _, third = change(hub, monkeypatch, "Add z", "z.py", "z = 1\n")
    assert hub.checker.step() and hub.board.last_check(third)["status"] == "merges"
    assert len(tasks_of(hub, "review", third)) == 1


def test_a_merge_that_breaks_the_check_becomes_a_task_of_the_swarm(team, monkeypatch):
    hub = team
    hub.set_check(ADMIN, IMPORTS)
    assert hub.checker.step()  # the integration branch passes
    _, conclusion = change(hub, monkeypatch, "Make x two", "calc.py", "x = (\n")
    accept(hub, conclusion)  # before its check: the Admin decides when it likes
    assert hub.checker.step()
    assert hub.board.baselines(IMPORTS)[0]["status"] == "fail"
    [fix] = [task for task in hub.board.tasks() if task["title"] == FIX_TITLE]
    assert (fix["role"], fix["priority"], fix["kind"]) == ("worker", 1, "work")
    assert f"Accepted #{conclusion}: Make x two" in fix["detail"] and "SyntaxError" in fix["detail"]
    assert "does not pass it (fail)" in briefing(hub.crew, 10)
    assert not hub.checker.step()  # one task for it


def test_a_check_the_integration_branch_fails_from_the_start_goes_to_the_admin(team, monkeypatch):
    hub = team
    hub.set_check(ADMIN, "echo 'latexmk: command not found'; exit 127")
    assert hub.checker.step()
    [item] = [item for item in hub.board.inbox("admin") if item["kind"] == "check"]
    assert "fails on the integration branch itself (fail), before any work of the swarm" in item["subject"]
    assert "latexmk: command not found" in item["subject"]
    # Work that fails a check the integration branch fails too is not to blame: it goes on to its review.
    _, conclusion = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    assert hub.checker.step()
    assert tasks_of(hub, "revise", conclusion) == [] and len(tasks_of(hub, "review", conclusion)) == 1
    assert "; the integration branch fails it too" in Direct(hub, ADMIN).get(f"/api/posts/{conclusion}")["check"]


def test_a_decision_cancels_the_reviews_and_fixes_still_to_come(team, monkeypatch):
    hub = team
    _, conclusion = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    assert hub.checker.step()
    [review] = tasks_of(hub, "review", conclusion)
    fix = hub.board.add_task("hub", "Fix it", role="worker", kind="revise", post=conclusion)
    accept(hub, conclusion)
    assert hub.board.get_task(review["id"])["status"] == "cancelled"
    assert hub.board.get_task(fix)["status"] == "cancelled"
    reasons = [event["reason"] for event in hub.board.events() if event["kind"] == "cancel"]
    assert f"Task #{review['id']} is over: #{conclusion} was accepted already." in reasons


def test_wait_returns_each_item_once(team, capsys):
    hub = team
    client = Direct(hub, ADMIN)
    for item in hub.board.inbox("admin"):
        hub.board.resolve(item["id"], "Not in this test.")
    hub.board.raise_item("admin", "blocker", "The data is missing", stakes=3)
    assert wait(client, hub.directory, 0) == 0
    assert "The data is missing" in capsys.readouterr().out
    assert wait(client, hub.directory, 0) == 3  # returned before: wait waits for new items
    assert "Nothing new waits for the Admin" in capsys.readouterr().out
    hub.board.raise_item("admin", "blocker", "The GPU is gone", stakes=3)
    assert wait(client, hub.directory, 0) == 0
    out = capsys.readouterr().out
    assert "The GPU is gone" in out and "The data is missing" not in out
    assert wait(client, hub.directory, 0, every=True) == 0
    out = capsys.readouterr().out
    assert "The GPU is gone" in out and "The data is missing" in out


def test_an_idle_item_closes_when_the_agents_have_work_again(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("m", 1)})
    item = hub.board.raise_item("admin", "idle", "1 agents have had nothing to do", stakes=2)
    hub.crew.keep_busy()
    assert hub.board.inbox_item(item)["resolved"] is None  # still idle
    hub.add_task(ADMIN, {"title": "Find the NaN", "role": "worker"})
    hub.crew.schedule()
    assert hub.board.inbox_item(item)["resolution"] == "The agents have work again."
    hub.board.close()


def test_each_task_has_a_scratch_directory_that_goes_with_it(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("m", 1)})
    task = hub.add_task(ADMIN, {"title": "Find the NaN", "role": "worker"})
    hub.crew.schedule()
    scratch = scratch_of(hub.directory, task)
    assert FakeProcess.started[-1].env["TMPDIR"] == str(scratch) and scratch.is_dir()
    hub.crew.check()
    assert scratch.is_dir()  # while its task runs
    hub.board.update_task(task, status="done")
    hub.crew.check()
    assert not scratch.exists()
    left = scratch.parent / f"{lifecycle.GONE}t9-1"  # what an earlier hub left half deleted
    (left / "deep").mkdir(parents=True)
    hub.crew.check()
    deadline = time.monotonic() + 5
    while left.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not left.exists()
    hub.board.close()
    # The agents that run commands hear of it, and a Claude session may write there.
    agent = {"name": "worker-1", "level": "member", "score": 0.0, "factor": 1.0}
    spec = CrewAgent("worker-1", "worker", "m", None, "work", "full", 10, 1000, 30.0, "")
    assert f"go in {scratch}, which is also $TMPDIR" in member.preamble(agent, spec, [], "", scratch)
    reading = dataclasses.replace(spec, mode="read")
    assert "$TMPDIR" not in member.preamble(agent, reading, [], "", scratch)
    model = ClaudeModel(name="claude", family="c", id="claude-test")
    options = SessionOptions(read_dirs=["/data"], write_dirs=[str(scratch)])
    command = session_command(ClaudeConfig(), model, "full", None, options)
    assert command[command.index("--add-dir") + 1 : command.index("--add-dir") + 3] == ["/data", str(scratch)]
    assert f"Write(/{scratch}/**)" not in command and "Write(//data/**)" in command


def test_a_scratch_directory_goes_in_the_background_and_one_that_stays_is_tried_again_later(tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    (scratch / "t1" / "deep").mkdir(parents=True)
    (scratch / "t1" / "deep" / "file").write_text("x")
    started, release = threading.Event(), threading.Event()
    delete = shutil.rmtree

    def slow(path, ignore_errors=False):
        started.set()
        release.wait(5)
        delete(path, ignore_errors=ignore_errors)

    monkeypatch.setattr(lifecycle.shutil, "rmtree", slow)
    lifecycle.discard(scratch / "t1")
    assert not (scratch / "t1").exists()  # moved aside at once, for the thread
    [gone] = scratch.iterdir()
    assert gone.name.startswith(lifecycle.GONE) and started.wait(5)
    release.set()
    deadline = time.monotonic() + 5
    while gone.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not gone.exists()
    # One that would not go, such as files of another user, is tried again after GONE_RETRY, not every round.
    tries = []
    monkeypatch.setattr(lifecycle.shutil, "rmtree", lambda path, ignore_errors=False: tries.append(path))
    stuck = scratch / f"{lifecycle.GONE}t2-1"
    stuck.mkdir()
    for _ in range(3):
        lifecycle.discard(stuck)
        deadline = time.monotonic() + 5
        while str(stuck) in lifecycle._going and time.monotonic() < deadline:
            time.sleep(0.01)
    assert tries == [stuck]
    lifecycle._gone_tried[str(stuck)] -= lifecycle.GONE_RETRY
    lifecycle.discard(stuck)
    deadline = time.monotonic() + 5
    while len(tries) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert tries == [stuck, stuck]


def fix(hub, monkeypatch, title, files):
    """Have a worker write `files`, by path, and report; return the conclusion."""
    task = hub.add_task(ADMIN, {"title": title, "role": "worker"})
    writes = [call("write_file", path=path, content=content) for path, content in files.items()]
    work(hub, monkeypatch, task, *writes, call("report", outcome="done", title=title, body="Done."))
    return hub.board.get_task(task)["result"]


def checked(hub):
    """Run the hub's checks until none waits."""
    while hub.checker.step():
        pass


def test_the_tests_a_piece_of_work_changes_must_fail_on_the_code_before_it(team, monkeypatch, capsys):
    hub = team
    hub.set_check(ADMIN, IMPORTS, before=f"{sys.executable} -B {{tests}}")
    two = "x = 2\ny = 1\n"
    proven = fix(hub, monkeypatch, "Make x two", {"calc.py": two, "test_calc.py": "import calc\nassert calc.x == 2\n"})
    unproven = fix(
        hub, monkeypatch, "Make x two again", {"calc.py": two, "test_calc.py": "import calc\nassert calc.y == 1\n"}
    )
    untested = fix(hub, monkeypatch, "Make x two once more", {"calc.py": two})
    tests_only = fix(hub, monkeypatch, "Test y", {"test_y.py": "import calc\nassert calc.y == 1\n"})
    checked(hub)
    check = hub.board.last_check(proven)
    assert check["status"] == "pass" and tasks_of(hub, "revise", proven) == []
    log = (hub.directory / "logs" / "checks" / f"c{check['id']}.log").read_text()
    assert "The tests the work changes (test_calc.py) fail on the code before it (exit 1), as they should." in log
    check = hub.board.last_check(unproven)
    assert (check["status"], check["code"]) == ("unproven", 0)  # its test passes without the work: it shows nothing
    assert "none of them fails without the work, so none shows what it fixes" in check["tail"]
    text = Direct(hub, ADMIN).get(f"/api/posts/{unproven}")["check"]
    assert text == "merges, but the tests it changes pass on the code before it too: none fails without the work"
    assert facts(hub.board, hub.directory, hub.board.get_post(unproven))["check"] == "fails its check"
    [revise] = tasks_of(hub, "revise", unproven)
    assert "Change a test so that it fails on the code before your change and passes with it" in revise["detail"]
    for conclusion in (untested, tests_only):  # nothing to prove: no test, or nothing but tests
        assert hub.board.last_check(conclusion)["status"] == "pass"
    _print_checks(hub.checks())
    assert f"Before the work: `{sys.executable} -B {{tests}}` runs the tests it changes" in capsys.readouterr().out


def test_the_admin_sets_the_check_of_the_swarm(team, monkeypatch):
    hub = team
    assert hub.state()["check"] == ""
    found = Direct(hub, ADMIN).post("/api/checks", {"command": IMPORTS})
    assert found["command"] == IMPORTS == hub.state()["check"]
    assert hub.board.events()[0]["reason"] == f"The check is now `{IMPORTS}`."
    found = Direct(hub, ADMIN).post("/api/checks", {"before": "pytest -q {tests}"})
    assert (found["command"], found["before"]) == (IMPORTS, "pytest -q {tests}")  # the other stays
    assert (
        hub.board.events()[0]["reason"]
        == "The tests a piece of work changes now run before it with `pytest -q {tests}`."
    )
    try:
        Direct(hub, ADMIN).post("/api/checks", {"before": "pytest -q"})
        raise AssertionError("a command without {tests}")
    except Exception as e:  # noqa: BLE001  BoardError
        assert "names them as {tests}" in str(e)
    member_client = Direct(hub, Actor("worker-1", "member"))
    try:
        member_client.post("/api/checks", {"command": "true"})
        raise AssertionError("a member set the check")
    except Exception as e:  # noqa: BLE001  Forbidden
        assert "Only the Admin sets the swarm's check" in str(e)
    assert git(hub.board.get("workdir"), "status", "--porcelain") == ""  # the checkout of the user is untouched


def test_a_conclusion_decided_while_it_is_checked_goes_nowhere(team, monkeypatch):
    hub = team
    _, conclusion = change(hub, monkeypatch, "Make x two", "calc.py", "x = (\n")
    job = hub.checker.next_job()
    accept(hub, conclusion)  # while its check runs, which takes minutes for a big build
    hub.checker.run(job)
    assert hub.board.last_check(conclusion)["status"] == "merges"
    assert tasks_of(hub, "review", conclusion) == [] and tasks_of(hub, "revise", conclusion) == []


def test_the_admin_hears_at_once_when_the_check_passes_and_no_work_is_left(team, monkeypatch):
    hub = team
    hub.set_check(ADMIN, IMPORTS)

    def done_items():
        return [item for item in hub.board.inbox("admin") if item["kind"] == "done"]

    _, conclusion = change(hub, monkeypatch, "Make x two", "calc.py", "x = 2\ny = 1\n")
    for _ in range(5):
        hub.checker.step()
    hub.check_done()
    assert done_items() == []  # its review and decision are still to come
    accept(hub, conclusion)
    for _ in range(5):
        hub.checker.step()  # the check of the integration branch with the work merged
    hub.tick()  # a round of the hub
    [item] = done_items()
    assert item["stakes"] == 3 and "passes on the integration branch, and no work is left" in item["subject"]
    hub.check_done()
    assert len(done_items()) == 1  # once for each commit of the integration branch
