import time

import pytest
from test_crew import ROLES, STAFF, add_task, finish, make_swarm
from test_teamwork import Direct

from f9_ai.swarm.admin import briefing
from f9_ai.swarm.board import BoardError, planning_text
from f9_ai.swarm.powers import Actor

ADMIN = Actor("admin", "admin")


class Clock:
    """The time the hub reads, moved on by hand."""

    def __init__(self, monkeypatch):
        self.now = time.time()
        monkeypatch.setattr(time, "time", lambda: self.now)

    def wait(self, seconds):
        self.now += seconds


def census_hub(config_file, tmp_path, monkeypatch, roster):
    """Return a hub whose census, t1, one worker works on, while two ranges wait for it: the other workers idle."""
    hub = make_swarm(config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, roster)
    census = add_task(hub, "Census of the base")
    for number in (1, 2):
        hub.add_task(ADMIN, {"title": f"Pass over range {number}", "role": "worker", "after": [census]})
    assert hub.crew.schedule() == [census]  # the ranges are coming: no plan for the idle workers
    return hub


@pytest.fixture
def census(config_file, tmp_path, monkeypatch):
    hub = census_hub(config_file, tmp_path, monkeypatch, {"worker": ("claude", 3), "dispatcher": ("small", 1)})
    yield hub
    hub.board.close()


def idle_workers(hub):
    return [f"worker-{n}" for n in (1, 2, 3) if f"worker-{n}" != hub.board.get_task(1)["assignee"]]


def test_a_task_under_way_holds_up_the_work_that_waits_for_it_while_agents_that_could_take_it_idle(census):
    assert census.crew.held_up() == {1: {"tasks": [2, 3], "alone": [2, 3], "agents": idle_workers(census)}}
    first, second = idle_workers(census)
    round_task = census.board.add_task("hub", "Round 1", role="worker", kind="discuss", assignee=second)
    census.board.update_task(round_task, status="working")
    census.board.set_task(second, round_task)
    assert census.crew.held_up()[1]["agents"] == [first, second]  # a round gives way to any task
    add_task(census, "Something ready")  # one of them takes it at the next round: it is not held up
    assert len(census.crew.held_up()[1]["agents"]) == 1


def test_the_hub_counts_the_agent_minutes_a_wait_costs_and_logs_them_once_it_ends(census, monkeypatch):
    clock = Clock(monkeypatch)
    census.crew.check_held()
    clock.wait(30)
    census.crew.check_held()
    clock.wait(600)  # a pause, or the hub stopped: one round counts HELD_STEP at most
    census.crew.check_held()
    [entry] = census.crew.held().values()
    assert (entry["tasks"], entry["minutes"]) == ([2, 3], 2.0)
    assert float(census.board.get("held_minutes")) == 2.0
    state = Direct(census, ADMIN).get("/api/state")
    assert state["held"][0]["task"] == 1 and state["held_minutes"] == 2.0
    finish(census, 1)  # the census reported: the ranges may start
    census.crew.check_held()
    assert census.crew.held() == {}
    [event] = [event for event in census.board.events() if event["kind"] == "held"]
    assert event["reason"] == (
        "Task t1 held up t2-t3 while agents that could take them had nothing to do: 2 agent-minutes. The waits were "
        "laid by admin (2)."
    )
    assert "waited 2 agent-minutes for tasks under way" in planning_text(census.board.planning())


def test_a_wait_that_holds_agents_too_long_has_the_plan_re_formed_once_then_the_admin_hears(census, monkeypatch):
    clock = Clock(monkeypatch)
    census.settings.replan_agents = 2
    census.crew.check_held()
    clock.wait(census.settings.replan_minutes * 60 - 30)
    census.crew.check_held()
    assert [task for task in census.board.tasks() if task["title"].startswith("Re-plan")] == []  # not yet
    clock.wait(30)
    census.crew.check_held()
    [plan] = [task for task in census.board.tasks() if task["title"].startswith("Re-plan")]
    assert (plan["title"], plan["kind"], plan["role"]) == (
        "Re-plan around t1: 2 tasks wait while 2 agents idle",
        "dispatch",
        "dispatcher",
    )
    assert plan["detail"].startswith(f"Open work waits for the tasks below, t2-t3, while 2 agents that could take it "
                                     f"have nothing to do: {', '.join(idle_workers(census))}.")  # fmt: skip
    assert "1. Split what is left of the tasks above into tasks for them" in plan["detail"]
    assert "- t1 Census of the base (working, " in plan["detail"]
    clock.wait(census.settings.replan_minutes * 60)  # no planner took it yet
    census.crew.check_held()
    assert len([task for task in census.board.tasks() if task["title"].startswith("Re-plan")]) == 1  # on its way
    assert [item for item in census.board.inbox("admin") if item["kind"] == "held"] == []
    census.board.update_task(plan["id"], status="done")  # the planner changed nothing
    clock.wait(census.settings.replan_minutes * 60)
    census.crew.check_held()
    census.crew.check_held()
    [item] = [item for item in census.board.inbox("admin") if item["kind"] == "held"]
    assert item["subject"].startswith("t1 still hold up t2-t3 after the plan around them, while 2 agents")
    assert len([task for task in census.board.tasks() if task["title"].startswith("Re-plan")]) == 1
    assert [event["kind"] for event in census.board.events() if event["kind"] == "replan"] == ["replan"]


def test_without_a_planner_the_admin_hears_of_held_up_work_at_once(config_file, tmp_path, monkeypatch):
    hub = census_hub(config_file, tmp_path, monkeypatch, {"worker": ("claude", 3)})
    try:
        clock = Clock(monkeypatch)
        hub.settings.replan_agents = 2
        hub.crew.check_held()
        clock.wait(hub.settings.replan_minutes * 60)
        hub.crew.check_held()
        hub.crew.check_held()
        [item] = [item for item in hub.board.inbox("admin") if item["kind"] == "held"]
        assert item["subject"].startswith("Open work waits for the tasks below, t2-t3")
    finally:
        hub.board.close()


def test_fewer_idle_agents_than_replan_agents_or_a_subforum_wrapping_up_plan_nothing(census, monkeypatch):
    clock = Clock(monkeypatch)
    census.crew.check_held()
    clock.wait(census.settings.replan_minutes * 60)
    census.crew.check_held()  # 2 agents idle, fewer than the default 3
    census.settings.replan_minutes = 0  # turned off
    census.settings.replan_agents = 1
    census.crew.check_held()
    assert [task for task in census.board.tasks() if task["title"].startswith("Re-plan")] == []
    assert [item for item in census.board.inbox("admin") if item["kind"] == "held"] == []


def test_the_agent_on_a_task_that_holds_work_up_hears_it_and_the_frontier_and_briefing_name_it(census):
    census.crew.check_held()
    agent = Actor(census.board.get_task(1)["assignee"], "member")

    def hints(turns):
        news = census.crew.heartbeat(agent, {"task": 1, "turns": turns})["messages"]
        return [line for line in news if "wait for your task" in line]

    first, second = idle_workers(census)
    assert hints(1) == [
        f"[hub] 2 tasks wait for your task alone, t2-t3, while 2 agents that could take them have nothing to do: "
        f"{first}, {second}. Hand them what you can as soon as you can: release to each the part of your result it "
        "needs, such as its list of items, and it starts on it; or split parts of your task off for them with "
        "split_task, each with its own items, for their role."
    ]
    assert hints(2) == [] and len(hints(6)) == 1  # every HELD_EVERY turns
    frontier = census.crew.frontier()
    assert frontier.startswith("Held up: open work waits for these tasks while agents that could take it have nothing")
    assert "- t1 [worker] Census of the base (working, " in frontier and "holds up t2-t3, while 2 agents" in frontier
    assert "Held up: open work waits" in briefing(census.crew)
    assert "holds up t2-t3, while 2 agents" in census.crew.node(task=1)


def test_a_message_to_a_task_reaches_its_agent_or_waits_for_whoever_takes_it(census):
    worker = Actor(census.board.get_task(1)["assignee"], "member")
    other = Actor(idle_workers(census)[0], "member")
    early = census.message(worker, {"to": "t2", "body": "Range 1 is arxiv-0704 to arxiv-1203."})
    assert census.board.get_message(early)["recipient"] == "t2"  # no agent has it yet
    assert census.board.get_message(early)["kind"] == "notice"  # it needs no answer
    sent = census.message(other, {"to": "t1", "body": "Which ranges are done?"})
    assert census.board.get_message(sent)["recipient"] == worker.name  # the agent working on it
    with pytest.raises(BoardError, match="Task t1 is your own"):
        census.message(worker, {"to": "t1", "body": "Hello"})
    with pytest.raises(BoardError, match="There is no task t99"):
        census.message(worker, {"to": "task 99", "body": "Hello"})
    census.message(worker, {"to": other.name, "body": "None yet."})  # it answers before it reports
    finish(census, 1)
    census.crew.schedule()
    taker = Actor(census.board.get_task(2)["assignee"], "member")
    digest = census.crew.digest(taker, 2)
    assert (
        "Messages to your task before you took it; answer one that asks something with message, to its sender:\n"
        f"- #{early} from {worker.name}: Range 1 is arxiv-0704 to arxiv-1203." in digest
    )
    assert f"Your task in the work graph: it waits for t1 (review, {worker.name}). Message any of them" in digest
    assert "these wait for it" not in digest
    assert f"these wait for it: t2 (working, {taker.name}); t3 (" in census.crew.neighbours(census.board.get_task(1))


def test_work_that_waits_for_several_tasks_is_held_up_by_each_and_named_once_for_them(census):
    other = add_task(census, "Count the topics")
    final = census.add_task(ADMIN, {"title": "End census", "role": "worker", "after": [1, other]})
    census.crew.schedule()  # one idle worker takes the count
    census.crew.check_held()
    held = census.crew.held()
    assert held[1]["tasks"] == [2, 3, final] and held[1]["alone"] == [2, 3]
    agent = Actor(census.board.get_task(other)["assignee"], "member")
    news = census.crew.heartbeat(agent, {"task": other, "turns": 1})["messages"]
    assert not [line for line in news if "wait for your task" in line]  # a part of its result starts nothing
    census.board.update_task(2, status="cancelled")  # the ranges gone, both hold up the end census alone
    census.board.update_task(3, status="cancelled")
    census.crew.check_held()
    lines = [line for line in census.crew.frontier().splitlines() if "holds up" in line or "hold up" in line]
    assert len(lines) == 1 and lines[0].startswith(f"- t1, t{other} hold up t{final}, while 1 agent that could take")
