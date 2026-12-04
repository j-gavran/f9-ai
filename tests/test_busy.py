import json
import time

import pytest
from conftest import BASE
from test_crew import ROLES, STAFF, add_task, finish, make_swarm
from test_teamwork import Direct

from f9_ai.swarm import crew as crew_module
from f9_ai.swarm import hub as hub_module
from f9_ai.swarm.admin import AdminTools, briefing
from f9_ai.swarm.board import URGENT, BoardError
from f9_ai.swarm.powers import Actor, Forbidden

ADMIN = Actor("admin", "admin")


@pytest.fixture
def staffed(config_file, tmp_path, monkeypatch):
    """Return a hub with three workers on Claude, whose slots are never short, and a dispatcher."""
    roster = {"worker": ("claude", 3), "dispatcher": ("small", 1)}
    hub = make_swarm(config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, roster)
    yield hub
    hub.board.close()


def plans(hub):
    return [task for task in hub.board.tasks() if task["kind"] == "dispatch"]


def plan_done(hub, plan):
    """Have the dispatcher finish its plan `plan` without creating a task."""
    hub.crew.schedule()
    dispatcher = Actor(hub.board.get_task(plan["id"])["assignee"], "staff")
    hub.crew.report(dispatcher, {"task": plan["id"], "outcome": "done", "body": "Nothing to plan."}, hub.post)


def test_idle_agents_get_tasks_planned_while_others_work(staffed):
    task = add_task(staffed, "Find where the loss becomes NaN")
    assert staffed.crew.schedule() == [task]
    busy = staffed.board.get_task(task)["assignee"]
    idle = [f"worker-{n} (worker)" for n in (1, 2, 3) if f"worker-{n}" != busy]
    [plan] = plans(staffed)  # one task in flight does not keep the other two workers busy
    assert (plan["title"], plan["role"], plan["priority"]) == ("Plan tasks for the idle agents", "dispatcher", 1)
    assert plan["detail"].startswith(f"These agents have nothing to do: {', '.join(idle)}. Plan a small task for each")
    assert "Never a task that only reviews, checks or reruns work that is done" in plan["detail"]
    staffed.crew.schedule()
    assert len(plans(staffed)) == 1  # one plan at a time


def test_no_plan_while_open_tasks_wait_for_the_idle_agents(staffed):
    for title in ("One", "Two", "Three"):
        add_task(staffed, title)
    staffed.crew.keep_busy()  # between two rounds: the next one gives the open tasks to the idle workers
    assert plans(staffed) == [] and staffed.crew.unoccupied() == []


def test_no_plan_for_idle_agents_whose_work_waits_for_results_on_their_way(config_file, tmp_path, monkeypatch):
    roles = {**ROLES, **STAFF, "tester": {"mode": "read"}}
    hub = make_swarm(
        config_file,
        tmp_path,
        monkeypatch,
        roles,
        {"worker": ("claude", 1), "tester": ("claude", 1), "dispatcher": ("small", 1)},
    )
    try:
        first = add_task(hub, "Write module a")
        add_task(hub, "Write module b")  # ready, with no free worker: other work waits for nothing
        hub.add_task(ADMIN, {"title": "Test module a", "role": "tester", "after": [first]})
        assert hub.crew.schedule() == [first]
        hub.crew.keep_busy()
        assert plans(hub) == []  # the tester's work is laid out, and comes when module a reports
        hub.crew.cancel(first, "admin", "Wrong approach")  # now it waits for nothing that will come
        hub.crew.keep_busy()
        assert [plan["detail"].split(":")[1].split(".")[0].strip() for plan in plans(hub)] == ["tester-1 (tester)"]
    finally:
        hub.board.close()


def test_no_plan_for_idle_agents_while_the_admin_judges_whether_the_goal_is_met(staffed):
    item = staffed.board.raise_item("admin", "done", "No work is left: every task of the work is over.")
    staffed.crew.keep_busy()
    assert plans(staffed) == []  # the Admin adds what is missing, or wraps up
    staffed.board.resolve(item, "More is needed: added it.")
    staffed.crew.keep_busy()
    assert len(plans(staffed)) == 1


def test_planning_backs_off_while_its_plans_leave_agents_idle(staffed):
    staffed.crew.schedule()
    [first] = plans(staffed)
    plan_done(staffed, first)
    staffed.crew.schedule()
    assert len(plans(staffed)) == 1  # the next plan only after swarm.dispatch_minutes
    minutes = staffed.settings.dispatch_minutes
    staffed.board.set("last_dispatch", str(time.time() - minutes * 60 - 1))
    staffed.crew.schedule()
    assert len(plans(staffed)) == 1  # its plan left them idle: twice as long now
    staffed.board.set("last_dispatch", str(time.time() - 2 * minutes * 60 - 1))
    staffed.crew.schedule()
    second = plans(staffed)[-1]
    assert len(plans(staffed)) == 2
    plan_done(staffed, second)
    staffed.board.set("last_dispatch", str(time.time() - 2 * minutes * 60 - 1))
    staffed.crew.schedule()
    assert len(plans(staffed)) == 2  # four times as long
    add_task(staffed, "Work at last")
    for title in ("More", "And more"):
        add_task(staffed, title)
    staffed.crew.schedule()
    assert staffed.board.get("idle_plans") == "2"  # busy between two idle spells: planning keeps its pace
    staffed.board.set("busy_since", str(time.time() - minutes * 60 - 1))
    staffed.crew.keep_busy()
    assert staffed.board.get("idle_plans") == "0"  # busy for a while: the next idle agent gets a plan at once


def test_a_result_that_other_work_waits_for_is_no_news_for_planning(staffed):
    board, crew = staffed.board, staffed.crew
    before = crew.news_mark()
    module = add_task(staffed, "Write module a")
    staffed.add_task(ADMIN, {"title": "Test module a", "role": "worker", "after": [module]})
    covered = board.post("worker-1", "conclusion", "Module a works", body="Ran it.", task=module)
    assert crew.news_mark() == before  # its test waits for it: what follows is planned already
    board.post("admin", "decision", "Accepted: Module a works", body="It holds.", reply_to=covered)
    assert crew.news_mark() == before  # nor its decision, which comes with every result of a pipeline
    loose = board.post("worker-2", "conclusion", "Module b works", body="Ran it.", task=add_task(staffed, "Module b"))
    assert crew.news_mark() == loose  # nothing waits for it: what follows may need a plan
    decided = board.post("admin", "decision", "Accepted: Module b works", body="It holds.", reply_to=loose)
    assert crew.news_mark() == decided
    finding = board.post("worker-1", "finding", "The loader drops the last batch", body="data/loader.py line 88.")
    assert crew.news_mark() == finding
    plot = add_task(staffed, "Plot")
    crew.cancel(staffed.add_task(ADMIN, {"title": "Caption it", "role": "worker", "after": [plot]}), "admin", "No")
    dropped = board.post("worker-3", "conclusion", "The plot is made", body="plot.png", task=plot)
    assert crew.news_mark() == dropped  # what waited for it was cancelled: nothing follows it now


def test_planning_keeps_backing_off_while_only_results_that_other_work_waits_for_come(staffed):
    staffed.crew.schedule()
    [first] = plans(staffed)
    plan_done(staffed, first)
    minutes = staffed.settings.dispatch_minutes
    module = staffed.board.add_task("admin", "Write module a", role="worker")
    staffed.board.add_task("admin", "Test module a", role="worker", after=[module])
    staffed.board.update_task(module, status="done")  # its test runs on an agent that is not idle
    staffed.board.post("worker-1", "conclusion", "Module a works", body="Ran it.", task=module)
    staffed.board.set("last_dispatch", str(time.time() - minutes * 60 - 1))
    staffed.crew.keep_busy()
    assert len(plans(staffed)) == 1  # no news: the plan left them idle, so it waits twice as long
    staffed.board.post("worker-1", "finding", "The loader drops the last batch", body="data/loader.py line 88.")
    staffed.crew.keep_busy()
    assert len(plans(staffed)) == 2  # news that may call for work: a plan again after swarm.dispatch_minutes


def test_rounds_on_the_board_do_not_start_planning_over(staffed):
    board = staffed.board
    board.set("idle_plans", "3")
    board.set("last_dispatch", str(time.time()))  # a plan was just made: none now
    model = board.actor("worker-1")["model"]
    for name in ("worker-1", "worker-2", "worker-3"):
        task = board.add_task("hub", "Vote on and answer the new posts of others", "#1", role="worker", priority=3,
                              kind="discuss", assignee=name)  # fmt: skip
        staffed.crew.start(board.get_task(task), name, model)
    plan = board.add_task("hub", "Plan tasks for the idle agents", role="dispatcher", priority=1, kind="dispatch")
    staffed.crew.start(board.get_task(plan), "dispatcher-1", board.actor("dispatcher-1")["model"])
    assert staffed.crew.unoccupied() == [] and not staffed.crew.at_work()  # a plan is not their work either
    board.set("busy_since", str(time.time() - 3600))
    staffed.crew.keep_busy()
    assert board.get("idle_plans") == "3"  # rounds are no work the plans gave them: planning keeps backing off
    work = board.add_task("admin", "Find the NaN", role="worker", priority=1)
    staffed.crew.start(board.get_task(work), "worker-1", model)  # its round gives way
    assert staffed.crew.at_work()
    staffed.crew.keep_busy()
    assert board.get("idle_plans") == "3"  # at work from now on
    board.set("busy_since", str(time.time() - staffed.settings.dispatch_minutes * 60 - 1))
    staffed.crew.keep_busy()
    assert board.get("idle_plans") == "0"


def test_agents_idle_for_long_come_to_the_admin(staffed):
    staffed.crew.schedule()
    assert [item for item in staffed.board.inbox("admin") if item["kind"] == "idle"] == []
    staffed.board.set("idle_since", str(time.time() - staffed.settings.idle_minutes * 60 - 1))
    staffed.crew.schedule()
    [item] = [item for item in staffed.board.inbox("admin") if item["kind"] == "idle"]
    assert item["subject"].startswith("3 agents have had nothing to do for 5 minutes: worker-1 (worker), worker-2")
    assert "worker-3 (worker); no task is open. Retire the agents the work cannot use" in item["subject"]  # and why
    assert item["stakes"] == URGENT  # it wakes the Admin at once: every minute of an idle crew is lost
    staffed.board.set("idle_since", str(time.time() - staffed.settings.idle_minutes * 60 - 1))
    staffed.crew.schedule()
    assert len([item for item in staffed.board.inbox("admin") if item["kind"] == "idle"]) == 1  # one at a time


def test_news_on_the_board_brings_the_next_plan_before_the_back_off_ends(staffed):
    staffed.crew.schedule()
    [first] = plans(staffed)
    plan_done(staffed, first)  # it planned nothing
    staffed.board.set("idle_plans", "3")
    minutes = staffed.settings.dispatch_minutes
    staffed.board.set("last_dispatch", str(time.time() - minutes * 60 - 1))
    staffed.crew.schedule()
    assert len(plans(staffed)) == 1  # nothing new: the back-off holds
    goal = int(staffed.board.get("goal_post"))
    staffed.post(Actor("worker-2", "member"), {"type": "finding", "title": "Agreed, it holds", "reply_to": goal})
    staffed.crew.schedule()
    assert len(plans(staffed)) == 1  # a reply is no news that calls for work
    staffed.post(Actor("worker-1", "member"), {"type": "finding", "title": "The loader drops the last batch"})
    staffed.crew.schedule()
    assert len(plans(staffed)) == 2  # a finding may call for work: planned again after dispatch_minutes
    plan_done(staffed, plans(staffed)[1])
    staffed.board.set("last_dispatch", str(time.time() - minutes * 60 - 1))
    staffed.crew.schedule()
    assert len(plans(staffed)) == 2  # it was planned for: without news since, the back-off holds again
    conclusion = staffed.post(Actor("worker-1", "member"), {"type": "conclusion", "title": "The last batch trains"})
    [decision] = staffed.decide(ADMIN, {"posts": [conclusion], "verdict": "accepted", "reason": "It holds."})
    assert staffed.crew.news_mark() == decision  # a decision may call for work, though it replies to its conclusion


def test_a_task_given_to_a_busy_agent_goes_to_a_free_one_of_its_role(staffed):
    first = add_task(staffed, "Find where the loss becomes NaN")
    staffed.crew.schedule()
    busy = staffed.board.get_task(first)["assignee"]
    named = staffed.add_task(ADMIN, {"title": "Clamp the focal term", "role": "worker", "to": busy})
    staffed.crew.schedule()
    assert staffed.board.get_task(named)["status"] == "assigned"  # it waits for its agent a while
    staffed.crew.settings.fallback_minutes = 1e-9
    staffed.crew.schedule()
    task = staffed.board.get_task(named)
    assert task["status"] == "working" and task["assignee"] != busy
    [event] = [event for event in staffed.board.events(busy) if event["kind"] == "reassign"]
    assert event["reason"].endswith(f"for {busy}, busy: any free worker takes it.")


def test_the_narrow_phase_plans_nothing_until_the_reviews_catch_up(staffed):
    conclusions = []
    for title in ("One", "Two"):
        task = add_task(staffed, title)
        staffed.crew.schedule()
        worker = Actor(staffed.board.get_task(task)["assignee"], "member")
        done = {"task": task, "outcome": "done", "title": title, "body": "Done."}
        conclusions.append(staffed.crew.report(worker, done, staffed.post)["post"])
    staffed.board.set("phase", "narrow")
    before = len(plans(staffed))
    staffed.board.set("last_dispatch", "0")
    staffed.crew.schedule()
    assert (len(plans(staffed)), staffed.board.get("phase")) == (before, "narrow")  # two wait, and no reviewer
    staffed.decide(ADMIN, {"posts": [conclusions[0]], "verdict": "accepted", "reason": "It holds."})
    staffed.crew.schedule()
    assert staffed.board.get("phase") == "wide"  # one waits: the reviews caught up
    [event] = [event for event in staffed.board.events("swarm") if event["kind"] == "phase"]
    assert (event["actor"], event["reason"]) == ("hub", "wide: the reviews caught up, 1 conclusion(s) wait")


def test_agents_without_a_free_slot_are_not_idle(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, {"worker": ("small", 2)})
    try:
        hub.crew.hire("admin", "dispatcher", "claude")
        add_task(hub, "One")
        hub.crew.schedule()  # the one slot of small is taken: the other worker could not start a task anyway
        assert plans(hub) == []
    finally:
        hub.board.close()


def test_a_working_agent_hears_that_agents_of_its_role_are_idle(staffed):
    task = add_task(staffed, "Fix the three bugs")
    staffed.crew.schedule()
    agent = Actor(staffed.board.get_task(task)["assignee"], "member")

    def hints(turns):
        news = staffed.crew.heartbeat(agent, {"task": task, "turns": turns})["messages"]
        return [line for line in news if "nothing to do" in line]

    assert hints(1) == []  # it reads its task first
    assert hints(3) == [
        "[hub] 2 agents that could take a part of your task (worker) have nothing to do: hand parts of your task to "
        "them with split_task, each small with one goal and for their role, and go on with your own part."
    ]
    assert hints(4) == [] and hints(12) == []
    assert len(hints(13)) == 1  # again after SPLIT_EVERY turns
    staffed.settings.max_splits = 1
    staffed.add_task(agent, {"title": "Fix is_leap", "role": "worker", "parent": task})  # for one of the two
    staffed.board.set(f"split_hint:{task}", "0")
    assert hints(30) == []  # split as far as it may, though one agent of its role stays idle


def test_the_idle_item_says_what_the_open_tasks_wait_for(staffed):
    first = staffed.board.add_task("admin", "Plan the work", role="dispatcher")
    staffed.board.add_task("admin", "Build on the plan", role="worker", after=[first])
    assert staffed.crew.open_work() == "the open tasks: 1 for the dispatchers, 1 waiting for other tasks to end"


def test_tasks_that_wait_for_agents_ask_the_admin_to_hire(staffed):
    for number in range(5):
        add_task(staffed, f"Part {number}")
    staffed.crew.schedule()  # the three workers take three
    assert staffed.crew.backlog() == {"worker": 2}
    # Before the first probe, by the config: m may start on pc a or b, but b runs small, for the dispatcher.
    assert staffed.crew.room() == ["m 1 free slot(s)", "claude (no cap; it costs money)"]
    assert [item for item in staffed.board.inbox("admin") if item["kind"] == "hire"] == []  # it may clear soon
    staffed.board.set("backlog_since", str(time.time() - staffed.settings.backlog_minutes * 60 - 1))
    staffed.crew.schedule()
    [item] = [item for item in staffed.board.inbox("admin") if item["kind"] == "hire"]
    assert item["subject"] == (
        "2 ready tasks wait with no free agent to take them: 2 for the workers. Room to hire: m 1 free slot(s), "
        "claude (no cap; it costs money). Hire for the roles that wait, as many as the tasks and the room allow."
    )
    assert "Ready tasks that no agent can take now: 2 for the workers. Room to hire: m 1 free slot(s)" in briefing(
        staffed.crew
    )
    assert item["stakes"] == URGENT and staffed.desk.due([item])  # at once, while three agents work, not in 10 min
    staffed.crew.schedule()
    assert len([item for item in staffed.board.inbox("admin") if item["kind"] == "hire"]) == 1  # one at a time
    staffed.crew.hire("admin", "worker", "m", count=2)
    staffed.crew.schedule()  # the new workers take the two
    assert staffed.crew.backlog() == {}
    assert staffed.board.inbox_item(item["id"])["resolution"] == "No ready task waits for an agent any more."


def test_no_hire_item_without_room_or_in_the_narrow_phase(config_file, tmp_path, monkeypatch):
    crew = {"models": ["local", {"model": "claude", "agents": 1}]}
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("claude", 1)}, crew=crew)
    hub.crew.hire("admin", "worker", "m", count=2)
    hub.crew.hire("admin", "worker", "small", count=1)
    for number in range(6):
        add_task(hub, f"Part {number}")
    hub.board.set("backlog_since", str(time.time() - hub.settings.backlog_minutes * 60 - 1))
    hub.crew.schedule()
    assert hub.crew.backlog() == {"worker": 2} and hub.crew.room() == []  # every slot and agent is taken
    assert [item for item in hub.board.inbox("admin") if item["kind"] == "hire"] == []
    hub.board.set("phase", "narrow")
    assert hub.crew.backlog() == {}  # the narrow phase holds work back on purpose
    hub.board.close()


def test_a_free_gpu_counts_once_for_the_models_it_could_start(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("claude", 1)})
    hub.crew.hosts_report = [
        {"name": "a", "error": None, "servers": [{"name": "m", "healthy": True, "usable": True, "capacity": 1}]},
        {
            "name": "b",
            "error": None,
            "servers": [
                {"name": "m", "healthy": False, "usable": True, "capacity": 0},
                {"name": "small", "healthy": False, "usable": True, "capacity": 0},
            ],
        },
    ]
    assert hub.crew.room() == [
        "m 1 free slot(s)",  # of its server on a
        "claude (no cap; it costs money)",
        "a free GPU on b, which runs one of m (1 slots), small (1 slots)",  # once, not once for each model
    ]
    assert (
        "- small (local, 0 slot(s) running now; it may start on the free GPU of b, with 1 slot(s) each, which "
        "another model may take first: up to 1 of its agents work at once; family g)"
    ) in hub.crew.describe(roles=False)
    hub.crew.hire("admin", "worker", "m", count=2)  # one more than its server on a holds: that one takes b
    assert hub.crew.room() == ["claude (no cap; it costs money)"]
    hub.board.close()


def test_a_planner_sees_the_tasks_that_wait_to_start(staffed):
    fix = add_task(staffed, "Fix the loss")
    later = staffed.add_task(
        Actor("admin", "admin"), {"title": "Check all the fixes", "role": "worker", "after": [fix]}
    )
    staffed.crew.schedule()
    assert plans(staffed) == []  # all the open work waits for the fix under way: nothing is made up meanwhile
    staffed.crew.dispatch("Plan the next part", "The Admin asks for it.")
    [plan] = plans(staffed)
    staffed.crew.schedule()
    planner = Actor(staffed.board.get_task(plan["id"])["assignee"], "staff")
    digest = staffed.crew.digest(planner, plan["id"])
    worker = staffed.board.get_task(fix)["assignee"]
    frontier = "The frontier of the work, from the work graph: never create again what it shows ready, waiting"
    assert digest.index(frontier) < digest.index("The crew, by role")  # before the rest, which a cut takes first
    assert f"- t{later} [worker] Check all the fixes: waits for t{fix} working" in digest
    assert f"- t{fix} [worker] Fix the loss: working, {worker}, for 0 min" in digest  # it must not make it again
    assert frontier not in staffed.crew.digest(Actor(worker, "member"), fix)  # for planners
    beat = {"task": plan["id"], "turns": 1}
    assert not [line for line in staffed.crew.heartbeat(planner, beat)["messages"] if "Others created" in line]
    fresh = add_task(staffed, "Fix the data loader")  # while it plans
    news = [line for line in staffed.crew.heartbeat(planner, beat)["messages"] if "Others created" in line]
    assert news == [
        f"[hub] Others created tasks since your last step: never create them again.\n- task t{fresh} Fix the data "
        "loader (worker)"
    ]
    assert not [line for line in staffed.crew.heartbeat(planner, beat)["messages"] if "Others created" in line]


def test_an_idle_agent_plans_when_no_dispatcher_is_free_and_sees_the_findings_no_task_takes_up(
    config_file, tmp_path, monkeypatch
):
    roster = {"worker": ("claude", 1), "dispatcher": ("small", 1), "reviewer": ("small", 1)}
    hub = make_swarm(config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, roster)
    try:
        hub.crew.hire("admin", "worker", "m")  # worker-2, on a model that costs nothing
        conclusion = hub.board.post("worker-1", "conclusion", "x is two", "calc.py sets it.")
        review = hub.board.add_task("hub", f"Review #{conclusion}", role="reviewer", kind="review", post=conclusion)
        finding = hub.board.post("worker-1", "finding", "The scaler divides by zero", "With one event, scale.py:12.")
        question = hub.board.post("worker-1", "question", "Which scaler runs?", "In the loader.")  # no finding
        assert hub.crew.schedule() == [review]  # the one slot of small: the dispatcher cannot plan now
        [plan] = plans(hub)
        assert hub.crew.schedule() == [plan["id"]]
        assert hub.board.get_task(plan["id"])["assignee"] == "worker-2"  # free, rather than on Claude
        [event] = [event for event in hub.board.events() if event["kind"] == "fallback"]
        assert event["reason"] == f"Task t{plan['id']} found no free planner: worker-2 plans the work instead."
        digest = hub.crew.digest(Actor("worker-2", "member"), plan["id"])
        assert "Loose ends, findings no task took up and failed work: plan what they call for:" in digest
        assert f"- #{finding} The scaler divides by zero (by worker-1)" in digest
        assert f"- #{question} Which scaler runs? (by worker-1)" not in digest
        assert f"- reviewer-1: task t{review} Review #{conclusion}" in digest  # a task, written as one
        hub.add_task(ADMIN, {"title": f"Fix the division of #{finding}", "role": "worker"})
        digest = hub.crew.digest(Actor("worker-2", "member"), plan["id"])
        assert f"- #{finding} The scaler divides by zero (by worker-1)" not in digest  # a task takes it up
    finally:
        hub.board.close()


def test_work_leaves_the_last_slot_of_a_local_model_to_the_reviews_of_its_agents(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("m", 2), "reviewer": ("m", 1)})
    try:
        first = add_task(hub, "Fix the loader")
        add_task(hub, "Fix the scaler")
        assert hub.crew.schedule() == [first]  # two slots on m, and a reviewer on it: the work takes one
        conclusion = hub.board.post("worker-1", "conclusion", "x is two", "calc.py sets it.")
        review = hub.board.add_task("hub", f"Review #{conclusion}", role="reviewer", kind="review", post=conclusion)
        assert hub.crew.schedule() == [review]  # the last, for the review
        assert hub.crew.backlog() == {"worker": 1}
        hub.retire(ADMIN, "reviewer-1", "Not needed")
        hub.board.update_task(review, status="done")
        assert len(hub.crew.schedule()) == 1  # without agents that review on m, work takes every slot
    finally:
        hub.board.close()


def test_idle_agents_get_tasks_planned_only_after_a_grace_for_the_admins_setup(staffed, monkeypatch):
    monkeypatch.setattr(crew_module, "PLAN_GRACE", 60.0)
    staffed.crew.keep_busy()
    assert plans(staffed) == []  # the Admin may still hire, open subforums and add tasks
    staffed.board.set("idle_since", str(time.time() - 61))
    staffed.crew.keep_busy()
    assert len(plans(staffed)) == 1


def test_planning_starts_over_only_after_the_agents_stayed_busy_for_a_while(staffed, monkeypatch):
    idle = []
    monkeypatch.setattr(staffed.crew, "unoccupied", lambda: list(idle))
    monkeypatch.setattr(staffed.crew, "at_work", lambda: True)  # with tasks the plans gave them
    staffed.board.set("idle_plans", "3")
    staffed.board.set("last_dispatch", str(time.time()))  # a plan was just made: none now
    staffed.crew.keep_busy()
    staffed.crew.keep_busy()
    assert staffed.board.get("idle_plans") == "3"  # busy for a moment: planning keeps its pace
    staffed.board.set("busy_since", str(time.time() - 3600))
    idle.append({"name": "worker-1", "role": "worker"})
    staffed.crew.keep_busy()  # idle again: that busy spell is over
    idle.clear()
    staffed.crew.keep_busy()
    assert staffed.board.get("idle_plans") == "3"  # a new busy spell counts from its own start
    staffed.board.set("busy_since", str(time.time() - staffed.settings.dispatch_minutes * 60 - 1))
    staffed.crew.keep_busy()
    assert staffed.board.get("idle_plans") == "0"


def test_the_admin_hires_on_a_local_model_for_the_share_of_its_slots_its_subforum_gets(
    config_file, tmp_path, monkeypatch
):
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("m", 1)})
    hub.crew.hosts_report = [
        {"name": "a", "error": None, "servers": [{"name": "m", "healthy": True, "usable": True, "capacity": 6}]},
    ]
    assert hub.crew.room()[0] == "m 5 free slot(s)"  # its own: six slots, one agent
    monkeypatch.setattr(hub.crew.executor, "sharers", lambda model: 3)  # two other subforums use m too
    assert hub.crew.room()[0] == "m 1 free slot(s)"  # its share is two
    assert "- m (local, 6 slot(s) running now, shared with 2 other subforum(s): about 2 for this one; family f)" in (
        hub.crew.describe(roles=False)
    )
    hub.board.close()


def test_the_crew_tool_offers_a_local_model_at_the_efforts_its_chat_template_takes(config_file, tmp_path, monkeypatch):
    models = {**BASE["models"], "m": {**BASE["models"]["m"], "efforts": ["off", "low", "high"], "effort": "high"}}
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {"worker": ("m", 1)}, models=models)
    hub.crew.hosts_report = [
        {"name": "a", "error": None, "servers": [{"name": "m", "healthy": True, "usable": True, "capacity": 2}]},
    ]
    assert "family f): effort off, low, high, else high; 1 agent(s)" in hub.crew.describe(roles=False)
    hub.board.close()


def test_no_work_is_made_up_while_all_the_open_work_waits_for_tasks_under_way(staffed):
    fix = add_task(staffed, "Fix the loss")
    staffed.add_task(ADMIN, {"title": "Check the fix", "role": "worker", "after": [fix]})
    staffed.crew.schedule()
    assert staffed.crew.plan_waits() == [fix] and plans(staffed) == []  # its plan is laid: the idle workers wait
    staffed.board.set("idle_since", str(time.time() - staffed.settings.idle_minutes * 60 - 1))
    staffed.crew.keep_busy()
    assert not [item for item in staffed.board.inbox("admin") if item["kind"] == "idle"]  # they wait, at no cost
    add_task(staffed, "Profile the loader")
    assert staffed.crew.plan_waits() == []  # some open work waits for nothing: the plan is not all laid


def test_the_admins_hold_plans_nothing_for_idle_agents_until_its_tasks_are_over(staffed):
    outline = add_task(staffed, "Write the outline")
    with pytest.raises(BoardError, match="There is no task t99 to hold for"):
        staffed.set_hold(ADMIN, ["t99"], "The slides follow the outline")
    with pytest.raises(BoardError, match="Every decision needs a reason"):
        staffed.set_hold(ADMIN, [f"t{outline}"], " ")
    with pytest.raises(Forbidden):
        staffed.set_hold(Actor("worker-1", "member"), [outline], "I want to wait")
    tools = AdminTools(Direct(staffed, ADMIN))
    answer = tools.call("hold", json.dumps({"tasks": [f"t{outline}"], "reason": "The slides follow the outline"}))
    assert answer == f"New work waits for t{outline}."
    assert staffed.state()["hold"] == {"tasks": [outline], "reason": "The slides follow the outline", "by": "admin"}
    staffed.crew.schedule()
    assert plans(staffed) == []  # nothing is made up for the two idle workers
    staffed.board.set("idle_since", str(time.time() - staffed.settings.idle_minutes * 60 - 1))
    staffed.crew.keep_busy()
    assert not [item for item in staffed.board.inbox("admin") if item["kind"] == "idle"]  # the Admin chose to wait
    report = finish(staffed, outline, title="The outline has 15 frames")
    staffed.crew.schedule()
    assert staffed.state()["hold"]["tasks"] == [outline] and plans(staffed) == []  # in review: not decided yet
    staffed.decide(ADMIN, {"posts": [report["post"]], "verdict": "accepted", "reason": "It covers the 20 minutes."})
    staffed.crew.schedule()
    assert staffed.state()["hold"] is None  # over by itself, once its result is decided
    assert f"The hold is over: t{outline} settled." in [event["reason"] for event in staffed.board.events()]
    assert len(plans(staffed)) == 1  # the idle agents get tasks planned again, from what was accepted
    with pytest.raises(BoardError, match="over and decided already"):
        staffed.set_hold(ADMIN, [outline], "Once more")
    later = add_task(staffed, "Write the slides")
    staffed.set_hold(ADMIN, [later], "Slides first")
    assert staffed.set_hold(ADMIN, [], "The notes need not wait") == [] and staffed.state()["hold"] is None


def idle_items(hub, kind="idle"):
    return [item for item in hub.board.inbox("admin") if item["kind"] == kind]


def test_the_admin_hears_once_no_work_is_left_without_a_check_however_much_time_is_left(staffed, monkeypatch):
    staffed.set_time("jang", 240, 80)

    def accepted(title):
        task = add_task(staffed, title)
        staffed.check_done()
        assert idle_items(staffed, "done") == []  # its work is open
        staffed.crew.schedule()
        report = finish(staffed, task, title=title)
        staffed.check_done()
        assert idle_items(staffed, "done") == []  # its conclusion is to be reviewed and decided
        staffed.decide(ADMIN, {"posts": [report["post"]], "verdict": "accepted", "reason": "It holds."})
        for task in staffed.board.tasks():  # its review ends with the decision
            if task["status"] in ("open", "assigned", "working"):
                staffed.board.update_task(task["id"], status="cancelled")

    staffed.check_done()
    assert idle_items(staffed, "done") == []  # nothing is accepted yet: the start
    accepted("The base holds 3350 documents")
    staffed.check_done()
    assert idle_items(staffed, "done") == []  # the planners plan first, for the agents idle by then
    monkeypatch.setattr(hub_module, "DONE_GRACE", 0.0)
    opinion = staffed.board.add_task("hub", "Second opinion on the count", role="worker", kind="opinion")
    staffed.check_done()
    assert idle_items(staffed, "done") == []  # a review of a result is still under way
    staffed.board.update_task(opinion, status="cancelled")
    staffed.check_done()
    [item] = idle_items(staffed, "done")
    assert item["stakes"] == URGENT
    assert item["subject"].startswith("No work is left: every task of the work is over, and every conclusion decided.")
    assert "If the goal is met, wrap up now, however much time is left (240 of 240 minutes now)" in item["subject"]
    staffed.board.set("idle_since", str(time.time() - 3600))
    staffed.crew.keep_busy()
    assert idle_items(staffed) == []  # the item that no work is left asks the Admin more
    staffed.check_done()
    assert len(idle_items(staffed, "done")) == 1  # once
    staffed.board.log("accept", "admin", "swarm", "One more holds.")  # accepted while the item waits
    staffed.check_done()
    assert len(idle_items(staffed, "done")) == 1  # it says so already
    staffed.board.resolve(item["id"], "Not met: the topics are left.")
    staffed.check_done()
    [again] = idle_items(staffed, "done")  # of the conclusion accepted since
    staffed.board.resolve(again["id"], "Not met still.")
    staffed.check_done()
    assert idle_items(staffed, "done") == []  # once for each conclusion accepted
    accepted("The base has 900 topics")
    staffed.check_done()
    [third] = idle_items(staffed, "done")
    assert third["id"] not in (item["id"], again["id"])


def test_from_the_wrap_up_share_the_hub_plans_nothing_raises_no_idle_item_and_calls_no_round(staffed, monkeypatch):
    staffed.set_time("jang", 240, 80)
    staffed.board.set("created", str(time.time() - 200 * 60))  # 200 of its 240 minutes are used: it wraps up
    staffed.board.set("idle_since", str(time.time() - 3600))  # its three workers are idle for an hour
    staffed.crew.keep_busy()
    assert plans(staffed) == [] and idle_items(staffed) == []  # no new part of the work starts
    monkeypatch.setattr(staffed.crew.settings, "round_posts", 1)
    staffed.post(Actor("worker-1", "member"), {"type": "finding", "title": "The loss is NaN at epoch 3"})
    staffed.crew._round_checked = 0.0
    staffed.crew.auto_round()
    assert staffed.state()["round"] == 0  # its new posts call no round on the board
    staffed.board.set("created", str(time.time()))  # in time again, as when a master gives it more
    staffed.crew.keep_busy()
    [item] = idle_items(staffed)
    assert (
        len(plans(staffed)) == 1 and "Retire the agents the work cannot use, and add tasks only for" in item["subject"]
    )
    assert item["subject"].endswith("Never work made up to keep them busy: once the goal is met, wrap up.")
    assert "When the goal is met, plan nothing, and say so: the Admin wraps up." in plans(staffed)[0]["detail"]
    staffed.crew._round_checked = 0.0
    staffed.crew.auto_round()
    assert staffed.state()["round"] == 1
