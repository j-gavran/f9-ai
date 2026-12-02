import pytest
from test_crew import ROLES, STAFF, add_task, finish, make_swarm
from test_teamwork import Direct

from f9_ai.swarm.board import BoardError
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.tools import STAFF as TOOL_STAFF
from f9_ai.swarm.tools import board_tools

ADMIN = Actor("admin", "admin")


@pytest.fixture
def census(config_file, tmp_path, monkeypatch):
    """Return a hub whose census, t1, one worker works on, while ranges t2 and t3 wait for it, and t4 waits for t2."""
    hub = make_swarm(
        config_file, tmp_path, monkeypatch, {**ROLES, **STAFF}, {"worker": ("claude", 3), "dispatcher": ("small", 1)}
    )
    census = add_task(hub, "Census of the base")
    for number in (1, 2):
        hub.add_task(ADMIN, {"title": f"Pass over range {number}", "role": "worker", "after": [census]})
    hub.add_task(ADMIN, {"title": "Index of range 1", "role": "worker", "after": [2]})
    assert hub.crew.schedule() == [census]
    yield hub
    hub.board.close()


def census_agent(hub):
    return Actor(hub.board.get_task(1)["assignee"], "member")


def test_a_task_hands_a_part_of_its_result_to_a_waiting_task_which_starts_on_it(census):
    agent = census_agent(census)
    answer = census.release(agent, {"task": 1, "to": ["t2"], "title": "Range 1: arxiv-0704 to arxiv-1203",
                                    "body": "Range 1 is the 812 documents from arxiv-0704.0001 to arxiv-1203.9999."})  # fmt: skip
    assert answer["to"] == [2]
    part = census.board.get_post(answer["post"])
    assert (part["type"], part["task"], part["author"]) == ("handoff", 1, agent.name)
    assert census.crew.ready(census.board.get_task(2)) and not census.crew.ready(census.board.get_task(3))
    graph = census.crew.graph()
    assert graph.pieces[2].waits == {1: "met"} and graph.pieces[2].phase == "ready"
    assert graph.gates() == {1: [3], 2: [4]}  # t2 waits for nothing now, but for an agent: it holds t4
    assert census.crew.schedule() == [2]
    taker = Actor(census.board.get_task(2)["assignee"], "member")
    digest = census.crew.digest(taker, 2)
    assert (
        f"- task t1 working, which handed you this part of its result before its report: #{part['id']} Range 1: "
        f"arxiv-0704 to arxiv-1203 (by {agent.name}):" in digest
    )
    assert "Range 1 is the 812 documents" in digest
    assert "which handed it a part of its result" in census.crew.node(task=2)
    body = "Range 2 is the rest.\n\nWork so far: commit 0a1b2c3 on branch swarm/t1, read its files with `git show`."
    census.release(agent, {"task": 1, "to": ["t3"], "title": "Range 2: the rest", "body": body})
    task = Direct(census, ADMIN).get("/api/tasks/1")
    assert task["released_to"] == {2: "", 3: "0a1b2c3"}  # the first part named no commit: no work went with it
    assert len([event for event in census.board.events() if event["kind"] == "release"]) == 2  # one per part


def test_a_part_goes_only_to_open_tasks_that_wait_for_the_task(census):
    agent = census_agent(census)
    part = {"task": 1, "title": "Range 1", "body": "The ids."}
    with pytest.raises(BoardError, match="t4 is no open task that waits for t1: t2-t3 do"):
        census.release(agent, {**part, "to": ["t4"]})
    with pytest.raises(BoardError, match="'range 1' is no task"):
        census.release(agent, {**part, "to": ["range 1"]})
    with pytest.raises(BoardError, match="needs a title and a body"):
        census.release(agent, {**part, "to": ["t2"], "body": " "})
    assert census.release(agent, {**part, "to": ["all"]})["to"] == [2, 3]
    with pytest.raises(BoardError, match="No open task waits for t1"):
        census.crew.schedule()  # both start
        census.release(agent, {**part, "to": ["all"]})


def test_a_failed_task_blocks_only_the_waiting_tasks_it_handed_no_part(census):
    agent = census_agent(census)
    census.release(agent, {"task": 1, "to": ["t2"], "title": "Range 1", "body": "The ids."})
    census.crew.cancel(1, "admin", "Wrong approach")
    census.crew.check_blocked()
    [plan] = [task for task in census.board.tasks() if task["title"].startswith("Plan around")]
    assert "the tasks that wait for it cannot start: t3 Pass over range 2." in plan["detail"]
    assert census.crew.ready(census.board.get_task(2))


def test_finishing_the_task_still_reports_the_whole_result(census):
    agent = census_agent(census)
    census.release(agent, {"task": 1, "to": ["t2"], "title": "Range 1", "body": "The ids."})
    finish(census, 1, title="Census done: seven ranges")
    assert census.crew.ready(census.board.get_task(3))  # it reported: the rest may start


def test_a_worker_has_release_and_may_use_it_when_its_report_is_due():
    assert "release" in board_tools("work") and "release" not in board_tools("review")
    assert "release" in TOOL_STAFF["work"]


def test_a_part_goes_only_to_a_task_that_waits_for_nothing_else(census):
    agent = census_agent(census)
    other = add_task(census, "Count the topics")
    final = census.add_task(ADMIN, {"title": "End census", "role": "worker", "after": [1, other]})
    part = {"task": 1, "title": "Range 1", "body": "The ids."}
    with pytest.raises(BoardError, match=f"t{final} waits for t{other} too: it needs their whole results"):
        census.release(agent, {**part, "to": [f"t{final}"]})
    assert census.release(agent, {**part, "to": ["all"]})["to"] == [2, 3]  # all: those that wait for it alone
    census.crew.schedule()  # the ranges start; the end census still waits for the count
    with pytest.raises(BoardError, match="wait for other tasks too: they need their whole results"):
        census.release(agent, {**part, "to": ["all"]})
