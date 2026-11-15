from typing import Any

from f9_swarm.board_graph.graph import WorkGraph, input_state, work_graph
from f9_swarm.swarm.board import Board

TASK: dict[str, Any] = {"after": [], "parent": None, "result": None, "post": None, "kind": "work", "subforum": "loss", "role": "worker",
        "assignee": None, "status": "open", "updated": 1.0}  # fmt: skip


def task(number: int, **fields):
    return {**TASK, "id": number, "title": f"Task {number}", **fields}


def test_a_piece_of_work_is_a_task_with_its_reviews_decision_fixes_and_the_answers_to_its_questions():
    tasks = [
        task(1, title="Plan subforum loss", kind="lead", status="done"),
        task(10, status="review", assignee="worker-1", result=100, parent=1),
        task(11, kind="review", status="done", assignee="inspector-1", post=100, subforum=""),
        task(12, kind="decide", status="open", post=100, subforum=""),
        task(13, kind="revise", status="working", assignee="worker-1", parent=10, post=100),
        task(14, kind="answer", status="done", post=200),  # a question #10 asked, which is no task's result
        task(15, kind="answer", status="open", post=300),  # one asked outside any piece: a piece of its own
        task(20, after=[10]),
        task(21, status="working", parent=10, assignee="worker-2"),
        task(22, kind="revise", parent=1, post=100),  # a fix a planner made: by the conclusion it fixes
        task(23, kind="revise", parent=21),  # a fix of what #21 found, before any conclusion
        task(40, kind="discuss", status="working", assignee="inspector-1"),
    ]
    graph = WorkGraph(tasks, [], {"loss": {"lead": "planner-1", "state": "open"}}, {200: 10, 300: None})
    assert sorted(graph.pieces) == [10, 15, 20, 21]  # neither plans nor rounds
    assert [stage["id"] for stage in graph.pieces[10].stages] == [11, 12, 13, 14, 22]
    assert graph.plans == {"loss": 1} and graph.piece_of[13] == 10
    assert (graph.pieces[10].phase, graph.pieces[10].state) == ("under way", "in review")
    assert graph.pieces[20].waits == {10: "met"} and graph.pieces[20].phase == "ready"  # #10 reported
    assert graph.pieces[21].split == 10 and graph.pieces[21].state == "working"
    assert [stage["id"] for stage in graph.pieces[21].stages] == [23]


def test_a_piece_is_ready_once_its_inputs_reported_waiting_while_one_runs_and_blocked_when_one_failed():
    tasks = [
        task(1, status="done"),
        task(2, status="review", result=20),
        task(3, status="working", assignee="worker-1"),
        task(4, status="failed"),
        task(5, status="cancelled"),
        task(6, kind="review", status="working", post=20),  # a review of #2's result: #2 is met all the same
        task(10, after=[1, 2]),
        task(11, after=[1, 3]),
        task(12, after=[3, 4]),
        task(13, after=[5]),
        task(14, after=[99]),  # gone: nothing to wait for
        task(15, status="assigned", assignee="worker-2"),
        task(16, after=[6]),  # waits for a review: for the piece the review is of
        task(17, status="done", result=170, updated=5.0),
        task(18, kind="review", status="done", post=170, updated=7.0),
    ]
    graph = WorkGraph(tasks, [], {}, {})
    phases = {number: (piece.phase, piece.state) for number, piece in graph.pieces.items()}
    assert phases[10] == ("ready", "ready") and phases[14] == ("ready", "ready")
    assert phases[11] == ("waiting", "waiting") and phases[16] == ("waiting", "waiting")
    assert phases[12] == ("blocked", "blocked") and phases[13] == ("blocked", "blocked")  # a failure over the rest
    assert phases[15] == ("under way", "starting") and phases[3] == ("under way", "working")
    assert phases[2] == ("under way", "in review")  # its review runs
    assert phases[17] == ("finished", "done") and graph.pieces[17].ended == 7.0  # when its last task ended
    assert graph.pieces[12].waits == {3: "waiting", 4: "blocked"} and graph.pieces[16].waits == {2: "waiting"}
    assert [input_state(None), input_state(task(9, status="open"))] == ["met", "waiting"]


def test_the_website_gets_the_areas_in_order_the_pieces_and_what_each_agent_works_on():
    tasks = [
        task(1, kind="dispatch", status="working", assignee="planner-1", subforum=""),
        task(10, status="working", assignee="worker-1", result=None),
        task(11, kind="review", status="working", assignee="inspector-1", post=100, subforum=""),
        task(12, status="done", result=100, subforum="data"),
        task(13, status="open", subforum="gone", after=[12]),
        task(40, kind="discuss", status="working", assignee="worker-2"),
    ]
    actors = [
        {"name": "admin", "rank": "admin", "role": "", "spec": "", "status": "active"},
        {"name": "planner-1", "rank": "staff", "role": "planner", "spec": "{}", "status": "active"},
        {"name": "worker-1", "rank": "member", "role": "worker", "spec": "{}", "status": "active"},
        {"name": "worker-2", "rank": "member", "role": "worker", "spec": "{}", "status": "active"},
        {"name": "worker-3", "rank": "member", "role": "worker", "spec": "{}", "status": "retired"},
        {"name": "inspector-1", "rank": "staff", "role": "inspector", "spec": "{}", "status": "active"},
    ]
    areas = {"empty": {"lead": "planner-1", "state": "open"}, "loss": {"lead": "planner-1", "state": "open"},
             "closed": {"lead": "x", "state": "closed"}, "data": {"lead": "y", "state": "closed"}}  # fmt: skip
    found = WorkGraph(tasks, actors, areas, {}).to_json()
    assert [area["name"] for area in found["areas"]] == ["empty", "loss", "data", "gone"]  # no work across areas
    assert found["areas"][1] == {"name": "loss", "lead": "planner-1", "state": "open", "plans": 0}
    assert [piece["id"] for piece in found["pieces"]] == [10, 12, 13]
    data = found["pieces"][1]
    assert (data["state"], data["post"], data["stages"][0]["assignee"]) == (
        "in review",
        100,
        "inspector-1",
    )  # done, its review not
    assert found["pieces"][2]["waits"] == [{"on": 12, "state": "met"}]
    doing = {agent["name"]: (agent["kind"], agent["piece"]) for agent in found["agents"]}
    assert doing == {
        "planner-1": ("dispatch", None),  # planning: in the dock
        "worker-1": ("work", 10),
        "worker-2": ("discuss", None),
        "inspector-1": ("review", 12),  # on the piece it reviews
    }


def test_the_hub_draws_the_graph_from_the_board_and_builds_it_again_only_after_a_write(running, tmp_path):
    hub, admin, _ = running
    board = hub.board
    work = board.add_task("admin", "Find the NaN", role="worker")
    question = board.post("worker-1", "question", "Which seed?", task=work)
    answer = board.add_task("hub", "Answer #2", kind="answer", post=question)
    found = admin.get("/api/graph")
    assert [piece["id"] for piece in found["pieces"]] == [work]
    assert [stage["id"] for stage in found["pieces"][0]["stages"]] == [answer]  # by the task the question was asked in
    built = hub.graph()
    assert hub.graph() is built  # nothing written since
    board.update_task(work, status="working", assignee="worker-1")
    assert hub.graph() is not built and hub.graph().pieces[work].state == "working"
    alone = Board(tmp_path / "alone.db")
    assert work_graph(alone, {}).to_json() == {"areas": [], "pieces": [], "agents": []}
