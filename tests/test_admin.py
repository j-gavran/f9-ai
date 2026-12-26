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

import pytest
from conftest import BASE
from test_crew import Direct, FakeProcess, end_processes, finish, reporting
from test_site import SITE

from f9_ai.agents.runs import Run, RunStore
from f9_ai.cern.gateway import CernModel
from f9_ai.compute import hosts
from f9_ai.compute.hosts import HostState
from f9_ai.config import load_config
from f9_ai.swarm import admin as admin_module
from f9_ai.swarm import executor as executor_module
from f9_ai.swarm import lifecycle, member
from f9_ai.swarm import wake as wake_module
from f9_ai.swarm.admin import (
    PROMPT,
    TOOLS,
    WAKE,
    WAKE_RETRY,
    WAKE_RETRY_MAX,
    AdminTools,
    meter_text,
    order_file,
    result_file,
    write_private,
)
from f9_ai.swarm.board import BoardError
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.crew import FAILING_SECONDS
from f9_ai.swarm.endpoint import ADMIN_HEADER
from f9_ai.swarm.hub import Hub, HubServer, route
from f9_ai.swarm.powers import Actor, Forbidden
from f9_ai.swarm.quota import EXTRA_VARIABLE, LIMIT_EXIT, told
from f9_ai.swarm.specs import Skill
from f9_ai.swarm.timeline import tier, timeline
from f9_ai.web import page as web_page

ADMIN = Actor("admin", "admin")
FAKE_CLAUDE = Path(__file__).with_name("fake_claude.py")
CREW = {"admin": {"model": "claude"}, "models": ["all"]}  # the Admin on Claude, agents on every model of F9 AI


def make_hub(config_file, tmp_path, command, changes=None, **swarm_settings):
    """Return the hub of a subforum, not serving, running with its goal: its Admin on Claude, which runs as `command`,
    and a pool of every model; with the keys of the config that `changes` gives.
    """
    path = config_file(
        **{
            "crew": CREW,
            "claude": {"command": str(command)},
            "swarm": {"dir": str(tmp_path / "swarms"), **swarm_settings},
            **(changes or {}),
        }
    )
    config = load_config(path)
    directory = lifecycle.create(config.swarm, "Find the NaN", tmp_path, 5.0, 10.0)
    hub = Hub(config, directory, path)
    hub.board.set("status", "running")
    hub.set_goal(ADMIN, "Find the NaN")
    return hub


@pytest.fixture
def hub(config_file, tmp_path, monkeypatch, fake_claude):
    """Return the hub of a subforum whose processes, the Admin's session too, are fakes."""
    FakeProcess.started = []
    monkeypatch.setattr(executor_module, "popen", FakeProcess)
    found = make_hub(config_file, tmp_path, fake_claude[0])
    yield found
    found.board.close()


@pytest.fixture
def live(config_file, tmp_path, fake_claude):
    """Return the hub of a subforum whose Admin's sessions run the fake `claude` for real: its API serves, as a session
    reports to it, but the tests do its rounds.
    """
    found = make_hub(config_file, tmp_path, fake_claude[0])
    server = HubServer(("127.0.0.1", 0), found)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    (found.directory / "hub.json").write_text(json.dumps({"pid": os.getpid(), "port": server.server_address[1]}))
    yield found
    found.desk.join(10)
    server.shutdown()
    server.server_close()
    found.board.close()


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
    answer = hub.crew.report(Actor(task["assignee"], "agent"), data, reporting(hub))
    end_processes()
    return answer["post"]


def items(hub):
    """Return the Admin's open items: their kind and post."""
    return [(item["kind"], item["post"]) for item in hub.board.inbox()]


def ended(hub):
    """Wait for the Admin's session to end by itself, and take it in: joining would stop it."""
    assert hub.crew.executor.wait(WAKE, 30) is not None
    hub.desk.collect()


def errors(hub):
    """Return what the hub logged of the Admin's sessions that failed, the latest first."""
    return [event["reason"] for event in hub.board.events("swarm") if event["kind"] == "error"]


def test_the_admin_starts_an_agent_for_each_task_which_reports_to_it_and_retires(hub):
    task_id = start(hub)
    task = hub.board.get_task(task_id)
    agent = task["assignee"]
    assert (agent, task["status"]) == ("find-where-the-loss-turns-nan", "assigned")
    assert task["detail"] == "Run batch 3 and report the first step whose loss is NaN."
    assert hub.board.inbox() == []  # nor did the goal ask it to hire a crew
    hub.crew.schedule()
    assert hub.board.get_task(task_id)["status"] == "working"
    hub.retire_done()
    assert hub.board.actor(agent)["status"] != "retired"  # at work
    post = finish(hub, task_id, title="log(0) in the focal loss")["post"]
    assert (hub.board.get_post(post)["type"], hub.board.get_task(task_id)["status"]) == ("conclusion", "done")
    assert items(hub) == [("conclusion", post)]  # no review first: the Admin reads it
    assert "find-where-the-loss-turns-nan, task t1, done: log(0) in the focal loss" in hub.board.inbox()[0]["subject"]
    hub.tick()  # and the Admin's session starts, for what came in
    assert hub.board.actor(agent)["status"] == "retired"
    with pytest.raises(BoardError, match="needs a new name"):
        start(hub, title="Clamp p", name=agent)  # a retired agent's name stays its own
    assert start(hub, title="Clamp p") == 2 and hub.board.get_task(2)["assignee"] == "clamp-p"  # a new agent


def test_only_the_admin_starts_agents_on_a_model_of_its_pool(hub):
    with pytest.raises(Forbidden, match="Only the Admin starts agents"):
        route(hub, Actor("viewer", "viewer"), "POST", "/api/start", {}, {"title": "x", "task": "y", "model": "m"})
    for wrong, why in (
        ({"title": ""}, "Give the task a title"), ({"task": " "}, "Give the task a title"),
        ({"title": "x" * (hub.settings.title_chars + 1)}, "characters, the limit is"),
        ({"model": "gpt"}, "There is no model gpt"), ({"model": "m", "effort": "max"}, "does not suit m"),
        ({"name": " "}, "Name the agent"), ({"name": "clamp p"}, "needs a new name"),
        ({"name": "admin"}, "needs a new name"), ({"name": "c" * 33}, "needs a new name of up to 32"),
    ):  # fmt: skip
        with pytest.raises(BoardError, match=why):
            Direct(hub, ADMIN).post(
                "/api/start", {"name": "clamper", "title": "Clamp p", "task": "Clamp it.", "model": "claude", **wrong}
            )
    assert hub.board.tasks() == [] and hub.crew.agents() == []  # a refused start starts no one


def test_an_unfinished_run_goes_on_and_a_blocked_or_failed_task_tells_the_admin(hub):
    first = start(hub)
    hub.crew.schedule()
    agent = hub.board.get_task(first)["assignee"]
    unfinished = report(hub, first, "blocked", title="Half the batches read", stopped=True)
    assert hub.board.get_post(unfinished)["title"] == "Unfinished, its next run goes on: Half the batches read"
    assert (hub.board.get_task(first)["status"], hub.board.get_task(first)["assignee"]) == ("assigned", agent)
    assert items(hub) == []  # it goes on by itself
    hub.crew.schedule()
    assert (hub.board.get_task(first)["status"], hub.board.get_task(first)["attempts"]) == ("working", 2)
    blocker = report(hub, first, "blocked", title="No access to the data")
    assert (hub.board.get_post(blocker)["type"], hub.board.get_task(first)["status"]) == ("blocker", "failed")
    assert items(hub) == [("blocker", blocker)]
    second = start(hub, title="Read the data")
    hub.crew.schedule()
    hub.settings.max_runs = 1
    gave_up = report(hub, second, "blocked", title="Out of turns", stopped=True)
    assert hub.board.get_post(gave_up)["title"] == f"Could not finish task t{second} in 1 runs: Out of turns"
    assert hub.board.get_task(second)["status"] == "failed" and ("failed", gave_up) in items(hub)


def test_the_admin_hears_once_an_hour_of_a_model_of_the_gateway_whose_server_keeps_failing_runs(hub):
    tasks = [start(hub, title=f"Read batch {number}") for number in range(1, 5)]
    hub.crew.schedule()
    report(hub, tasks[0], "blocked", title="Out of turns", stopped=True)  # a stop of its own: not the model's
    failing = {"stopped": True, "failing": "glm"}  # as a member says, whose model failed every attempt
    title = "Stopped: The CERN AI Gateway answers, but its model glm failed"
    report(hub, tasks[1], "blocked", title=title, **failing)
    assert items(hub) == []  # once may be a moment's trouble, and its agent goes on in its next run
    report(hub, tasks[2], "blocked", title=title, **failing)
    assert [(item["kind"], item["subject"]) for item in hub.board.inbox()] == [
        (
            "model",
            "glm keeps failing: 2 runs stopped in the last hour as CERN's server of the model failed their requests, "
            f"the latest of task t{tasks[2]}. Their agents go on with it in their next runs.",
        )
    ]
    assert hub.board.get_task(tasks[2])["status"] == "assigned"  # it goes on all the same
    report(hub, tasks[3], "blocked", title=title, **failing)
    assert len(hub.board.inbox()) == 1  # once an hour
    hub.crew._failing_told["glm"] -= FAILING_SECONDS  # an hour on
    hub.crew.schedule()
    report(hub, tasks[1], "blocked", title=title, **failing)
    subjects = [item["subject"] for item in hub.board.inbox()]
    assert len(subjects) == 2 and subjects[1].startswith("glm keeps failing: 4 runs stopped in the last hour")


def test_a_task_its_runner_does_not_take_or_whose_process_dies_stays_with_its_own_agent(hub, monkeypatch):
    task_id = start(hub)
    agent = hub.board.get_task(task_id)["assignee"]

    def refused(*args, **kwargs):
        raise RuntimeError("No runner takes it now.")

    taking = hub.crew.executor.start
    monkeypatch.setattr(hub.crew.executor, "start", refused)
    hub.crew.schedule()
    assert (hub.board.get_task(task_id)["status"], hub.board.get_task(task_id)["assignee"]) == ("assigned", agent)
    monkeypatch.setattr(hub.crew.executor, "start", taking)
    hub.crew.schedule()
    FakeProcess.started[-1].code = 1  # it dies without a report
    hub.crew.check()
    assert (hub.board.get_task(task_id)["status"], hub.board.get_task(task_id)["assignee"]) == ("assigned", agent)
    assert any("runs again" in event["reason"] for event in hub.board.events(limit=20))
    hub.retire_done()
    assert hub.board.actor(agent)["status"] != "retired"  # its task is not over


def test_the_admin_waits_for_what_comes_in_reads_a_message_whole_and_wait_and_agents_end_with_the_meter(
    hub, monkeypatch
):
    monkeypatch.setattr(admin_module, "WAIT_POLL", 0.05)
    monkeypatch.setattr(admin_module, "GATHER", 0.1)
    tools = AdminTools(Direct(hub, ADMIN))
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
    assert started == "Started nan-hunter on task t1: at most 60 turns, 450000 tokens and 45 minutes."  # no meter
    hub.crew.schedule()
    assert tools.call("wait", json.dumps({"seconds": 0.2})).startswith("Nothing new in 0 s: 1 agent(s) work.")
    long = "The loss turns NaN at step 312, where p is 0 and log(p) is -inf. " * 8
    route(hub, Actor("nan-hunter", "agent"), "POST", "/api/messages", {}, {"to": "admin", "body": long})
    heard = tools.call("wait", json.dumps({"seconds": 600}))
    assert heard.startswith("[message] #1 from nan-hunter: The loss turns NaN")
    assert long.strip() in heard  # whole, not the item's excerpt
    assert "1 agent(s) at work (claude 1)" in heard
    assert hub.board.inbox() == [] and float(hub.board.get("admin_handled")) > 0  # read: closed
    assert tools.call("wait", json.dumps({"seconds": 601})).startswith(
        "Error: Wait more than 0 and at most 600 seconds, not 601.\n\n[meter]"
    )
    agents = tools.call("agents", "{}")
    assert agents.startswith("task t1 working nan-hunter on claude: Find the NaN")
    assert "\n\n[meter] $0.00 of $5" in agents
    assert tools.call("stop_agent", json.dumps({"task": "t1", "reason": "Not needed"})) == "Stopped task t1."
    assert (
        tools.call("stop_agent", json.dumps({"task": "nan", "reason": "x"})) == "Error: nan is no task: name it as t12."
    )
    assert tools.call("fly", "{}") == "Error: there is no tool fly."
    with pytest.raises(Forbidden, match="Only the Admin reads its meter"):
        route(hub, Actor("nan-hunter", "agent"), "GET", "/api/meter", {}, {})


def test_the_timeline_has_each_agents_runs_and_end_the_links_the_messages_and_the_spend(hub):
    first = start(hub, title="Find the NaN")
    hub.crew.schedule()  # its first run
    agent = hub.board.get_task(first)["assignee"]
    finding = hub.post(Actor(agent, "agent"), {"type": "finding", "title": "Batch 3 is NaN", "task": first})
    unfinished = report(hub, first, "blocked", title="Half the batches read", stopped=True)
    hub.crew.schedule()  # its second
    done = report(hub, first, "done", title="log(0) in the focal loss", refs=[finding])
    second = start(hub, title="Clamp p", task=f"Clamp p where #{finding} found log(0).")
    hub.crew.schedule()
    other = hub.board.get_task(second)["assignee"]
    route(hub, Actor(other, "agent"), "POST", "/api/messages", {}, {"to": "admin", "body": "Clamping at 1e-7."})
    hub.crew.cancel(second, "admin", "Not needed")
    third = start(hub, title="Read the data")
    hub.crew.schedule()
    blocker = report(hub, third, "blocked", title="No access to the data")
    hub.board.record_usage("admin", "claude", "claude", usd=1.5)
    hub.board.record_usage(agent, "claude", "claude", usd=0.25)
    found = timeline(hub.board, hub.config, False)
    lanes = {lane["task"]: lane for lane in found["lanes"]}
    assert list(lanes) == [first, second, third]
    one = lanes[first]
    assert (one["agent"], one["tier"], one["outcome"], one["report"]) == (agent, "claude", "done", done)
    assert one["end"] == hub.board.get_post(done)["created"]  # its report ends it, not a later change of the task
    assert [run["end"] for run in one["runs"]] == [hub.board.get_post(unfinished)["created"], one["end"]]
    assert one["runs"][0]["start"] <= one["runs"][0]["end"] <= one["runs"][1]["start"]
    assert (lanes[second]["outcome"], lanes[second]["report"], len(lanes[second]["runs"])) == ("stopped", None, 1)
    assert (lanes[third]["outcome"], lanes[third]["report"]) == ("blocked", blocker)
    assert {"from": finding, "post": done} in found["links"] and {"from": finding, "task": second} in found["links"]
    said = [(message["from"], message["to"], message["text"]) for message in found["messages"]]
    assert said == [(other, "admin", "Clamping at 1e-7.")]
    assert found["spend"][0] == [found["start"], 0.0] and found["spend"][-1][1] == 1.75
    assert (found["sessions"], found["usd_cap"], found["closed"]) == ([], 5.0, None)
    served = route(hub, Actor("viewer", "viewer"), "GET", "/api/timeline", {}, {})  # for any reader of its page
    assert served["lanes"] == found["lanes"] and served["links"] == found["links"]
    assert (tier(hub.config, "m"), tier(hub.config, "claude"), tier(hub.config, "gone")) == ("local", "claude", "other")


def test_wait_gathers_what_comes_in_for_a_minute_after_the_first_and_cuts_a_long_report_short(hub, monkeypatch):
    clock = {"now": 0.0}
    later = [(3.0, "report"), (30.0, "message")]  # what comes in when, on the clock
    first, second = start(hub, title="Read batch 1"), start(hub, title="Read batch 2")
    hub.crew.schedule()
    monkeypatch.setattr(hub.board, "body_chars", 10000)  # as F9 AI's config has it
    body = "The loss turns NaN at step 312, where p is 0 and log(p) is -inf. " * 40  # 2640 characters
    sender = hub.board.get_task(second)["assignee"]

    def sleep(seconds):
        clock["now"] += seconds
        while later and later[0][0] <= clock["now"]:
            what = later.pop(0)[1]
            if what == "report":
                report(hub, first, "done", title="log(0) in the focal loss", body=body)
            else:
                route(hub, Actor(sender, "agent"), "POST", "/api/messages", {}, {"to": "admin", "body": "Halfway."})

    clocks = {"monotonic": lambda: clock["now"], "sleep": sleep, "time": time.time}  # the hub's side: the real one
    monkeypatch.setattr(admin_module, "time", type("Time", (), {k: staticmethod(f) for k, f in clocks.items()}))
    tools = AdminTools(Direct(hub, ADMIN))
    heard = tools.call("wait", json.dumps({"seconds": 600}))
    assert clock["now"] == 65.0  # a minute after the report came in at the poll of 5 s, not 600
    lines = heard.split("\n")
    assert lines[0].startswith("[conclusion] read-batch-1, task t1, done: log(0) in the focal loss (#")
    assert body[:1400] in heard and body not in heard  # cut short
    post = int(lines[0].rsplit("(#", 1)[1].rstrip(")"))
    assert f" ... [cut: read_post {post} gives all of it]" in heard and len(heard) < 2200
    assert f"[message] #1 from {sender}: Halfway." in heard  # it came within the minute: the same answer
    assert hub.board.inbox() == []  # all it gave is read
    report(hub, second, "done", title="Batch 2 is clean")  # the last agent at work ends
    again = tools.call("wait", json.dumps({"seconds": 600}))
    assert clock["now"] == 65.0 and again.startswith("[conclusion] read-batch-2, task t2, done: Batch 2 is clean")
    hub.board.record_usage("admin", "claude", "claude", usd=0.75, role="admin")
    hub.board.record_usage(sender, "claude", "claude", usd=0.5, role="")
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


def test_its_owner_changes_its_models_on_the_crew_page_and_its_admin_hears_no_advice(hub):
    owner = Actor(hub.board.get("owner"), "user")
    start(hub)
    crew = {"admin": {"model": "claude"}, "models": ["local"]}
    route(hub, owner, "POST", "/api/crew/settings", {}, crew)
    assert [offer.model for offer in hub.crew.offers()] == ["m", "small"] and items(hub) == []  # the meter shows it
    route(hub, owner, "POST", "/api/crew/settings", {}, {**crew, "admin": {"model": "m"}})  # a local one too
    assert hub.config.crew.admin is not None and hub.config.crew.admin.model == "m"
    with pytest.raises(BoardError, match="local chat or CERN model, not nope"):
        route(hub, owner, "POST", "/api/crew/settings", {}, {**crew, "admin": {"model": "nope"}})


def test_its_crew_holds_the_admin_to_its_models_so_many_at_once_at_their_efforts_as_its_briefing_and_meter_say(
    hub, monkeypatch
):
    owner = Actor(hub.board.get("owner"), "user")
    models = [{"model": "m", "agents": 1}, {"model": "claude", "agents": 2, "effort": "high"}]
    route(hub, owner, "POST", "/api/crew/settings", {}, {"admin": {"model": "claude"}, "models": models})
    briefing = hub.desk.order(hub.config.models["claude"])["briefing"]
    pool = "- m, local, at most 1 at once\n- claude, Claude, at most 2 at once, effort high\nUse the whole pool"
    assert f"The models you may start agents on:\n{pool}" in briefing
    with pytest.raises(BoardError, match="The crew may not run on small, only on m, claude"):
        start(hub, model="small")
    with pytest.raises(BoardError, match="Agents on claude work at high effort; name one, not low"):
        start(hub, model="claude", effort="low")
    assert start(hub, model="m") == 1
    with pytest.raises(BoardError, match=r"1 agent\(s\) on m, and has 1: start one once one of them is done, or stop"):
        start(hub, title="Another", model="m")
    assert start(hub, title="On Claude", model="claude") == 2 and hub.board.actor("on-claude")["effort"] == "high"
    supply = {"m": {"free": 3}, "small": {"free": 4}, "claude": {"free": 5}}
    monkeypatch.setattr(hub.crew.executor, "supply", lambda: supply)
    assert hub.desk.meter()["free"] == {"m": 0, "claude": 1}  # what its crew takes more, of what is free


def test_its_briefing_lists_the_pool_local_then_cern_then_claude_an_order_of_preference_and_not_a_limit(
    hub, monkeypatch
):
    hub.config.models["glm"] = CernModel(name="glm", family="glm", id="glm-x", context=32768)
    owner = Actor(hub.board.get("owner"), "user")
    models = [{"model": "claude", "agents": 2}, {"model": "glm", "agents": 3}, {"model": "m", "agents": 1}]
    route(hub, owner, "POST", "/api/crew/settings", {}, {"admin": {"model": "claude"}, "models": models})
    briefing = hub.desk.order(hub.config.models["claude"])["briefing"]  # Claude first, as its owner picked them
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
    assert start(hub, model="claude") == 1  # which it may start at any time
    assert "ATLAS Search" not in briefing  # its owner added none
    monkeypatch.setattr(hub.crew.executor, "atlas", lambda: True)  # its owner's runner says it has their token
    briefing = hub.desk.order(hub.config.models["claude"])["briefing"]
    pool = briefing.split("# The pool\n")[1].split("\n\n# Caps")[0].splitlines()
    assert pool[-1] == (
        "Your agents read ATLAS Search, as the swarm's owner does: ATLAS's internal notes, meetings, papers, code and "
        "tickets, with the aos_ tools."
    )


def test_its_briefing_says_where_the_swarm_works_when_it_has_a_folder(hub):
    claude = hub.config.models["claude"]
    hub.board.set("workdir", "")  # opened without a folder: its agents work in their scratch folders
    assert "# The work" not in hub.desk.order(claude)["briefing"]
    hub.board.set("workdir", "/data/project")  # the owner's folder, outside git
    assert "\n\n# The work\nThe swarm works on /data/project.\n\n" in hub.desk.order(claude)["briefing"] + "\n\n"
    hub.board.set("workdir", "/swarms/f/repo")
    hub.board.set("source", "/home/ana/project")  # a copy, outside git too: no integration branch
    assert "\n# The work\nThe swarm works on /swarms/f/repo, a copy of /home/ana/project.\n" in (
        hub.desk.order(claude)["briefing"] + "\n"
    )


def test_the_admin_gives_an_agent_more_or_fewer_turns_tokens_and_minutes_than_the_configs(hub):
    tools = AdminTools(Direct(hub, ADMIN))
    found = {"name": "long-reader", "title": "Read the repository", "task": "Read all of it.", "model": "claude"}
    started = tools.call("start", json.dumps({**found, "turns": 200, "tokens": 2000000, "minutes": 120}))
    assert started.startswith("Started long-reader on task t1: at most 200 turns, 2000000 tokens and 120 minutes.")
    task = route(hub, Actor("long-reader", "agent"), "GET", "/api/tasks/1", {}, {})  # as its runner reads it
    assert task["budget"] == {"turns": 200, "tokens": 2000000, "minutes": 120.0, "mode": "full"}
    quick = tools.call("start", json.dumps({**found, "name": "quick-look", "title": "Look", "turns": 5}))
    assert quick.startswith("Started quick-look on task t2: at most 5 turns, 450000 tokens and 45 minutes.")
    assert hub.crew.budget("quick-look") == {"turns": 5, "tokens": 450000, "minutes": 45.0, "mode": "full"}
    assert "turns must be at least 1, got 0" in tools.call("start", json.dumps({**found, "name": "none", "turns": 0}))
    wrong = tools.call("start", json.dumps({**found, "name": "many", "tokens": "many"}))
    assert "tokens must be a number, got 'many'" in wrong
    assert hub.board.actor("none") is None and hub.board.actor("many") is None  # nobody started


def test_its_owner_has_its_waiting_admin_look_at_once_and_starts_a_session_when_none_runs(hub, monkeypatch):
    owner, viewer = Actor(hub.board.get("owner"), "user"), Actor("viewer", "viewer")
    hub.desk.tick()  # its session starts
    assert hub.desk.awake and not hub.desk.waits  # at work: its wait has not asked yet
    start(hub)
    hub.crew.schedule()  # an agent works: wait waits
    clock = {"now": 0.0}
    shown = []

    def sleep(seconds):
        clock["now"] += seconds
        if clock["now"] == 20.0:  # a while into its wait
            shown.append(route(hub, viewer, "GET", "/api/admin", {}, {}))
            shown.append(route(hub, owner, "POST", "/api/wake", {}, {}))

    clocks = {"monotonic": lambda: clock["now"], "sleep": sleep, "time": time.time}  # the hub's side: the real one
    monkeypatch.setattr(admin_module, "time", type("Time", (), {k: staticmethod(f) for k, f in clocks.items()}))
    heard = AdminTools(Direct(hub, ADMIN)).call("wait", json.dumps({"seconds": 600}))
    assert clock["now"] == 20.0 and heard.startswith(f"[look] {owner.name} asks you to look now.\n")  # at once
    assert (shown[0]["awake"], shown[0]["waits"], shown[1]) == (True, True, {"asked": True})
    assert hub.board.inbox() == []  # read
    hub.crew.executor._processes[WAKE].code = 0  # it ends without a result: its retry falls due in a minute
    hub.desk.tick()
    assert not hub.desk.awake and not hub.desk.waits
    hub.desk.tick()
    assert not hub.desk.awake
    route(hub, owner, "POST", "/api/wake", {}, {})
    hub.desk.tick()
    assert hub.desk.awake and hub.board.inbox() == []  # a session starts now, with no item for it
    with pytest.raises(Forbidden, match="Only the owner of the subforum wakes its Admin"):
        route(hub, viewer, "POST", "/api/wake", {}, {})


def test_its_owner_or_a_master_has_the_admin_look_now_but_starts_no_session_past_its_cap(hub):
    hub.board.set("last_wake", json.dumps({"status": "done"}))  # one ended well, and nothing waits
    assert not hub.desk.due(hub.desk.waiting())
    hub.desk.ask_wake("jang")
    assert hub.board.get("wake_asked") == "jang"
    hub.desk.tick()  # at once
    assert hub.desk.awake and hub.board.get("wake_asked") == ""
    wakes = [event["reason"] for event in hub.board.events("swarm") if event["kind"] == "wake"]
    assert wakes == ["The Admin's session starts on claude, as jang asked."]
    hub.desk.ask_wake("jang")  # the session that runs looks now
    assert [item["kind"] for item in hub.board.inbox()] == ["look"]
    hub.crew.executor._processes[WAKE].code = 0
    hub.desk.tick()  # it ended
    hub.board.record_usage("admin", "claude", "admin", usd=5.0, role="admin")  # at its cap of $5
    with pytest.raises(BoardError, match="cap of dollars"):
        hub.desk.ask_wake("jang")


def test_its_inbox_page_shows_the_first_message_of_a_session_that_starts_now_and_marks_nothing_read(hub):
    task = start(hub)
    hub.crew.schedule()
    agent = hub.board.get_task(task)["assignee"]
    route(hub, Actor(agent, "agent"), "POST", "/api/messages", {}, {"to": "admin", "body": "Batch 3 is NaN."})
    shown = route(hub, Actor("viewer", "viewer"), "GET", "/api/admin", {}, {})["briefing"]
    assert shown.startswith("# Goal\nFind the NaN\n\n# The pool\nThe models you may start agents on:\n")
    assert shown.endswith(f"# What came in for you\n[message] #1 from {agent}: Batch 3 is NaN.\nBatch 3 is NaN.")
    assert [item["kind"] for item in hub.desk.news()["items"]] == ["message"]  # still for the session's wait


def test_a_new_session_starts_only_for_what_comes_in_after_one_that_ended_well_and_never_past_the_cap(hub):
    desk = hub.desk
    assert desk.due([])  # the first, at once
    hub.board.set("last_wake", json.dumps({"status": "done"}))
    assert not desk.due([])
    waiting = [{"id": 1}]
    assert desk.due(waiting)
    hub.board.set("last_wake", json.dumps({"status": "error"}))
    hub.board.set("wake_retry", str(time.time() + 60))
    assert not desk.due(waiting) and not desk.due([])
    hub.board.set("wake_retry", "")
    assert desk.due([])  # one that failed starts again
    hub.board.record_usage("admin", "claude", "admin", usd=5.0)
    assert not desk.due(waiting)  # at the cap of dollars


def test_the_first_session_reads_the_goal_the_pool_and_the_caps_and_one_that_starts_again_where_it_stands(hub):
    order = hub.desk.order(hub.config.models["claude"])
    assert (order["model"], order["budget"]) == ("claude", 5.0)  # what is left of its cap
    assert order["compact_tokens"] == 150000  # the config's, as the form gave none
    text = order["briefing"]
    pool = "- m, local\n- small, local\n- claude, Claude, efforts low, medium, high, xhigh, max\nUse the whole pool"
    assert text.startswith(f"# Goal\nFind the NaN\n\n# The pool\nThe models you may start agents on:\n{pool}")
    limits = "An agent takes at most 60 turns, 450000 tokens and 45 minutes for its task, unless you give it others"
    assert f"{limits} as you start it.\n\n# Caps\n" in text  # the config's, which the Admin may change
    assert "# Caps\n[meter] $0.00 of $5 (you $0.00) | 0.00 of 10 GPU-hours |" in text
    assert "Where it stands" not in text
    assert (
        "\n\n# Skills\nThe library has no skill yet: the skill tool writes one, which you give an agent with " in text
    )
    for word in ("planner", "review", "role", "area", "crew", "hire"):
        assert word not in text.lower()  # nothing of how to organize the work
    hub.board.set("compact_tokens", "250000")
    hub.board.set("admin_notes", "Batch 3 first.")
    task = start(hub)
    hub.crew.schedule()
    post = finish(hub, task, title="log(0) in the focal loss")["post"]
    hub.board.log("wake", "hub", "swarm", "The Admin's session starts on claude.")
    again = hub.desk.order(hub.config.models["claude"])
    assert again["compact_tokens"] == 250000
    stands = again["briefing"].split("# Where it stands\n")[1]
    assert stands.startswith("Your session starts again: the board kept what happened.\n\nYour notes:\nBatch 3 first.")
    assert f"#{post} log(0) in the focal loss (find-where-the-loss-turns-nan)" in stands
    came = (
        "# What came in for you\n[conclusion] find-where-the-loss-turns-nan, task t1, done: log(0) in the focal loss "
        f"(#{post})\nChecked."
    )
    assert again["briefing"].endswith(came)
    assert hub.desk.news()["items"] == []  # in its briefing: wait gives what comes after
    hub.desk.handled()  # it ended well
    assert items(hub) == []


def test_an_agent_has_the_skills_its_admin_gives_it_alone_and_its_prompt_says_nothing_of_a_role(
    config_file, tmp_path, monkeypatch, fake_claude
):
    FakeProcess.started = []
    monkeypatch.setattr(executor_module, "popen", FakeProcess)
    found = make_hub(config_file, tmp_path, fake_claude[0])
    try:
        found.board.save_skill("curate-knowledge", "Keep the base tidy.", "Summaries in the template.", "ana")
        found.board.save_skill("latex", "Write LaTeX.", "Build it with latexmk.", "bob")
        assert (
            "- curate-knowledge: Keep the base tidy.\n- latex: Write LaTeX."
            in (found.desk.order(found.config.models["claude"])["briefing"])
        )  # the library, for the Admin to give
        tools = AdminTools(Direct(found, ADMIN))
        task = {"name": "nan-hunter", "title": "Find the NaN", "task": "Find it.", "model": "claude"}
        assert "No skill 'tikz' in the library, which has curate-knowledge, latex." in (
            tools.call("start", json.dumps({**task, "skills": ["latex", "tikz"]}))
        )
        assert tools.call("start", json.dumps({**task, "skills": ["latex", "latex"]})) == (
            "Started nan-hunter on task t1: at most 60 turns, 450000 tokens and 45 minutes, with the skills latex."
        )
        start(found, title="Clamp p", model="claude")  # none: an agent has no skill it was not given
        me = Direct(found, Actor("nan-hunter", "agent")).get("/api/me")
        assert me["skills"] == [
            {"name": "latex", "description": "Write LaTeX.", "instructions": "Build it with latexmk."}
        ]
        assert Direct(found, Actor("clamp-p", "agent")).get("/api/me")["skills"] == []
        budget = found.crew.budget("nan-hunter")
        given = [Skill(**skill) for skill in me["skills"]]
        text = member.preamble("nan-hunter", budget["mode"], given, "Digest", budget)
        assert text.startswith("You are nan-hunter, an agent in a swarm:")
        assert "An Admin started you on your task, and reads your report." in text
        assert "\n\nYour skills\n\nlatex: Write LaTeX.\nBuild it with latexmk.\n\nRules\n1. Follow the Admin's" in text
        assert "Summaries in the template." not in text  # the library's other skill, not given
        assert "Your budget for this task: 450000 tokens and 45 minutes" in text
        for word in ("role", "worker", "split_task", "propose", "review", "finding", "Post each result"):
            assert word not in text  # nothing of a structure or a way of working: the Admin's task says it
        bare = member.preamble("clamp-p", budget["mode"], [], "Digest", budget, internal=["ATLAS Search", "CDS"])
        assert "Your skills" not in bare
        assert "What you read in ATLAS Search and CDS may be for their members alone" in bare
    finally:
        found.board.close()


def test_the_admin_writes_a_skill_into_the_library_and_changes_its_own_alone(hub):
    tools = AdminTools(Direct(hub, ADMIN))
    skill = {"name": "kahan", "description": "Sum floats exactly.", "instructions": "Use math.fsum."}
    assert tools.call("skill", json.dumps(skill)) == "Added skill kahan in the library."
    assert tools.call("skill", json.dumps({**skill, "instructions": "Use math.fsum, never sum."})) == (
        "Changed skill kahan in the library."
    )
    kept = hub.board.skill("kahan")
    assert (kept["author"], kept["instructions"]) == (f"Admin of {hub.swarm}", "Use math.fsum, never sum.")
    hub.board.save_skill("latex", "Write LaTeX.", "Build it with latexmk.", "ana")  # a user's, on the website
    assert tools.call("skill", json.dumps({**skill, "name": "latex"})).endswith(
        "The skill latex is ana's: only they or a master change it."
    )
    assert "Skill name 'a b'" in tools.call("skill", json.dumps({**skill, "name": "a b"}))
    assert tools.call("skill", json.dumps({**skill, "instructions": " "})).endswith(
        "Skill kahan needs a description and instructions."
    )
    with pytest.raises(Forbidden, match="Only the Admin writes a skill here"):
        Direct(hub, Actor(hub.board.get("owner"), "user")).post("/api/skills", skill)


def test_an_agent_says_the_tools_it_has_and_the_agents_list_shows_them_with_its_skills(hub):
    hub.board.save_skill("latex", "Write LaTeX.", "Build it with latexmk.", "ana")
    start(hub, skills=["latex"])
    agent = Direct(hub, Actor("find-where-the-loss-turns-nan", "agent"))
    assert agent.post("/api/me/tools", {"tools": ["Read", "Bash", "post", "report"]}) == {"kept": True}
    listed = {actor["name"]: actor for actor in Direct(hub, ADMIN).get("/api/agents")}
    found = listed["find-where-the-loss-turns-nan"]
    assert (found["skills"], found["tools"]) == (["latex"], ["Read", "Bash", "post", "report"])
    with pytest.raises(BoardError, match="tools is a list of the names of the tools, not 'Read'"):
        agent.post("/api/me/tools", {"tools": "Read"})


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_inbox_page_says_whether_the_admin_waits_or_works_and_what_a_new_session_reads(tmp_path):
    page = SITE.read_text()
    at = page.index("async function viewInbox() {")
    script = tmp_path / "inbox.js"
    script.write_text(
        "\n".join(
            [
                page[page.index("const esc = ") :].split("\n", 1)[0],
                page[at : page.index("\n}\n", at)] + "\n}",
                "const ago = () => 'now'; const linkify = esc; const markdown = esc; const kept = () => '';",
                "let admin = null;",
                "const api = async (path) => path === '/api/inbox' ? [] : admin;",
                "const shown = async (found) => { admin = {last_wake: null, briefing: '# Goal', ...found}; "
                "return viewInbox(); };",
                "(async () => {",
                "  const waits = await shown({awake: true, waits: true});",
                "  const works = await shown({awake: true, waits: false});",
                "  const ended = await shown({awake: false, waits: false});",
                "  process.stdout.write(JSON.stringify({waits, works, ended}));",
                "})();",
            ]
        )
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    pages = json.loads(done.stdout)
    found = {
        name: " ".join(html.split('<div class="meta">')[1].split("</div>")[0].split()) for name, html in pages.items()
    }
    reads = {name: html.split('<summary class="meta">')[1].split("</summary>")[0] for name, html in pages.items()}
    assert set(reads.values()) == {"What a session that starts now reads first"}
    assert '<pre class="body mono"># Goal</pre>' in pages["waits"]  # as /api/admin gives it
    session = "One Claude session for the run, which the hub starts again when something new comes in after it ended"
    assert found["waits"] == f"{session}, <b>waiting</b> for what comes in. None of its sessions has ended yet."
    assert found["works"] == f"{session}, <b>at work now</b>. None of its sessions has ended yet."
    assert found["ended"] == f"{session}. None of its sessions has ended yet."


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_agents_tab_shows_each_agent_with_its_model_and_task_what_it_was_given_and_no_rank_or_score(tmp_path):
    page = SITE.read_text()

    def cut(start, end):
        """Return the page's code from `start` to just before `end`."""
        at = page.index(start)
        return page[at : page.index(end, at)]

    agents = {
        "admin": {"name": "admin", "rank": "admin", "model": None, "status": "active"},
        "jang": {"name": "jang", "rank": "user", "model": None, "status": "active"},
        "nan-hunter": {
            "name": "nan-hunter", "rank": "agent", "model": "claude", "effort": "high", "status": "active", "task": 1,
            "skills": ["latex"], "tools": ["Read", "Bash", "report"],
        },
        "clamper": {
            "name": "clamper", "rank": "agent", "model": "m", "effort": None, "status": "retired", "task": None,
            "skills": [], "tools": [],
        },
    }  # fmt: skip
    tasks = [
        {"id": 1, "assignee": "nan-hunter", "status": "working", "title": "Find the **NaN**", "detail": "Run batch 3."},
        {"id": 2, "assignee": "clamper", "status": "done", "title": "Clamp p", "detail": ""},
    ]
    script = tmp_path / "agents.js"
    script.write_text(
        "\n".join(
            [
                cut("const plain = ", "\n"),
                cut("const esc = ", "\n"),
                cut("function who(name) {", "\n}\n") + "\n}",
                cut("const openKept = ", "\n"),
                cut("function kept(key) {", "\n}\n") + "\n}",
                "const markdown = (text) => `<md>${esc(text)}</md>`;",  # the page's own, which needs its math
                'const token = "secret", state = {};',
                cut("async function viewAgents() {", "async function viewRun("),
                f"const agents = {json.dumps(agents)};",
                f"const api = async (path) => {{ if (path !== '/api/tasks') throw new Error(path); "
                f"return {json.dumps(tasks)}; }};",
                "(async () => {",
                "  process.stdout.write(JSON.stringify({shown: await viewAgents(), who: who('clamper')}));",
                "})();",
            ]
        )
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    found = json.loads(done.stdout)
    shown = found["shown"]
    assert "<th>Name</th><th>Model</th><th>Status</th><th>Task</th>" in shown
    assert shown.count("<tr><td>") == 2 and "#/u/admin" not in shown and "#/u/jang" not in shown  # its agents alone
    given = shown.split('<tr class="agent-given">')
    assert len(given) == 3 and 'data-keep="given:nan-hunter"' in given[1]  # a row under each, which stays open
    assert 'Its task, as the Admin wrote it</div><div class="body md"><md>Run batch 3.</md>' in given[1]
    assert '<a href="/?token=secret#/skills">latex</a>' in given[1]  # in the library, on the front page
    assert '<div class="mono">Read, Bash, report</div>' in given[1]
    assert "<md>Clamp p</md>" in given[2] and "none: the Admin gave it none" in given[2]  # no detail: its title
    assert "not known until its process starts" in given[2]
    assert 'claude <span class="meta">high</span>' in shown and "t1</a> Find the NaN" in shown
    assert 's-working"></span>working' in shown and 's-done"></span>done' in shown and "t2</a> Clamp p" in shown
    for word in ("Rank", "Role", "Score", "member", "pts"):
        assert word not in shown
    assert found["who"] == '<a href="#/u/clamper">clamper</a> <span class="flair">m</span>'  # its model, no role


def test_the_hub_stops_a_session_which_ends_stopped(config_file, tmp_path):
    sleeper = tmp_path / "claude-sleeps"  # a session under way
    sleeper.write_text("#!/bin/sh\ncat > /dev/null\nsleep 60\n")
    sleeper.chmod(0o755)
    hub = make_hub(config_file, tmp_path, sleeper)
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
    """Return a subforum's hub that serves, whose Admin's session runs the fake `claude`, which writes where Claude
    Code compacts to compact.txt, and the file of its arguments.
    """
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: HostState(error="no ssh in tests"))
    command = tmp_path / "claude-env"
    command.write_text(
        f'#!/bin/sh\nprintf %s "$CLAUDE_CODE_AUTO_COMPACT_WINDOW" > {tmp_path / "compact.txt"}\n'
        f'exec {sys.executable} {FAKE_CLAUDE} "$@"\n'
    )
    command.chmod(0o755)
    hub = make_hub(config_file, tmp_path, command, refresh=0.2)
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


def test_the_admin_is_one_claude_session_with_a_shell_its_tools_and_its_compaction(serving, tmp_path):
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
    worker = HubClient(json.loads((hub.directory / "hub.json").read_text())["port"], hub.board.add_actor("w", "agent"))
    worker.post("/api/messages", {"to": "admin", "body": "Batch 3 is NaN."})
    wait_for(lambda: json.loads(hub.board.get("last_wake"))["started"] != last["started"])
    again = (tmp_path / "prompt.txt").read_text()
    assert "# Where it stands\nYour session starts again" in again
    assert again.endswith("# What came in for you\n[message] #1 from w: Batch 3 is NaN.\nBatch 3 is NaN.")
    time.sleep(1.5)  # it ended well: what its briefing showed is read, and starts no more sessions
    assert [event["kind"] for event in hub.board.events("swarm")].count("wake") == 2
    assert hub.board.inbox() == []
    wait_for(lambda: [event["kind"] for event in hub.board.events("swarm")].count("wake-end") == 2)
    sessions = timeline(hub.board, hub.config, hub.desk.awake)["sessions"]  # each with its end, for the timeline
    assert [session["status"] for session in sessions] == ["done", "done"]
    assert sessions[0]["start"] <= sessions[0]["end"] <= sessions[1]["start"] <= sessions[1]["end"]


def test_a_session_may_spend_what_is_left_of_the_cap_and_without_a_cap_has_none(live, tmp_path):
    live.board.record_usage("w", "claude", "claude", usd=0.75)
    live.desk.tick()
    ended(live)
    arguments = json.loads((tmp_path / "arguments.json").read_text())
    assert arguments[arguments.index("--max-budget-usd") + 1] == "4.25"  # what is left of the subforum's $5
    live.board.set("budget_usd", "0")  # no cap
    live.desk.ask_wake("jang")
    live.desk.tick()
    ended(live)
    assert "--max-budget-usd" not in json.loads((tmp_path / "arguments.json").read_text())


def test_a_failed_session_is_tried_again_a_minute_later_then_twice_as_late(live, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_END", "crash")
    live.desk.tick()
    ended(live)
    assert json.loads(live.board.get("last_wake"))["status"] == "error"
    assert live.board.get("admin_handled") == ""
    assert "not logged in" in errors(live)[0]
    assert float(live.board.get("wake_retry")) == pytest.approx(time.time() + WAKE_RETRY, abs=5)
    assert not live.desk.due(live.desk.waiting())  # not at every round
    live.board.set("wake_retry", str(time.time() - 1))
    assert live.desk.due(live.desk.waiting())
    live.desk.tick()
    ended(live)
    assert float(live.board.get("wake_retry")) == pytest.approx(time.time() + 2 * WAKE_RETRY, abs=5)
    live.board.set("wake_failures", "9")
    live.desk.put_off()
    assert float(live.board.get("wake_retry")) == pytest.approx(time.time() + WAKE_RETRY_MAX, abs=5)
    monkeypatch.setenv("FAKE_CLAUDE_END", "success")
    live.board.set("wake_retry", str(time.time() - 1))
    live.desk.tick()
    ended(live)
    assert json.loads(live.board.get("last_wake"))["status"] == "done"
    assert (live.board.get("wake_failures"), live.board.get("wake_retry")) == ("", "")  # one that went well


def test_a_session_at_the_usage_limit_of_its_login_tells_its_runner(live, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_CLAUDE_END", "limit")
    monkeypatch.setenv("TMPDIR", str(tmp_path))  # the scratch its runner gives it
    live.desk.tick()
    ended(live)
    last = json.loads(live.board.get("last_wake"))
    assert last["status"] == "error" and "hit your limit" in last["final"]
    assert "The Claude login met its usage limit" in errors(live)[0]
    assert (told(tmp_path)["window"], told(tmp_path)["resets"]) == ("five_hour", 1800000000)
    assert live.desk.due(live.desk.waiting())  # the next round starts one, on a pledge if need be
    assert live.board.get("wake_retry") == ""


def test_a_session_pays_extra_usage_up_to_what_its_pool_gave_and_its_owners_login_counts_it(
    live, monkeypatch, tmp_path
):
    monkeypatch.setenv("FAKE_CLAUDE_END", "overage")  # its second turn on extra usage: the 5 hours are spent
    monkeypatch.setenv("TMPDIR", str(tmp_path))  # the scratch its runner gives it
    monkeypatch.setattr(live.crew.executor, "where", lambda key: "ann")  # its owner's runner, on their login
    monkeypatch.setenv(EXTRA_VARIABLE, "0")  # the pool gave it nothing to pay on top of the subscription
    live.desk.tick()
    ended(live)
    assert json.loads(live.board.get("last_wake"))["status"] == "error" and told(tmp_path)["extra"] is True
    assert live.desk.due(live.desk.waiting())
    monkeypatch.setenv(EXTRA_VARIABLE, "1")
    live.desk.tick()
    ended(live)
    assert json.loads(live.board.get("last_wake"))["status"] == "done"
    rows = live.board._all("SELECT runner, extra_usd FROM usage WHERE actor = 'admin' ORDER BY id")
    assert [row["runner"] for row in rows] == ["ann", "ann"]  # its own sessions, on its owner's accounts
    assert rows[0]["extra_usd"] == 0 and rows[1]["extra_usd"] == pytest.approx((110 * 1.0 + 20 * 5.0) / 1e6)


def test_an_admin_on_a_local_model_asks_its_owners_endpoint_at_no_price_and_meters_itself_once(
    config_file, tmp_path, monkeypatch
):
    models = {**BASE["models"], "m": {**BASE["models"]["m"], "args": ["-c", "16384", "--parallel", "2"]}}
    config = load_config(config_file(models=models))
    directory = tmp_path / "swarm"
    (directory / "logs").mkdir(parents=True)
    started = {**os.environ, "F9_AI_TOKEN": "t", "F9_AI_API": "http://127.0.0.1:9", "ANTHROPIC_API_KEY": "key"}
    monkeypatch.setattr(os, "environ", dict(started))  # each session is a process of its own: what it sets goes
    seen = {}

    class Session:
        def __init__(self, claude, model, effort, options, before_turn):
            seen.update(model=model, effort=effort, extra=options.extra_usd, leave=options.leave, budget=claude.run_usd)

        def execute(self, run, store):
            seen["env"] = dict(os.environ)
            run.cost_usd, run.extra_usd = 3.0, 1.0  # Claude Code's price of a model it does not know

    monkeypatch.setattr(wake_module, "ClaudeSession", Session)
    monkeypatch.setattr(wake_module, "endpoint_of", lambda found: None)
    order = {"compact_tokens": 150000, "effort": "max", "budget": 0}
    run = Run.new("brief", "full", tmp_path, "prompt")
    with pytest.raises(RuntimeError, match="asks the endpoint of its owner's runner, which serves none"):
        wake_module.session(config, config.models["m"], order, directory, run, RunStore(tmp_path / "runs"), "1")
    monkeypatch.setattr(wake_module, "endpoint_of", lambda found: {"port": 8095, "key": "endpoint-key", "pid": 1})
    wake_module.session(config, config.models["m"], order, directory, run, RunStore(tmp_path / "runs"), "1")
    env = seen["env"]
    assert (env["ANTHROPIC_BASE_URL"], env["ANTHROPIC_AUTH_TOKEN"]) == ("http://127.0.0.1:8095", "endpoint-key")
    assert "ANTHROPIC_API_KEY" not in env and env["ANTHROPIC_MODEL"] == "m"
    assert env["ANTHROPIC_CUSTOM_HEADERS"] == f"{ADMIN_HEADER}: swarm"  # the endpoint leaves its books to it
    assert env[wake_module.COMPACT_VARIABLE] == "8192"  # within one request of its server: 16384 in 2 slots
    assert seen["model"].name == "m" and seen["model"].input_usd == 0 and seen["effort"] == "max"
    assert seen["extra"] is None and seen["leave"] == ["WebSearch"] and seen["budget"] == 0
    assert (run.cost_usd, run.extra_usd) == (0.0, 0.0)  # F9 AI's own models cost nothing
    assert RunStore(tmp_path / "runs").load(run.id).cost_usd == 0.0  # its transcript too
    monkeypatch.setattr(os, "environ", dict(started))
    wake_module.session(
        config, config.models["m"], {**order, "effort": "none"}, directory, run, RunStore(tmp_path), "1"
    )
    assert seen["effort"] is None  # the model's own default, which Claude Code takes none of: the endpoint's then
    seen.clear()
    monkeypatch.setattr(os, "environ", dict(started))
    wake_module.session(config, config.models["claude"], order, directory, run, RunStore(tmp_path / "runs"), "1")
    assert seen["model"] is config.models["claude"] and seen["leave"] == []  # on Claude, as before
    assert seen["env"]["ANTHROPIC_API_KEY"] == "key" and "ANTHROPIC_BASE_URL" not in seen["env"]


def test_a_session_that_met_the_usage_limit_ends_so_for_its_runner(tmp_path, monkeypatch):
    (tmp_path / "logs").mkdir()
    for limited, code in ((True, LIMIT_EXIT), (False, 0)):
        monkeypatch.setattr(
            wake_module, "wake", lambda directory, stamp, said=limited: {"status": "error", "limited": said}
        )
        assert wake_module.main([str(tmp_path), "1"]) == code
        assert json.loads((tmp_path / "logs" / "wake-1-result.json").read_text())["limited"] == limited


def test_a_session_goes_to_a_pledge_of_its_model_when_the_owners_runner_cannot_run_it(live, monkeypatch):
    started = []
    taking = live.crew.executor.start

    def owner_has_no_claude(key, module, args, env, log, model="", owner=False):
        if owner:
            raise RuntimeError("no `claude` command here")
        started.append((key, model))
        return taking(key, module, args, env, log, model=model, owner=owner)

    monkeypatch.setattr(live.crew.executor, "start", owner_has_no_claude)
    monkeypatch.setattr(live.crew.executor, "where", lambda key: "bob")  # whose runner took it, on his pledge
    live.desk.tick()
    assert started == [(WAKE, "claude")] and live.desk._wake is not None and live.desk._wake[2] is False
    ended(live)
    rows = live.board._all("SELECT runner, usd FROM usage WHERE actor = 'admin'")
    assert [row["runner"] for row in rows] == ["bob"] and rows[0]["usd"] > 0  # his pledge paid the session


def test_the_admin_tools_act_through_the_hub_with_its_powers(running):
    hub, admin, directory = running
    tools = AdminTools(admin)
    worker = HubClient(admin.port, hub.board.add_actor("worker-1", "agent"))
    blocker = worker.post("/api/posts", {"type": "blocker", "title": "No data", "body": "@admin"})["id"]
    assert tools.call("read_post", json.dumps({"post": blocker})) == f"#{blocker} [blocker] No data -- worker-1\n@admin"
    assert tools.call("search", json.dumps({"query": "data"})) == f"#{blocker} [blocker] No data (worker-1)"
    assert (
        tools.call("notes", json.dumps({"text": "Check the clamp."})) == "Your notes are saved for your next session."
    )
    assert hub.board.get("admin_notes") == "Check the clamp."
    assert tools.call("notes", json.dumps({"text": "x" * 6001})).startswith("Error: The notes have 6001 characters")
    posted = tools.call("post", json.dumps({"title": "Clamp first"}))
    assert hub.board.get_post(int(posted.removeprefix("Posted #").rstrip(".")))["type"] == "guidance"
    assert tools.call("message", json.dumps({"to": "worker-1", "text": "Where is the data?"})) == "Sent to worker-1."
    assert tools.call("accept", json.dumps({"posts": [blocker], "reason": "ok"})) == (
        f"Error: Post {blocker} is no result of an agent's task."
    )
    assert tools.call("accept", "{").startswith("Error: arguments are not valid JSON")
    assert tools.call("accept", "{}").startswith("Error: wrong arguments for accept")
    assert tools.call("fly", "{}") == "Error: there is no tool fly."
    for path, data in (
        ("/api/notes", {"text": "mine"}),
        ("/api/start", {"name": "x", "title": "x", "task": "x", "model": "m"}),
        ("/api/decide", {"posts": [blocker], "verdict": "accepted", "reason": "x"}),
        ("/api/tasks/1/cancel", {"reason": "x"}),
    ):
        with pytest.raises(HubError, match="Only the Admin"):
            worker.post(path, data)
    viewer = HubClient(admin.port, (directory / "viewer.token").read_text())
    shown = viewer.get("/api/admin")
    assert (shown["awake"], shown["last_wake"]) == (False, None)
    with pytest.raises(HubError, match="Only the Admin, its owner and the viewer"):
        worker.get("/api/admin")
    assert tools.call("stop_swarm", json.dumps({"reason": "done"})) == "The swarm stops. Reply with one line."


def test_a_session_that_leaves_no_result_is_an_error_to_try_again(hub):
    hub.desk.tick()
    assert hub.desk.awake  # its process runs
    hub.desk.tick()
    assert hub.desk.awake and hub.board.get("last_wake") == ""
    hub.crew.executor._processes[WAKE].code = 1
    hub.desk.tick()  # takes it in; the next tries again a minute later
    last = json.loads(hub.board.get("last_wake"))
    assert (last["status"], last["final"]) == ("error", "its process ended with code 1 and left no result")
    assert hub.board.get("admin_handled") == "" and "left no result" in errors(hub)[0]
    assert not hub.desk.awake


def test_a_session_waits_for_the_machine_of_the_swarms_owner(hub, monkeypatch):
    monkeypatch.setattr(hub.crew.executor, "can_run", lambda: False)  # on the daemon: the owner's runner is away
    hub.desk.tick()
    assert not hub.desk.awake and hub.board.get("last_wake") == ""
    assert "wake" not in [event["kind"] for event in hub.board.events("swarm")]


def test_a_session_that_cannot_start_says_why_once_and_tries_again_later_not_at_every_round(hub, monkeypatch):
    tried = []

    def refused(*args, **kwargs):
        tried.append(kwargs.get("owner", False))
        raise RuntimeError("No runner can take a process on claude for the swarm now.")

    monkeypatch.setattr(hub.crew.executor, "start", refused)
    hub.desk.tick()
    hub.desk.tick()
    assert tried == [True, False]  # its owner's runner, then a pledge, once: not at every round
    no_runner = "No runner can take a process on claude for the swarm now."
    said = [f"The Admin cannot start on claude now: {no_runner} Nor on a pledge: {no_runner}"]

    def failed():
        return [event["reason"] for event in hub.board.events("swarm") if event["kind"] == "wake-failed"]

    assert failed() == said
    assert not hub.desk.awake and hub.desk._wake is None
    hub.board.set("wake_retry", str(time.time() - 1))
    hub.desk.tick()
    assert tried == [True, False, True, False] and failed() == said  # said once
    assert float(hub.board.get("wake_retry")) == pytest.approx(time.time() + 2 * WAKE_RETRY, abs=5)


def test_an_admin_on_a_local_model_runs_on_its_owners_runner_alone_with_no_dollars_to_spend(hub, monkeypatch):
    owner = Actor(hub.board.get("owner"), "user")
    route(hub, owner, "POST", "/api/crew/settings", {}, {"admin": {"model": "m"}, "models": ["local"]})
    hub.board.set("budget_usd", "5")
    assert hub.desk.order(hub.config.models["m"])["budget"] == 0  # F9 AI's own model: its session costs none
    assert hub.desk.order(hub.config.models["claude"])["budget"] == 5  # a Claude one spends the cap
    tried = []

    def refused(*args, **kwargs):
        tried.append(kwargs.get("owner", False))
        raise RuntimeError("No runner can take a process on m for the swarm now.")

    monkeypatch.setattr(hub.crew.executor, "start", refused)
    hub.desk.tick()
    assert tried == [True]  # never on a pledge: the endpoint of a runner serves its own user alone
    said = "The Admin cannot start on m now: No runner can take a process on m for the swarm now."
    assert [event["reason"] for event in hub.board.events("swarm") if event["kind"] == "wake-failed"] == [said]


def test_a_subforum_without_a_time_limit_never_closes_by_itself_and_one_with_closes_past_its_limit(hub, monkeypatch):
    started = float(hub.board.get("created"))
    monkeypatch.setattr(lifecycle.time, "time", lambda: started + 30 * 24 * 3600)  # a month on, without a limit
    hub.check_limit()
    assert not hub.stopping
    hub.set_time("jang", 240, 80)
    monkeypatch.setattr(lifecycle.time, "time", lambda: started + (240 + lifecycle.OVER_GRACE - 1) * 60)
    hub.check_limit()
    assert not hub.stopping  # the Admin has OVER_GRACE minutes past the limit to write its report and stop
    hub.board.set("status", "paused")
    monkeypatch.setattr(lifecycle.time, "time", lambda: started + (240 + lifecycle.OVER_GRACE) * 60)
    hub.check_limit()
    assert hub.stopping  # paused or not
    assert any("past its time limit of 240 minutes" in event["reason"] for event in hub.board.events())


def test_the_admin_hears_once_when_it_is_time_to_wrap_up_and_when_the_time_is_up(hub, monkeypatch):
    hub.set_time("jang", 240, 80)
    started = float(hub.board.get("created"))
    found = lifecycle.time_left(hub.board, now=started + 108 * 60)
    assert (found["phase"], round(found["left"]), found["wrap_percent"]) == ("plan", 132, 80.0)
    assert lifecycle.time_left(hub.board, now=started + 210 * 60)["phase"] == "wrap"
    assert lifecycle.time_left(hub.board, now=started + 255 * 60)["phase"] == "over"
    assert "| 0 of 240 minutes |" in meter_text(hub.desk.meter())  # in every meter

    def told_time():
        return [item["subject"] for item in hub.board.inbox() if item["kind"] == "time"]

    hub.check_time()
    assert told_time() == []  # in time: nothing to say
    hub.board.set("created", str(time.time() - 200 * 60))  # 200 of 240 minutes are used
    monkeypatch.setattr(hub, "meter", lambda: None)
    hub.tick()  # each round of the hub checks the time
    hub.check_time()
    assert told_time() == ["80% of the time limit is used: 40 of 240 minutes left."]  # once
    hub.board.set("created", str(time.time() - 250 * 60))
    hub.check_time()
    assert told_time()[-1] == (
        "The time is up: the time limit of 240 minutes is over. Write the final report with write_report now, with "
        "what is done, and stop the swarm; the hub closes it 30 minutes past the limit."
    )
    hub.set_time("jang", 300, None)  # a master gives it more time: the Admin hears of the new limit as of the old
    hub.check_time()
    assert len(told_time()) == 3 and told_time()[-1].startswith("80% of the time limit is used: 50 of 300 minutes")
    with pytest.raises(BoardError, match="must not be negative"):
        hub.set_time("jang", -1, None)


def test_the_form_and_the_page_show_every_subforum_its_timeline_and_its_admins_compaction():
    page = SITE.read_text()
    front = SITE.with_name("front.html").read_text()
    for text in (page, front, SITE.with_name("crew.js").read_text(), SITE.with_name("site.css").read_text()):
        assert "freehand" not in text.lower()  # one kind of subforum
    assert '<a href="#/timeline">Timeline</a>' in page and "timeline: viewTimeline}" in page
    assert "async function viewTimeline()" in web_page("site.html")
    assert 'name="compact_k" type="number" min="100"' in front
    assert 'compact_tokens: Math.round(1000 * Number(field("compact_k").value)) || null' in front
    for gone in ("#/graph", "#/leaders", "#/library", "#/areas"):
        assert gone not in page and gone not in front


TIMELINE_AT = 1_800_000_000.0
TIMELINE = {
    "start": TIMELINE_AT, "now": TIMELINE_AT + 3600, "closed": None, "limit": 0, "usd_cap": 5.0,
    "sessions": [{"start": TIMELINE_AT, "end": TIMELINE_AT + 1200, "status": "done"},
                 {"start": TIMELINE_AT + 1800, "end": None, "status": ""}],
    "lanes": [
        {"task": 1, "title": "Find where the loss turns NaN in batch 3", "agent": "worker-1", "model": "claude",
         "effort": "high", "tier": "claude", "created": TIMELINE_AT + 60, "end": TIMELINE_AT + 1500,
         "runs": [{"start": TIMELINE_AT + 120, "end": TIMELINE_AT + 600},
                  {"start": TIMELINE_AT + 700, "end": TIMELINE_AT + 1500}],
         "status": "done", "report": 5, "outcome": "done", "compactions": [TIMELINE_AT + 900]},
        {"task": 2, "title": "Clamp p", "agent": "worker-2", "model": "m", "effort": "", "tier": "local",
         "created": TIMELINE_AT + 1600, "runs": [{"start": TIMELINE_AT + 1700, "end": None}], "end": None,
         "status": "working", "report": None, "outcome": "", "compactions": []},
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
    assert html.count('class="tl-end"') == 1 and ">✓</text></a>" in html  # done, its report a link
    assert html.count('<circle class="tl-post"') == 2  # the goal and the finding: the report is its end
    assert html.count('class="tl-compact"') == 1 and "compacted its context at" in html
    assert html.count('class="tl-link"') == 2 and html.count('class="tl-message"') == 2
    assert "<b>Batch 3</b>" not in html and "&lt;b&gt;Batch 3&lt;/b&gt; &amp; more" in html
    assert "<title>t1 Find where the loss turns NaN in batch 3</title>t1 Find where the loss turn…</text>" in html
    assert 'href="#/tasks/1"' in html and 'href="#/p/5"' in html and 'class="tl-now"' in html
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
    assert 'class="tl-compact"' not in last
    assert 'class="tl-post"' not in last and 'class="tl-link"' not in last and 'class="tl-message"' not in last
    assert 'class="tl-now"' in last and 'title="Earlier">' in last and 'title="Later" disabled>' in last
    back = found["back"]  # 15 minutes ending just after the first agent's report
    assert "t1 Find where" in back and "t2 Clamp p" not in back and ">✓</text></a>" in back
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
def test_the_crew_editor_picks_the_admins_model_and_the_models_of_its_pool(tmp_path):
    script = tmp_path / "crew.js"
    script.write_text(
        (SITE.parent / "crew.js").read_text()
        + """
const claude = ["low", "high", "max"];
const options = {models: [
  {name: "opus", backend: "claude", efforts: claude, effort: "medium", price: [4, 20]},
  {name: "fable", backend: "claude", efforts: claude, effort: "high", price: [10, 50]},
  {name: "glm", backend: "cern", efforts: ["low", "high"], effort: "high"},
  {name: "gemma", backend: "local", efforts: [], effort: null}],
  suggested: {admin: {model: "fable", effort: null}, models: ["local", {model: "opus", agents: 2}]}};
const saved = [];
function make(settings) {
  const handlers = {};
  const root = {innerHTML: "", isConnected: true, addEventListener: (type, handler) => { handlers[type] = handler; }};
  const onSave = async (crew) => { saved.push(crew); };
  return {root, handlers, editor: CrewEditor.mount(root, options, {settings, editable: true, onSave})};
}
const pick = (handlers, field, value) => handlers.change({target: {dataset: {field}, value, type: "select-one", name: ""}});
const row = (index, field, value, type) => ({target: {dataset: {field}, value, type, name: "",
  closest: () => ({dataset: {index: String(index)}})}});
const click = (handlers, dataset) => handlers.click({target: {closest: () => ({dataset, disabled: false})}});
const steps = [];
const suggested = make(null);
steps.push(suggested.editor.value());
const html = suggested.root.innerHTML;
pick(suggested.handlers, "admin-model", "opus"); steps.push(suggested.editor.value());
pick(suggested.handlers, "admin-effort", "low"); steps.push(suggested.editor.value());
suggested.handlers.change(row(0, "model", "glm", "select-one"));
suggested.handlers.input(row(0, "agents", "3", "number")); steps.push(suggested.editor.value().models);
click(suggested.handlers, {max: ""}); steps.push(suggested.editor.value().models);
const none = make({admin: null, models: ["local"]});
steps.push(none.editor.value());
(async () => {
  await click(none.handlers, {save: ""});
  const refused = none.root.innerHTML;
  pick(none.handlers, "admin-model", "fable");
  await click(none.handlers, {save: ""});
  process.stdout.write(JSON.stringify({steps, html, refused, saved}));
})();
"""
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    found = json.loads(done.stdout)
    assert found["steps"] == [
        {"admin": {"model": "fable", "effort": None}, "models": ["local", {"model": "opus", "agents": 2}]},
        {"admin": {"model": "opus", "effort": None}, "models": ["local", {"model": "opus", "agents": 2}]},
        {"admin": {"model": "opus", "effort": "low"}, "models": ["local", {"model": "opus", "agents": 2}]},
        [{"model": "glm", "agents": 3}, {"model": "opus", "agents": 2}],  # at most 3 agents at once on glm
        ["all"],  # the MAX crew: every model F9 AI has, of which this F9 AI says nothing more
        {"admin": None, "models": ["local"]},
    ]
    assert "Pick the Admin&#39;s model: every crew has an Admin." in found["refused"]  # the daemon refuses it too
    assert found["saved"] == [{"admin": {"model": "fable", "effort": None}, "models": ["local"]}]
    html = found["html"]
    admin = html[html.index("<h3>Admin</h3>") :]
    assert admin.index(">gemma") < admin.index(">opus") < admin.index(">fable") < admin.index(">glm")  # by kind, price
    assert ">local" not in admin  # a model, not the pool's group of them
    assert '<div class="crew-row crew-head"><span>Model</span><span>At most</span><span>Effort</span>' in html
    assert 'data-index="0"' in html and "+ Add a model" in html and "data-max" in html
    assert "The Admin starts agents on these models for the tasks it writes, at most as many at once" in html
