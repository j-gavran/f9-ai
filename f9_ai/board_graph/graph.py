"""The work of a subforum as a graph: its pieces of work, what each waits for or was split off, and how far each is.

A piece of work is a task of work with the tasks that followed it: the reviews, second opinions and decision of its
result, its fixes, and the answers to the questions it asked. It waits for the tasks of its `after`: it is ready once
each of them reported, waiting while one still runs, and blocked when one failed or was cancelled, since its result
is not there to build on (a rejected result fails its task).
"""

import json
import time
from dataclasses import dataclass, field
from typing import Any

from f9_ai.swarm.board import Board
from f9_ai.swarm.jobs import state_line

HIDDEN_KINDS = ("discuss", "reply", "check", "brief", "summary")  # rounds, answers to messages, checks, the scribe's
PLANNING_KINDS = ("lead", "dispatch", "tend")  # a planner's and the gardener's tasks: they make pieces of work
FOLLOWING_KINDS = ("review", "opinion", "decide", "answer")  # follow the task that wrote the post they are about
CLOSED = ("done", "failed", "cancelled")
LIVE = ("assigned", "working")  # an agent works on it
INPUT_STATES = ("met", "waiting", "blocked")  # from best to worst
UNDER_WAY = {"assigned": "starting", "working": "working"}  # else in review: its result waits for a decision or a fix


def input_state(task: dict[str, Any] | None) -> str:
    """Return how input `task` stands for the tasks that wait for it: met once it reported, blocked when it failed or
    was cancelled, else waiting; met when it is gone, as nothing is left to wait for.
    """
    if task is None or task["status"] in ("review", "done"):
        return "met"
    return "blocked" if task["status"] in ("failed", "cancelled") else "waiting"


def edge_state(
    task: dict[str, Any] | None, waiter: int, released: set[tuple[int, int]] | frozenset[tuple[int, int]]
) -> str:
    """Return how input `task` stands for task `waiter`, which waits for it: met once it reported, or handed a part
    of its result to `waiter` with release, as `released` has it (each pair the task that handed it and the task it
    went to); else as `input_state` says.
    """
    if task is not None and (int(task["id"]), waiter) in released:
        return "met"
    return input_state(task)


@dataclass
class Piece:
    """A piece of work: its first task, the tasks that followed it in order, what it waits for and how far it is."""

    task: dict[str, Any]
    stages: list[dict[str, Any]] = field(default_factory=list)
    waits: dict[int, str] = field(default_factory=dict)  # the pieces its inputs belong to, each met, waiting or blocked
    split: int | None = None  # the piece it was split off
    phase: str = ""  # proposed, under way, ready, waiting, blocked or finished
    state: str = ""  # under way: starting, working or in review; finished: done, failed or cancelled; else its phase
    ended: float | None = None  # when it finished


class WorkGraph:
    """The pieces of work of a subforum, with their areas, inputs and phases, and its agents with what each does."""

    def __init__(
        self,
        tasks: list[dict[str, Any]],
        actors: list[dict[str, Any]],
        areas: dict[str, Any],
        written_in: dict[int, int | None],
        released: set[tuple[int, int]] | None = None,
    ) -> None:
        """Build the graph of `tasks`, `actors` and `areas`, the subforum's; `written_in` is the task each post that
        a task follows was written in, for the posts that are no task's result, such as questions; `released`, each
        task that handed a part of its result to a task that waits for it, with that task.
        """
        self.released = frozenset(released or set())
        self.tasks: dict[int, dict[str, Any]] = {}
        for task in sorted(tasks, key=lambda task: task["id"]):
            self.tasks[task["id"]] = task
        self.areas = areas
        self.actors = actors
        writers = dict(written_in)  # a post to the task that wrote it
        for number, task in self.tasks.items():
            if task["result"] is not None:
                writers[task["result"]] = number
        self.pieces: dict[int, Piece] = {}
        self.piece_of: dict[int, int] = {}  # a task to the id of its piece
        self.plans: dict[str, int] = {}  # how many planning tasks each area had
        for task in self.tasks.values():
            if task["kind"] in PLANNING_KINDS:
                self.plans[task["subforum"]] = self.plans.get(task["subforum"], 0) + 1
            if task["kind"] in HIDDEN_KINDS or task["kind"] in PLANNING_KINDS:
                continue
            root = self._root(task, writers)
            if root["id"] not in self.pieces:
                self.pieces[root["id"]] = Piece(root)
            if root["id"] != task["id"]:
                self.pieces[root["id"]].stages.append(task)
            self.piece_of[task["id"]] = root["id"]
        for number, piece in self.pieces.items():
            states = []
            for earlier in piece.task["after"]:
                state = edge_state(self.tasks.get(earlier), number, self.released)
                states.append(state)
                before = self.piece_of.get(earlier)
                if before is not None and before != number:
                    shown = piece.waits.get(before, "met")
                    piece.waits[before] = max(shown, state, key=INPUT_STATES.index)
            parent = self.piece_of.get(piece.task["parent"]) if piece.task["parent"] is not None else None
            if parent is not None and parent != number:
                piece.split = parent
            self._settle(piece, states)

    def _root(self, task: dict[str, Any], writers: dict[int, int | None]) -> dict[str, Any]:
        """Return the first task of the piece of work `task` belongs to: up the fixes to the work they fix, and from a
        review, opinion, decision or answer to the task that wrote the post it is about.
        """
        seen = set()
        while task["id"] not in seen:
            seen.add(task["id"])
            candidates = []
            if task["kind"] == "revise":
                candidates.append(task["parent"])
            if (task["kind"] == "revise" or task["kind"] in FOLLOWING_KINDS) and task["post"] is not None:
                candidates.append(writers.get(task["post"]))
            before = None
            for number in candidates:
                found = self.tasks.get(number) if number is not None else None
                if found is not None and found["kind"] not in HIDDEN_KINDS and found["kind"] not in PLANNING_KINDS:
                    before = found
                    break
            if before is None or before["id"] in seen:
                return task
            task = before
        return task

    def _settle(self, piece: Piece, states: list[str]) -> None:
        """Set the phase and state of `piece`, from its tasks and the states of its inputs, `states`."""
        task = piece.task
        if task["status"] == "proposed":
            piece.phase = piece.state = "proposed"  # an agent proposed it: it starts once taken up
        elif task["status"] in CLOSED and all(stage["status"] in CLOSED for stage in piece.stages):
            piece.phase, piece.state = "finished", task["status"]
            piece.ended = max(stage["updated"] for stage in [task, *piece.stages])
        elif task["status"] != "open":
            piece.phase, piece.state = "under way", UNDER_WAY.get(task["status"], "in review")
        elif "blocked" in states:
            piece.phase = piece.state = "blocked"
        elif "waiting" in states:
            piece.phase = piece.state = "waiting"
        else:
            piece.phase = piece.state = "ready"

    def gates(self) -> dict[int, list[int]]:
        """Return the tasks that hold open work up, by number, each with the open tasks behind it: a task under way,
        or open and ready with no agent yet, that an open task waits for, at once or through open tasks that wait in
        turn. Work that waits for a task that failed or was cancelled is blocked, which no gate holds.
        """
        held: dict[int, set[int]] = {}  # an input, and the gates at the root of its waits

        def roots(number: int) -> set[int]:
            if number in held:
                return held[number]
            held[number] = set()  # no task waits in a circle; this ends one all the same
            task = self.tasks.get(number)
            if task is None or input_state(task) != "waiting":
                return held[number]
            found: set[int] = set()
            if task["status"] != "open":
                found.add(number)
            else:
                states = {
                    earlier: edge_state(self.tasks.get(earlier), number, self.released) for earlier in task["after"]
                }
                if "blocked" in states.values():
                    return held[number]  # blocked: so is all that waits for it
                for earlier, state in states.items():
                    if state == "waiting":
                        found |= roots(earlier)
                if not found:
                    found.add(number)  # ready: it waits for an agent
            held[number] = found
            return found

        behind: dict[int, list[int]] = {}
        for number, task in self.tasks.items():
            if task["status"] != "open" or task["kind"] in HIDDEN_KINDS or task["kind"] in PLANNING_KINDS:
                continue
            states = {earlier: edge_state(self.tasks.get(earlier), number, self.released) for earlier in task["after"]}
            if "waiting" not in states.values() or "blocked" in states.values():
                continue
            gates: set[int] = set()
            for earlier, state in states.items():
                if state == "waiting":
                    gates |= roots(earlier)
            for gate in sorted(gates):
                behind.setdefault(gate, []).append(number)
        return behind

    def doing(self) -> dict[str, dict[str, Any]]:
        """Return the task each agent works on now, by its name."""
        found = {}
        for task in self.tasks.values():
            if task["status"] in LIVE and task["assignee"]:
                found[str(task["assignee"])] = task
        return found

    def area_names(self) -> list[str]:
        """Return the areas that have work or are open, in order: across areas first, then those of the subforum, then
        any the work names that the subforum no longer has.
        """
        names = ["", *self.areas]
        for piece in self.pieces.values():
            if piece.task["subforum"] not in names:
                names.append(piece.task["subforum"])
        used = {piece.task["subforum"] for piece in self.pieces.values()}
        found = []
        for name in names:
            if name in used or (name and (self.areas.get(name) or {}).get("state") != "closed"):
                found.append(name)
        return found

    def of_area(self, name: str) -> list[Piece]:
        """Return the pieces of work of area `name`, by id."""
        return [self.pieces[number] for number in sorted(self.pieces) if self.pieces[number].task["subforum"] == name]

    def to_json(self, held: dict[int, dict[str, Any]] | None = None) -> dict[str, Any]:
        """Return the graph for the website: its areas in order, across areas first; its pieces of work by id, a job
        with how it stands as the hub last saw it, and how many agents with nothing to do the work that waits for it
        holds up, of `held` as `Crew.held` keeps it; and its agents, each with the piece it works on.
        """
        holding: dict[int, int] = {}  # by piece, the idle agents its tasks hold up
        for gate, entry in (held or {}).items():
            owner = self.piece_of.get(gate)
            if owner is not None:
                holding[owner] = max(holding.get(owner, 0), len(entry["agents"]))
        seen = time.time()  # for how long a job has run
        areas = []
        for name in self.area_names():
            area = self.areas.get(name) or {}
            areas.append({"name": name, "lead": area.get("lead"), "state": area.get("state"),
                          "plans": self.plans.get(name, 0)})  # fmt: skip
        pieces = []
        for number in sorted(self.pieces):
            piece = self.pieces[number]
            task = piece.task
            stages = []
            for stage in piece.stages:
                stages.append({"id": stage["id"], "kind": stage["kind"], "status": stage["status"],
                               "assignee": stage["assignee"]})  # fmt: skip
            pieces.append({
                "id": task["id"], "title": task["title"], "kind": task["kind"], "role": task["role"],
                "area": task["subforum"], "assignee": task["assignee"], "phase": piece.phase, "state": piece.state,
                "post": task["result"] or task["post"], "ended": piece.ended, "stages": stages,
                "waits": [{"on": number, "state": state} for number, state in sorted(piece.waits.items())],
                "split": piece.split, "job": state_line(task["job"], seen) if task["kind"] == "job" and task.get("job") else None,
                "held": holding.get(number, 0),
            })  # fmt: skip
        doing = self.doing()
        agents = []
        for actor in self.actors:
            if not actor["spec"] or actor["status"] == "retired":
                continue
            now = doing.get(actor["name"])
            agents.append({
                "name": actor["name"], "role": actor["role"], "status": actor["status"],
                "task": now["id"] if now is not None else None, "kind": now["kind"] if now is not None else None,
                "piece": self.piece_of.get(now["id"]) if now is not None else None,
            })  # fmt: skip
        return {"areas": areas, "pieces": pieces, "agents": agents}


def work_graph(board: Board, areas: dict[str, Any]) -> WorkGraph:
    """Return the work graph of the subforum of `board`, whose areas are `areas`; a job's task with what the hub keeps
    of it, as `job`.
    """
    tasks = [
        {**task, "job": json.loads(board.get(f"job:{task['id']}") or "{}")} if task["kind"] == "job" else task
        for task in board.tasks()
    ]
    written = set()
    for task in tasks:
        if task["result"] is not None:
            written.add(task["result"])
    written_in: dict[int, int | None] = {}
    for task in tasks:
        post = task["post"]
        if task["kind"] in FOLLOWING_KINDS and post is not None and post not in written and post not in written_in:
            found = board.get_post(post)
            written_in[post] = found["task"] if found is not None else None
    return WorkGraph(tasks, board.actors(), areas, written_in, set(board.releases()))
