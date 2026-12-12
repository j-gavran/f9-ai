"""The timeline of a freehand subforum, for its Timeline tab: its Admin's sessions, each agent's task from the start
the Admin gave it to its report, with its runs and posts, the posts that others built on, the messages between them,
and the dollars spent over time.
"""

import re
import time
from typing import Any

from f9_ai.agents.claude import ClaudeModel
from f9_ai.cern.gateway import CernModel
from f9_ai.compute.hosts import LocalModel
from f9_ai.config import Config
from f9_ai.swarm.board import Board
from f9_ai.swarm.crew import UNFINISHED

REF = re.compile(r"#(\d+)\b")  # a post that the text of a task names, as the Admin cites one
EVENTS = 5000  # the most events of sessions and runs read
POSTS = 5000  # the latest posts read
MESSAGES = 1000  # the latest messages read
MESSAGE_CHARS = 200  # of a message, as its tooltip shows it
SPEND_POINTS = 400  # the most points of the dollars spent over time
OVER = ("done", "failed", "cancelled")  # a task over: its lane ends with its report, else when it was stopped
REPORTED = ("done", "failed")  # a task over whose last report, its result, ends it


def timeline(board: Board, config: Config, awake: bool) -> dict[str, Any]:
    """Return the timeline of the freehand subforum of `board`, whose Admin's session runs now if `awake`: its start,
    end and caps; the sessions; a lane per agent's task, with its runs, its report and how it ended; the posts of the
    Admin and the agents; the links from a post to a post or task that cites it; the messages between them; and the
    dollars spent so far at each point in time.
    """
    now = time.time()
    start = float(board.get("started") or board.get("created") or now)
    closed = float(board.get("closed") or 0) or None
    sessions: list[dict[str, Any]] = []
    runs: dict[int, list[float]] = {}
    for event in sorted(board.events_of(("wake", "wake-end", "run"), EVENTS), key=lambda event: event["id"]):
        if event["kind"] == "wake":
            if sessions and sessions[-1]["end"] is None:
                sessions[-1]["end"] = event["created"]  # one that a restart of the daemon ended
            sessions.append({"start": event["created"], "end": None, "status": ""})
        elif event["kind"] == "wake-end" and sessions and sessions[-1]["end"] is None:
            sessions[-1]["end"] = event["created"]
            sessions[-1]["status"] = event["reason"].split(": ", 1)[-1].rstrip(".")
        elif event["kind"] == "run" and event["subject"][1:].isdigit():
            runs.setdefault(int(event["subject"][1:]), []).append(event["created"])
    if sessions and sessions[-1]["end"] is None and not awake:
        sessions[-1]["end"] = closed or now  # its end was not seen
    tasks = [task for task in sorted(board.tasks(), key=lambda task: task["id"]) if task["kind"] == "work"]
    lanes: list[dict[str, Any]] = []
    agents: dict[str, int] = {}
    for task in tasks:
        actor = board.actor(task["assignee"]) if task["assignee"] else None
        model = str(actor["model"]) if actor is not None else str(task["model"])
        started = runs.get(task["id"]) or ([task["started"]] if task["started"] else [])
        reported = task["status"] in REPORTED and task["result"]
        lanes.append({
            "task": task["id"], "title": task["title"], "agent": task["assignee"] or "", "model": model,
            "effort": (actor["effort"] if actor is not None else None) or "", "tier": tier(config, model),
            "created": task["created"], "runs": started, "end": task["updated"] if task["status"] in OVER else None,
            "status": task["status"], "report": int(task["result"]) if reported else None, "outcome": "",
        })  # fmt: skip
        if task["assignee"]:
            agents[str(task["assignee"])] = task["id"]
    posts: list[dict[str, Any]] = []
    for post in sorted(board.latest_posts(limit=POSTS), key=lambda post: post["id"]):
        if post["author"] != "admin" and post["author"] not in agents:
            continue
        refs = [ref for ref in post["refs"] or [] if isinstance(ref, int)]
        posts.append({
            "id": post["id"], "author": post["author"], "task": post["task"], "type": post["type"],
            "title": post["title"], "created": post["created"], "refs": refs, "verdict": post["verdict"],
        })  # fmt: skip
    by_id = {post["id"]: post for post in posts}
    own: dict[int, list[dict[str, Any]]] = {}  # of each task, the posts of its agent on it
    for post in posts:
        if post["task"] is not None and agents.get(post["author"]) == post["task"]:
            own.setdefault(post["task"], []).append(post)
    for lane in lanes:
        report = by_id.get(lane["report"]) if lane["report"] is not None else None
        if report is not None:  # it ends the lane
            lane["end"] = report["created"]
        lane["runs"] = runs_of(lane["runs"], lane["end"], own.get(lane["task"], []))
        lane["outcome"] = outcome(lane["status"], report["type"] if report is not None else "")
    links: list[dict[str, Any]] = []
    for post in posts:
        for ref in post["refs"]:
            if ref in by_id and ref != post["id"]:
                links.append({"from": ref, "post": post["id"]})
    for task in tasks:
        for ref in sorted({int(found) for found in REF.findall(task["detail"] or "")}):
            if ref in by_id:
                links.append({"from": ref, "task": task["id"]})
    names = {*agents, "admin"}
    messages: list[dict[str, Any]] = []
    for message in sorted(board.messages(None, MESSAGES), key=lambda message: message["id"]):
        if message["sender"] in names and (message["recipient"] in names or message["recipient"] == "all"):
            messages.append({
                "from": message["sender"], "to": message["recipient"], "created": message["created"],
                "text": message["body"][:MESSAGE_CHARS],
            })  # fmt: skip
    return {
        "start": start, "now": now, "closed": closed, "limit": float(board.get("time_limit_minutes") or 0),
        "usd_cap": float(board.get("budget_usd") or 0), "sessions": sessions, "lanes": lanes, "posts": posts,
        "links": links, "messages": messages, "spend": spend(board, start, closed or now),
    }  # fmt: skip


def runs_of(starts: list[float], end: float | None, posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the runs of a task that started at `starts`, each with its start and end: the report of a run that
    stopped unfinished, among `posts`, its agent's on it; else the next run's start; else `end`, None while it runs.
    """
    runs = []
    for index, start in enumerate(starts):
        until = starts[index + 1] if index + 1 < len(starts) else end
        for post in posts:
            stopped = post["title"].startswith(UNFINISHED) and post["created"] >= start
            if stopped and (until is None or post["created"] <= until):
                until = post["created"]
                break
        runs.append({"start": start, "end": until})
    return runs


def outcome(status: str, report: str) -> str:
    """Return how a task of status `status` ended, by the type of its report `report`: done, blocked, failed, or
    stopped by the Admin; "" while it goes on.
    """
    if status == "done":
        return "done"
    if status == "cancelled":
        return "stopped"
    if status == "failed":
        return "blocked" if report == "blocker" else "failed"
    return ""


def tier(config: Config, model: str) -> str:
    """Return where `model` runs, by the config: on Claude, the CERN AI Gateway or the GPU pcs; else "other"."""
    found = config.models.get(model)
    if isinstance(found, ClaudeModel):
        return "claude"
    if isinstance(found, CernModel):
        return "cern"
    if isinstance(found, LocalModel):
        return "local"
    return "other"  # a model no longer in the config


def spend(board: Board, start: float, end: float) -> list[list[float]]:
    """Return the dollars spent by the end of each of at most SPEND_POINTS steps between `start` and `end` in which
    the meters recorded some, as [time, dollars] in time order, from [start, 0].
    """
    step = max((end - start) / SPEND_POINTS, 1.0)
    points: list[list[float]] = [[start, 0.0]]
    last = -1
    total = 0.0
    for row in board.spend_points():
        total += float(row["usd"])
        bucket = int((float(row["time"]) - start) // step)
        point = [float(row["time"]), round(total, 4)]
        if bucket == last:
            points[-1] = point
        else:
            points.append(point)
            last = bucket
    return points
