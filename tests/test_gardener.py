import time

import pytest
from test_crew import ROLES, STAFF, add_task, finish, make_swarm

from f9_ai.swarm import crew as crew_module
from f9_ai.swarm import hub as hub_module
from f9_ai.swarm.board import BoardError, planning_text
from f9_ai.swarm.powers import Actor, Forbidden
from f9_ai.swarm.tools import TITLES, board_tools

ADMIN = Actor("admin", "admin")
GARDENER = {"gardener": {"rank": "staff", "kinds": ["tend"], "mode": "read"}}


class Clock:
    """The time the hub reads, moved on by hand."""

    def __init__(self, monkeypatch):
        self.now = time.time()
        monkeypatch.setattr(time, "time", lambda: self.now)

    def wait(self, seconds):
        self.now += seconds


def swarm_of(config_file, tmp_path, monkeypatch, roster):
    """Return a hub whose t1 one worker works on, with the agents of `roster`."""
    hub = make_swarm(config_file, tmp_path, monkeypatch, {**ROLES, **STAFF, **GARDENER}, roster)
    first = add_task(hub, "Tidy range 1")
    assert hub.crew.schedule()[0] == first
    return hub


@pytest.fixture
def plain(config_file, tmp_path, monkeypatch):
    """Return a hub with three workers and a planner, without a gardener."""
    hub = swarm_of(config_file, tmp_path, monkeypatch, {"worker": ("claude", 3), "dispatcher": ("small", 1)})
    yield hub
    hub.board.close()


@pytest.fixture
def tended(config_file, tmp_path, monkeypatch):
    """Return a hub with three workers, a planner and a gardener."""
    roster = {"worker": ("claude", 3), "dispatcher": ("small", 1), "gardener": ("claude", 1)}
    hub = swarm_of(config_file, tmp_path, monkeypatch, roster)
    yield hub
    hub.board.close()


def on(hub, task):
    return Actor(hub.board.get_task(task)["assignee"], "member")


def proposals(hub):
    return [task for task in hub.board.tasks() if hub.crew.proposal(int(task["id"])) is not None]


FOUND = {
    "title": "Re-extract the LSTM paper",
    "detail": "Its text.md holds a table of employees (#12); done: clean text.",
}


def test_an_agent_proposes_a_follow_up_that_branches_off_its_task_and_starts_when_an_agent_could_take_it(plain):
    agent = on(plain, 1)
    found = plain.propose(agent, {"task": 1, **FOUND})
    task = plain.board.get_task(found["id"])
    assert (task["status"], task["parent"], task["created_by"], task["role"]) == ("proposed", 1, agent.name, "worker")
    assert found["like"] == 0 and plain.crew.proposal(task["id"])["state"] == "proposed"
    assert task["id"] not in plain.crew.schedule()  # a proposed task starts only once taken up
    plain.crew.check_proposals()  # two workers have nothing to do
    assert plain.board.get_task(task["id"])["status"] == "open"
    assert plain.crew.proposal(task["id"])["state"] == "started"
    [event] = [event for event in plain.board.events() if event["kind"] == "propose" and event["actor"] == "hub"]
    assert event["reason"].startswith(f"{agent.name} proposed it from t1; it starts at once, as worker-")
    assert task["id"] in plain.crew.schedule()
    graph = plain.crew.graph()
    assert graph.pieces[task["id"]].split == 1  # it hangs off the task that found it


def test_a_follow_up_waits_for_a_look_when_it_reads_like_a_task_needs_a_result_or_lies_deep(plain, monkeypatch):
    agent = on(plain, 1)
    monkeypatch.setattr(plain, "embed", lambda texts, query=False: [b"\x00" * 8])
    monkeypatch.setattr(plain.board, "nearest", lambda kind, vector, limit: [(1, 0.99)])
    monkeypatch.setattr(plain.board, "store_vectors", lambda *args: None)
    twin = plain.propose(agent, {"task": 1, **FOUND})
    assert twin["like"] == 1
    monkeypatch.setattr(plain.board, "nearest", lambda kind, vector, limit: [])
    later = plain.propose(agent, {"task": 1, "title": "Index the range", "detail": "After the pass.", "after": ["t1"]})
    plain.crew.check_proposals()
    assert [plain.board.get_task(found["id"])["status"] for found in (twin, later)] == ["proposed", "proposed"]
    plain.settings.proposal_depth = 1
    first = plain.propose(agent, {"task": 1, "title": "Fix the stub", "detail": "The stub of #14."})["id"]
    plain.crew.check_proposals()
    assert plain.board.get_task(first)["status"] == "open"  # 1 deep
    plain.crew.schedule()
    deeper = plain.propose(on(plain, first), {"task": first, "title": "Fix its twin", "detail": "The twin of #14."})
    assert plain.crew.proposal_depth(plain.board.get_task(deeper["id"])) == 2
    assert plain.crew.spare()  # an agent could take it
    plain.crew.check_proposals()
    assert plain.board.get_task(deeper["id"])["status"] == "proposed"  # 2 deep: it waits for a look


def test_a_follow_up_comes_from_a_task_of_the_work_with_what_it_needs_and_up_to_max_proposals(plain):
    agent = on(plain, 1)
    with pytest.raises(BoardError, match="needs a title and a detail"):
        plain.propose(agent, {"task": 1, "title": "Something", "detail": " "})
    with pytest.raises(BoardError, match="There is no role cook"):
        plain.propose(agent, {"task": 1, **FOUND, "role": "cook"})
    plain.settings.max_proposals = 1
    plain.propose(agent, {"task": 1, **FOUND})
    with pytest.raises(BoardError, match="proposed 1 follow-ups, as many as it may"):
        plain.propose(agent, {"task": 1, "title": "More", "detail": "More of it."})
    review = plain.board.add_task("hub", "Review #3", role="worker", kind="review")
    plain.board.update_task(review, status="working", assignee="worker-9")
    with pytest.raises(BoardError, match="A task of review proposes no work"):
        plain.propose(Actor("worker-9", "member"), {"task": review, **FOUND})


def test_the_gardener_takes_up_or_drops_a_follow_up_and_its_proposer_hears_of_it(tended):
    agent = on(tended, 1)
    tended.settings.proposal_depth = 0  # none starts at once
    first = tended.propose(agent, {"task": 1, **FOUND})["id"]
    second = tended.propose(agent, {"task": 1, "title": "Re-extract it again", "detail": "The same PDF."})["id"]
    waiter = tended.add_task(ADMIN, {"title": "Summarize it", "role": "worker", "after": [second]})
    gardener = Actor("gardener-1", "staff")
    with pytest.raises(Forbidden):
        tended.take_up(agent, first, {})
    tended.take_up(gardener, first, {"note": "The goal needs clean text."})
    assert tended.board.get_task(first)["status"] == "open" and tended.crew.proposal(first)["state"] == "accepted"
    with pytest.raises(BoardError, match="only a proposed task is taken up"):
        tended.take_up(gardener, first, {})
    with pytest.raises(BoardError, match="Say why"):
        tended.drop_task(gardener, second, {"reason": ""})
    tended.drop_task(gardener, second, {"reason": "The same work.", "duplicate_of": f"t{first}"})
    assert tended.board.get_task(second)["status"] == "cancelled" and tended.crew.proposal(second)["state"] == "dropped"
    assert tended.board.get_task(waiter)["after"] == [first]  # what waited for the twin waits for the one kept
    said = [message["body"] for message in tended.board.messages(agent.name) if message["recipient"] == agent.name]
    assert f"Your proposal t{first} is taken up. The goal needs clean text." in said
    assert f"Your proposal t{second} is dropped: The same work." in said
    with pytest.raises(BoardError, match="only a proposed or open task that has not started is dropped"):
        tended.drop_task(gardener, 1, {"reason": "Done elsewhere."})  # it runs
    measures = tended.board.planning()
    assert (measures["proposals"], measures["accepted"], measures["dropped"]) == (2, 1, 1)
    assert "2 follow-ups proposed by the agents, 0 started at once, 1 taken up and 1 dropped." in planning_text(
        measures
    )


def test_the_gardener_tends_the_graph_when_something_new_calls_for_it_and_no_planner_plans_for_idle_agents(
    tended, monkeypatch
):
    clock = Clock(monkeypatch)
    tended.settings.proposal_depth = 0
    tended.crew.keep_busy()
    clock.wait(crew_module.PLAN_GRACE + 1)  # the idle agents wait long enough for a plan
    tended.crew.keep_busy()
    assert [task for task in tended.board.tasks() if task["title"] == "Plan tasks for the idle agents"] == []
    agent = on(tended, 1)
    found = tended.propose(agent, {"task": 1, **FOUND})["id"]
    tended.crew.check_tend()
    [tend] = [task for task in tended.board.tasks() if task["kind"] == "tend"]
    assert (tend["title"], tend["role"], tend["priority"]) == ("Tend the work graph", "gardener", 1)
    assert "Proposed by the agents, not started: take up with accept those the goal needs" in tend["detail"]
    assert (
        f"- t{found} [worker] Re-extract the LSTM paper (by {agent.name}, from t1 Tidy range 1): Its text.md"
        in (tend["detail"])
    )
    assert "Agents with nothing to do and no work coming: " in tend["detail"]
    clock.wait(tended.settings.tend_minutes * 60)
    tended.crew.check_tend()
    assert len([task for task in tended.board.tasks() if task["kind"] == "tend"]) == 1  # one at a time
    tended.board.update_task(tend["id"], status="done")
    clock.wait(tended.settings.tend_minutes * 60)
    tended.crew.check_tend()
    assert len([task for task in tended.board.tasks() if task["kind"] == "tend"]) == 1  # nothing new since
    tended.propose(agent, {"task": 1, "title": "Fix the stub", "detail": "The stub of #14."})
    tended.crew.check_tend()
    assert len([task for task in tended.board.tasks() if task["kind"] == "tend"]) == 1  # looked TEND_CHECK_SECONDS ago
    clock.wait(crew_module.TEND_CHECK_SECONDS)
    tended.crew.check_tend()
    assert len([task for task in tended.board.tasks() if task["kind"] == "tend"]) == 2  # a new proposal
    later = [task for task in tended.board.tasks() if task["kind"] == "tend"][-1]
    tended.board.update_task(later["id"], status="done")
    clock.wait(tended.settings.tend_minutes * 60)
    tended.board.set("time_limit", "1")  # it wraps up: no new part of the work starts
    tended.propose(agent, {"task": 1, "title": "Fix the other stub", "detail": "The stub of #15."})
    monkeypatch.setattr(tended.crew, "wrapping", lambda: True)
    tended.crew.check_tend()
    assert len([task for task in tended.board.tasks() if task["kind"] == "tend"]) == 2


def test_the_gardener_reads_the_frontier_and_tends_with_the_planners_tools(tended):
    tended.settings.proposal_depth = 0
    tended.propose(on(tended, 1), {"task": 1, **FOUND})
    tended.crew.check_tend()
    [tend] = [task for task in tended.board.tasks() if task["kind"] == "tend"]
    assert tend["id"] in tended.crew.schedule()
    gardener = Actor(tended.board.get_task(tend["id"])["assignee"], "staff")
    digest = tended.crew.digest(gardener, tend["id"])
    assert "The frontier of the work, from the work graph" in digest
    assert "Proposed by the agents, not started: take each up with accept, or drop it:" in digest
    assert {"accept", "drop", "create_task", "plan", "rewire", "graph_frontier"} <= set(board_tools("tend"))
    assert "propose" in board_tools("work") and "propose" not in board_tools("review") and TITLES["tend"] == "Tended"
    assert "accept" in board_tools("dispatch")  # a planner takes proposals up without a gardener


def test_without_a_gardener_the_planner_plans_for_idle_agents_as_before(plain, monkeypatch):
    clock = Clock(monkeypatch)
    plain.crew.keep_busy()
    clock.wait(crew_module.PLAN_GRACE + 1)
    plain.crew.keep_busy()
    assert len([task for task in plain.board.tasks() if task["title"] == "Plan tasks for the idle agents"]) == 1


def test_a_finished_tend_leaves_what_it_did_and_without_a_gardener_none_comes(plain, tended):
    plain.settings.proposal_depth = 0
    plain.propose(on(plain, 1), {"task": 1, **FOUND})
    plain.crew.check_tend()
    assert [task for task in plain.board.tasks() if task["kind"] == "tend"] == []
    tended.settings.proposal_depth = 0
    tended.propose(on(tended, 1), {"task": 1, **FOUND})
    tended.crew.check_tend()
    [tend] = [task for task in tended.board.tasks() if task["kind"] == "tend"]
    tended.crew.schedule()
    finish(tended, tend["id"], body="Took up t3: the goal needs clean text.")
    assert tended.board.get_task(tend["id"])["status"] == "done"


def test_the_hub_routes_proposals_and_the_gardeners_answers(tended):
    route = hub_module.route
    tended.settings.proposal_depth = 0
    agent = on(tended, 1)
    found = route(tended, agent, "POST", "/api/proposals", {}, {"task": 1, **FOUND})
    gardener = Actor("gardener-1", "staff")
    assert route(tended, gardener, "POST", f"/api/tasks/{found['id']}/accept", {}, {}) == {"id": found["id"]}
    other = route(tended, agent, "POST", "/api/proposals", {}, {"task": 1, "title": "Other", "detail": "Other work."})
    route(tended, gardener, "POST", f"/api/tasks/{other['id']}/drop", {}, {"reason": "Not needed."})
    assert tended.board.get_task(other["id"])["status"] == "cancelled"
    assert tended.crew.graph().pieces[found["id"]].phase in ("ready", "under way")


def test_with_a_gardener_held_up_work_gets_no_re_plan_task_and_the_admin_hears_only_when_it_lasts(
    config_file, tmp_path, monkeypatch
):
    roster = {"worker": ("claude", 3), "dispatcher": ("small", 1), "gardener": ("claude", 1)}
    hub = make_swarm(config_file, tmp_path, monkeypatch, {**ROLES, **STAFF, **GARDENER}, roster)
    try:
        census = add_task(hub, "Census of the base")
        for number in (1, 2):
            hub.add_task(ADMIN, {"title": f"Pass over range {number}", "role": "worker", "after": [census]})
        hub.crew.schedule()
        clock = Clock(monkeypatch)
        hub.settings.replan_agents = 2
        window = hub.settings.replan_minutes * 60
        hub.crew.check_held()
        clock.wait(window)
        hub.crew.check_held()
        assert [task for task in hub.board.tasks() if task["title"].startswith("Re-plan")] == []  # the gardener's
        assert [item for item in hub.board.inbox("admin") if item["kind"] == "held"] == []
        clock.wait(2 * window)
        hub.crew.check_held()
        [item] = [item for item in hub.board.inbox("admin") if item["kind"] == "held"]
        assert item["subject"].startswith(f"t{census} still hold up t2-t3, though the gardener tends the graph")
    finally:
        hub.board.close()
