import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from xml.etree import ElementTree

import httpx
import pytest
from test_crew import FakeProcess, end_processes, finish
from test_daemon import repository, runner, swarm  # noqa: F401  the fixtures
from test_site import SITE
from test_teamwork import Direct

from f9_ai.cern.gateway import CernModel
from f9_ai.compute import hosts
from f9_ai.compute.hosts import HostState
from f9_ai.config import load_config
from f9_ai.swarm import executor as executor_module
from f9_ai.swarm import freehand as freehand_module
from f9_ai.swarm import lifecycle, member
from f9_ai.swarm.admin import WAKE, order_file, result_file, write_private
from f9_ai.swarm.board import Board, BoardError
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.crew import FAILING_SECONDS, SKILL_TOOLS
from f9_ai.swarm.freehand import PROMPT, TOOLS, FreehandDesk, FreehandTools, meter_text
from f9_ai.swarm.hub import Forbidden, Hub, route
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.roles import spec_of
from f9_ai.swarm.timeline import tier, timeline
from f9_ai.swarm.tools import FREEHAND_NONE, board_tools
from f9_ai.web import page as web_page

ADMIN = Actor("admin", "admin")
FAKE_CLAUDE = Path(__file__).with_name("fake_claude.py")
CREW = {"admin": {"models": ["claude"]}, "models": ["all"]}  # as the website gives a freehand subforum
SKILLS = {  # one of the Admin's, one of a role's, and one of nobody's
    "swarm-architect": {
        "description": "Design the crew.",
        "instructions": "Roles by kind of work.",
        "agents": ["admin"],
    },
    "curate-knowledge": {
        "description": "Keep the base tidy.",
        "instructions": "Summaries in the template.",
        "agents": ["librarian"],
        "tools": ["knowledge_summarize"],
    },
    "latex": {"description": "Write LaTeX.", "instructions": "Build it with latexmk."},
}


def make_freehand(config_file, tmp_path, command, changes=None, **swarm_settings):
    """Return the hub of a freehand subforum, not serving, running with its goal: its Admin on Claude, which runs as
    `command`, and a quota of every model; with the keys of the config that `changes` gives.
    """
    path = config_file(
        **{
            "roles": {"worker": {"mode": "read"}},
            "crew": CREW,
            "claude": {"command": str(command), "run_usd": 0.5},
            "swarm": {"dir": str(tmp_path / "swarms"), **swarm_settings},
            **(changes or {}),
        }
    )
    config = load_config(path)
    directory = lifecycle.create(config.swarm, "Find the NaN", tmp_path, 5.0, 10.0)
    board = Board(directory / "swarm.db")
    board.set("freehand", "1")  # as the daemon opens it, before its hub starts
    board.close()
    hub = Hub(config, directory, path)
    hub.board.set("status", "running")
    hub.set_goal(ADMIN, "Find the NaN")
    return hub


@pytest.fixture
def free(config_file, tmp_path, monkeypatch, fake_claude):
    """Return the hub of a freehand subforum whose processes, the Admin's session too, are fakes."""
    FakeProcess.started = []
    monkeypatch.setattr(executor_module, "popen", FakeProcess)
    hub = make_freehand(config_file, tmp_path, fake_claude[0])
    yield hub
    hub.board.close()


def start(hub, title="Find where the loss turns NaN", model="claude", **fields):
    """Start an agent on a task as the Admin, named after the task's title unless `fields` name it, and return the
    task.
    """
    task = "Run batch 3 and report the first step whose loss is NaN."
    data = {"name": "-".join(title.lower().split())[:32], "title": title, "task": task, "model": model, **fields}
    return Direct(hub, ADMIN).post("/api/start", data)["task"]


def report(hub, task_id, outcome, **fields):
    """Report task `task_id` as its agent, and end its process; return the post of the report."""
    task = hub.board.get_task(task_id)
    data = {"task": task_id, "outcome": outcome, "title": "Clamp p", "body": "Checked.", **fields}
    answer = hub.crew.report(Actor(task["assignee"], "member"), data, hub.post)
    end_processes()
    return answer["post"]


def items(hub):
    """Return the Admin's open items: their kind and post."""
    return [(item["kind"], item["post"]) for item in hub.board.inbox("admin")]


def test_the_admin_starts_an_agent_for_each_task_which_reports_to_it_and_retires(free):
    task_id = start(free)
    task = free.board.get_task(task_id)
    agent = task["assignee"]
    assert (agent, task["status"], task["kind"], task["role"]) == (
        "find-where-the-loss-turns-nan",
        "assigned",
        "work",
        "",
    )
    assert task["detail"] == "Run batch 3 and report the first step whose loss is NaN."
    assert free.board.inbox("admin") == []  # nor did the goal ask it to hire a crew
    free.crew.schedule()
    assert free.board.get_task(task_id)["status"] == "working"
    free.retire_done()
    assert free.board.actor(agent)["status"] != "retired"  # at work
    post = finish(free, task_id, title="log(0) in the focal loss")["post"]
    assert (free.board.get_post(post)["type"], free.board.get_task(task_id)["status"]) == ("conclusion", "done")
    assert items(free) == [("conclusion", post)]  # no review first: the Admin reads it
    assert (
        "find-where-the-loss-turns-nan, task t1, done: log(0) in the focal loss"
        in free.board.inbox("admin")[0]["subject"]
    )
    free.tick()  # and the Admin's session starts, for what came in
    assert free.board.actor(agent)["status"] == "retired"
    with pytest.raises(BoardError, match="needs a new name"):
        start(free, title="Clamp p", name=agent)  # a retired agent's name stays its own
    assert start(free, title="Clamp p") == 2 and free.board.get_task(2)["assignee"] == "clamp-p"  # a new agent


def test_only_the_admin_of_a_freehand_subforum_starts_agents_on_a_model_of_its_pool(free, tmp_path):
    with pytest.raises(Forbidden, match="Only the Admin starts agents"):
        route(free, Actor("viewer", "viewer"), "POST", "/api/start", {}, {"title": "x", "task": "y", "model": "m"})
    for wrong, why in (
        ({"title": ""}, "Give the task a title"), ({"task": " "}, "Give the task a title"),
        ({"title": "x" * (free.settings.title_chars + 1)}, "characters, the limit is"),
        ({"model": "gpt"}, "There is no model gpt"), ({"model": "m", "effort": "max"}, "does not suit m"),
        ({"name": " "}, "Name the agent"), ({"name": "clamp p"}, "needs a new name"),
        ({"name": "admin"}, "needs a new name"), ({"name": "c" * 33}, "needs a new name of up to 32"),
    ):  # fmt: skip
        with pytest.raises(BoardError, match=why):
            Direct(free, ADMIN).post(
                "/api/start", {"name": "clamper", "title": "Clamp p", "task": "Clamp it.", "model": "claude", **wrong}
            )
    assert free.board.tasks() == [] and free.crew.agents() == []  # a refused start hires no one
    other = Hub(free.config, lifecycle.create(free.config.swarm, "Other", tmp_path, 1.0, 1.0), free.config_file)
    with pytest.raises(BoardError, match="Only the Admin of a freehand subforum starts agents"):
        route(other, ADMIN, "POST", "/api/start", {}, {"title": "x", "task": "y", "model": "claude"})
    other.board.close()


def test_an_unfinished_run_goes_on_and_a_blocked_or_failed_task_tells_the_admin(free):
    first = start(free)
    free.crew.schedule()
    agent = free.board.get_task(first)["assignee"]
    unfinished = report(free, first, "blocked", title="Half the batches read", stopped=True)
    assert free.board.get_post(unfinished)["title"] == "Unfinished, its next run goes on: Half the batches read"
    assert (free.board.get_task(first)["status"], free.board.get_task(first)["assignee"]) == ("assigned", agent)
    assert items(free) == []  # it goes on by itself
    free.crew.schedule()
    assert (free.board.get_task(first)["status"], free.board.get_task(first)["attempts"]) == ("working", 2)
    blocker = report(free, first, "blocked", title="No access to the data")
    assert (free.board.get_post(blocker)["type"], free.board.get_task(first)["status"]) == ("blocker", "failed")
    assert items(free) == [("blocker", blocker)]
    second = start(free, title="Read the data")
    free.crew.schedule()
    free.settings.max_runs = 1
    gave_up = report(free, second, "blocked", title="Out of turns", stopped=True)
    assert free.board.get_post(gave_up)["title"] == f"Could not finish task t{second} in 1 runs: Out of turns"
    assert free.board.get_task(second)["status"] == "failed" and ("failed", gave_up) in items(free)


def test_the_admin_hears_once_an_hour_of_a_model_of_the_gateway_whose_server_keeps_failing_runs(free):
    tasks = [start(free, title=f"Read batch {number}") for number in range(1, 5)]
    free.crew.schedule()
    report(free, tasks[0], "blocked", title="Out of turns", stopped=True)  # a stop of its own: not the model's
    failing = {"stopped": True, "failing": "glm"}  # as a member says, whose model failed every attempt
    report(free, tasks[1], "blocked", title="Stopped: The CERN AI Gateway answers, but its model glm failed", **failing)
    assert items(free) == []  # once may be a moment's trouble, and its agent goes on in its next run
    report(free, tasks[2], "blocked", title="Stopped: The CERN AI Gateway answers, but its model glm failed", **failing)
    told = [(item["kind"], item["subject"]) for item in free.board.inbox("admin")]
    assert told == [
        (
            "crew",
            "glm keeps failing: 2 runs stopped in the last hour as CERN's server of the model failed their requests, "
            f"the latest of task t{tasks[2]}. Their agents go on with it in their next runs.",
        )
    ]
    assert free.board.get_task(tasks[2])["status"] == "assigned"  # it goes on all the same
    report(free, tasks[3], "blocked", title="Stopped: The CERN AI Gateway answers, but its model glm failed", **failing)
    assert len(free.board.inbox("admin")) == 1  # once an hour
    free.crew._failing_told["glm"] -= FAILING_SECONDS  # an hour on
    free.crew.schedule()
    report(free, tasks[1], "blocked", title="Stopped: The CERN AI Gateway answers, but its model glm failed", **failing)
    subjects = [item["subject"] for item in free.board.inbox("admin")]
    assert len(subjects) == 2 and subjects[1].startswith("glm keeps failing: 4 runs stopped in the last hour")


def test_a_task_its_runner_does_not_take_or_whose_process_dies_stays_with_its_own_agent(free, monkeypatch):
    task_id = start(free)
    agent = free.board.get_task(task_id)["assignee"]

    def refused(*args, **kwargs):
        raise RuntimeError("No runner takes it now.")

    taking = free.crew.executor.start
    monkeypatch.setattr(free.crew.executor, "start", refused)
    free.crew.schedule()
    assert (free.board.get_task(task_id)["status"], free.board.get_task(task_id)["assignee"]) == ("assigned", agent)
    monkeypatch.setattr(free.crew.executor, "start", taking)
    free.crew.schedule()
    FakeProcess.started[-1].code = 1  # it dies without a report
    free.crew.check()
    assert (free.board.get_task(task_id)["status"], free.board.get_task(task_id)["assignee"]) == ("assigned", agent)
    assert any("runs again" in event["reason"] for event in free.board.events(limit=20))
    free.retire_done()
    assert free.board.actor(agent)["status"] != "retired"  # its task is not over


def test_the_admin_waits_for_what_comes_in_reads_a_message_whole_and_wait_and_agents_end_with_the_meter(
    free, monkeypatch
):
    monkeypatch.setattr(freehand_module, "WAIT_POLL", 0.05)
    monkeypatch.setattr(freehand_module, "GATHER", 0.1)
    tools = FreehandTools(Direct(free, ADMIN))
    assert list(TOOLS) == [schema["function"]["name"] for schema in tools.schemas()]
    assert TOOLS["start"][2] == ["name", "title", "task", "model"]  # it names each agent it starts
    nothing = tools.call("wait", json.dumps({"seconds": 1}))
    assert nothing.startswith(
        "Nothing new, and no agent works.\n\n[meter] $0.00 of $5 (you $0.00) | 0.00 of 10 GPU-hours | 0"
    )
    assert nothing.endswith("0 agent(s) at work | free now: every model of the pool.")  # its own accounts: all
    found = {"name": "nan-hunter", "title": "Find the NaN", "task": "Find it.", "model": "claude"}
    assert "Name the agent: a word or two" in tools.call("start", json.dumps({**found, "name": ""}))
    started = tools.call("start", json.dumps(found))
    assert started == "Started nan-hunter on task t1: at most 40 turns, 300000 tokens and 30 minutes."  # no meter
    free.crew.schedule()
    assert tools.call("wait", json.dumps({"seconds": 0.2})).startswith("Nothing new in 0 s: 1 agent(s) work.")
    long = "The loss turns NaN at step 312, where p is 0 and log(p) is -inf. " * 8
    route(free, Actor("nan-hunter", "member"), "POST", "/api/messages", {}, {"to": "admin", "body": long})
    heard = tools.call("wait", json.dumps({"seconds": 600}))
    assert heard.startswith("[message] #1 from nan-hunter: The loss turns NaN")
    assert long.strip() in heard  # whole, not the item's excerpt
    assert "1 agent(s) at work (claude 1)" in heard
    assert free.board.inbox("admin") == [] and float(free.board.get("admin_handled")) > 0  # read: closed
    assert tools.call("wait", json.dumps({"seconds": 601})).startswith(
        "Error: Wait more than 0 and at most 600 seconds, not 601.\n\n[meter]"
    )
    agents = tools.call("agents", "{}")
    assert agents.startswith("task t1 p2 work working nan-hunter: Find the NaN") and "\n\n[meter] $0.00 of $5" in agents
    assert tools.call("stop_agent", json.dumps({"task": "t1", "reason": "Not needed"})) == "Cancelled task t1."
    assert tools.call("fly", "{}") == "Error: there is no tool fly."
    with pytest.raises(Forbidden, match="Only the Admin of a freehand subforum"):
        route(free, Actor("nan-hunter", "member"), "GET", "/api/meter", {}, {})


def test_the_timeline_has_each_agents_runs_and_end_the_links_the_messages_and_the_spend(free):
    first = start(free, title="Find the NaN")
    free.crew.schedule()  # its first run
    agent = free.board.get_task(first)["assignee"]
    finding = free.post(Actor(agent, "member"), {"type": "finding", "title": "Batch 3 is NaN", "task": first})
    unfinished = report(free, first, "blocked", title="Half the batches read", stopped=True)
    free.crew.schedule()  # its second
    done = report(free, first, "done", title="log(0) in the focal loss", refs=[finding])
    second = start(free, title="Clamp p", task=f"Clamp p where #{finding} found log(0).")
    free.crew.schedule()
    other = free.board.get_task(second)["assignee"]
    route(free, Actor(other, "member"), "POST", "/api/messages", {}, {"to": "admin", "body": "Clamping at 1e-7."})
    free.crew.cancel(second, "admin", "Not needed")
    third = start(free, title="Read the data")
    free.crew.schedule()
    blocker = report(free, third, "blocked", title="No access to the data")
    free.board.record_usage("admin", "claude", "claude", usd=1.5)
    free.board.record_usage(agent, "claude", "claude", usd=0.25)
    found = timeline(free.board, free.config, False)
    lanes = {lane["task"]: lane for lane in found["lanes"]}
    assert list(lanes) == [first, second, third]
    one = lanes[first]
    assert (one["agent"], one["tier"], one["outcome"], one["report"]) == (agent, "claude", "done", done)
    assert one["end"] == free.board.get_post(done)["created"]  # its report ends it, not a later change of the task
    assert [run["end"] for run in one["runs"]] == [free.board.get_post(unfinished)["created"], one["end"]]
    assert one["runs"][0]["start"] <= one["runs"][0]["end"] <= one["runs"][1]["start"]
    assert (lanes[second]["outcome"], lanes[second]["report"], len(lanes[second]["runs"])) == ("stopped", None, 1)
    assert (lanes[third]["outcome"], lanes[third]["report"]) == ("blocked", blocker)
    assert {"from": finding, "post": done} in found["links"] and {"from": finding, "task": second} in found["links"]
    said = [(message["from"], message["to"], message["text"]) for message in found["messages"]]
    assert said == [(other, "admin", "Clamping at 1e-7.")]
    assert found["spend"][0] == [found["start"], 0.0] and found["spend"][-1][1] == 1.75
    assert (found["sessions"], found["usd_cap"], found["closed"]) == ([], 5.0, None)
    served = route(free, Actor("viewer", "viewer"), "GET", "/api/timeline", {}, {})  # for any reader of its page
    assert served["lanes"] == found["lanes"] and served["links"] == found["links"]
    assert (tier(free.config, "m"), tier(free.config, "claude"), tier(free.config, "gone")) == (
        "local",
        "claude",
        "other",
    )


def test_wait_gathers_what_comes_in_for_a_minute_after_the_first_and_cuts_a_long_report_short(free, monkeypatch):
    clock = {"now": 0.0}
    later = [(3.0, "report"), (30.0, "message")]  # what comes in when, on the clock
    first, second = start(free, title="Read batch 1"), start(free, title="Read batch 2")
    free.crew.schedule()
    monkeypatch.setattr(free.board, "body_chars", 10000)  # as F9 AI's config has it
    body = "The loss turns NaN at step 312, where p is 0 and log(p) is -inf. " * 40  # 2640 characters
    sender = free.board.get_task(second)["assignee"]

    def sleep(seconds):
        clock["now"] += seconds
        while later and later[0][0] <= clock["now"]:
            what = later.pop(0)[1]
            if what == "report":
                report(free, first, "done", title="log(0) in the focal loss", body=body)
            else:
                route(free, Actor(sender, "member"), "POST", "/api/messages", {}, {"to": "admin", "body": "Halfway."})

    clocks = {"monotonic": lambda: clock["now"], "sleep": sleep, "time": time.time}  # the hub's side: the real one
    monkeypatch.setattr(freehand_module, "time", type("Time", (), {k: staticmethod(f) for k, f in clocks.items()}))
    tools = FreehandTools(Direct(free, ADMIN))
    heard = tools.call("wait", json.dumps({"seconds": 600}))
    assert clock["now"] == 65.0  # a minute after the report came in at the poll of 5 s, not 600
    lines = heard.split("\n")
    assert lines[0].startswith("[conclusion] read-batch-1, task t1, done: log(0) in the focal loss (#")
    assert body[:1400] in heard and body not in heard  # cut short
    post = int(lines[0].rsplit("(#", 1)[1].rstrip(")"))
    assert f" ... [cut: read_post {post} gives all of it]" in heard and len(heard) < 2200
    assert f"[message] #1 from {sender}: Halfway." in heard  # it came within the minute: the same answer
    assert free.board.inbox("admin") == []  # all it gave is read
    report(free, second, "done", title="Batch 2 is clean")  # the last agent at work ends
    again = tools.call("wait", json.dumps({"seconds": 600}))
    assert clock["now"] == 65.0 and again.startswith("[conclusion] read-batch-2, task t2, done: Batch 2 is clean")
    free.board.record_usage("admin", "claude", "claude", usd=0.75, role="admin")
    free.board.record_usage(sender, "claude", "claude", usd=0.5, role="")
    assert "[meter] $1.25 of $5 (you $0.75) |" in tools.call("agents", "{}")  # its own share of the dollars


def test_the_meter_says_what_is_spent_of_the_caps_and_what_is_free():
    found = {
        "usd": 1.234, "usd_cap": 5.0, "admin_usd": 1.004, "gpu_hours": 0.5, "gpu_cap": 0.0, "minutes": 42.4,
        "limit": 300.0, "status": "paused", "working": {"m": 2, "claude": 1}, "free": {"m": 0, "small": 1, "claude": 3},
    }  # fmt: skip
    assert meter_text(found) == (
        "[meter] $1.23 of $5 (you $1.00) | 0.50 GPU-hours | 42 of 300 minutes | 3 agent(s) at work (claude 1, m 2) | "
        "free now: claude 3, small 1. The swarm is paused at a cap."
    )
    found.update(status="running", working={}, free={"m": 0})
    assert meter_text(found).endswith("| 0 agent(s) at work | free now: none, a new agent waits for room.")


def test_its_owner_changes_its_models_on_the_crew_page_and_its_admin_hears_no_advice(free):
    owner = Actor(free.board.get("owner"), "user")
    state = route(free, owner, "GET", "/api/state", {}, {})
    assert state["freehand"] is True  # its page shows no areas, graph or scores
    settings = route(free, owner, "GET", "/api/crew/settings", {}, {})
    assert settings["freehand"] is True
    start(free)
    crew = {"mode": "quota", "admin": {"models": ["claude"]}, "agents": [], "models": ["local"]}
    route(free, owner, "POST", "/api/crew/settings", {}, crew)
    assert [offer.model for offer in free.crew.offers()] == ["m", "small"] and items(free) == []  # the meter shows it
    with pytest.raises(BoardError, match="a quota"):
        explicit = {**crew, "mode": "explicit", "agents": [{"role": "worker", "model": "m", "count": 1}]}
        route(free, owner, "POST", "/api/crew/settings", {}, explicit)
    with pytest.raises(BoardError, match="give it a Claude model, not m"):
        route(free, owner, "POST", "/api/crew/settings", {}, {**crew, "admin": {"models": ["m"]}})


def test_its_crew_holds_the_admin_to_its_models_so_many_at_once_at_their_efforts_as_its_briefing_and_meter_say(
    free, monkeypatch
):
    owner = Actor(free.board.get("owner"), "user")
    models = [{"model": "m", "agents": 1}, {"model": "claude", "agents": 2, "effort": "high"}]
    route(
        free,
        owner,
        "POST",
        "/api/crew/settings",
        {},
        {"mode": "quota", "admin": {"models": ["claude"]}, "agents": [], "models": models},
    )
    briefing = free.desk.order(free.config.models["claude"])["briefing"]
    pool = "- m, local, at most 1 at once\n- claude, Claude, at most 2 at once, effort high\nUse the whole pool"
    assert f"The models you may start agents on:\n{pool}" in briefing
    with pytest.raises(BoardError, match="The crew may not run on small, only on m, claude"):
        start(free, model="small")
    with pytest.raises(BoardError, match="Agents on claude work at high effort; name one, not low"):
        start(free, model="claude", effort="low")
    assert start(free, model="m") == 1
    with pytest.raises(BoardError, match=r"1 agent\(s\) on m, and has 1: start one once one of them is done, or stop"):
        start(free, title="Another", model="m")
    assert start(free, title="On Claude", model="claude") == 2 and free.board.actor("on-claude")["effort"] == "high"
    supply = {"m": {"free": 3}, "small": {"free": 4}, "claude": {"free": 5}}
    monkeypatch.setattr(free.crew.executor, "supply", lambda: supply)
    assert free.desk.meter()["free"] == {"m": 0, "claude": 1}  # what its crew takes more, of what is free


def test_its_briefing_lists_the_pool_local_then_cern_then_claude_an_order_of_preference_and_not_a_limit(free):
    free.config.models["glm"] = CernModel(name="glm", family="glm", id="glm-x", context=32768)
    owner = Actor(free.board.get("owner"), "user")
    models = [{"model": "claude", "agents": 2}, {"model": "glm", "agents": 3}, {"model": "m", "agents": 1}]
    settings = {"mode": "quota", "admin": {"models": ["claude"]}, "agents": [], "models": models}
    route(free, owner, "POST", "/api/crew/settings", {}, settings)  # Claude first, as its owner picked them
    briefing = free.desk.order(free.config.models["claude"])["briefing"]
    pool = briefing.split("# The pool\n")[1].split("\n\n# Caps")[0].splitlines()
    assert pool[1:4] == [
        "- m, local, at most 1 at once",
        "- glm, CERN, at most 3 at once",
        "- claude, Claude, at most 2 at once, efforts low, medium, high, xhigh, max",
    ]
    assert pool[4] == (
        "Use the whole pool, and keep each of its free agents at work. Start agents on the local models first, then "
        "on the CERN ones, then on Claude, so that most of the work goes in that order. This is an order of "
        "preference, not a limit: Claude agents take part too."
    )
    assert start(free, model="claude") == 1  # which it may start at any time


def test_the_admin_gives_an_agent_more_or_fewer_turns_tokens_and_minutes_than_the_crews(free):
    tools = FreehandTools(Direct(free, ADMIN))
    found = {"name": "long-reader", "title": "Read the repository", "task": "Read all of it.", "model": "claude"}
    started = tools.call("start", json.dumps({**found, "turns": 200, "tokens": 2000000, "minutes": 120}))
    assert started.startswith("Started long-reader on task t1: at most 200 turns, 2000000 tokens and 120 minutes.")
    me = route(free, Actor("long-reader", "member"), "GET", "/api/me", {}, {})
    spec = spec_of(free.config.roles, me)  # as its runner reads it
    assert (spec.max_turns, spec.task_tokens, spec.task_minutes) == (200, 2000000, 120.0)
    assert member.max_turns(free.board.get_task(1), spec) == 200
    assert free.crew.budget("long-reader") == {"tokens": 2000000, "minutes": 120.0}  # which the hub holds it to
    quick = tools.call("start", json.dumps({**found, "name": "quick-look", "title": "Look", "turns": 5}))
    assert quick.startswith("Started quick-look on task t2: at most 5 turns, 300000 tokens and 30 minutes.")
    assert free.crew.budget("quick-look") == {"tokens": 300000, "minutes": 30.0}  # the crew's, as it gave none
    assert "turns must be at least 1, got 0" in tools.call("start", json.dumps({**found, "name": "none", "turns": 0}))
    wrong = tools.call("start", json.dumps({**found, "name": "many", "tokens": "many"}))
    assert "tokens must be a number, got 'many'" in wrong
    assert free.board.actor("none") is None and free.board.actor("many") is None  # nobody started


def test_its_owner_has_its_waiting_admin_look_at_once_and_starts_a_session_when_none_runs(free, monkeypatch):
    owner, viewer = Actor("jang", "user"), Actor("viewer", "viewer")
    free.desk.tick()  # its session starts
    assert free.desk.awake and not free.desk.waits  # at work: its wait has not asked yet
    start(free)
    free.crew.schedule()  # an agent works: wait waits
    clock = {"now": 0.0}
    shown = []

    def sleep(seconds):
        clock["now"] += seconds
        if clock["now"] == 20.0:  # a while into its wait
            shown.append(route(free, viewer, "GET", "/api/admin", {}, {}))
            shown.append(route(free, owner, "POST", "/api/wake", {}, {}))

    clocks = {"monotonic": lambda: clock["now"], "sleep": sleep, "time": time.time}  # the hub's side: the real one
    monkeypatch.setattr(freehand_module, "time", type("Time", (), {k: staticmethod(f) for k, f in clocks.items()}))
    heard = FreehandTools(Direct(free, ADMIN)).call("wait", json.dumps({"seconds": 600}))
    assert clock["now"] == 20.0 and heard.startswith("[wake] jang asks you to look now.\n")  # at once: no gathering
    assert (shown[0]["awake"], shown[0]["waits"], shown[1]) == (True, True, {"asked": True})
    assert free.board.inbox("admin") == []  # read
    free.crew.executor._processes[WAKE].code = 0  # it ends without a result: its retry falls due in a minute
    free.desk.tick()
    assert not free.desk.awake and not free.desk.waits
    free.desk.tick()
    assert not free.desk.awake
    route(free, owner, "POST", "/api/wake", {}, {})
    free.desk.tick()
    assert free.desk.awake and free.board.inbox("admin") == []  # a session starts now, with no item for it


def test_its_inbox_page_shows_the_first_message_of_a_session_that_starts_now_and_marks_nothing_read(free):
    task = start(free)
    free.crew.schedule()
    agent = free.board.get_task(task)["assignee"]
    route(free, Actor(agent, "member"), "POST", "/api/messages", {}, {"to": "admin", "body": "Batch 3 is NaN."})
    shown = route(free, Actor("viewer", "viewer"), "GET", "/api/admin", {}, {})["briefing"]
    assert shown.startswith("# Goal\nFind the NaN\n\n# The pool\nThe models you may start agents on:\n")
    assert shown.endswith(f"# What came in for you\n[message] #1 from {agent}: Batch 3 is NaN.\nBatch 3 is NaN.")
    assert [item["kind"] for item in free.desk.news()["items"]] == ["message"]  # still for the session's wait


def test_a_new_session_starts_only_for_what_comes_in_after_one_that_ended_well_and_never_past_the_cap(free):
    desk = free.desk
    assert isinstance(desk, FreehandDesk) and desk.due([])  # the first, at once
    free.board.set("last_wake", json.dumps({"status": "done"}))
    assert not desk.due([])
    waiting = [{"id": 1}]
    assert desk.due(waiting)
    free.board.set("last_wake", json.dumps({"status": "error"}))
    free.board.set("wake_retry", str(time.time() + 60))
    assert not desk.due(waiting) and not desk.due([])
    free.board.set("wake_retry", "")
    assert desk.due([])  # one that failed starts again
    free.board.record_usage("admin", "claude", "admin", usd=5.0)
    assert not desk.due(waiting)  # at the cap of dollars


def test_the_first_session_reads_the_goal_the_pool_and_the_caps_and_one_that_starts_again_where_it_stands(free):
    order = free.desk.order(free.config.models["claude"])
    assert (order["model"], order["budget"], order["freehand"]) == ("claude", 5.0, True)  # what is left of its cap
    assert order["compact_tokens"] == 150000  # the config's, as the form gave none
    text = order["briefing"]
    pool = "- m, local\n- small, local\n- claude, Claude, efforts low, medium, high, xhigh, max\nUse the whole pool"
    assert text.startswith(f"# Goal\nFind the NaN\n\n# The pool\nThe models you may start agents on:\n{pool}")
    limits = "An agent takes at most 40 turns, 300000 tokens and 30 minutes for its task, unless you give it others"
    assert f"{limits} as you start it.\n\n# Caps\n" in text  # the crew's, which the Admin may change
    assert "# Caps\n[meter] $0.00 of $5 (you $0.00) | 0.00 of 10 GPU-hours |" in text
    assert "Where it stands" not in text
    for word in ("planner", "review", "role", "area", "crew", "hire"):
        assert word not in text.lower()  # nothing of how to organize the work
    free.board.set("compact_tokens", "250000")
    free.board.set("admin_notes", "Batch 3 first.")
    task = start(free)
    free.crew.schedule()
    post = finish(free, task, title="log(0) in the focal loss")["post"]
    free.board.log("wake", "hub", "swarm", "The Admin wakes on claude for 0 new item(s).")
    again = free.desk.order(free.config.models["claude"])
    assert again["compact_tokens"] == 250000
    stands = again["briefing"].split("# Where it stands\n")[1]
    assert stands.startswith("Your session starts again: the board kept what happened.\n\nYour notes:\nBatch 3 first.")
    assert f"#{post} log(0) in the focal loss (find-where-the-loss-turns-nan)" in stands
    came = f"# What came in for you\n[conclusion] find-where-the-loss-turns-nan, task t1, done: log(0) in the focal loss (#{post})\nChecked."
    assert again["briefing"].endswith(came)
    assert free.desk.news()["items"] == []  # in its briefing: wait gives what comes after
    free.desk.handled(time.time())  # it ended well
    assert items(free) == []


def test_an_agent_of_a_freehand_subforum_has_every_skills_tool_and_none_of_the_planning(free):
    task = start(free)
    agent = free.board.get_task(task)["assignee"]
    assert free.crew.skill_tools(agent) == list(SKILL_TOOLS)
    assert route(free, Actor(agent, "member"), "GET", f"/api/tasks/{task}", {}, {})["freehand"] is True
    every = board_tools("work")
    tools = board_tools("work", freehand=True)
    assert set(every) - set(tools) == {name for name in FREEHAND_NONE if name in every} and "report" in tools
    actor = free.board.actor(agent)
    text = member.preamble(actor, spec_of(free.config.roles, actor), [], "Digest", freehand=True)
    assert "report blocked, with what you need: the Admin reads it." in text
    assert "say so in your report: the Admin starts the agents for it." in text
    assert "split_task" not in text and "propose" not in text
    finding = free.post(
        Actor(agent, "member"), {"type": "finding", "title": "p hits 0", "body": "At step 312.", "task": task}
    )
    assert free.board.get_post(finding) is not None
    assert [found["kind"] for found in free.board.tasks()] == ["work"]  # no check: nothing waits for the finding


def test_the_admin_names_each_agent_which_has_no_role_and_every_skill_but_the_admins(
    config_file, tmp_path, monkeypatch, fake_claude
):
    FakeProcess.started = []
    monkeypatch.setattr(executor_module, "popen", FakeProcess)
    worker = {"mode": "read", "prompt": "You do the work: change code and run checks."}
    changes = {"roles": {"worker": worker, "librarian": {"mode": "read"}}, "skills": SKILLS}
    hub = make_freehand(config_file, tmp_path, fake_claude[0], changes=changes)
    try:
        task = start(hub, name="nan-hunter")
        actor = hub.board.actor("nan-hunter")
        assert (actor["role"], hub.board.get_task(task)["role"]) == ("", "")  # its task says what it does
        assert actor["skills"] == ["curate-knowledge", "latex"]
        assert hub.crew.skill_tools("nan-hunter") == list(SKILL_TOOLS)
        assert [event["reason"] for event in hub.board.events("nan-hunter") if event["kind"] == "hire"] == [
            "Started on claude."
        ]
        skills = [hub.config.skills[name] for name in actor["skills"]]
        text = member.preamble(actor, spec_of(hub.config.roles, actor), skills, "Digest", freehand=True)
        assert text.startswith("You are nan-hunter, an agent in a swarm:")
        assert "change code and run checks" not in text and "worker" not in text  # nothing of the role
        assert "Summaries in the template." in text and "Build it with latexmk." in text
        assert "Roles by kind of work." not in text
        classic = member.preamble(actor, spec_of(hub.config.roles, actor), skills, "Digest")
        assert "change code and run checks" in classic  # a role's agent of another subforum has its prompt
    finally:
        hub.board.close()


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_inbox_page_says_whether_a_freehand_admin_waits_or_works_and_what_a_new_session_reads(tmp_path):
    page = SITE.read_text()
    at = page.index("async function viewInbox() {")
    script = tmp_path / "inbox.js"
    script.write_text(
        "\n".join(
            [
                page[page.index("const esc = ") :].split("\n", 1)[0],
                page[at : page.index("\n}\n", at)] + "\n}",
                "const ago = () => 'now'; const linkify = esc; const markdown = esc; const kept = () => '';",
                "let state = {freehand: true}; let admin = null;",
                "const api = async (path) => path === '/api/inbox' ? [] : admin;",
                "const shown = async (found) => { admin = {last_wake: null, briefing: '# Goal', ...found}; "
                "return viewInbox(); };",
                "(async () => {",
                "  const waits = await shown({awake: true, waits: true});",
                "  const works = await shown({awake: true, waits: false});",
                "  const ended = await shown({awake: false, waits: false});",
                "  state = {freehand: false};",
                "  const classic = await shown({awake: true, waits: false});",
                "  process.stdout.write(JSON.stringify({waits, works, ended, classic}));",
                "})();",
            ]
        )
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    pages = json.loads(done.stdout)
    found = {name: html.split('<div class="meta">')[1].split("</div>")[0] for name, html in pages.items()}
    reads = {name: html.split('<summary class="meta">')[1].split("</summary>")[0] for name, html in pages.items()}
    assert reads == {
        "waits": "What a session that starts now reads first", "works": "What a session that starts now reads first",
        "ended": "What a session that starts now reads first", "classic": "What it reads when it wakes",
    }  # fmt: skip
    assert '<pre class="body mono"># Goal</pre>' in pages["waits"]  # as /api/admin gives it
    session = "One Claude session for the run, which the hub starts again when something new comes in after it ended"
    assert found["waits"] == f"{session}, <b>waiting</b> for what comes in. None of its sessions has ended yet."
    assert found["works"] == f"{session}, <b>awake now</b>. None of its sessions has ended yet."
    assert found["ended"] == f"{session}. None of its sessions has ended yet."
    assert (
        found["classic"]
        == "A Claude session the hub wakes when the inbox needs it, <b>awake now</b>. It has not woken yet."
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_agents_tab_of_a_freehand_subforum_shows_each_agent_with_its_model_and_task_and_no_rank_or_score(
    tmp_path,
):
    page = SITE.read_text()

    def cut(start, end):
        """Return the page's code from `start` to just before `end`."""
        at = page.index(start)
        return page[at : page.index(end, at)]

    agents = {
        "admin": {"name": "admin", "rank": "admin", "role": "", "model": None, "status": "active", "score": 0},
        "jang": {"name": "jang", "rank": "user", "role": "", "model": None, "status": "active", "score": 0},
        "nan-hunter": {
            "name": "nan-hunter", "rank": "member", "role": "", "model": "claude", "effort": "high",
            "status": "active", "score": 3, "task": 1,
        },
        "clamper": {
            "name": "clamper", "rank": "member", "role": "", "model": "m", "effort": None, "status": "retired",
            "score": 0, "task": None,
        },
    }  # fmt: skip
    tasks = [
        {"id": 1, "assignee": "nan-hunter", "status": "working", "title": "Find the **NaN**"},
        {"id": 2, "assignee": "clamper", "status": "done", "title": "Clamp p"},
    ]
    script = tmp_path / "agents.js"
    script.write_text(
        "\n".join(
            [
                cut("const plain = ", "\n"),
                cut("const esc = ", "\n"),
                cut("function who(name) {", "\n}\n") + "\n}",
                cut("async function viewAgents() {", "async function viewLeaders("),
                "const openAbout = new Set();",
                f"let state = {{freehand: true}};\nconst agents = {json.dumps(agents)};",
                f"const api = async (path) => {{ if (path !== '/api/tasks') throw new Error(path); "
                f"return {json.dumps(tasks)}; }};",
                "(async () => {",
                "  const free = await viewAgents();",
                "  state = {freehand: false};",
                "  process.stdout.write(JSON.stringify({free, classic: await viewAgents(), who: who('clamper')}));",
                "})();",
            ]
        )
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    found = json.loads(done.stdout)
    free = found["free"]
    assert "<th>Name</th><th>Model</th><th>Status</th><th>Task</th>" in free
    assert free.count("<tr><td>") == 2 and "#/u/admin" not in free and "#/u/jang" not in free  # its agents alone
    assert 'claude <span class="meta">high</span>' in free and "t1</a> Find the NaN" in free
    assert 's-working"></span>working' in free and 's-done"></span>done' in free and "t2</a> Clamp p" in free
    for word in ("Rank", "Role", "Score", "member", "pts"):
        assert word not in free
    assert "<th>Rank</th><th>Role</th>" in found["classic"]  # another subforum's tab, as it was
    assert found["who"] == '<a href="#/u/clamper">clamper</a> <span class="flair">m</span>'  # its model, no role


def test_the_hub_stops_a_session_which_ends_stopped(config_file, tmp_path):
    sleeper = tmp_path / "claude-sleeps"  # a session under way
    sleeper.write_text("#!/bin/sh\ncat > /dev/null\nsleep 60\n")
    sleeper.chmod(0o755)
    hub = make_freehand(config_file, tmp_path, sleeper)
    stamp = "1.000000"
    write_private(order_file(hub.directory, stamp), json.dumps(hub.desk.order(hub.config.models["claude"])))
    env = {**os.environ, "F9_AI_TOKEN": hub.board.token("admin"), "F9_AI_API": "http://127.0.0.1:9"}
    command = [sys.executable, "-m", "f9_ai.swarm.wake", str(hub.directory), stamp]
    process = subprocess.Popen(command, env=env, start_new_session=True)
    try:
        wait_for(lambda: (hub.directory / "logs" / "mcp-admin.json").exists(), 30)
        time.sleep(1)  # its session started
        process.send_signal(signal.SIGTERM)
        assert process.wait(30) == 0
    finally:
        process.kill()
        hub.board.close()
    result = json.loads(result_file(hub.directory, stamp).read_text())
    assert (result["status"], result["error"]) == ("stopped", "The hub stopped the session.")
    assert not (hub.directory / "logs" / "mcp-admin.json").exists()  # its token outlives no session


@pytest.fixture
def serving(config_file, tmp_path, monkeypatch, fake_claude):
    """Return a freehand subforum's hub that serves, whose Admin's session runs the fake `claude`, which writes where
    Claude Code compacts to compact.txt, and the file of its arguments.
    """
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: HostState(error="no ssh in tests"))
    command = tmp_path / "claude-env"
    command.write_text(
        f'#!/bin/sh\nprintf %s "$CLAUDE_CODE_AUTO_COMPACT_WINDOW" > {tmp_path / "compact.txt"}\n'
        f'exec {sys.executable} {FAKE_CLAUDE} "$@"\n'
    )
    command.chmod(0o755)
    hub = make_freehand(config_file, tmp_path, command, refresh=0.2)
    hub.board.set("compact_tokens", "300000")
    thread = threading.Thread(target=hub.run, daemon=True)
    thread.start()
    yield hub, fake_claude[1]
    hub.stop()
    thread.join(timeout=20)


def wait_for(found, seconds=60):
    """Wait until `found()` is true."""
    deadline = time.monotonic() + seconds
    while not found():
        if time.monotonic() > deadline:
            raise AssertionError("It did not happen in time.")
        time.sleep(0.1)


def test_a_freehand_admin_is_one_claude_session_with_a_shell_its_tools_and_its_compaction(serving, tmp_path):
    hub, arguments = serving
    wait_for(lambda: hub.board.get("last_wake"))
    last = json.loads(hub.board.get("last_wake"))
    assert (last["status"], last["model"]) == ("done", "claude"), last
    found = json.loads(arguments.read_text())
    assert found[found.index("--append-system-prompt") + 1] == PROMPT
    assert found[found.index("--max-budget-usd") + 1] == "5"  # what is left of its cap
    assert "Bash" in found[found.index("--tools") + 1].split(",")
    allowed = found[found.index("--allowedTools") + 1].split(",")
    assert [name for name in allowed if name.startswith("mcp__")] == [f"mcp__admin__{name}" for name in TOOLS]
    assert "--settings" not in found  # on its owner's runner, as its owner's agents: unconfined
    assert (tmp_path / "compact.txt").read_text() == "300000"
    assert (hub.directory / "admin").is_dir() and not (hub.directory / "logs" / "mcp-admin.json").exists()
    first = (tmp_path / "prompt.txt").read_text()
    assert first.startswith("# Goal\nFind the NaN\n") and "Where it stands" not in first
    time.sleep(1)
    assert json.loads(hub.board.get("last_wake"))["started"] == last["started"]  # nothing came in: no new one
    worker = HubClient(json.loads((hub.directory / "hub.json").read_text())["port"], hub.board.add_actor("w", "member"))
    worker.post("/api/messages", {"to": "admin", "body": "Batch 3 is NaN."})
    wait_for(lambda: json.loads(hub.board.get("last_wake"))["started"] != last["started"])
    again = (tmp_path / "prompt.txt").read_text()
    assert "# Where it stands\nYour session starts again" in again
    assert again.endswith("# What came in for you\n[message] #1 from w: Batch 3 is NaN.\nBatch 3 is NaN.")
    time.sleep(1.5)  # it ended well: what its briefing showed is read, and starts no more sessions
    assert [event["kind"] for event in hub.board.events("swarm")].count("wake") == 2
    assert hub.board.inbox("admin") == []
    wait_for(lambda: [event["kind"] for event in hub.board.events("swarm")].count("wake-end") == 2)
    sessions = timeline(hub.board, hub.config, hub.desk.awake)["sessions"]  # each with its end, for the timeline
    assert [session["status"] for session in sessions] == ["done", "done"]
    assert sessions[0]["start"] <= sessions[0]["end"] <= sessions[1]["start"] <= sessions[1]["end"]


def test_a_freehand_subforum_opens_from_the_website_with_its_compaction(swarm, runner, tmp_path):  # noqa: F811
    daemon, _, url = swarm
    options = httpx.get(f"{url}/api/new", params={"token": runner.token}).json()
    assert options["compact_tokens"] == 150000
    crew = {"mode": "quota", "admin": {"models": ["claude"]}, "agents": [], "models": ["all"]}
    data = {
        "title": "Find the NaN", "description": "Find why the loss is NaN.", "workdir": str(repository(tmp_path / "p")),
        "crew": crew, "name": "nan-free", "freehand": True, "compact_tokens": 300000,
    }  # fmt: skip
    for wrong, why in (
        ({"crew": {**crew, "mode": "explicit", "agents": [{"role": "worker", "model": "m", "count": 1}]}}, "a quota"),
        ({"crew": {**crew, "admin": {"models": ["m"]}}}, "give it a Claude model, not m"),
        ({"compact_tokens": 50000}, "100000 tokens of context or more, not 50000"),
        ({"compact_tokens": "lots"}, "a number of tokens, not 'lots'"),
    ):
        refused = httpx.post(f"{url}/api/forums", params={"token": runner.token}, json={**data, **wrong}, timeout=60)
        assert refused.status_code == 400 and why in refused.json()["error"], refused.text
    opened = httpx.post(f"{url}/api/forums", params={"token": runner.token}, json=data, timeout=60)
    assert opened.status_code == 200, opened.text
    board = daemon.board.scope("nan-free")
    assert (board.get("freehand"), board.get("compact_tokens")) == ("1", "300000")
    assert isinstance(daemon.hubs["nan-free"].desk, FreehandDesk)
    listed = httpx.get(f"{url}/api/forums", params={"token": runner.token}).json()
    assert [forum["freehand"] for forum in listed if forum["forum"] == "nan-free"] == [True]

    def awake():
        forums = httpx.get(f"{url}/api/activity", params={"token": runner.token}).json()["forums"]
        return [forum["admin_awake"] for forum in forums if forum["forum"] == "nan-free"] == [True]

    wait_for(awake)  # its session runs, at work
    daemon.hubs["nan-free"].desk.news()  # as its wait asks what came in
    assert not awake()  # it waits: the front page shows no Admin at work


def test_the_form_has_the_freehand_tick_and_the_crew_editor_a_freehand_mode():
    page = SITE.read_text()
    assert 'for (const tab of ["#/forums", "#/graph", "#/leaders"]) {' in page
    assert 'document.querySelector(`#tabs a[href="${tab}"]`).hidden = state.freehand;' in page
    assert 'document.getElementById("round").hidden = state.freehand;' in page
    assert 'if (state.freehand) wake.title = "The Admin looks now: the wait of its session ends at once;' in page
    assert ".pill[hidden] { display: none; }" in SITE.with_name("site.css").read_text()
    front = SITE.with_name("front.html").read_text()
    assert 'name="freehand"> Freehand: its Admin runs it as one session</label>' in front
    assert 'name="compact_k" type="number" min="100"' in front and 'id="freehand-compact"${given.freehand' in front
    assert 'compact_tokens: field("freehand").checked ? Math.round(1000 * Number(field("compact_k").value))' in front
    assert "editor.setFreehand(freehand.checked);" in front
    assert "${forum.freehand ? ' <span class=\"pill\">freehand</span>'" in front
    assert "${item.freehand ? ' <span class=\"pill\">freehand</span>'" in front
    assert '<a href="#/timeline" hidden>Timeline</a>' in page and "timeline: viewTimeline}" in page
    assert """document.querySelector('#tabs a[href="#/timeline"]').hidden = !state.freehand;""" in page
    assert "async function viewTimeline()" in web_page("site.html")


TIMELINE_AT = 1_800_000_000.0
TIMELINE = {
    "start": TIMELINE_AT, "now": TIMELINE_AT + 3600, "closed": None, "limit": 0, "usd_cap": 5.0,
    "sessions": [{"start": TIMELINE_AT, "end": TIMELINE_AT + 1200, "status": "done"},
                 {"start": TIMELINE_AT + 1800, "end": None, "status": ""}],
    "lanes": [
        {"task": 1, "title": "Find where the loss turns NaN in batch 3", "agent": "worker-1", "model": "claude",
         "effort": "high", "tier": "claude", "created": TIMELINE_AT + 60, "end": TIMELINE_AT + 1500,
         "runs": [{"start": TIMELINE_AT + 120, "end": TIMELINE_AT + 600}, {"start": TIMELINE_AT + 700, "end": TIMELINE_AT + 1500}],
         "status": "done", "report": 5, "outcome": "done"},
        {"task": 2, "title": "Clamp p", "agent": "worker-2", "model": "m", "effort": "", "tier": "local",
         "created": TIMELINE_AT + 1600, "runs": [{"start": TIMELINE_AT + 1700, "end": None}], "end": None,
         "status": "working", "report": None, "outcome": ""},
    ],
    "posts": [
        {"id": 1, "author": "admin", "task": None, "type": "goal", "title": "Find the NaN", "created": TIMELINE_AT,
         "refs": [], "verdict": ""},
        {"id": 3, "author": "worker-1", "task": 1, "type": "finding", "title": "Batch 3 is NaN",
         "created": TIMELINE_AT + 300, "refs": [], "verdict": ""},
        {"id": 5, "author": "worker-1", "task": 1, "type": "conclusion", "title": "log(0) in the focal loss",
         "created": TIMELINE_AT + 1500, "refs": [3], "verdict": "accepted"},
    ],
    "links": [{"from": 3, "post": 5}, {"from": 3, "task": 2}],
    "messages": [{"from": "worker-1", "to": "all", "created": TIMELINE_AT + 400, "text": "<b>Batch 3</b> & more"},
                 {"from": "worker-2", "to": "admin", "created": TIMELINE_AT + 2000, "text": "Clamping at 1e-7."}],
    "spend": [[TIMELINE_AT, 0.0], [TIMELINE_AT + 600, 0.5], [TIMELINE_AT + 1800, 1.25]],
}  # fmt: skip


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_timeline_tab_draws_the_admin_a_lane_per_agent_their_links_and_messages_and_the_meters(tmp_path):
    script = tmp_path / "timeline.js"
    empty = {**TIMELINE, "sessions": [], "lanes": [], "posts": [], "links": [], "messages": []}
    script.write_text(
        (SITE.parent / "timeline.js").read_text()
        + """
const esc = (value) => String(value ?? "").replace(/[&<>"]/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
const handlers = {};  // of the page, as the timeline listens
const document = {addEventListener(type, handler) { handlers[type] = handler; }, querySelector() { return null; }, querySelectorAll() { return []; }};
let redrawn = 0;
const refresh = () => { redrawn += 1; };
const press = (dataset, disabled = false) => handlers.click({target: {closest: () => ({dataset, disabled})}});
const given = DATA;
const api = async (path) => { if (path !== "/api/timeline") throw new Error(path); return given.shift(); };
(async () => {
  const shown = await viewTimeline();
  timelineShow.links = false;  // as its reader unticks them
  const hidden = await viewTimeline();
  const empty = await viewTimeline();
  timelineShow.links = true;
  timelineWindow.span = 900;  // as its reader picks the last 15 minutes
  const last = await viewTimeline();
  timelineWindow.until = BACK;  // and moves them back
  const back = await viewTimeline();
  timelineWindow.until = FURTHER;  // and further back
  const further = await viewTimeline();
  timelineWindow.span = 10800;  // 3 hours of a run of one
  const longer = await viewTimeline();
  const pressed = [];  // what its reader's clicks leave: a window following the end, moved back, the end again
  press({tlWindow: "1800"});
  pressed.push({...timelineWindow});
  press({tlPan: "1800000600"});
  pressed.push({...timelineWindow});
  press({tlPan: "end"});
  pressed.push({...timelineWindow});
  press({tlWindow: "900"}, true);  // a button the run is too short for
  pressed.push({...timelineWindow}, redrawn);
  process.stdout.write(JSON.stringify({shown, hidden, empty, last, back, further, longer, pressed}));
})();
""".replace("DATA", json.dumps([TIMELINE, TIMELINE, empty, *[TIMELINE] * 4]))
        .replace("BACK", str(TIMELINE_AT + 1560))
        .replace("FURTHER", str(TIMELINE_AT + 1200))
    )
    done = subprocess.run(
        ["node", str(script)], capture_output=True, text=True, check=True, timeout=60, env={**os.environ, "TZ": "UTC"}
    )
    found = json.loads(done.stdout)
    html = found["shown"]
    charts = re.findall(r"<svg .*?</svg>", html, re.S)
    assert len(charts) == 3  # the lanes, the agents at work, the dollars
    for chart in charts:
        ElementTree.fromstring(chart)  # noqa: S314  our own page's markup: every mark closed, every text escaped
    assert html.count('<rect class="tier-claude"') == 4  # the Admin's 2 sessions, and the 2 runs of the first agent
    assert html.count('<rect class="tier-local"') == 1
    assert html.count('class="tl-end"') == 1 and ">\u2713</text></a>" in html  # done, its report a link
    assert html.count('<circle class="tl-post"') == 2  # the goal and the finding: the report is its end
    assert html.count('class="tl-link"') == 2 and html.count('class="tl-message"') == 2
    assert "<b>Batch 3</b>" not in html and "&lt;b&gt;Batch 3&lt;/b&gt; &amp; more" in html
    assert "<title>t1 Find where the loss turns NaN in batch 3</title>t1 Find where the loss turn\u2026</text>" in html
    assert 'href="#/tasks/all/1"' in html and 'href="#/p/5"' in html and 'class="tl-now"' in html
    assert '<path class="tier-claude tl-area"' in html and '<path class="tier-local tl-area"' in html
    assert "Dollars spent: $1.25 of $5.00" in html and ">cap $5.00</text>" in html
    assert "GPU pcs" in html and "Claude" in html and "CERN" not in html
    assert 'class="card chart-card tl-view"' in html and 'data-tl-show="links" checked' in html
    hidden = found["hidden"]
    assert 'class="card chart-card tl-view tl-hide-links"' in hidden and 'data-tl-show="links" checked' not in hidden
    assert "Nothing on the timeline yet" in found["empty"]
    assert '<button type="button" data-tl-window="0" class="on" aria-pressed="true">All</button>' in html
    assert 'data-tl-window="3600" class="" aria-pressed="false" disabled' in html  # the run is an hour: All shows it
    assert "data-tl-pan" not in html  # all of it: nothing to move
    last = found["last"]  # its last 15 minutes: the Admin's second session, and the agent at work in them
    assert 'data-tl-window="900" class="on"' in last and 'data-tl-window="1800" class=""' in last
    assert last.count('<rect class="tier-claude"') == 1 and last.count('<rect class="tier-local"') == 1
    assert "t1 Find where" not in last and "t2 Clamp p" in last  # the first agent ended before them
    assert 'class="tl-post"' not in last and 'class="tl-link"' not in last and 'class="tl-message"' not in last
    assert 'class="tl-now"' in last and 'title="Earlier">' in last and 'title="Later" disabled>' in last
    back = found["back"]  # 15 minutes ending just after the first agent's report
    assert "t1 Find where" in back and "t2 Clamp p" not in back and ">\u2713</text></a>" in back
    assert back.count('<rect class="tier-claude"') == 2  # the Admin's first session and the agent's second run
    assert 'class="tl-now"' not in back and 'title="Later">' in back
    assert f'data-tl-pan="{int(TIMELINE_AT + 2460)}"' in back  # a window later: still not the end
    further = found["further"]  # 15 minutes before the report: its finding, and its message to all
    assert 'class="tl-end"' not in further and "t1 Find where" in further  # it ends after them
    assert further.count('<circle class="tl-post"') == 1 and further.count('class="tl-message"') == 1
    assert 'class="tl-link"' not in further  # the finding's link goes to the report, after them
    assert '<button type="button" data-tl-window="0" class="on"' in found["longer"]  # no longer than the run: all
    assert found["pressed"] == [
        {"span": 1800, "until": None}, {"span": 1800, "until": 1800000600}, {"span": 1800, "until": None},
        {"span": 1800, "until": None}, 3,  # a disabled button changes nothing
    ]  # fmt: skip


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_crew_editor_of_a_freehand_subforum_picks_the_admins_claude_model_and_its_agents_models(tmp_path):
    script = tmp_path / "crew.js"
    script.write_text(
        (SITE.parent / "crew.js").read_text()
        + """
const claude = ["low", "high", "max"];
const options = {roles: [{name: "worker", kinds: ["work"]}], specialists: [], models: [
  {name: "opus", backend: "claude", efforts: claude, effort: "medium", price: [4, 20]},
  {name: "fable", backend: "claude", efforts: claude, effort: "high", price: [10, 50]},
  {name: "glm", backend: "cern", efforts: ["low", "high"], effort: "high"},
  {name: "gemma", backend: "local", efforts: [], effort: null}],
  suggested: {mode: "quota", admin: {models: ["gemma", "glm"], effort: null}, agents: [], models: [{model: "local"}]}};
function make(settings) {
  const handlers = {};
  const root = {innerHTML: "", isConnected: true, addEventListener: (type, handler) => { handlers[type] = handler; }};
  return {root, handlers, editor: CrewEditor.mount(root, options, {settings, editable: true})};
}
const pick = (handlers, field, value) => handlers.change({target: {dataset: {field}, value, type: "select-one", name: ""}});
const row = (index, field, value, type) => ({target: {dataset: {field}, value, type, name: "",
  closest: () => ({dataset: {kind: "models", index: String(index)}})}});
const steps = [];
const suggested = make(null);
suggested.editor.setFreehand(true); steps.push(suggested.editor.value());
const html = suggested.root.innerHTML;
pick(suggested.handlers, "admin-model", "opus"); steps.push(suggested.editor.value());
pick(suggested.handlers, "admin-effort", "low"); steps.push(suggested.editor.value());
suggested.handlers.change(row(0, "model", "glm", "select-one"));
suggested.handlers.input(row(0, "agents", "2", "number")); steps.push(suggested.editor.value().models);
suggested.editor.setFreehand(false); steps.push(suggested.editor.value().mode);
const picked = make({mode: "explicit", admin: {models: ["glm"]}, models: [], agents: [
  {role: "worker", model: "glm", effort: "high", count: 2}, {role: "worker", model: "gemma", count: 1}]});
picked.editor.setFreehand(true); steps.push(picked.editor.value());
const none = make({mode: "quota", admin: {models: ["opus"]}, agents: [], models: []});
none.editor.setFreehand(true); steps.push(none.editor.value().models);
process.stdout.write(JSON.stringify({steps, html}));
"""
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    found = json.loads(done.stdout)
    fable = {"models": ["fable"], "efforts": {}}  # the most expensive Claude model, for a local or CERN one
    assert found["steps"] == [
        {"mode": "quota", "admin": fable, "agents": [], "models": ["local"]},  # the models the crew had
        {"mode": "quota", "admin": {"models": ["opus"], "efforts": {}}, "agents": [], "models": ["local"]},
        {"mode": "quota", "admin": {"models": ["opus"], "efforts": {"opus": "low"}}, "agents": [], "models": ["local"]},
        [{"model": "glm", "agents": 2}],  # at most 2 agents at once on glm
        "quota",
        {"mode": "quota", "admin": fable, "agents": [], "models": [  # those of the agents picked one by one
            {"model": "glm", "agents": 2, "effort": "high"}, {"model": "gemma", "agents": 1}]},
        ["all"],  # a crew of none: every model of F9 AI
    ]  # fmt: skip
    html = found["html"]
    admin = html[html.index("<h3>Admin</h3>") :]
    assert ">fable" in admin and "glm" not in admin and "gemma" not in admin and 'data-field="admin-high"' not in admin
    assert '<div class="crew-row quota crew-head"><span>Model</span><span>At most</span>' in html
    assert 'data-kind="models" data-index="0"' in html and "+ Add a model" in html
    assert 'name="crew-mode"' not in html  # no agents one by one: its Admin starts them
    assert "Freehand: its Admin starts agents on these models for the tasks it writes, at most as many at once" in html
