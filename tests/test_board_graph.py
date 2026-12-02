import json
import re
from typing import Any

import pytest

from f9_ai.board_graph.graph import WorkGraph, input_state, work_graph
from f9_ai.board_graph.reading import briefing_lines, changes_of, frontier_text, result_text
from f9_ai.swarm.admin import SPECS as ADMIN_SPECS
from f9_ai.swarm.admin import AdminTools, briefing
from f9_ai.swarm.board import Board
from f9_ai.swarm.client import HubError
from f9_ai.swarm.tools import STAFF, board_tools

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


def test_a_gate_is_the_task_under_way_or_ready_at_the_root_of_the_waits_of_open_work():
    tasks = [
        task(1, status="working", assignee="census-1"),  # the census: everything waits for it
        task(2, status="open"),  # ready, with no agent yet
        task(3, status="failed"),
        task(4, status="review", result=40),
        task(10, after=[1]),
        task(11, after=[1, 4]),  # #4 reported: only #1 holds it
        task(20, after=[10, 11]),  # through #10 and #11, both waiting for #1
        task(21, after=[2]),
        task(22, after=[1, 3]),  # blocked: no gate holds it
        task(23, after=[4]),  # ready
        task(24, after=[10, 2]),
        task(25, after=[22]),  # behind blocked work: blocked too, whatever else #22 waits for
        task(30, kind="discuss", status="open", after=[1]),  # a round is no work
    ]
    graph = WorkGraph(tasks, [], {}, {})
    assert graph.gates() == {1: [10, 11, 20, 24], 2: [21, 24]}
    assert WorkGraph([task(1, status="done"), task(2, after=[1])], [], {}, {}).gates() == {}


def test_the_website_gets_the_areas_in_order_the_pieces_and_what_each_agent_works_on():
    tasks = [
        task(1, kind="dispatch", status="working", assignee="planner-1", subforum=""),
        task(10, status="working", assignee="worker-1", result=None),
        task(11, kind="review", status="working", assignee="inspector-1", post=100, subforum=""),
        task(12, status="done", result=100, subforum="data"),
        task(13, status="open", subforum="gone", after=[12]),
        task(14, kind="job", status="working", parent=10, job={"pid": 7, "host": "f9pc12", "looked": 1.0, "age": 60}),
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
    assert [piece["id"] for piece in found["pieces"]] == [10, 12, 13, 14]
    assert found["pieces"][0]["job"] is None and found["pieces"][3]["job"].startswith("process 7 on f9pc12, running ")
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
    built = hub.crew.graph()
    assert hub.crew.graph() is built  # nothing written since
    board.update_task(work, status="working", assignee="worker-1")
    assert hub.crew.graph() is not built and hub.crew.graph().pieces[work].state == "working"
    alone = Board(tmp_path / "alone.db")
    assert work_graph(alone, {}).to_json() == {"areas": [], "pieces": [], "agents": []}


def test_the_frontier_names_the_work_of_each_state_area_by_area_with_what_waits_for_what():
    tasks = [
        task(1, status="done", priority=2, result=10, updated=3.0),
        task(2, status="failed", priority=2, updated=4.0),
        task(3, status="working", assignee="worker-1", started=1000.0, priority=2),
        task(4, after=[1], priority=3),
        task(5, after=[1], priority=1),
        task(6, after=[3], priority=2),
        task(7, after=[2], priority=2),
        task(8, status="review", result=11, priority=2),
        task(9, kind="review", status="working", assignee="inspector-1", post=11, priority=2),
        task(20, subforum="", priority=2),
        *[task(30 + n, subforum="data", priority=2) for n in range(5)],
    ]
    graph = WorkGraph(
        tasks, [], {"loss": {"lead": "planner-1", "state": "open"}, "data": {"lead": "planner-2", "state": "open"}}, {}
    )
    loose = {"loss": ["- #40 The scaler divides by zero (by worker-2)"]}
    text = frontier_text(graph, graph.area_names(), loose, now=1600.0, shown=3)
    assert (
        text.index("## across areas: 1 ready.") < text.index("## loss (lead planner-1, open)") < text.index("## data")
    )
    loss = text.split("## loss")[1].split("## data")[0]
    assert ": 1 working, 1 in review, 2 ready, 1 waiting, 1 blocked, 2 finished." in loss
    assert "Ready to start, with no agent yet:\n- t5 [worker] Task 5\n- t4 [worker] Task 4" in loss  # by priority
    assert "- t7 [worker] Task 7: after t2 failed" in loss and "- t6 [worker] Task 6: waits for t3 working" in loss
    assert "- t3 [worker] Task 3: working, worker-1, for 10 min" in loss
    assert "- t8 [worker] Task 8: #11 waits for its review t9 working (inspector-1)" in loss
    assert "Finished: 2, the latest:\n- t2 [worker] Task 2: failed\n- t1 [worker] Task 1: done, #10" in loss
    assert "- #40 The scaler divides by zero (by worker-2)" in loss  # a loose end
    assert "- t2 [worker] Task 2 failed, and nothing builds on it" not in loss  # t7 waits for it
    assert "- t30 [worker] Task 30\n- t31 [worker] Task 31\n- t32 [worker] Task 32\n- and 2 more" in text  # capped
    lines = briefing_lines(graph, shown=2)
    assert "- loss (lead planner-1): 1 working, 1 in review, 2 ready, 1 waiting, 1 blocked, 2 finished." in lines
    assert "  Ready with no agent yet: t5 [worker] Task 5; t4 [worker] Task 4." in lines
    assert "  Blocked: t7 [worker] Task 7, after t2 failed." in lines
    assert "  Ready with no agent yet: t30 [worker] Task 30; t31 [worker] Task 31; and 3 more." in lines


def test_a_node_reads_a_piece_with_its_inputs_what_waits_for_it_its_splits_citations_and_roll_up(running):
    hub, admin, _ = running
    board = hub.board
    board.set("subforums", json.dumps({"loss": {"lead": "planner-1", "state": "open", "goal": "the loss"}}))
    plan = board.add_task("planner-1", "Plan subforum loss", kind="lead", subforum="loss")
    load = board.add_task("planner-1", "Load the data", role="worker", parent=plan, subforum="loss")
    loaded = board.post(
        "worker-1", "conclusion", "The data loads", "In 3 s.\n\nChanges: commit abc on branch t2.", task=load
    )
    board.update_task(load, status="done", result=loaded)
    board.update_post(loaded, verdict="accepted")
    fit = board.add_task("planner-1", "Fit the loss", role="worker", parent=plan, subforum="loss", after=[load])
    fitted = board.post("worker-2", "conclusion", "The fit converges", "Chi2 1.1", task=fit, refs=[loaded])
    board.update_task(fit, status="review", result=fitted, assignee="worker-2")
    review = board.add_task("hub", f"Review #{fitted}", kind="review", post=fitted)
    part = board.add_task("worker-2", "Plot the fit", role="worker", parent=fit, subforum="loss")
    after = board.add_task("planner-1", "Write it up", role="worker", subforum="loss", after=[fit])
    citing = board.post("worker-3", "finding", "The fit is good", "See it.", task=after, refs=[fitted])
    board.add_task("planner-1", "Roll up subforum loss", kind="rollup", subforum="loss")
    text = admin.get("/api/graph/node", task=f"t{review}")["text"]  # by any task of the piece
    assert text.startswith(
        f"Piece of work t{fit} [worker] Fit the loss (work), in loss (lead planner-1): under way, in review."
    )
    assert (
        f"- t{fit} work, review, worker-2: #{fitted}" in text
        and f"- t{review} review, open, no agent: no result" in text
    )
    assert f"Its result #{fitted} [conclusion] The fit converges: Chi2 1.1" in text
    assert (
        f"- t{load} [worker] Load the data (done): its result #{loaded} [conclusion, accepted] The data loads; Changes: commit abc on branch t2."
        in text
    )
    assert f"Waiting for it: t{after} [worker] Write it up (ready)." in text
    assert f"Split off it: t{part} [worker] Plot the fit (ready)." in text
    assert f"It cites: #{loaded} (t{load} [worker] Load the data)." in text
    assert f"Cited by: #{citing} (t{after} [worker] Write it up)." in text
    assert f"Planned in t{plan} (lead, by no agent)." in text and "Its area's roll-up: t" in text
    assert admin.get("/api/graph/node", post=str(fitted))["text"] == text  # by its result
    planned = admin.get("/api/graph/node", task=str(plan))["text"]
    assert planned.startswith(f"Task t{plan} is a planning task (lead, open, by no agent): it made t{load}")
    for query, said in (
        ({"task": "t99"}, "There is no task t99."),
        ({"post": "99"}, "There is no post #99."),
        ({}, "Name a task"),
    ):
        with pytest.raises(HubError, match=re.escape(said)):
            admin.get("/api/graph/node", **query)
    frontier = admin.get("/api/graph/frontier", area="loss")["text"]
    assert frontier.startswith("## loss (lead planner-1, open):") and "## across areas" not in frontier
    assert "## across areas" in admin.get("/api/graph/frontier", area="across")["text"]
    with pytest.raises(HubError, match="There is no area nowhere"):
        admin.get("/api/graph/frontier", area="nowhere")


def test_planners_and_the_deputy_read_the_frontier_and_every_agent_reads_a_node():
    for kind in ("work", "review", "answer", "dispatch", "lead", "decide", "summary"):
        assert "graph_node" in board_tools(kind)
    assert {kind for kind in STAFF if "graph_frontier" in board_tools(kind)} == {"dispatch", "lead", "decide", "tend"}
    assert {"graph_node", "graph_frontier"} <= set(ADMIN_SPECS)


def test_the_admin_lists_each_tasks_role_area_and_inputs_and_its_briefing_has_the_work_by_area(running):
    hub, admin, _ = running
    first = hub.board.add_task("admin", "Load the data", role="worker", subforum="")
    hub.board.add_task("admin", "Fit the loss", role="fitter", after=[first])
    tools = AdminTools(admin)
    lines = tools.call("tasks", "{}").splitlines()
    assert lines[-1] == f"task t{first + 1} p2 work open - [fitter] after t{first}: Fit the loss"
    assert "# The work, by area: graph_frontier gives all of it, graph_node a piece" in briefing(hub.crew)
    assert "- across areas: 1 ready, 1 waiting." in briefing(hub.crew)
    node = tools.call("graph_node", json.dumps({"task": f"t{first}"}))
    assert node.startswith(f"Piece of work t{first} [worker] Load the data (work), across areas: ready.")
    assert tools.call("graph_node", "{}") == "Error: Name a task of the piece, as t12, or a post of it."


def test_a_task_reads_each_result_it_builds_on_whole_and_where_its_work_is():
    body = "First line.\n" + "x" * 2000 + "\nChanges: commit abc123 on branch t7, see them with `f9-ai diff 7`."
    found = result_text(body, 1500)
    assert len(found) <= 1500 and found.startswith("First line.") and found.endswith("`f9-ai diff 7`.")
    assert result_text("Short.\nChanges: commit a on branch t1.", 1500) == "Short.\nChanges: commit a on branch t1."
    assert result_text("y" * 2000, 1500).endswith("\n...") and changes_of("no branch") is None
