import json
import time
from types import SimpleNamespace

import pytest
from test_crew import ROLES, STAFF, add_task, finish, make_swarm
from test_embeddings import meaning
from test_teamwork import ADMIN, Direct, beat

from f9_ai.agents.tools import ToolsConfig
from f9_ai.board_graph.planning import PLAN_NODES, plan_nodes
from f9_ai.swarm import hub as hub_module
from f9_ai.swarm import member
from f9_ai.swarm.admin import AdminTools
from f9_ai.swarm.board import BoardError
from f9_ai.swarm.powers import Actor, Forbidden
from f9_ai.swarm.tools import SwarmTools

PLANNER = Actor("dispatcher-1", "staff")


@pytest.fixture
def team(config_file, tmp_path, monkeypatch):
    """Return a hub with three workers on Claude, a reviewer on another family, and a dispatcher."""
    roster = {"worker": ("claude", 3), "reviewer": ("small", 1), "dispatcher": ("m", 1)}
    hub = make_swarm(config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, roster)
    yield hub
    hub.board.close()


def node(name, after=(), **fields):
    return {
        "name": name,
        "title": f"Do {name}",
        "detail": "Done when it is.",
        "role": "worker",
        "after": list(after),
        **fields,
    }


def test_a_plan_spells_its_chain_out_for_each_item_and_orders_every_node_after_what_it_waits_for():
    chain = [node("fetch", title="Fetch {item}"), node("check", ["fetch"], detail="Check {item} against fetch")]
    nodes = [node("index", ["check-*", "outline"]), node("outline")]
    found = plan_nodes({"nodes": nodes, "chain": chain, "items": ["paper A", "paper B"], "subforum": "kb"})
    names = [entry["name"] for entry in found]
    assert names == ["fetch-1", "check-1", "fetch-2", "check-2", "outline", "index"]  # what it waits for first
    assert found[1]["after"] == ["fetch-1"] and found[1]["detail"] == "Check paper A against fetch"
    assert found[2]["title"] == "Fetch paper B" and found[5]["after"] == ["check-1", "check-2", "outline"]
    assert {entry["subforum"] for entry in found} == {"kb"}
    assert plan_nodes({"nodes": [node("a", ["t7"]), node("b", ["a"], subforum="x")]})[1]["subforum"] == "x"
    for data, said in (
        ({}, "A plan needs nodes"),
        ({"chain": [node("fetch")]}, "A chain needs items"),
        ({"nodes": [node("a"), node("a")]}, "Two nodes of the plan are named a"),
        ({"nodes": [node("a", role="")]}, "Node a needs a title and a role"),
        ({"nodes": [{**node("a"), "kind": "review"}]}, "Node a has kind"),
        ({"nodes": [node("a", ["b"]), node("b", ["a"])]}, "Nodes a, b wait for each other in a circle"),
        ({"nodes": [node(f"n{number}") for number in range(PLAN_NODES + 1)]}, "at most 60 tasks"),
        ({"nodes": [{"title": "Nameless", "role": "worker"}]}, "needs a name"),
    ):
        with pytest.raises(BoardError, match=said):
            plan_nodes(data)


def test_a_planner_lays_out_connected_tasks_in_one_call_and_hears_which_were_held(team, monkeypatch):
    planning = team.crew.dispatch("Plan the work")
    team.crew.schedule()
    tools = SwarmTools(team.directory, "none", ToolsConfig(), Direct(team, PLANNER), team.board.get_task(planning))
    known = add_task(team, "Fix the median for even counts")
    plan = {
        "chain": [node("fetch", title="Fetch {item}"), node("sum", ["fetch"], title="Summarize {item}")],
        "items": ["paper A", "paper B"],
        "nodes": [node("index", ["sum-*", f"t{known}"]), node("lost", ["nowhere"])],
    }
    said = tools.call("plan", json.dumps(plan))
    assert said.startswith("Created 5 tasks of 6:")
    created = {line.split(": ")[0][2:]: line.split(": ")[1] for line in said.splitlines()[1:] if ": t" in line}
    assert list(created) == ["fetch-1", "sum-1", "fetch-2", "sum-2", "index"]
    index = team.board.get_task(int(created["index"][1:]))
    assert index["after"] == sorted([int(created["sum-1"][1:]), int(created["sum-2"][1:]), known])
    assert (
        index["parent"] == planning and team.board.get_task(int(created["sum-2"][1:]))["title"] == "Summarize paper B"
    )
    assert "- lost: not created. No task you created in this task is named nowhere" in said
    with pytest.raises(Forbidden, match="plans are for the planners and the Admin"):
        team.plan(Actor("worker-1", "member"), {"nodes": [node("a")]})
    monkeypatch.setattr(team, "embed", lambda texts, query=False: [meaning(text) for text in texts])
    monkeypatch.setattr(hub_module, "embedding_model", lambda models: SimpleNamespace(name="fake"))
    key = team.board.get_task(known)["key"]
    team.board.store_vectors("task", [(key, team.board.forum, meaning("Fix the median for even counts"))], "fake")
    same = {"nodes": [node("median", title="Median: take the middle two"), node("loader", title="Speed up the loader")]}
    said = tools.call("plan", json.dumps(same))
    assert "- loader: t" in said and f"- median: not created. Not created yet: it reads like task t{known}" in said
    admin = AdminTools(Direct(team, ADMIN))
    assert admin.call("plan", json.dumps({"nodes": [node("outline"), node("draft", ["outline"])]})).startswith(
        "Created 2 tasks of 2"
    )


def test_rewire_changes_what_a_task_waits_for_until_it_starts_and_never_into_a_circle(team):
    first = add_task(team, "Fit the signal")
    second = team.add_task(ADMIN, {"title": "Fit the background", "role": "worker", "after": [first]})
    third = team.add_task(ADMIN, {"title": "Combine the fits", "role": "worker", "after": [second]})
    with pytest.raises(BoardError, match=f"Task t{second} would then wait for itself"):
        team.rewire(PLANNER, second, {"add": [f"t{third}"], "reason": "A loop through the combination"})
    with pytest.raises(BoardError, match="Say why you rewire it"):
        team.rewire(PLANNER, third, {"add": [f"t{first}"]})
    with pytest.raises(BoardError, match="t99"):
        team.rewire(PLANNER, third, {"add": ["t99"], "reason": "Another task"})
    with pytest.raises(Forbidden):
        team.rewire(Actor("worker-1", "member"), third, {"add": [f"t{first}"], "reason": "Mine"})
    assert team.rewire(
        PLANNER, third, {"add": [f"t{first}"], "remove": [f"t{second}"], "reason": "Only the signal"}
    ) == [first]
    assert team.board.events()[0]["reason"] == f"Only the signal It waits for t{first}."
    team.crew.schedule()
    assert team.board.get_task(first)["status"] == "working"
    with pytest.raises(BoardError, match=f"Task t{first} is working: only a task that has not started is rewired"):
        team.rewire(PLANNER, first, {"add": [f"t{second}"], "reason": "Too late"})
    admin = AdminTools(Direct(team, ADMIN))
    assert admin.call("rewire", json.dumps({"task": f"t{third}", "remove": [f"t{first}"], "reason": "Free it"})) == (
        f"Task t{third} waits for nothing now."
    )


def test_work_on_a_failed_cancelled_or_rejected_input_waits_and_is_planned_again_once(team):
    team.board.set("subforums", json.dumps({"loss": {"lead": "dispatcher-1", "state": "open", "goal": "Loss"}}))
    fit = team.board.add_task("admin", "Fit", role="worker", subforum="loss")
    cancelled = team.board.add_task("admin", "Plot", role="worker", subforum="loss")
    after = team.board.add_task("admin", "Write it up", role="worker", subforum="loss", after=[fit, cancelled])
    elsewhere = team.board.add_task("admin", "Tell the others", role="worker", after=[fit])
    team.crew.schedule()
    team.crew.cancel(cancelled, "admin", "Not needed")
    assert team.crew.plan_waits() == []  # blocked work needs a plan, though other work waits for the fit at work
    report = finish(team, fit, title="The fit converges")  # in review: reported, so its dependents may start
    assert team.board.get_task(fit)["status"] == "review"
    team.crew.check_blocked()
    assert team.board.get_task(after)["status"] == "open"  # blocked by the cancelled plot
    [lead] = [task for task in team.board.tasks() if task["kind"] == "lead"]
    assert lead["subforum"] == "loss" and lead["assignee"] == "dispatcher-1"  # the area's lead plans around it
    assert f"Task t{cancelled} (Plot) cancelled" in lead["detail"] and f"t{after} Write it up" in lead["detail"]
    team.crew.schedule()
    assert team.board.get_task(elsewhere)["status"] == "working"  # #fit reported: what waits for it alone starts
    agent = team.board.get_task(elsewhere)["assignee"]
    team.settle("admin", [report["post"]], "rejected", "The fit uses the wrong range")
    assert team.board.get_task(fit)["status"] == "failed"
    news = beat(team, agent, elsewhere)
    assert any(f"[hub] Task t{fit}, which your task builds on, failed since you started" in line for line in news)
    assert not any("[hub] Task t" in line for line in beat(team, agent, elsewhere))  # once
    team.crew.check_blocked()
    team.crew.check_blocked()
    plans = [task for task in team.board.tasks() if task["kind"] in ("lead", "dispatch")]
    assert len(plans) == 2 and f"Task t{fit} (Fit) failed" in plans[1]["detail"]  # once for each failed task


def test_blocked_work_whose_plan_ended_without_a_way_round_goes_to_the_admin(team):
    plot = team.board.add_task("admin", "Plot", role="worker")
    after = team.board.add_task("admin", "Write it up", role="worker", after=[plot])
    team.crew.cancel(plot, "admin", "Not needed")
    team.crew.check_blocked()
    [plan] = [task for task in team.board.tasks() if task["kind"] == "dispatch"]  # a planner plans around it
    assert team.crew.blocked_plans() == {plot: plan["id"]}
    team.crew.check_blocked()
    assert not [item for item in team.board.inbox("admin") if item["kind"] == "blocked"]  # its plan is on its way
    team.crew.schedule()
    finish(team, plan["id"], title="Nothing to plan")  # it created nothing: the work still waits for the plot
    team.crew.check_blocked()
    team.crew.check_blocked()
    [item] = [item for item in team.board.inbox("admin") if item["kind"] == "blocked"]  # once
    assert item["subject"].startswith(
        f"Task t{plot} (Plot) cancelled, and the plan around it, task t{plan['id']}, ended done with the work still "
        f"waiting for it: t{after} Write it up. Add the task again"
    )
    assert team.crew.blocked_plans() == {plot: 0}  # the Admin has it
    assert len([task for task in team.board.tasks() if task["kind"] == "dispatch"]) == 1  # and no plan again
    team.board.set("blocked_planned", json.dumps([plot]))  # as a board before these plans kept it
    assert team.crew.blocked_plans() == {plot: 0}


def test_the_idle_item_tells_blocked_work_from_work_that_waits_for_a_task_under_way(team):
    fit = add_task(team, "Fit")
    team.add_task(ADMIN, {"title": "Write it up", "role": "worker", "after": [fit]})
    plot = add_task(team, "Plot")
    team.add_task(ADMIN, {"title": "Caption it", "role": "worker", "after": [plot]})
    team.crew.schedule()
    team.crew.cancel(plot, "admin", "Not needed")
    said = team.crew.open_work()
    assert "1 waiting for other tasks to end" in said and "1 blocked by a failed or cancelled task" in said


def test_the_costs_count_what_each_planning_task_created_and_what_started_on_a_failed_input(team):
    board = team.board

    def planned(title, kind="dispatch"):
        task = board.add_task("hub", title, role="dispatcher", kind=kind)
        board.update_task(task, status="working", assignee="dispatcher-1", started=time.time())
        return task

    busy = planned("Plan tasks for the idle agents")
    made = [board.add_task("dispatcher-1", f"Part {number}", role="worker") for number in range(2)]  # while it plans
    board.update_task(busy, status="done")
    board.set(f"held:{busy}", "a1b2,c3d4")  # two that read like tasks of the subforum, held back
    idle = planned("Plan subforum loss", kind="lead")
    board.update_task(idle, status="done")  # it created nothing
    board.add_task("hub", "Plan again", role="dispatcher", kind="dispatch")  # not over: not counted
    board.add_task("admin", "The Admin's own", role="worker")
    lost = board.add_task("hub", "Fit", role="worker")
    board.update_task(lost, status="cancelled")
    late = board.add_task("hub", "Write it up", role="worker", after=[lost])
    board.update_task(late, status="working", assignee="worker-1", started=time.time())  # started on it, cancelled
    earlier = board.add_task("hub", "Plot", role="worker")
    before = board.add_task("hub", "Caption it", role="worker", after=[earlier])
    board.update_task(before, status="working", assignee="worker-2", started=time.time())
    board.update_task(earlier, status="failed")  # failed after the caption started: it did not start on a failure
    assert board.planning() == {
        "plans": 2, "empty": 1, "created": 2, "most": 2, "held": 2, "by_admin": 1, "by_planners": 2,
        "on_failed_input": 1, "held_minutes": 0, "worked_minutes": 0, "proposals": 0, "started": 0, "accepted": 0,
        "dropped": 0,
    }  # fmt: skip
    assert made and board.dashboard()["planning"] == board.planning()


def test_without_a_planner_the_admin_hears_of_blocked_work(config_file, tmp_path, monkeypatch):
    hub = make_swarm(config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, {"worker": ("claude", 2)})
    try:
        first = add_task(hub, "Fit")
        hub.add_task(ADMIN, {"title": "Write it up", "role": "worker", "after": [first]})
        hub.crew.cancel(first, "admin", "Wrong approach")
        hub.crew.check_blocked()
        [item] = [item for item in hub.board.inbox("admin") if item["kind"] == "blocked"]
        assert item["subject"].startswith(f"Task t{first} (Fit) cancelled: its result is not there to build on")
    finally:
        hub.board.close()


def test_a_task_starts_without_the_work_of_an_input_that_failed_since(tmp_path, monkeypatch):
    tasks = {1: {"id": 1, "status": "review"}, 2: {"id": 2, "status": "failed"}, 3: {"id": 3, "status": "done"}}
    client = SimpleNamespace(get=lambda path: tasks[int(path.rsplit("/", 1)[1])])
    merged = []
    monkeypatch.setattr(member, "branch_of", lambda checkout, directory, task: f"t{task['id']}")
    monkeypatch.setattr(member, "merge", lambda path, branch, message, author: merged.append(branch))
    note = member.build_on(client, tmp_path, tmp_path, {"id": 9, "after": [1, 2, 3]}, tmp_path, "worker-1")
    assert merged == ["t1", "t3"] and note == "Your working directory has the work of task t1, t3 merged in."


def test_a_task_starts_with_the_work_that_an_input_under_way_handed_it(tmp_path, monkeypatch):
    tasks = {
        1: {"id": 1, "status": "working", "released_to": {"9": "abc123", "10": "def456"}},
        2: {"id": 2, "status": "working", "released_to": {"9": ""}},  # a part that held no work
        3: {"id": 3, "status": "working"},  # a hub before releases says nothing of them
    }
    client = SimpleNamespace(get=lambda path: tasks[int(path.rsplit("/", 1)[1])])
    merged = []
    monkeypatch.setattr(member, "branch_of", lambda checkout, directory, task: f"t{task['id']}")
    monkeypatch.setattr(member, "merge", lambda path, branch, message, author: merged.append(branch))
    note = member.build_on(client, tmp_path, tmp_path, {"id": 9, "after": [1, 2, 3]}, tmp_path, "worker-1")
    assert merged == ["abc123"] and note == "Your working directory has the work of task t1 merged in."
