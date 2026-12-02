"""What the Admin and the agents read of the work graph: the frontier of the work, area by area, and a piece of work
with everything it connects to. Compact lines with the numbers of tasks and posts, which the other tools take.
"""

import json
import re
import time
from typing import Any

from f9_ai.board_graph.graph import PLANNING_KINDS, Piece, WorkGraph, edge_state
from f9_ai.swarm.board import Board, BoardError, counted, task_ref
from f9_ai.swarm.jobs import state_line, state_text

SHOWN = 12  # pieces of each kind an area's frontier names, besides how many there are
LATEST = 5  # finished pieces it names: the latest
RESULT_CHARS = 600  # of a piece's result, in its node
STAGE_NAMES = {
    "review": "review",
    "opinion": "second opinion",
    "decide": "decision",
    "revise": "fix",
    "answer": "answer",
}
CHANGES = re.compile(r"^Changes: commit .*$", re.MULTILINE)  # where the work of a result is, which the hub adds


def result_text(body: str, chars: int) -> str:
    """Return result `body` as the tasks that build on it read it: whole up to `chars` characters, else its start and
    the line that says where its work is.
    """
    said = body.strip()
    if len(said) <= chars:
        return said
    changes = changes_of(said)
    tail = f"\n...\n{changes}" if changes else "\n..."
    return said[: chars - len(tail)] + tail


def changes_of(body: str) -> str | None:
    """Return the line of result `body` that says on which branch its work is, or None for a result without one."""
    found = CHANGES.search(body)
    return found.group(0) if found is not None else None


def area_name(name: str) -> str:
    """Return how the texts name area `name`: across areas for the work of none."""
    return name or "across areas"


COUNTED = {"starting": "working", "working": "working", "in review": "in review"}  # the states of work under way


def counts_text(pieces: list[Piece]) -> str:
    """Return how many of `pieces` are in each state: working, in review, ready, waiting, blocked and finished."""
    counts: dict[str, int] = {}
    for piece in pieces:
        state = COUNTED.get(piece.state, piece.phase)
        counts[state] = counts.get(state, 0) + 1
    order = ("working", "in review", "ready", "waiting", "blocked", "proposed", "finished")
    return ", ".join(f"{counts[state]} {state}" for state in order if counts.get(state)) or "no work yet"


def capped(lines: list[str], shown: int) -> list[str]:
    """Return the first `shown` of `lines`, and how many more there are."""
    return lines[:shown] + ([f"- and {len(lines) - shown} more"] if len(lines) > shown else [])


def numbers_text(numbers: list[int]) -> str:
    """Return tasks by number as the texts name them, a run of consecutive numbers by its ends: t8-t14, t20."""
    runs: list[list[int]] = []
    for number in sorted(set(numbers)):
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return ", ".join(f"t{first}" if first == last else f"t{first}-t{last}" for first, last in runs)


def held_lines(graph: WorkGraph, held: dict[int, dict[str, Any]], now: float) -> list[str]:
    """Return a line for each group of tasks that hold the same open work up while the same agents that could take
    that work have nothing to do, those that hold the most agents first: the tasks behind them, the agents, since
    when, and the agent-minutes they cost so far. `held` is by task, as `Crew.held` keeps it.
    """
    groups: dict[tuple[tuple[int, ...], tuple[str, ...]], list[int]] = {}
    for gate, entry in held.items():
        if gate in graph.tasks:
            groups.setdefault((tuple(entry["tasks"]), tuple(entry["agents"])), []).append(gate)
    lines = []
    for (tasks, agents), gates in sorted(groups.items(), key=lambda item: (-len(item[0][1]), min(item[1]))):
        since = min(float(held[gate]["since"]) for gate in gates)
        cost = max(float(held[gate]["minutes"]) for gate in gates)  # they hold the same agents up
        if len(gates) == 1:
            task = graph.tasks[gates[0]]
            if task["status"] == "open":
                state = "ready, with no agent yet"
            else:
                state = f"{task['status']}, {task['assignee'] or 'no agent'}"
            who = f"{task_line(task)} ({state}) holds up"
        else:
            who = f"{numbers_text(gates)} hold up"
        lines.append(
            f"- {who} {numbers_text(list(tasks))}, while {counted(len(agents), 'agent')} that could take them "
            f"{'has' if len(agents) == 1 else 'have'} nothing to do ({', '.join(agents)}), for "
            f"{round((now - since) / 60)} min: {cost:.0f} agent-minutes so far."
        )
    return lines


HELD_HEAD = (
    "Held up: open work waits for these tasks while agents that could take it have nothing to do. Split what is left "
    "of such a task into tasks for them, or rewire the waits that keep only an order and use nothing of its result:"
)


def inputs_state(graph: WorkGraph, number: int, waiter: int) -> str:
    """Return how task `number` of `graph` stands for task `waiter`, which waits for it, see `edge_state`; "met" for a
    task the graph does not have.
    """
    if number not in graph.tasks:
        return "met"
    return edge_state(graph.tasks[number], waiter, graph.released)


def task_line(task: dict[str, Any]) -> str:
    """Return a task as the frontier names it: its number, role and title."""
    role = f" [{task['role']}]" if task["role"] else ""
    return f"t{task['id']}{role} {task['title']}"


def area_frontier(graph: WorkGraph, name: str, loose: list[str], now: float, shown: int) -> list[str]:
    """Return the frontier of area `name` as lines: how much work is in each state; the work ready to start, blocked,
    waiting, under way and in review; the latest finished; and the loose ends, `loose` findings among them.
    """
    pieces = graph.of_area(name)
    area = graph.areas.get(name) or {}
    about = f" (lead {area['lead']}, {area['state']})" if area.get("lead") else ""
    lines = [f"## {area_name(name)}{about}: {counts_text(pieces)}."]
    waited: set[int] = set()  # the pieces that work waits for
    for other in graph.pieces.values():
        waited.update(other.waits)
    ready, blocked, waiting, going, review, finished, failed, proposed = [], [], [], [], [], [], [], []
    for piece in pieces:
        task = piece.task
        if piece.phase == "proposed":
            proposed.append(f"- {task_line(task)}: by {task['created_by']}, from t{task['parent']}")
        elif piece.phase == "ready":
            ready.append(piece)
        elif piece.phase == "blocked":
            lost = [f"t{number} {graph.tasks[number]['status']}" for number in task["after"]
                    if inputs_state(graph, number, task["id"]) == "blocked"]  # fmt: skip
            blocked.append(f"- {task_line(task)}: after {', '.join(lost)}")
        elif piece.phase == "waiting":
            on = [f"t{number} {graph.tasks[number]['status']}" for number in task["after"]
                  if inputs_state(graph, number, task["id"]) == "waiting"]  # fmt: skip
            waiting.append(f"- {task_line(task)}: waits for {', '.join(on)}")
        elif task["kind"] == "job" and task["status"] == "working":
            going.append(f"- {task_line(task)}: a job the hub watches, {state_line(task.get('job') or {}, now)}")
        elif piece.state in ("starting", "working"):
            since = f", for {round((now - task['started']) / 60)} min" if task.get("started") else ""
            going.append(f"- {task_line(task)}: {piece.state}, {task['assignee'] or 'no agent'}{since}")
        elif piece.phase == "under way":
            pending = [f"its {STAGE_NAMES.get(stage['kind'], stage['kind'])} t{stage['id']} {stage['status']}"
                       + (f" ({stage['assignee']})" if stage["assignee"] else "")
                       for stage in piece.stages if stage["status"] not in ("done", "failed", "cancelled")]  # fmt: skip
            result = f"#{task['result']}" if task["result"] else "its result"
            review.append(f"- {task_line(task)}: {result} waits for {', '.join(pending) or 'a decision'}")
        else:
            finished.append(piece)
            if piece.state == "failed" and task["id"] not in waited:
                failed.append(f"- {task_line(task)} failed, and nothing builds on it")
    if ready:
        first = sorted(ready, key=lambda piece: piece.task["priority"])  # by priority, then by number
        lines += [
            "Ready to start, with no agent yet:",
            *capped([f"- {task_line(piece.task)}" for piece in first], shown),
        ]
    if proposed:
        lines += [
            "Proposed by the agents, not started: take each up with accept, or drop it:",
            *capped(proposed, shown),
        ]
    if blocked:
        lines += ["Blocked: a task it waits for failed or was cancelled:", *capped(blocked, shown)]
    if waiting:
        lines += ["Waiting for its inputs:", *capped(waiting, shown)]
    if going:
        lines += ["Under way:", *capped(going, shown)]
    if review:
        lines += ["In review:", *capped(review, shown)]
    if finished:
        latest = sorted(finished, key=lambda piece: -(piece.ended or 0))[:LATEST]
        named = [
            f"- {task_line(piece.task)}: {piece.state}" + (f", #{piece.task['result']}" if piece.task["result"] else "")
            for piece in latest
        ]
        lines += [f"Finished: {len(finished)}, the latest:", *named]
    ends = [*loose, *failed[:LATEST]]
    if ends:
        lines += [
            "Loose ends, findings no task took up and failed work: plan what they call for:",
            *capped(ends, shown),
        ]
    return lines


def frontier_text(
    graph: WorkGraph,
    names: list[str],
    loose: dict[str, list[str]],
    now: float,
    shown: int = SHOWN,
    held: dict[int, dict[str, Any]] | None = None,
) -> str:
    """Return the frontier of the work of areas `names`, at time `now`: first the tasks that hold work up while agents
    that could take it have nothing to do, `held` as `Crew.held` keeps them; then of each area, how much work is in
    each state, and the pieces ready to start, blocked, waiting, under way, in review, the latest finished, and the
    loose ends, with `loose` the findings no task took up, by area. At most `shown` pieces of each kind are named.
    """
    parts = []
    stuck = held_lines(graph, held or {}, now)
    if stuck:
        parts.append("\n".join([HELD_HEAD, *capped(stuck, shown)]))
    for name in names:
        parts.append("\n".join(area_frontier(graph, name, loose.get(name, []), now, shown)))
    return "\n\n".join(parts) or "No work yet."


def briefing_lines(graph: WorkGraph, held: dict[int, dict[str, Any]] | None = None, shown: int = 5) -> list[str]:
    """Return the short frontier of the Admin's briefing: the tasks that hold work up while agents that could take it
    have nothing to do, `held` as `Crew.held` keeps them; then for each area, how much work is in each state, the work
    ready with no agent yet and the work blocked, with what it waited for.
    """
    lines = []
    stuck = held_lines(graph, held or {}, time.time())
    if stuck:
        lines += [HELD_HEAD, *capped(stuck, shown)]
    for name in graph.area_names():
        pieces = graph.of_area(name)
        area = graph.areas.get(name) or {}
        lead = f" (lead {area['lead']})" if area.get("lead") else ""
        lines.append(f"- {area_name(name)}{lead}: {counts_text(pieces)}.")
        first = sorted([piece for piece in pieces if piece.phase == "ready"], key=lambda piece: piece.task["priority"])
        ready = [task_line(piece.task) for piece in first]
        if ready:
            more = f"; and {len(ready) - shown} more" if len(ready) > shown else ""
            lines.append(f"  Ready with no agent yet: {'; '.join(ready[:shown])}{more}.")
        for piece in pieces:
            if piece.phase == "blocked":
                lost = ", ".join(f"t{number} {graph.tasks[number]['status']}" for number in piece.task["after"]
                                 if inputs_state(graph, number, piece.task["id"]) == "blocked")  # fmt: skip
                lines.append(f"  Blocked: {task_line(piece.task)}, after {lost}.")
    return lines


def node_text(
    graph: WorkGraph,
    board: Board,
    task: int | None = None,
    post: int | None = None,
    held: dict[int, dict[str, Any]] | None = None,
) -> str:
    """Return the piece of work that task `task` or post `post` belongs to, with everything it connects to: its tasks
    in order, its result, what it waits for with their results, what waits for it, and of `held`, as `Crew.held`
    keeps it, what its tasks hold up while agents have nothing to do; what it was split off and split off it, the
    posts it cites and that cite it, the planning task that made it and its area's roll-up.
    """
    if post is not None:
        found = board.get_post(post)
        if found is None:
            raise BoardError(f"There is no post #{post}.")
        task = found["task"]
        for number, other in graph.tasks.items():  # the task whose result it is, such as a fix's conclusion
            if other["result"] == post:
                task = number
        if task is None:
            raise BoardError(f"Post #{post} was written in no task: it belongs to no piece of work.")
    if task is None:
        raise BoardError("Name a task, as t12, or a post, as 12.")
    if task not in graph.tasks:
        raise BoardError(f"There is no task {task_ref(task)}.")
    if task not in graph.piece_of:
        other = graph.tasks[task]
        if other["kind"] in PLANNING_KINDS:
            made = [task_line(piece.task) for piece in graph.pieces.values() if piece.task["parent"] == task]
            return (f"Task {task_ref(task)} is a planning task ({other['kind']}, {other['status']}, by "
                    f"{other['assignee'] or 'no agent'}): it made {'; '.join(made) or 'no piece of work'}.")  # fmt: skip
        return f"Task {task_ref(task)} is a {other['kind']} task, {other['status']}: it belongs to no piece of work."
    piece = graph.pieces[graph.piece_of[task]]
    root = piece.task
    area = graph.areas.get(root["subforum"]) or {}
    lead = f" (lead {area['lead']})" if area.get("lead") else ""
    where = f"in {root['subforum']}" if root["subforum"] else "across areas"
    lines = [f"Piece of work {task_line(root)} ({root['kind']}), {where}{lead}: {piece.phase}"
             + (f", {piece.state}" if piece.state != piece.phase else "") + "."]  # fmt: skip
    if root["kind"] == "job":
        record = json.loads(board.get(f"job:{root['id']}") or "{}")
        lines.append(f"The job, as the hub last saw it: {state_text(record, time.time())}")
    lines.append("Its tasks, in order:")
    for other in [root, *piece.stages]:
        said = f"#{other['result']}" if other["result"] else "no result"
        who = other["assignee"] or ("the hub watches it" if other["kind"] == "job" else "no agent")
        lines.append(f"- t{other['id']} {STAGE_NAMES.get(other['kind'], other['kind'])}, {other['status']}, "
                     f"{who}: {said}")  # fmt: skip
    if root["result"]:
        result = board.get_post(root["result"])
        if result is not None:
            verdict = f", {result['verdict']}" if result["verdict"] else ""
            body = " ".join(result["body"].split())
            short = body[:RESULT_CHARS] + ("..." if len(body) > RESULT_CHARS else "")
            changes = changes_of(result["body"])
            lines.append(f"Its result #{result['id']} [{result['type']}{verdict}] {result['title']}: {short}"
                         + (f"\n{changes}" if changes and changes not in short else ""))  # fmt: skip
    if root["after"]:
        lines.append("It waits for:")
        for number in root["after"]:
            before = graph.tasks.get(number)
            if before is None:
                lines.append(f"- t{number}, gone")
                continue
            said = f"{task_line(before)} ({before['status']})"
            if (number, root["id"]) in graph.released and before["status"] not in ("review", "done"):
                said += ", which handed it a part of its result"
            result = board.get_post(before["result"]) if before["result"] else None
            if result is not None:
                verdict = f", {result['verdict']}" if result["verdict"] else ""
                changes = changes_of(result["body"])
                said += f": its result #{result['id']} [{result['type']}{verdict}] {result['title']}"
                said += f"; {changes}" if changes else ""
            lines.append(f"- {said}")
    after = [other for other in graph.pieces.values() if root["id"] in other.waits]
    if after:
        lines.append(
            "Waiting for it: " + "; ".join(f"{task_line(other.task)} ({other.phase})" for other in after) + "."
        )
    holding = {gate: entry for gate, entry in (held or {}).items() if graph.piece_of.get(gate) == root["id"]}
    lines += held_lines(graph, holding, time.time())
    split = [other for other in graph.pieces.values() if other.split == root["id"]]
    if split:
        lines.append("Split off it: " + "; ".join(f"{task_line(other.task)} ({other.phase})" for other in split) + ".")
    if piece.split is not None:
        lines.append(f"Split off {task_line(graph.pieces[piece.split].task)}.")
    lines += citations(graph, board, piece)
    planner = graph.tasks.get(root["parent"]) if root["parent"] is not None else None
    if planner is not None and planner["kind"] in PLANNING_KINDS:
        lines.append(f"Planned in t{planner['id']} ({planner['kind']}, by {planner['assignee'] or 'no agent'}).")
    rollups = [other for other in graph.of_area(root["subforum"]) if other.task["kind"] == "rollup"]
    if root["subforum"] and root["kind"] != "rollup":
        latest = rollups[-1].task if rollups else None
        lines.append(f"Its area's roll-up: {f't{latest["id"]} ({latest["status"]})' if latest else 'not yet'}.")
    return "\n".join(lines)


def citations(graph: WorkGraph, board: Board, piece: Piece) -> list[str]:
    """Return the lines of the posts the posts of `piece` cite and of those that cite them, each with its piece."""
    mine = []
    for other in [piece.task, *piece.stages]:
        mine += board.posts_of_task(other["id"])
    ids = {post["id"] for post in mine}

    def named(post_id: int, task: int | None) -> str:
        owner = graph.piece_of.get(task) if task is not None else None
        return f"#{post_id} ({task_line(graph.pieces[owner].task)})" if owner is not None else f"#{post_id}"

    cites = []
    for post in mine:
        for ref in post["refs"]:
            if ref in ids:
                continue
            found = board.get_post(ref)
            cites.append(named(ref, found["task"] if found is not None else None))
        cites += list(post.get("elsewhere") or [])
    cited = []
    for post in board.citing(sorted(ids)):
        if post["forum"] != board.forum:
            cited.append(f"f/{post['forum']}/{post['id']}")
        elif post["id"] not in ids:
            cited.append(named(post["id"], post["task"]))
    lines = []
    if cites:
        lines.append("It cites: " + ", ".join(dict.fromkeys(cites)) + ".")
    if cited:
        lines.append("Cited by: " + ", ".join(dict.fromkeys(cited)) + ".")
    return lines
