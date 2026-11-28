import getpass
import json
import subprocess
import threading
import time
from typing import ClassVar

import pytest

from f9_ai.agents.model import Reply, ToolCall
from f9_ai.compute import hosts
from f9_ai.compute.hosts import HostState
from f9_ai.config import load_config
from f9_ai.swarm import branches, lifecycle, member
from f9_ai.swarm import executor as executor_module
from f9_ai.swarm.board import Board, BoardError
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.hub import Hub, NotFound, crew_of, kept_crew, route
from f9_ai.swarm.powers import Actor, Forbidden
from f9_ai.swarm.quota import LIMIT_EXIT

ROLES = {
    "worker": {"mode": "read", "task_tokens": 1000, "task_minutes": 30},
    "reviewer": {"kinds": ["review"], "mode": "read"},
    "scribe": {"kinds": ["summary"], "mode": "none"},
}
STAFF = {
    "dispatcher": {"rank": "staff", "kinds": ["dispatch"], "mode": "read"},
    "moderator": {"rank": "staff", "kinds": ["moderate"], "mode": "none"},
}


class FakeProcess:
    """Stand-in for the process of a task: records how it was started, and exits when told."""

    started: ClassVar[list["FakeProcess"]] = []

    def __init__(self, command, env, **kwargs):
        self.command = command
        self.env = env
        self.code = None
        FakeProcess.started.append(self)

    def poll(self):
        return self.code

    def terminate(self):
        self.code = -15

    def kill(self):
        self.code = -9

    def wait(self, timeout=None):
        return self.code


ADMIN_PICK = {"models": ["claude"]}  # every crew has an Admin


def end_processes():
    """End the fake processes of the tasks, as the process of a task ends after its report."""
    for process in FakeProcess.started:
        if process.code is None:
            process.code = 0


def make_swarm(config_file, tmp_path, monkeypatch, roles, roster, crew=None, **files):
    """Return a hub, not serving, with the agents of `roster` hired, by role: a model and how many, and the swarm
    running. The crew file is `crew`, by default every local model and Claude, and `files` may give the specialists
    and the skills. The processes of the tasks are fakes.
    """
    FakeProcess.started = []
    monkeypatch.setattr(
        executor_module, "popen", FakeProcess
    )  # only the agents': git, checks and the rest run for real
    path = config_file(
        roles=roles, crew=crew or {"models": ["local", "claude"]}, swarm={"dir": str(tmp_path / "swarms")}, **files
    )
    config = load_config(path)
    directory = lifecycle.create(config.swarm, "Find the NaN", tmp_path, 5.0, 10.0)
    hub = Hub(config, directory, path)
    hub.board.set("status", "running")
    hub.set_goal(Actor("admin", "admin"), "Find the NaN")
    for role, (model, count) in roster.items():
        hub.crew.hire("admin", role, model, count=count)
    return hub


@pytest.fixture
def swarm(config_file, tmp_path, monkeypatch):
    """Return a hub with workers, a reviewer and the scribe, but no staff."""
    roster = {"worker": ("m", 2), "reviewer": ("small", 1), "scribe": ("small", 1)}
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, roster)
    yield hub
    hub.board.close()


@pytest.fixture
def staffed(config_file, tmp_path, monkeypatch):
    """Return a hub with workers and the staff: a dispatcher and a moderator."""
    roster = {"worker": ("m", 2), "dispatcher": ("small", 1), "moderator": ("small", 1)}
    hub = make_swarm(config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, roster)
    yield hub
    hub.board.close()


def add_task(hub, title, priority=2, role="worker"):
    return hub.add_task(Actor("admin", "admin"), {"title": title, "priority": priority, "role": role})


def test_a_task_waits_for_the_process_of_its_last_attempt_to_end(swarm):
    task = add_task(swarm, "Find the NaN")
    swarm.crew.schedule()
    agent = Actor(swarm.board.get_task(task)["assignee"], "member")
    blocked = {"task": task, "outcome": "blocked", "title": "Half done", "body": "x is next.", "stopped": True}
    swarm.crew.report(agent, blocked, swarm.post)
    assert swarm.board.get_task(task)["status"] == "open"
    swarm.crew.schedule()
    assert swarm.board.get_task(task)["attempts"] == 1  # its process still removes the worktree the next one takes
    end_processes()
    swarm.crew.schedule()
    assert (swarm.board.get_task(task)["status"], swarm.board.get_task(task)["attempts"]) == ("working", 2)


def test_only_runs_that_end_without_a_report_use_up_the_tries_of_a_task(swarm):
    task = add_task(swarm, "Find the NaN")
    swarm.crew.schedule()
    swarm.board.update_task(task, attempts=3)  # it went on twice after its turns ran out
    swarm.crew.recover()  # the hub restarted: no fault of the task's
    assert (swarm.board.get_task(task)["status"], swarm.board.get_task(task)["failures"]) == ("open", 0)
    end_processes()
    for expected in [("open", 1), ("failed", 2)]:  # its process dies without a report, twice: attempts is 2
        swarm.crew.schedule()
        FakeProcess.started[-1].code = 1
        swarm.crew.check()
        found = swarm.board.get_task(task)
        assert (found["status"], found["failures"]) == expected
    assert [item["kind"] for item in swarm.board.inbox("admin")] == ["failed"]


def test_a_run_at_the_usage_limit_of_its_claude_login_fails_none_on_the_pool(swarm):
    task = add_task(swarm, "Find the NaN")
    swarm.crew.schedule()
    FakeProcess.started[-1].code = LIMIT_EXIT
    swarm.crew.check()
    found = swarm.board.get_task(task)
    assert (found["status"], found["failures"]) == ("open", 1)  # without a pool to hold the login, it counts
    swarm.crew.executor.shared = True  # on the pool, the login takes no agent until the limit resets
    swarm.crew.schedule()
    FakeProcess.started[-1].code = LIMIT_EXIT
    swarm.crew.check()
    found = swarm.board.get_task(task)
    assert (found["status"], found["failures"]) == ("open", 1)
    assert "goes back to open: its Claude login met a limit." in swarm.board.events()[0]["reason"]


def test_a_process_that_ended_is_dealt_with_once_and_forgotten(swarm):
    task = add_task(swarm, "Find the NaN")
    swarm.crew.schedule()
    assert swarm.crew.executor.keys() == [f"t{task}"]
    FakeProcess.started[-1].code = 1  # it died before it reported
    swarm.crew.check()
    assert swarm.crew.executor.keys() == []
    assert (swarm.board.get_task(task)["status"], swarm.board.get_task(task)["assignee"]) == ("open", None)


def test_a_stopping_swarm_stops_its_tasks_and_gives_up_those_that_work(swarm):
    work = add_task(swarm, "Find the NaN")
    swarm.crew.schedule()
    process = FakeProcess.started[-1]
    swarm.crew.stop_all()
    assert process.code == -15 and swarm.crew.executor.keys() == []
    assert swarm.board.get_task(work)["status"] == "failed"  # a stopped swarm tries no task again
    assert swarm.board.actor(swarm.board.get_task(work)["assignee"])["task"] is None  # its agent is free


def test_a_round_ends_when_its_agent_takes_work_and_tasks_leave_a_retired_agent(swarm):
    board = swarm.board
    rounds = [
        board.add_task("hub", "Vote on and answer the new posts of others", "#1", role="worker", priority=3,
                       kind="discuss", assignee=name)
        for name in ("worker-1", "worker-2")
    ]  # fmt: skip
    work = board.add_task("admin", "Find the NaN", role="worker", priority=1)
    swarm.crew.start(board.get_task(work), "worker-1", "m")
    assert board.get_task(rounds[0])["status"] == "cancelled"  # a round is for an idle agent
    assert board.get_task(rounds[1])["status"] == "assigned"
    fix = board.add_task("admin", "Fix the loader", role="worker", assignee="worker-2")
    swarm.retire(Actor("admin", "admin"), "worker-2", "Not needed")
    swarm.crew.schedule()
    assert board.get_task(rounds[1])["status"] == "cancelled"  # it would never run
    assert (board.get_task(fix)["status"], board.get_task(fix)["assignee"]) == ("open", None)  # for another worker


def test_an_agent_retires_while_the_task_the_hub_cancelled_winds_down(swarm):
    board = swarm.board
    task = board.add_task("admin", "Find the NaN", role="worker", priority=1)
    swarm.crew.start(board.get_task(task), "worker-1", "m")
    swarm.crew.cancel(task, "hub", "The Admin woke before the briefing was done.")
    assert board.actor("worker-1")["task"] == task  # until its process ends
    swarm.retire(Actor("admin", "admin"), "worker-1", "It crashes on every task.")
    assert board.actor("worker-1")["status"] == "retired" and board.get_task(task)["status"] == "cancelled"


def test_a_swarm_keeps_its_own_commands_for_its_checks(config_file, tmp_path):
    config = load_config(config_file(swarm={"dir": str(tmp_path / "swarms"), "check_before": "pytest -q {tests}"}))
    directory = lifecycle.create(
        config.swarm, "Find the NaN", tmp_path, 5.0, 10.0, check="make", check_before="t {tests}"
    )
    board = Board(directory / "swarm.db", 200, 3000, 6000)
    assert (board.get("check"), board.get("check_before")) == ("make", "t {tests}")  # over the config's
    board.close()


def test_tasks_go_to_idle_agents_by_priority_within_the_free_slots(swarm):
    low = add_task(swarm, "Low", priority=3)
    normal = add_task(swarm, "Normal")
    high = add_task(swarm, "High", priority=1)
    started = swarm.crew.schedule()
    assert started == [high, normal]  # model m has one slot on each of its two hosts
    first = swarm.board.get_task(high)
    assert (first["status"], first["assignee"], first["model"], first["attempts"]) == ("working", "worker-1", "m", 1)
    assert swarm.board.actor("worker-1")["task"] == high
    process = FakeProcess.started[0]
    assert process.command[2:4] == ["f9_ai.swarm.member", str(swarm.directory)]
    assert process.env["F9_AI_TOKEN"] == swarm.board.token("worker-1")
    assert swarm.board.get_task(low)["status"] == "open"
    assert swarm.crew.schedule() == []  # no idle worker, no free slot


def test_the_admin_hires_named_agents_that_all_take_tasks_on_their_models(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {})
    assert [item["kind"] for item in hub.board.inbox("admin")] == ["crew"]  # the goal waits for a crew
    for name, model in (("fermi", "m"), ("feynman", "claude"), ("dirac", "m")):
        assert hub.crew.hire("admin", "worker", model, name=name) == [name]
    assert hub.board.inbox("admin") == []  # hiring closes the item
    agents = [(actor["name"], actor["role"], actor["model"]) for actor in hub.crew.agents()]
    assert agents == [("fermi", "worker", "m"), ("feynman", "worker", "claude"), ("dirac", "worker", "m")]
    tasks = [add_task(hub, f"Task {number}") for number in range(4)]
    hub.crew.schedule()
    assigned = [(hub.board.get_task(task)["assignee"], hub.board.get_task(task)["model"]) for task in tasks]
    assert assigned == [("fermi", "m"), ("feynman", "claude"), ("dirac", "m"), (None, "")]  # m has two slots
    assert hub.crew.hire("admin", "worker", "claude") == ["worker-1"]
    hub.crew.schedule()
    assert (hub.board.get_task(tasks[3])["assignee"], hub.board.get_task(tasks[3])["model"]) == ("worker-1", "claude")
    for task in tasks[:3]:
        hub.board.update_task(task, status="done")
        hub.board.set_task(hub.board.get_task(task)["assignee"], None)
        time.sleep(0.01)
    later = add_task(hub, "Task 4")
    hub.crew.schedule()
    assert hub.board.get_task(later)["assignee"] == "fermi"  # idle the longest
    assert hub.crew.hire("admin", "worker", "claude", "max", count=2) == ["worker-2", "worker-3"]
    assert hub.board.actor("worker-2")["effort"] == "max"
    with pytest.raises(BoardError, match="'max' does not suit m"):
        hub.crew.hire("admin", "worker", "m", "max")  # a local model takes no max
    with pytest.raises(BoardError, match="There is no model gpt"):
        hub.crew.hire("admin", "worker", "gpt")
    with pytest.raises(BoardError, match="new name"):
        hub.crew.hire("admin", "worker", "m", name="fermi")
    with pytest.raises(BoardError, match="alone"):
        hub.crew.hire("admin", "worker", "m", count=2, name="bohr")
    hub.board.close()


def test_the_crew_file_limits_the_agents_on_a_model_and_their_effort(config_file, tmp_path, monkeypatch):
    crew = {
        "models": [
            "m",
            {"model": "claude", "effort": "low", "agents": 1},
            {"model": "claude", "effort": "high", "agents": 2},
        ]
    }
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {}, crew)
    assert hub.crew.hire("admin", "worker", "claude", "high", count=2) == ["worker-1", "worker-2"]
    with pytest.raises(BoardError, match=r"may have 2 agent\(s\) on claude at high effort, and has 2"):
        hub.crew.hire("admin", "worker", "claude", "high")
    with pytest.raises(BoardError, match="work at low or high effort; name one, not none"):
        hub.crew.hire("admin", "reviewer", "claude")
    assert hub.crew.hire("admin", "reviewer", "claude", "low") == ["reviewer-1"]
    assert hub.board.actor("reviewer-1")["effort"] == "low"
    with pytest.raises(BoardError, match="may not run on small, only on m, claude"):
        hub.crew.hire("admin", "worker", "small")
    hub.retire(Actor("admin", "admin"), "worker-1", "Done with the first job")
    assert hub.crew.hire("admin", "worker", "claude", "high") == ["worker-3"]  # a retired agent frees its place
    assert hub.crew.hire("admin", "worker", "m", count=5)  # a local model has no limit: its slots bound the work
    hub.board.close()


def test_the_admin_makes_a_role_for_a_special_job(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("m", 1)})
    prompt = "You know floating point: trace where the loss turns NaN."
    with pytest.raises(BoardError, match="There is no role numerics: hire one of worker, reviewer, scribe"):
        hub.crew.hire("admin", "numerics", "claude")
    with pytest.raises(BoardError, match="needs a prompt"):
        hub.crew.hire("admin", "numerics", "claude", like="worker")
    assert hub.crew.hire("admin", "numerics", "claude", name="kahan", like="worker", prompt=prompt) == ["kahan"]
    spec = hub.crew.spec_of("kahan")
    assert (spec.role, spec.kinds, spec.mode, spec.task_tokens) == ("numerics", ["work"], "read", 1000)
    assert spec.prompt.endswith(prompt)
    assert hub.crew.made_roles() == {"numerics": ("worker", prompt)}
    assert hub.crew.hire("admin", "numerics", "m") == ["numerics-1"]  # more of it, with its prompt
    assert hub.crew.spec_of("numerics-1").prompt.endswith(prompt)
    with pytest.raises(BoardError, match="Role numerics exists already"):
        hub.crew.hire("admin", "numerics", "m", like="reviewer", prompt="Another job")
    with pytest.raises(BoardError, match="Role worker exists already"):
        hub.crew.hire("admin", "worker", "m", prompt="A worker with a twist")
    add_task(hub, "General work")
    hub.crew.schedule()  # worker-1 takes it
    general = add_task(hub, "More general work")
    special = add_task(hub, "Trace the NaN", role="numerics")
    hub.crew.schedule()
    assert hub.board.get_task(general)["assignee"] is None  # the special agents take no general work
    assert hub.board.get_task(special)["assignee"] == "kahan"
    assert "numerics" in hub.crew.describe() and "made like worker" in hub.crew.describe()
    hub.board.close()


def test_a_task_assigned_to_a_busy_agent_waits_for_it(swarm):
    first = add_task(swarm, "First")
    swarm.crew.schedule()
    second = swarm.add_task(Actor("admin", "admin"), {"title": "Second", "role": "worker", "to": "worker-1"})
    assert swarm.crew.schedule() == []  # worker-1 is busy, and the task is its own
    finish(swarm, first)
    assert swarm.crew.schedule()[-1] == second


def test_nothing_starts_while_the_swarm_is_paused(swarm):
    add_task(swarm, "Wait")
    swarm.board.set("status", "paused")
    assert swarm.crew.schedule() == []


def finish(hub, task_id, outcome="done", **fields):
    """Report task `task_id` as its agent; its process then ends, as a member's does after its report."""
    task = hub.board.get_task(task_id)
    actor = Actor(task["assignee"], "member")
    data = {"task": task_id, "outcome": outcome, "title": fields.pop("title", "Clamp p"), "body": "Checked.", **fields}
    answer = hub.crew.report(actor, data, hub.post)
    for process in FakeProcess.started:
        if process.command[4] == str(task_id) and process.code is None:
            process.code = 0
    return answer


def test_a_report_sent_again_while_its_first_waits_on_the_board_gets_the_same_post(swarm):
    task = add_task(swarm, "Find the NaN")
    swarm.crew.schedule()
    agent = Actor(swarm.board.get_task(task)["assignee"], "member")
    data = {"task": task, "outcome": "done", "title": "Clamp p", "body": "Checked."}
    entered, release = threading.Event(), threading.Event()

    def slow_post(actor, fields):  # as on a board that answers late: the agent's call times out, and it sends again
        entered.set()
        release.wait(10)
        return swarm.post(actor, fields)

    answers = []
    first = threading.Thread(target=lambda: answers.append(swarm.crew.report(agent, data, slow_post)))
    first.start()
    entered.wait(10)
    again = threading.Thread(target=lambda: answers.append(swarm.crew.report(agent, data, swarm.post)))
    again.start()
    time.sleep(0.2)  # the second waits for the first, past the check that the task still works
    release.set()
    first.join(10)
    again.join(10)
    [conclusion] = [post for post in swarm.board.latest_posts("conclusion", 50) if post["task"] == task]
    assert [answer["post"] for answer in answers] == [conclusion["id"], conclusion["id"]]
    assert swarm.crew.report(agent, data, swarm.post)["post"] == conclusion["id"]  # and once it went in
    assert swarm.board.get_task(task)["status"] == "review"
    other = Actor("worker-2" if agent.name == "worker-1" else "worker-1", "member")
    with pytest.raises(Forbidden, match="is not working on task"):  # never another agent's report
        swarm.crew.report(other, data, swarm.post)


def test_a_conclusion_is_reviewed_by_another_family_first_then_by_any_other_agent(swarm):
    task = add_task(swarm, "Find where the loss becomes NaN")
    swarm.crew.schedule()
    report = finish(swarm, task)
    assert report["status"] == "review"
    conclusion = swarm.board.get_post(report["post"])
    assert (conclusion["type"], conclusion["task"]) == ("conclusion", task)
    review = [entry for entry in swarm.board.tasks() if entry["kind"] == "review"]
    assert [(entry["role"], entry["post"]) for entry in review] == [("reviewer", conclusion["id"])]
    assert swarm.crew.schedule() == [review[0]["id"]]
    assert swarm.board.get_task(review[0]["id"])["model"] == "small"  # another family than the author's, m
    # small is busy: a second review goes to a reviewer of the author's family rather than wait.
    other = add_task(swarm, "Second finding")
    swarm.crew.schedule()
    finish(swarm, other, title="Second")
    swarm.crew.hire("admin", "reviewer", "m")
    [second] = swarm.crew.schedule()
    assert swarm.board.get_task(second)["assignee"] == "reviewer-2"
    # With a reviewer of each family idle, the review of m's work goes to the other family, though the one of
    # m is idle the longest, which would come first otherwise.
    for task_id, agent in ((second, "reviewer-2"), (review[0]["id"], "reviewer-1")):
        swarm.board.update_task(task_id, status="done")
        swarm.board.set_task(agent, None)
    assert swarm.crew.pick("reviewer", None, set(), "review") == ("reviewer-2", "m")
    assert swarm.crew.pick("reviewer", "f", set(), "review") == ("reviewer-1", "small")
    assert swarm.crew.pick("reviewer", "f", {"reviewer-1"}, "review") == (
        "reviewer-2",
        "m",
    )  # else one of the same family


def test_no_agent_reviews_its_own_work(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"reviewer": ("m", 2)})
    author = Actor("reviewer-1", "member")
    conclusion = hub.post(author, {"type": "conclusion", "title": "The loss is clamped"})
    hub.crew.ask_review({"priority": 2}, conclusion)
    with hub.board._write() as db:  # reviewer-1 is idle the longest: it would come first
        db.execute("UPDATE actors SET created = 0 WHERE name = 'reviewer-1'")
    [review] = hub.crew.schedule()
    assert hub.board.get_task(review)["assignee"] == "reviewer-2"
    hub.board.close()


def test_reviews_endorse_challenge_or_flag(swarm):
    task = add_task(swarm, "Find it")
    swarm.crew.schedule()
    conclusion = finish(swarm, task)["post"]
    review = swarm.crew.schedule()[0]
    with pytest.raises(BoardError, match="reports endorse, challenge, flag"):
        swarm.crew.report(Actor("reviewer-1", "member"), {"task": review, "outcome": "done"}, swarm.post)
    challenge = finish(swarm, review, "challenge", title="The test is missing")
    post = swarm.board.get_post(challenge["post"])
    assert (post["type"], post["review"], post["parent"]) == ("review", "challenge", conclusion)
    assert swarm.board.get_post(conclusion)["verdict"] == "contested"
    fix = next(entry for entry in swarm.board.tasks() if entry["kind"] == "revise")
    assert (fix["post"], fix["parent"], fix["role"], fix["priority"]) == (conclusion, task, "worker", 1)
    assert "The test is missing" in fix["detail"]
    assert swarm.board.inbox("admin") == []  # it goes back to be fixed before it comes to the Admin


def test_a_conclusion_reaches_the_admin_with_its_review(swarm):
    task = add_task(swarm, "Find it")
    swarm.crew.schedule()
    conclusion = finish(swarm, task)["post"]
    assert swarm.board.inbox("admin") == []  # it waits for its review
    review = swarm.crew.schedule()[0]
    finish(swarm, review, "endorse", title="Rerun, it holds")
    assert [(item["kind"], item["post"], item["subject"]) for item in swarm.board.inbox("admin")] == [
        ("conclusion", conclusion, f"reviewer-1 endorses #{conclusion}: Rerun, it holds")
    ]


def test_without_reviewers_a_conclusion_goes_to_the_admin_at_once(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, {"worker": ROLES["worker"]}, {"worker": ("m", 1)})
    task = add_task(hub, "Find it")
    hub.crew.schedule()
    conclusion = finish(hub, task)["post"]
    assert [(item["kind"], item["post"]) for item in hub.board.inbox("admin")] == [("conclusion", conclusion)]
    hub.board.close()


def test_a_cancelled_task_stops_its_agent_then_frees_it(swarm):
    task = add_task(swarm, "Not needed")
    swarm.crew.schedule()
    swarm.crew.cancel(task, "admin", "The Admin found it already")
    assert swarm.crew.heartbeat(Actor("worker-1", "member"), {"task": task})["stop"] == "Your task was cancelled."
    with pytest.raises(Forbidden, match="is not working on task"):
        finish(swarm, task)
    assert swarm.board.actor("worker-1")["task"] == task  # busy until its process ends
    FakeProcess.started[-1].code = 0
    swarm.crew.check()
    assert (swarm.board.actor("worker-1")["task"], swarm.board.get_task(task)["status"]) == (None, "cancelled")
    assert swarm.board.events("worker-1")[0]["reason"] == "The Admin found it already"
    with pytest.raises(BoardError, match="is cancelled already"):
        swarm.crew.cancel(task, "admin", "Again")


def test_failed_and_blocked_tasks(swarm):
    failing = add_task(swarm, "Hard one")
    blocked = add_task(swarm, "Needs data")
    swarm.crew.schedule()
    assert finish(swarm, failing, "failed", title="No luck")["status"] == "failed"
    assert swarm.board.get_post(swarm.board.get_task(failing)["result"])["title"].startswith("Could not finish task t")
    assert finish(swarm, blocked, "blocked", title="The data is on a dead disk")["status"] == "open"
    task = swarm.board.get_task(blocked)
    assert (task["status"], task["assignee"]) == ("open", None)
    assert swarm.board.actor("worker-2")["task"] is None
    assert swarm.board.inbox("admin") == []  # the crew helps first
    blocker = task["result"]
    swarm.board.set_after(blocked, [failing])  # it runs again only once planned anew
    swarm.crew.settings.answer_minutes = 0  # no agent answered in its thread
    swarm.crew.check_questions()
    [helping] = [found for found in swarm.board.tasks() if found["kind"] == "answer"]
    assert (helping["title"], helping["post"]) == (f"Unblock #{blocker}: The data is on a dead disk", blocker)
    swarm.crew.schedule()
    assert swarm.board.get_task(helping["id"])["assignee"] == "worker-1"  # not its author
    finish(swarm, helping["id"], "unknown", title="No copy of the data anywhere")
    [item] = swarm.board.inbox("admin")  # nobody could help: the Admin, at once
    assert (item["kind"], item["stakes"], item["post"]) == ("blocker", 3, blocker)
    assert item["subject"] == f"Nobody could unblock #{blocker}; worker-1 tried: No copy of the data anywhere"


def answers_of(hub):
    return [found for found in hub.board.tasks() if found["kind"] == "answer"]


def test_one_task_at_a_time_unblocks_a_task_and_answers_its_other_blockers(swarm):
    blocked = add_task(swarm, "Needs data")
    swarm.crew.schedule()
    swarm.crew.settings.answer_minutes = 0  # no agent answered in their threads

    def blocked_again(title):
        finish(swarm, blocked, "blocked", title=title)  # it goes back to open, and runs again
        swarm.crew.schedule()
        return swarm.board.get_task(blocked)["result"]

    blockers = [blocked_again("The data is on a dead disk"), blocked_again("Still no copy of the data")]
    swarm.crew.check_questions()
    [helping] = answers_of(swarm)
    assert helping["post"] == blockers[1]  # the newest, which says what is needed now
    assert f"Task t{blocked} posted these blockers too: #{blockers[0]}. Answer each in its thread" in helping["detail"]
    meanwhile = blocked_again("The disk is still dead")
    swarm.crew.check_questions()
    assert [found["id"] for found in answers_of(swarm)] == [helping["id"]]  # one at a time: the one that came
    # meanwhile waits for its end
    swarm.board.update_task(helping["id"], status="done")
    swarm.post(Actor("reviewer-1", "member"), {"type": "finding", "title": "A copy is on tape", "reply_to": meanwhile})
    swarm.crew.check_questions()
    assert [found["id"] for found in answers_of(swarm)] == [helping["id"]]  # the first blocker was its to answer
    recurring = blocked_again("No disk at all")
    swarm.crew.check_questions()
    assert [found["post"] for found in answers_of(swarm)] == [blockers[1], recurring]  # the need came back


def test_the_blockers_of_a_task_that_is_over_need_no_help(swarm):
    blocked = add_task(swarm, "Needs data")
    swarm.crew.schedule()
    swarm.crew.settings.answer_minutes = 0
    finish(swarm, blocked, "blocked", title="The data is on a dead disk")
    swarm.crew.cancel(blocked, "admin", "The goal no longer needs the data.")
    swarm.crew.check_questions()
    assert answers_of(swarm) == []


def test_only_the_assignee_reports_and_beats(swarm):
    task = add_task(swarm, "Mine")
    swarm.crew.schedule()
    with pytest.raises(Forbidden, match="worker-2 is not working on task"):
        swarm.crew.heartbeat(Actor("worker-2", "member"), {"task": task})


def test_heartbeats_meter_usage_bring_news_and_enforce_the_budget(swarm):
    task = add_task(swarm, "Find it")
    swarm.crew.schedule()
    worker = Actor("worker-1", "member")
    swarm.board.message("admin", "worker-1", "Look at losses.py first.")
    swarm.post(Actor("worker-2", "member"), {"type": "question", "title": "@worker-1 is it the focal loss?"})
    answer = swarm.crew.heartbeat(
        worker, {"task": task, "turns": 1, "prompt_tokens": 300, "cached_tokens": 50, "completion_tokens": 100}
    )
    assert answer["stop"] is None
    assert answer["messages"] == [
        "[message #1 from admin] Look at losses.py first.\n(Answer it before you report: message to admin with "
        "reply_to 1.)",
        "[worker-2 mentions you in #2] @worker-1 is it the focal loss? (read it with board_read, and answer in its thread what it asks of you)",
    ]
    totals = {"task": task, "turns": 2, "prompt_tokens": 400, "cached_tokens": 50, "completion_tokens": 100}
    assert swarm.crew.heartbeat(worker, totals)["messages"] == []  # heartbeats carry running totals
    spend = swarm.board.spend()
    local = next(row for row in spend["by_tier"] if row["tier"] == "local")
    assert (local["input_tokens"], local["cached_tokens"], local["output_tokens"]) == (400, 50, 100)
    answer = swarm.crew.heartbeat(worker, {"task": task, "turns": 3, "prompt_tokens": 900, "completion_tokens": 150})
    assert answer["stop"] == "Your budget of 1000 tokens for this task is spent."


def test_a_loop_is_warned_once_then_stopped(swarm):
    task = add_task(swarm, "Loop")
    swarm.crew.schedule()
    worker = Actor("worker-1", "member")
    call = 'grep({"pattern": "x"})'
    answer = swarm.crew.heartbeat(worker, {"task": task, "calls": [call] * 3})
    assert answer["messages"][-1].startswith("[hub] You made the same tool call 3 times in a row.")
    assert not any(
        line.startswith("[hub]")
        for line in swarm.crew.heartbeat(worker, {"task": task, "calls": [call] * 4})["messages"]
    )
    assert (
        swarm.crew.heartbeat(worker, {"task": task, "calls": [call] * 5})["stop"]
        == "You made the same tool call 5 times in a row."
    )
    assert swarm.board.events("worker-1")[0]["kind"] == "loop"


def test_a_review_that_fails_for_good_leaves_its_conclusion_to_the_admin(swarm):
    conclusion = swarm.post(Actor("worker-1", "member"), {"type": "conclusion", "title": "The loader drops a batch"})
    review = swarm.board.add_task("hub", f"Review #{conclusion}", role="reviewer", kind="review", post=conclusion)
    for _ in range(2):  # its process dies, the review is tried again, and dies again
        assert review in swarm.crew.schedule()
        FakeProcess.started[-1].code = 1
        swarm.crew.check()
    assert swarm.board.get_task(review)["status"] == "failed"
    [item] = [item for item in swarm.board.inbox("admin") if item["kind"] == "failed"]
    assert item["post"] == conclusion  # the Admin sees the conclusion that waits, with its work and check
    assert item["subject"].endswith(
        f"Conclusion #{conclusion} has no review now: decide it, or add a task to check it."
    )


def test_a_dead_process_is_retried_then_the_task_fails(swarm):
    task = add_task(swarm, "Crashes")
    swarm.crew.schedule()
    FakeProcess.started[-1].code = 1
    swarm.crew.check()
    assert (swarm.board.get_task(task)["status"], swarm.board.actor("worker-1")["task"]) == ("open", None)
    swarm.crew.schedule()
    FakeProcess.started[-1].code = 1
    swarm.crew.check()
    assert swarm.board.get_task(task)["status"] == "failed"
    assert swarm.board.inbox("admin")[0]["kind"] == "failed"
    assert [event["kind"] for event in swarm.board.events()][:2] == ["fail", "retry"]  # after the hires


def test_a_task_without_signs_of_life_is_given_up(swarm):
    task = add_task(swarm, "Hangs")
    swarm.crew.schedule()
    swarm.board.update_task(task, heartbeat=time.time() - 3600)
    swarm.crew.check()
    assert FakeProcess.started[-1].code == -9
    assert swarm.board.get_task(task)["status"] == "open"


def test_long_threads_are_summarized_every_three_posts(swarm):
    worker = Actor("worker-1", "member")

    def summaries():
        return [task for task in swarm.board.tasks() if task["kind"] == "summary"]

    root = swarm.post(worker, {"type": "finding", "title": "Loss is NaN"})
    for title in ("Only after epoch 3", "In fp32 too", "From the focal term", "Of log(0)"):
        swarm.post(worker, {"type": "finding", "title": title, "reply_to": root})
    assert summaries() == []  # five posts: quicker to read than to summarize
    swarm.post(worker, {"type": "question", "title": "Which floor?", "reply_to": root})
    assert [(task["role"], task["post"]) for task in summaries()] == [("scribe", root)]
    swarm.post(worker, {"type": "finding", "title": "1e-7", "reply_to": root})
    assert len(summaries()) == 1  # one at a time
    started = swarm.crew.schedule()
    assert summaries()[0]["id"] in started
    limit = swarm.settings.body_chars
    assert f"in at most {limit} characters, the length of a post" in summaries()[0]["detail"]
    summary = "NaN from log(0) in the focal term; floor 1e-7. " + "More. " * limit
    swarm.crew.report(
        Actor("scribe-1", "member"), {"task": summaries()[0]["id"], "outcome": "done", "body": summary}, swarm.post
    )
    assert swarm.board.get_post(root)["summary"] == summary[:limit]  # as long as a post, more than a third of it
    assert swarm.board.get_post(root)["summarized"] == 7
    short = swarm.post(worker, {"type": "finding", "title": "The loader is slow"})
    swarm.crew.after_post(short, every=1)  # as when its thread closes
    assert [task["post"] for task in summaries()] == [root]  # a short thread closes without a summary


def test_the_digest_has_the_goal_related_posts_and_the_work_of_others(swarm):
    worker = Actor("worker-2", "member")
    related = swarm.post(worker, {"type": "finding", "title": "The focal loss takes log(p) without a floor"})
    swarm.post(worker, {"type": "finding", "title": "The GPU fan is loud"})
    first = add_task(swarm, "Fix the focal loss")
    add_task(swarm, "Check the loader")
    swarm.crew.schedule()
    digest = swarm.crew.digest(Actor("worker-1", "member"), first)
    assert digest.startswith("Goal of the swarm: Find the NaN")
    assert f"#{related} [finding] The focal loss takes log(p) without a floor" in digest
    assert "fan" not in digest.split("Related posts")[1].split("The crew, by role")[0]
    assert "Under way (2):\n- worker-1: task t1 Fix the focal loss\n- worker-2: task t2 Check the loader" in digest
    # The Admin's goal may be longer than a post; the digest keeps the start of it, and says where the rest is.
    goal = swarm.set_goal(Actor("admin", "admin"), "Find the NaN. " + "x" * swarm.settings.body_chars)
    digest = swarm.crew.digest(Actor("worker-1", "member"), first)
    assert f"x ... (the whole goal: board_read #{goal})" in digest
    assert len(digest.split("\n")[0]) < swarm.settings.body_chars + 100


class ScriptedModel:
    """A model that searches the board, reports, then replies, as a worker would."""

    n_ctx = 32768

    def __init__(self):
        self.turn = 0

    def chat(self, messages, tools, think=True, max_tokens=None):
        self.turn += 1
        if self.turn == 1:
            return Reply(
                tool_calls=[ToolCall("c1", "board_search", '{"query": "focal"}')],
                prompt_tokens=500,
                completion_tokens=20,
            )
        if self.turn == 2:
            report = {"outcome": "done", "title": "Clamp p before the log", "body": "log(0) at epoch 3.", "refs": [2]}
            return Reply(
                tool_calls=[ToolCall("c2", "report", json.dumps(report))], prompt_tokens=600, completion_tokens=40
            )
        return Reply(content="Reported the clamp.", prompt_tokens=700, completion_tokens=5)


def test_a_member_does_its_task_end_to_end(swarm, monkeypatch):
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: HostState(error="no ssh in tests"))
    connected = []
    monkeypatch.setattr(member, "connect", lambda *args: connected.append(args) or ScriptedModel())
    monkeypatch.setattr(Hub, "meter", lambda hub: None)  # no probe: the crew trusts the config's slots
    server_thread = threading.Thread(target=swarm.run, daemon=True)
    swarm.board.set("status", "running")
    server_thread.start()
    deadline = time.monotonic() + 5
    while not (swarm.directory / "hub.json").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        swarm.post(Actor("worker-2", "member"), {"type": "finding", "title": "The focal loss underflows"})
        task = add_task(swarm, "Find where the loss becomes NaN")
        deadline = time.monotonic() + 5
        while swarm.board.get_task(task)["status"] != "working" and time.monotonic() < deadline:
            time.sleep(0.05)  # the hub's loop schedules it, with a fake process
        agent = swarm.board.get_task(task)["assignee"]
        with swarm.board._write() as db:
            db.execute("UPDATE actors SET effort = 'high' WHERE name = ?", (agent,))  # as `effort` in the crew file
        client = HubClient(json.loads((swarm.directory / "hub.json").read_text())["port"], swarm.board.token(agent))
        assert member.work(swarm.config, swarm.directory, client, task, "m") == 0
        assert connected[0][1:3] == ("m", "high")  # the agent's effort, over its role's and the model's
        done = swarm.board.get_task(task)
        assert done["status"] == "review"
        conclusion = swarm.board.get_post(done["result"])
        assert (conclusion["type"], conclusion["title"], conclusion["refs"]) == (
            "conclusion",
            "Clamp p before the log",
            [2],
        )
        assert done["turns"] == 3 and done["tokens"] > 0
        run = json.loads((swarm.directory / "runs" / f"{done['run']}.json").read_text())
        assert run["messages"][0]["content"].startswith(f"You are {agent}, a worker in a swarm")
        assert "Goal of the swarm: Find the NaN" in run["messages"][0]["content"]
        assert "#2 [finding] The focal loss underflows" in run["messages"][3]["content"]  # the board_search result
    finally:
        swarm.stop()
        server_thread.join(timeout=15)


def test_the_dispatcher_proposes_tasks_when_the_queue_runs_dry(staffed):
    staffed.crew.schedule()  # nothing to start: the idle workers get tasks planned, from the next round
    started = staffed.crew.schedule()
    dispatch = [task for task in staffed.board.tasks() if task["kind"] == "dispatch"]
    assert [(task["title"], task["role"]) for task in dispatch] == [("Plan tasks for the idle agents", "dispatcher")]
    assert dispatch[0]["detail"].startswith("These agents have nothing to do: worker-1 (worker), worker-2 (worker).")
    assert started == [dispatch[0]["id"]]
    staffed.crew.schedule()
    assert len([task for task in staffed.board.tasks() if task["kind"] == "dispatch"]) == 1  # one at a time
    dispatcher = Actor("dispatcher-1", "staff")
    created = staffed.add_task(dispatcher, {"title": "Find where the loss becomes NaN", "role": "worker"})
    report = staffed.crew.report(
        dispatcher, {"task": dispatch[0]["id"], "outcome": "done", "body": f"Created #{created}."}, staffed.post
    )
    assert staffed.board.get_post(report["post"])["type"] == "action"
    staffed.crew.schedule()
    assert staffed.board.get_task(created)["status"] == "working"
    assert len([task for task in staffed.board.tasks() if task["kind"] == "dispatch"]) == 1  # work is in the queue


def test_an_approved_plan_goes_to_the_dispatcher(staffed):
    admin = Actor("admin", "admin")
    plan = staffed.post(admin, {"type": "proposal", "title": "Plan: bisect the epochs, then the loss terms"})
    assert staffed.crew.dispatch(f"Turn plan #{plan} into tasks", post=plan) is not None
    task = next(task for task in staffed.board.tasks() if task["kind"] == "dispatch")
    assert (task["post"], task["priority"]) == (plan, 1)


def test_a_spent_budget_stops_the_task_without_the_moderator(staffed):
    task = add_task(staffed, "Big job")
    staffed.crew.schedule()
    agent = Actor(staffed.board.get_task(task)["assignee"], "member")
    answer = staffed.crew.heartbeat(agent, {"task": task, "turns": 9, "prompt_tokens": 10**7})
    assert answer["stop"].startswith("Your budget of ") and answer["stop"].endswith(" tokens for this task is spent.")
    assert [t for t in staffed.board.tasks() if t["kind"] == "moderate"] == []  # running out is no misconduct


def test_a_loop_goes_to_the_moderator(staffed):
    task = add_task(staffed, "Loop")
    staffed.crew.schedule()
    call = 'grep({"pattern": "x"})'
    staffed.crew.heartbeat(Actor("worker-1", "member"), {"task": task, "calls": [call] * 5})
    moderate = [entry for entry in staffed.board.tasks() if entry["kind"] == "moderate"]
    assert [entry["title"] for entry in moderate] == ["Look into worker-1: made the same tool call 5 times in a row"]
    assert call in moderate[0]["detail"]


def test_the_staff_hide_posts_lock_threads_and_mute(staffed):
    moderator = Actor("moderator-1", "staff")
    noise = staffed.post(Actor("worker-1", "member"), {"type": "finding", "title": "Still running"})
    with pytest.raises(Forbidden, match="may not reject post"):
        staffed.moderate_post(Actor("worker-2", "member"), noise, "reject", "noise")
    with pytest.raises(BoardError, match="needs a reason"):
        staffed.moderate_post(moderator, noise, "reject", " ")
    staffed.moderate_post(moderator, noise, "reject", "A progress note, not a finding")
    assert staffed.board.get_post(noise)["state"] == "hidden"
    told = staffed.board.unseen("worker-1")[0][-1]
    assert (told["sender"], told["body"]) == (
        "moderator-1",
        f"I hid your post #{noise}: A progress note, not a finding",
    )
    staffed.moderate_post(moderator, noise, "lock", "Settled")
    assert staffed.board.get_post(noise)["locked"] == 1
    with pytest.raises(BoardError, match="1 to 60 minutes"):
        staffed.mute(moderator, "worker-1", 90, "Loops")
    staffed.mute(moderator, "worker-1", 10, "Loops")
    assert staffed.board.actor("worker-1")["status"] == "muted"
    add_task(staffed, "For an unmuted worker")
    staffed.crew.schedule()
    assert staffed.board.actor("worker-1")["task"] is None  # muted agents take no tasks
    staffed.board.set_status("worker-1", "muted", until=time.time() - 1)
    assert staffed.board.expire_statuses() == ["worker-1"]
    assert staffed.board.actor("worker-1")["status"] == "active"


def test_a_decision_closes_the_task_of_its_conclusion(swarm):
    accepted = add_task(swarm, "One")
    rejected = add_task(swarm, "Two")
    swarm.crew.schedule()
    first = finish(swarm, accepted)["post"]
    second = finish(swarm, rejected, title="Wrong")["post"]
    admin = Actor("admin", "admin")
    swarm.decide(admin, {"posts": [first], "verdict": "accepted", "reason": "Verified"})
    swarm.decide(admin, {"posts": [second], "verdict": "rejected", "reason": "No evidence"})
    assert (swarm.board.get_task(accepted)["status"], swarm.board.get_task(rejected)["status"]) == ("done", "failed")


def test_a_stopped_swarm_removes_its_worktrees_and_keeps_the_branches(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "calc.py").write_text("x = 1\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "Start"], check=True)
    directory = tmp_path / "swarm"
    directory.mkdir()
    task = {"id": 7, "title": "Fix x", "kind": "work", "parent": None}
    found = branches.worktree(repo, directory, task, "fermi")
    assert found is not None
    path, branch = found
    (path / "calc.py").write_text("x = 2\n")
    assert branches.commit(path, task, "fermi") is not None
    assert branches.worktree(repo, directory, task, "dirac") == (path, branch)  # a retry, on the same branch
    fix = {"id": 9, "title": "Fix #3: x", "kind": "revise", "parent": 7}
    assert branches.worktree(repo, directory, fix, "dirac") == (path, branch)  # a fix, on the branch it fixes
    branches.remove_worktrees(repo, directory)
    assert not path.exists()
    listed = subprocess.run([*git, "worktree", "list"], capture_output=True, text=True).stdout
    assert str(path) not in listed
    assert subprocess.run([*git, "show", f"{branch}:calc.py"], capture_output=True, text=True).stdout == "x = 2\n"


def test_the_owner_picks_the_agents_one_by_one_and_the_hub_keeps_the_crew_so(config_file, tmp_path, monkeypatch):
    specialists = {"numerics": {"description": "Knows floating point.", "models": ["m"]}}
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {}, specialists=specialists)
    owner = Actor(getpass.getuser(), "user")
    picked = {"mode": "explicit", "admin": ADMIN_PICK, "agents": [
        {"role": "worker", "model": "m", "count": 2}, {"role": "reviewer", "model": "claude", "effort": "low", "count": 1},
    ]}  # fmt: skip
    answer = hub.set_crew(owner, picked)
    hired = sorted((agent["role"], agent["model"], agent["effort"]) for agent in answer["agents"])
    assert hired == [("reviewer", "claude", "low"), ("worker", "m", None), ("worker", "m", None)]
    assert [(offer["model"], offer["agents"]) for offer in answer["offers"]] == [("m", 2), ("claude", 1)]
    items = [item for item in hub.board.inbox("admin") if item["kind"] == "picked"]
    assert len(items) == 1 and "set the crew: the agents 2 worker on m, 1 reviewer on claude. The hub hires" in (
        items[0]["subject"])  # fmt: skip
    with pytest.raises(BoardError, match="may have 2 agent"):
        hub.crew.hire("admin", "worker", "m")  # the Admin does not grow it
    first, second = [agent["name"] for agent in hub.crew.agents() if agent["role"] == "worker"]
    hub.board.set_task(first, 1)
    hub.board.set_task(second, 2)
    hub.set_crew(
        owner, {"mode": "explicit", "admin": ADMIN_PICK, "agents": [{"role": "worker", "model": "m", "count": 1}]}
    )
    assert [agent["name"] for agent in hub.crew.agents()] == [first, second]  # the reviewer retired; both work
    items = [item for item in hub.board.inbox("admin") if item["kind"] == "picked"]
    assert len(items) == 1 and "the agents 1 worker on m" in items[0]["subject"]  # the latest change alone
    hub.board.set_task(second, None)
    hub.tick()  # once its task is over, the worker beyond the crew retires
    assert [agent["name"] for agent in hub.crew.agents()] == [first]
    hub.board.set_task(first, None)
    hub.retire(Actor("admin", "admin"), first, "Not needed")
    hub.tick()  # the crew stays as its owner picked it
    assert [agent["role"] for agent in hub.crew.agents()] == ["worker"]
    for data, why in (
        ({"mode": "explicit", "admin": ADMIN_PICK, "agents": []}, "at least one agent"),
        (
            {"mode": "explicit", "admin": ADMIN_PICK, "agents": [{"role": "nope", "model": "m"}]},
            "no role or specialist",
        ),
        (
            {"mode": "explicit", "admin": ADMIN_PICK, "agents": [{"role": "worker", "model": "nope"}]},
            "no model agents run on",
        ),
        (
            {"mode": "explicit", "admin": ADMIN_PICK, "agents": [{"role": "worker", "model": "m", "count": 21}]},
            "between 1 and 20",
        ),
        (
            {"mode": "explicit", "admin": ADMIN_PICK, "agents": [{"role": "worker", "model": "m", "effort": "max"}]},
            "does not suit m",
        ),
        (
            {"mode": "explicit", "admin": ADMIN_PICK, "agents": [{"role": "numerics", "model": "claude"}]},
            "a numerics works on m, not on claude",
        ),
        ({"mode": "quota", "models": ["local"]}, "Pick the Admin's model"),
        ({"mode": "explicit", "agents": [{"role": "worker", "model": "m"}]}, "Pick the Admin's model"),  # never none
        ({"mode": "explicit", "admin": {"models": []}, "agents": [{"role": "worker", "model": "m"}]}, "Admin's model"),
        ({"mode": "quota", "models": [], "admin": {"models": ["claude"]}}, "at least one model"),
        ({"mode": "quota", "models": ["local"], "admin": {"models": ["nope"]}}, "nope, which is not in models"),
        ({"mode": "both"}, "agent by agent"),
    ):
        with pytest.raises(BoardError, match=why):
            hub.set_crew(owner, data)
    with pytest.raises(Forbidden):
        hub.set_crew(Actor("admin", "admin"), picked)


def test_a_picked_crew_is_hired_as_room_comes_and_the_admin_is_never_asked_to_hire(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {})
    owner, admin = Actor(getpass.getuser(), "user"), Actor("admin", "admin")
    hub.set_crew(
        owner, {"mode": "explicit", "admin": ADMIN_PICK, "agents": [{"role": "worker", "model": "m", "count": 3}]}
    )
    hub.tick()
    assert [item["kind"] for item in hub.board.inbox("admin")] == ["picked"]  # complete, but no wake saw it yet
    old = [agent["name"] for agent in hub.crew.agents()]
    for number, name in enumerate(old, 1):
        hub.board.set_task(name, number)  # all three at work
    hub.set_crew(
        owner,
        {
            "mode": "explicit",
            "admin": ADMIN_PICK,
            "agents": [{"role": "worker", "model": "m", "effort": "high", "count": 3}],
        },
    )
    assert [agent["name"] for agent in hub.crew.agents()] == old  # no room yet: they work on
    hub.board.raise_item("admin", "hire", "3 ready task(s) wait. Room to hire: m 2 free slot(s).", stakes=2)
    hub.board.set("admin_handled", str(time.time()))  # a wake saw the change
    hub.board.set_task(old[0], None)
    hub.tick()  # one ends its task and retires: its place is taken at once, not once all three are over
    efforts = sorted(str(agent["effort"]) for agent in hub.crew.agents())
    assert efforts == ["None", "None", "high"]
    assert not [item for item in hub.board.inbox("admin") if item["kind"] == "hire"]  # the hub hires a picked crew
    [picked] = [item for item in hub.board.inbox("admin") if item["kind"] == "picked"]  # open while it is not done
    for name in old[1:]:
        hub.board.set_task(name, None)
    hub.tick()
    assert sorted(str(agent["effort"]) for agent in hub.crew.agents()) == ["high", "high", "high"]
    assert not [item for item in hub.board.inbox("admin") if item["kind"] == "picked"]  # done: the crew is as picked
    assert hub.board.inbox_item(picked["id"])["resolution"] == "The hub hired the crew its owner picked."
    with pytest.raises(BoardError, match="picked the crew agent by agent"):
        route(hub, admin, "POST", "/api/agents", {}, {"role": "worker", "model": "m"})  # nor does the Admin hire
    monkeypatch.setattr(hub.crew, "backlog", lambda: {"worker": 3})  # tasks wait, and there would be room
    monkeypatch.setattr(hub.crew, "room", lambda: ["m 2 free slot(s)"])
    hub.board.set("backlog_since", str(time.time() - 3600))
    hub.crew.ask_to_hire()
    assert not [item for item in hub.board.inbox("admin") if item["kind"] == "hire"]  # nothing for the Admin to hire
    hub.set_crew(owner, {"mode": "quota", "models": ["local"], "admin": {"models": ["claude"]}})
    hub.crew.ask_to_hire()
    assert [item["kind"] for item in hub.board.inbox("admin") if item["kind"] == "hire"] == ["hire"]  # a quota's Admin


def test_a_task_for_the_dispatcher_plans(staffed):
    admin = Actor("admin", "admin")
    plan = staffed.add_task(admin, {"title": "Plan the work", "role": "dispatcher"})
    assigned = staffed.add_task(admin, {"title": "Plan more", "to": "dispatcher-1"})
    work = staffed.add_task(admin, {"title": "Fix it", "role": "worker"})
    kinds = [staffed.board.get_task(task)["kind"] for task in (plan, assigned, work)]
    assert kinds == ["dispatch", "dispatch", "work"]  # the hub counts them as planning: it plans no more meanwhile
    assert {task["id"] for task in staffed.crew.in_flight("dispatch")} == {plan, assigned}


def test_the_owner_retires_an_agent_and_the_crew_keeps_one_fewer(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {})
    owner = Actor(getpass.getuser(), "user")
    hub.set_crew(
        owner, {"mode": "explicit", "admin": ADMIN_PICK, "agents": [{"role": "worker", "model": "m", "count": 2}]}
    )
    first, second = [agent["name"] for agent in hub.crew.agents()]
    answer = hub.owner_retire(owner, first)
    assert [agent["name"] for agent in answer["agents"]] == [second]
    assert answer["settings"]["agents"] == [{"role": "worker", "model": "m", "effort": None, "count": 1}]
    hub.tick()
    assert [agent["name"] for agent in hub.crew.agents()] == [second]  # the hub does not hire it again
    with pytest.raises(BoardError, match="may have 1 agent"):
        hub.crew.hire("admin", "worker", "m")  # nor does anyone else
    [event] = [event for event in hub.board.events() if event["kind"] == "retire"]
    assert (event["actor"], event["reason"]) == (owner.name, f"Its owner, {owner.name}, retired it.")
    with pytest.raises(Forbidden):
        hub.owner_retire(Actor("admin", "admin"), second)
    for name in ("nobody", "admin", owner.name):  # only an agent of the crew retires, not the Admin or a user
        with pytest.raises(NotFound):
            hub.owner_retire(owner, name)
    with pytest.raises(BoardError, match="retired already"):
        hub.owner_retire(owner, first)
    assert hub.crew_settings(owner)["settings"]["agents"][0]["count"] == 1  # which leaves the crew as it was
    hub.set_crew(owner, {"mode": "quota", "models": ["local"], "admin": {"models": ["claude"]}})
    answer = hub.owner_retire(owner, second)  # with a quota, the agent retires and the quota stays
    assert answer["agents"] == [] and answer["settings"]["models"] == ["local"]


def test_agents_on_a_model_that_left_the_config_retire_once_their_task_is_over(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {})
    owner, admin = Actor(getpass.getuser(), "user"), Actor("admin", "admin")
    hub.set_crew(
        owner, {"mode": "explicit", "admin": ADMIN_PICK, "agents": [{"role": "worker", "model": "m", "count": 2}]}
    )
    first, second = [agent["name"] for agent in hub.crew.agents()]
    task = hub.add_task(admin, {"title": "Fix it", "role": "worker"})
    hub.board.set_task(first, task)
    del hub.config.models["m"]  # the daemon restarted on a config without it
    assert not hub.crew.free("m", "work") and hub.crew.planner(set()) is None  # it takes no task
    hub.tick()
    assert [agent["name"] for agent in hub.crew.agents()] == [first]  # its task is not cut short
    [item] = [item for item in hub.board.inbox("admin") if item["kind"] == "crew"]
    assert item["subject"].startswith(f"Retired {second} on m: the model left F9 AI's config")
    hub.board.set_task(first, None)
    hub.tick()
    assert hub.crew.agents() == []  # and the hub hires none again on it
    reasons = {event["subject"]: event["reason"] for event in hub.board.events() if event["kind"] == "retire"}
    assert reasons == {name: "Its model, m, left F9 AI's config." for name in (first, second)}
    again = Hub(hub.config, hub.directory, hub.config_file)  # the hub starts again on its stored crew, which names m
    assert again.config.crew.admin.models == ["claude"] and again.config.crew.models == []
    again.board.close()
    # A subforum's crew keeps the models there are.
    settings = {
        "mode": "quota",
        "admin": {"models": ["m", "claude"], "efforts": {"m": "high", "claude": "max"}},
        "models": ["local", "m", {"model": "m", "agents": 2}, {"model": "claude", "agents": 1}],
    }
    crew = crew_of(kept_crew(settings, hub.config.models), hub.config.models)
    assert crew.admin.models == ["claude"] and crew.admin.efforts == {"claude": "max"}
    assert [(offer.model, offer.agents) for offer in crew.models] == [("small", None), ("claude", 1)]
    assert kept_crew({**settings, "admin": {"models": ["m"]}}, hub.config.models)["admin"] is None
    picked = {"mode": "explicit", "admin": ADMIN_PICK, "agents": [{"role": "worker", "model": "m"}]}
    assert kept_crew(picked, hub.config.models)["agents"] == []
    with pytest.raises(BoardError, match="no model agents run on"):
        hub.set_crew(owner, picked)  # what its owner picks names models of the config


def test_a_quota_of_all_lets_the_admin_hire_on_every_model_of_the_swarm(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {})
    owner = Actor(getpass.getuser(), "user")
    answer = hub.set_crew(owner, {"mode": "quota", "models": ["all"], "admin": {"models": ["claude"]}})
    assert [(offer["model"], offer["agents"]) for offer in answer["offers"]] == [
        ("m", None),
        ("small", None),
        ("claude", None),
    ]
    assert answer["settings"]["models"] == ["all"]
    [event] = [event for event in hub.board.events() if event["kind"] == "crew"]
    assert event["reason"] == "The crew is set: a quota for the Admin to hire within: every model of F9 AI."
    hub.crew.hire("admin", "reviewer", "claude")  # a Claude model too


def test_the_crew_history_says_who_hired_retired_or_changed_whom_and_why(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {})
    owner, admin = Actor(getpass.getuser(), "user"), Actor("admin", "admin")
    hub.crew.hire("admin", "worker", "m")
    hub.board.log("wake", "hub", "swarm", "The Admin wakes.")  # no crew's business
    hub.set_crew(owner, {"mode": "quota", "admin": ADMIN_PICK, "models": ["local"]})
    hub.retire(admin, "worker-1", "No work for it.")
    history = route(hub, Actor("viewer", "viewer"), "GET", "/api/crew/history", {}, {})  # anyone who reads the crew
    assert [(event["kind"], event["actor"], event["subject"]) for event in history] == [
        ("retire", "admin", "worker-1"),
        ("crew", owner.name, "swarm"),
        ("hire", "admin", "worker-1"),
    ]  # the latest first
    assert history[2]["reason"] == "Hired as worker on m." and history[0]["reason"] == "No work for it."
    hub.board.close()
