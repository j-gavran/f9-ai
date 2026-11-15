import json
import time

import pytest
from test_long_runs import CREW, ROLES, FakeProcess
from test_swarm_talk import number
from test_teamwork import Direct

from f9_swarm.agents.tools import ToolsConfig
from f9_swarm.config import load_config
from f9_swarm.swarm import crew as crew_module
from f9_swarm.swarm import executor as executor_module
from f9_swarm.swarm import lifecycle
from f9_swarm.swarm.admin import AREA_AGENTS, AREA_STRAYS, AdminTools, areas_line, briefing
from f9_swarm.swarm.board import BoardError
from f9_swarm.swarm.hub import Hub
from f9_swarm.swarm.powers import Actor, Forbidden
from f9_swarm.swarm.tools import SwarmTools

ADMIN = Actor("admin", "admin")
RUNNING = ("open", "assigned", "working")
LEAD = Actor("lead-1", "lead")


def make_forum(config_file, tmp_path, monkeypatch, roles=None):
    """Return a hub with two workers and a lead, and the roles of `roles` besides, and subforum "loss" open, its
    lead's planning task working.
    """
    monkeypatch.setattr(executor_module, "popen", FakeProcess)
    roles = {**ROLES, "lead": {"kinds": ["lead"], "rank": "lead"}, **(roles or {})}
    path = config_file(roles=roles, crew=CREW, swarm={"dir": str(tmp_path / "swarms")})
    config = load_config(path)
    hub = Hub(config, lifecycle.create(config.swarm, "Find the NaN", tmp_path, 5.0, 10.0), path)
    hub.board.set("status", "running")
    hub.crew.hire("admin", "worker", "m", count=2)
    hub.crew.hire("admin", "lead", "claude")
    hub.open_subforum(ADMIN, "loss", "Find which term of the loss underflows")
    hub.crew.schedule()
    return hub


@pytest.fixture
def forum(config_file, tmp_path, monkeypatch):
    """Return a hub with two workers and a lead, and subforum "loss" open, its lead's planning task working. Its
    idle agents get nothing planned, so that the roll-ups follow the work alone.
    """
    monkeypatch.setattr(crew_module, "PLAN_GRACE", 1e9)
    hub = make_forum(config_file, tmp_path, monkeypatch)
    yield hub
    hub.board.close()


@pytest.fixture
def planned(config_file, tmp_path, monkeypatch):
    """Return the hub of `forum`, with a dispatcher besides."""
    hub = make_forum(config_file, tmp_path, monkeypatch, {"dispatcher": {"kinds": ["dispatch"], "rank": "staff"}})
    hub.crew.hire("admin", "dispatcher", "claude")
    yield hub
    hub.board.close()


def test_a_planner_plans_the_goal_and_leads_a_subforum(config_file, tmp_path, monkeypatch):
    monkeypatch.setattr(executor_module, "popen", FakeProcess)
    roles = {**ROLES, "planner": {"kinds": ["dispatch", "lead"], "rank": "staff"}}
    path = config_file(roles=roles, crew=CREW, swarm={"dir": str(tmp_path / "swarms")})
    config = load_config(path)
    hub = Hub(config, lifecycle.create(config.swarm, "Find the NaN", tmp_path, 5.0, 10.0), path)
    try:
        hub.board.set("status", "running")
        hub.crew.hire("admin", "worker", "m")
        hub.crew.hire("admin", "planner", "claude", count=2)
        assert hub.crew.role_of_kind("dispatch") == hub.crew.role_of_kind("lead") == "planner"
        hub.open_subforum(ADMIN, "loss", "Find which term of the loss underflows")
        [lead] = lead_tasks(hub)
        assert lead["role"] == "planner" and lead["assignee"].startswith("planner-")
        assert hub.coordinates(hub.board, lead["assignee"])  # it talks to the other subforums' coordinators
        plan = hub.crew.dispatch("Plan tasks for the idle agents")
        assert plan is not None and hub.board.get_task(plan)["role"] == "planner"  # the plans of the goal too
        hub.open_subforum(ADMIN, "data", "Check the data loader")
        with pytest.raises(BoardError, match="No planner of the crew is free to lead a subforum"):
            hub.open_subforum(ADMIN, "third", "Check the optimizer")
    finally:
        hub.board.close()


def lead_tasks(hub):
    return [task for task in hub.board.tasks() if task["kind"] == "lead"]


def rollups(hub):
    """Return the roll-up tasks in progress."""
    return [task for task in hub.board.tasks() if task["kind"] == "rollup" and task["status"] in RUNNING]


def finish_planning(hub):
    """Have the lead report its planning task."""
    planning = next(task for task in lead_tasks(hub) if task["status"] in ("assigned", "working", "open"))
    hub.crew.schedule()
    hub.crew.report(LEAD, {"task": planning["id"], "outcome": "done", "body": "Planned."}, hub.post)


def conclude(hub, title):
    """Have a worker do a new task of the subforum and conclude it; return the conclusion."""
    task = hub.add_task(ADMIN, {"title": title, "role": "worker", "subforum": "loss"})
    hub.crew.schedule()
    worker = Actor(hub.board.get_task(task)["assignee"], "member")
    done = {"task": task, "outcome": "done", "title": title, "body": "Checked."}
    return hub.crew.report(worker, done, hub.post)["post"]


def roll_up(hub, verdict, reason):
    """Have the lead roll the team's work up, and the Admin decide it; return the roll-up."""
    hub.crew.check_subforums()
    [rollup] = rollups(hub)
    hub.crew.schedule()
    data = {"task": rollup["id"], "outcome": "done", "title": "The focal term underflows", "body": "See refs."}
    post = hub.crew.report(LEAD, data, hub.post)["post"]
    hub.decide(ADMIN, {"posts": [post], "verdict": verdict, "reason": reason})
    return rollup


def test_planners_put_tasks_in_the_subforum_of_their_area(planned, tmp_path):
    hub = planned
    planning = next(task for task in lead_tasks(hub) if task["status"] == "working")
    lead = SwarmTools(tmp_path, "read", ToolsConfig(), Direct(hub, LEAD), hub.board.get_task(planning["id"]))
    created = lambda **arguments: hub.board.get_task(number(lead.call("create_task", json.dumps(arguments))))  # noqa: E731
    task = {"title": "Check the focal term", "detail": "Its log has a floor.", "role": "worker"}
    assert created(**task)["subforum"] == "loss"  # a lead's stay in its subforum
    assert created(**task, subforum="")["subforum"] == ""  # unless it says otherwise
    plan = hub.board.add_task("hub", "Plan tasks for the idle agents", role="dispatcher", kind="dispatch")
    hub.crew.schedule()
    dispatcher = Actor(hub.board.get_task(plan)["assignee"], "staff")
    tools = SwarmTools(tmp_path, "read", ToolsConfig(), Direct(hub, dispatcher), hub.board.get_task(plan))
    made = hub.board.get_task(number(tools.call("create_task", json.dumps({**task, "subforum": "loss"}))))
    assert made["subforum"] == "loss"  # a planner of the whole swarm files it in the subforum of its area
    digest = hub.crew.digest(dispatcher, plan)
    assert "The open subforums, one per area of the goal: put each task in the one of its area" in digest
    assert "- loss (lead lead-1): Find which term of the loss underflows" in digest


def test_a_lead_sees_the_findings_of_its_own_area_that_no_task_takes_up(planned):
    hub = planned
    planning = next(task for task in lead_tasks(hub) if task["status"] == "working")
    mine = hub.board.post("worker-1", "finding", "The focal term has no floor", "focal.py:3.", subforum="loss")
    other = hub.board.post("worker-1", "finding", "The loader drops a file", "loader.py:9.")
    digest = hub.crew.digest(LEAD, planning["id"])
    assert f"- #{mine} The focal term has no floor (by worker-1)" in digest
    assert f"- #{other} The loader drops a file (by worker-1)" not in digest  # another area's
    finish_planning(hub)
    busy = hub.board.add_task("hub", "Answer your messages", role="lead", kind="reply", assignee="lead-1")
    hub.board.update_task(busy, status="working")
    hub.board.set_task("lead-1", busy)  # no lead is free to plan: the dispatcher plans, by area
    hub.crew.keep_busy()
    [plan] = [task for task in hub.board.tasks() if task["kind"] == "dispatch"]
    assert plan["detail"].endswith("Put each task in the subforum of its area.")


def test_the_leads_plan_for_idle_agents_before_the_dispatcher_and_it_waits_for_them(planned):
    hub = planned
    hub.crew.keep_busy()
    assert [task for task in hub.board.tasks() if task["kind"] == "dispatch"] == []  # the lead plans: its tasks come
    finish_planning(hub)
    hub.add_task(ADMIN, {"title": "Find the epoch of the NaN", "role": "worker", "subforum": "loss"})
    hub.crew.schedule()  # one worker takes it, and the other has nothing to do while the area still works
    hub.board.set("last_dispatch", "0")
    hub.crew.keep_busy()
    assert [task for task in hub.board.tasks() if task["kind"] == "dispatch"] == []
    [plan] = [task for task in lead_tasks(hub) if task["status"] in RUNNING]
    assert (plan["title"], plan["assignee"]) == ("Plan subforum loss", "lead-1")
    assert plan["detail"].startswith("These agents have nothing to do: worker-")
    assert "Plan the next tasks of your sub-goal for them" in plan["detail"]


def test_the_first_crew_item_suggests_a_subforum_per_area(config_file, tmp_path, monkeypatch):
    hub = make_forum(config_file, tmp_path, monkeypatch)
    try:
        fresh = Hub(
            hub.config, lifecycle.create(hub.config.swarm, "Find every bug", tmp_path, 5.0, 10.0), hub.config_file
        )
        fresh.set_goal(ADMIN, "Find every bug of the four areas")
        [item] = [item for item in fresh.board.inbox("admin") if item["kind"] == "crew"]
        assert item["subject"].endswith(
            "Split the goal into areas wherever its work can go side by side: hire a lead per area, and open a "
            "subforum for each: it leads the area and plans it at once, its team's conclusions are decided as they "
            "come, and its roll-up of the area, which you decide, closes it. Put every task in the subforum of its "
            "area, but the few that several areas wait for, which you add first and name."
        )
        fresh.board.close()
    finally:
        hub.board.close()


def test_the_briefing_asks_a_big_swarm_for_areas_and_for_its_work_in_them(config_file, tmp_path, monkeypatch):
    monkeypatch.setattr(executor_module, "popen", FakeProcess)
    roles = {**ROLES, "lead": {"kinds": ["lead"], "rank": "lead"}}
    path = config_file(roles=roles, crew=CREW, swarm={"dir": str(tmp_path / "swarms")})
    config = load_config(path)
    hub = Hub(config, lifecycle.create(config.swarm, "Find every bug", tmp_path, 5.0, 10.0), path)
    try:
        hub.board.set("status", "running")
        hub.crew.hire("admin", "worker", "claude", count=AREA_AGENTS - 1)
        hub.crew.hire("admin", "lead", "claude")
        assert areas_line(hub.crew) == ""  # a small swarm stays whole
        hub.crew.hire("admin", "worker", "claude")
        line = (
            f"No subforum is open, with {AREA_AGENTS} agents that do work and 0 tasks of work open or under way: a "
            "goal of several parts goes faster in areas, a subforum per part, with its lead and sub-goal. Open them, "
            "and the leads plan their parts at once."
        )
        assert areas_line(hub.crew) == line
        assert f"\n\n{line}\n" in briefing(hub.crew)  # a line of the briefing, not an item
        assert [item["kind"] for item in hub.board.inbox("admin")] == []
        hub.open_subforum(ADMIN, "loss", "Find which term of the loss underflows")
        assert areas_line(hub.crew) == ""
        strays = [hub.add_task(ADMIN, {"title": f"Part {part}", "role": "worker"}) for part in range(AREA_STRAYS)]
        hub.add_task(ADMIN, {"title": "Check the loss", "role": "worker", "subforum": "loss"})
        assert areas_line(hub.crew) == (
            f"{AREA_STRAYS} of the {AREA_STRAYS + 1} tasks of work open or under way are in no subforum, though loss "
            "is open: put each new task in the subforum of its area, with subforum, so that its lead plans around it "
            "and rolls it up."
        )
        hub.board.update_task(strays[0], status="done")
        assert areas_line(hub.crew) == ""  # a few strays are no news
    finally:
        hub.board.close()


def test_a_lead_whose_area_has_no_work_in_progress_rolls_it_up_rather_than_plan_more(planned):
    hub = planned
    finish_planning(hub)
    hub.crew.keep_busy()
    assert [task for task in lead_tasks(hub) if task["status"] in RUNNING] == []  # its roll-up or re-plan comes


def test_a_conclusion_of_a_subforum_is_decided_as_it_comes_and_its_roll_up_sums_it_up(
    config_file, tmp_path, monkeypatch
):
    monkeypatch.setattr(crew_module, "PLAN_GRACE", 1e9)
    deputy = {"deputy": {"kinds": ["decide"], "rank": "staff"}, "reviewer": {"kinds": ["review"]}}
    hub = make_forum(config_file, tmp_path, monkeypatch, deputy)
    try:
        hub.crew.hire("admin", "deputy", "claude")
        hub.crew.hire("admin", "reviewer", "claude")
        finish_planning(hub)
        conclusion = conclude(hub, "The focal term underflows")
        hub.crew.schedule()
        [review] = [task["id"] for task in hub.board.tasks() if task["kind"] == "review" and task["post"] == conclusion]
        reviewer = Actor(hub.board.get_task(review)["assignee"], "member")
        hub.crew.report(
            reviewer, {"task": review, "outcome": "endorse", "title": "Holds", "body": "Read it."}, hub.post
        )
        [decide] = [task for task in hub.board.tasks() if task["kind"] == "decide"]  # at once, not after the roll-up
        assert (decide["post"], decide["priority"]) == (conclusion, 1)
        hub.crew.check_subforums()
        assert rollups(hub) == []  # the roll-up waits for the decision in hand
        hub.crew.schedule()
        deputy_agent = Actor(hub.board.get_task(decide["id"])["assignee"], "staff")
        accept = {"task": decide["id"], "outcome": "accept", "title": "Holds", "body": "Checked the refs."}
        hub.crew.report(deputy_agent, accept, hub.post, hub.settle)
        assert hub.board.get_post(conclusion)["verdict"] == "accepted"
        hub.crew.check_subforums()
        [rollup] = rollups(hub)
        assert f"- #{conclusion} The focal term underflows (" in rollup["detail"]
        assert ", accepted)" in rollup["detail"] and "each decided as it came" in rollup["detail"]
    finally:
        hub.board.close()


def test_the_admin_files_tasks_under_an_open_subforum(forum):
    task = forum.add_task(ADMIN, {"title": "Bisect the loss terms", "role": "worker", "subforum": "loss"})
    assert forum.board.get_task(task)["subforum"] == "loss"
    with pytest.raises(BoardError, match="There is no subforum data"):
        forum.add_task(ADMIN, {"title": "Check the loader", "subforum": "data"})


def test_a_subforum_whose_lead_left_goes_to_a_free_planner_or_the_admin_hires_one(forum):
    finish_planning(forum)
    forum.crew.plan_subforum("loss", "Plan more.")  # a plan for its lead, not started
    planning = lead_tasks(forum)[-1]
    forum.retire(ADMIN, "lead-1", "Not needed")
    forum.crew.check_subforums()
    [item] = [item for item in forum.board.inbox("admin") if item["kind"] == "subforum"]
    assert item["subject"] == "Subforum loss has no lead: lead-1 left it. Hire a planner, and it leads the subforum."
    forum.crew.check_subforums()
    assert len([item for item in forum.board.inbox("admin") if item["kind"] == "subforum"]) == 1  # once
    forum.crew.hire("admin", "lead", "claude")
    forum.open_subforum(ADMIN, "data", "Check the input data")  # lead-2 leads another area: it is not free
    forum.crew.check_subforums()
    assert forum.crew.subforums()["loss"]["lead"] == "lead-1"
    forum.crew.hire("admin", "lead", "claude")
    forum.crew.check_subforums()
    assert forum.crew.subforums()["loss"]["lead"] == "lead-3"
    assert forum.board.get_task(planning["id"])["assignee"] == "lead-3"  # with the plan its lead had not started
    assert "Leads subforum loss in place of lead-1, who left it" in forum.board.events()[0]["reason"]


def test_a_subforum_whose_lead_plans_nothing_is_planned_again_then_comes_to_the_admin(forum):
    finish_planning(forum)  # it created no task
    forum.crew.check_subforums()
    again = lead_tasks(forum)[-1]
    assert (again["title"], again["assignee"], again["subforum"]) == ("Plan subforum loss", "lead-1", "loss")
    assert "no work in progress, and nothing new to roll up" in again["detail"]
    forum.crew.check_subforums()
    assert len(lead_tasks(forum)) == 2  # one plan at a time
    finish_planning(forum)
    forum.crew.check_subforums()
    [item] = [item for item in forum.board.inbox("admin") if item["kind"] == "subforum"]
    assert "Subforum loss has no work and nothing to roll up" in item["subject"]
    assert "Close it with close_subforum when its part of the goal is done; else add the tasks" in item["subject"]
    forum.crew.check_subforums()
    assert len([item for item in forum.board.inbox("admin") if item["kind"] == "subforum"]) == 1


def test_a_subforum_with_nothing_left_is_not_planned_again_once_the_swarm_wraps_up(forum):
    forum.set_time("jang", 240, 80)
    forum.board.set("created", str(time.time() - 200 * 60))  # 200 of its 240 minutes are used
    finish_planning(forum)  # it created no task
    for _ in range(2):
        forum.crew.check_subforums()
    assert len(lead_tasks(forum)) == 1  # no new part of the work starts: the Admin closes the area as it wraps up
    assert not [item for item in forum.board.inbox("admin") if item["kind"] == "subforum"]


def test_a_rejected_roll_up_opens_the_subforum_for_new_work_only(forum):
    finish_planning(forum)
    first = conclude(forum, "The focal term underflows")
    roll_up(forum, "rejected", "No run shows it")
    assert forum.crew.subforums()["loss"]["state"] == "open"
    replan = lead_tasks(forum)[-1]
    assert "rejected your roll-up" in replan["detail"] and "No run shows it" in replan["detail"]
    finish_planning(forum)
    forum.crew.check_subforums()
    assert rollups(forum) == []  # nothing new to roll up
    second = conclude(forum, "A 10-epoch run shows log(0)")  # new work: a new roll-up, of both
    forum.crew.check_subforums()
    [rollup] = rollups(forum)
    assert f"#{first} " in rollup["detail"] and f"#{second} " in rollup["detail"]


def test_a_failed_roll_up_opens_the_subforum_and_its_lead_plans_again(forum):
    finish_planning(forum)
    conclude(forum, "The focal term underflows")
    forum.crew.check_subforums()
    rollup = next(task for task in forum.board.tasks() if task["kind"] == "rollup")
    forum.crew.cancel(rollup["id"], "admin", "The lead is off the goal")
    forum.crew.check_subforums()
    assert forum.crew.subforums()["loss"]["state"] == "open"
    assert f"Your roll-up, task t{rollup['id']}, cancelled." in lead_tasks(forum)[-1]["detail"]
    finish_planning(forum)
    forum.crew.check_subforums()
    assert rollups(forum) == []  # nothing new since the cancelled one


def test_the_admin_closes_an_area_the_goal_no_longer_needs_and_opens_another(forum):
    hub = forum
    kept = conclude(hub, "The focal term underflows")  # in review: decided all the same
    waiting = hub.add_task(ADMIN, {"title": "Check the scale", "role": "worker", "subforum": "loss"})
    with pytest.raises(BoardError, match="No planner of the crew is free to lead a subforum"):
        hub.open_subforum(ADMIN, "data", "Find where the loader drops samples")  # its one lead leads loss
    with pytest.raises(BoardError, match="There is no subforum nowhere"):
        hub.end_subforum(ADMIN, "nowhere", "Gone")
    with pytest.raises(BoardError, match="Every decision needs a reason"):
        hub.end_subforum(ADMIN, "loss", " ")
    with pytest.raises(Forbidden):
        hub.end_subforum(LEAD, "loss", "I am done")
    tools = AdminTools(Direct(hub, ADMIN))
    answer = tools.call("close_subforum", json.dumps({"name": "loss", "reason": "The loss is not the cause"}))
    assert answer == "Closed f/loss; 2 of its tasks cancelled. Its lead is free to lead another area."
    assert hub.board.get_task(waiting)["status"] == "cancelled"  # with the lead's planning: what was not over
    assert hub.crew.subforums()["loss"]["state"] == "closed" and not hub.board.get_post(kept)["verdict"]
    assert "Closed subforum loss: The loss is not the cause" in [event["reason"] for event in hub.board.events()]
    with pytest.raises(BoardError, match="Subforum loss is closed already"):
        hub.end_subforum(ADMIN, "loss", "Again")
    with pytest.raises(BoardError, match="Subforum loss is closed"):
        hub.add_task(ADMIN, {"title": "One more", "role": "worker", "subforum": "loss"})
    hub.open_subforum(ADMIN, "data", "Find where the loader drops samples")  # its lead is free for another area
    assert hub.crew.subforums()["data"]["lead"] == "lead-1"
