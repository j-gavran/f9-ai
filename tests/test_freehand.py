import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from test_crew import FakeProcess, end_processes, finish
from test_daemon import repository, runner, swarm  # noqa: F401  the fixtures
from test_site import SITE
from test_teamwork import Direct

from f9_ai.compute import hosts
from f9_ai.compute.hosts import HostState
from f9_ai.config import load_config
from f9_ai.swarm import executor as executor_module
from f9_ai.swarm import freehand as freehand_module
from f9_ai.swarm import lifecycle, member
from f9_ai.swarm.admin import order_file, result_file, write_private
from f9_ai.swarm.board import Board, BoardError
from f9_ai.swarm.client import HubClient
from f9_ai.swarm.crew import SKILL_TOOLS
from f9_ai.swarm.freehand import PROMPT, TOOLS, FreehandDesk, FreehandTools, meter_text
from f9_ai.swarm.hub import Forbidden, Hub, route
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.roles import spec_of
from f9_ai.swarm.tools import FREEHAND_NONE, board_tools

ADMIN = Actor("admin", "admin")
FAKE_CLAUDE = Path(__file__).with_name("fake_claude.py")
CREW = {"admin": {"models": ["claude"]}, "models": ["all"]}  # as the website gives a freehand subforum


def make_freehand(config_file, tmp_path, command, **swarm_settings):
    """Return the hub of a freehand subforum, not serving, running with its goal: its Admin on Claude, which runs as
    `command`, and a quota of every model.
    """
    path = config_file(
        roles={"worker": {"mode": "read"}},
        crew=CREW,
        claude={"command": str(command), "run_usd": 0.5},
        swarm={"dir": str(tmp_path / "swarms"), **swarm_settings},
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
    """Start an agent on a task as the Admin, and return the task."""
    task = "Run batch 3 and report the first step whose loss is NaN."
    return Direct(hub, ADMIN).post("/api/start", {"title": title, "task": task, "model": model, **fields})["task"]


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
    assert (agent, task["status"], task["kind"], task["role"]) == ("worker-1", "assigned", "work", "worker")
    assert task["detail"] == "Run batch 3 and report the first step whose loss is NaN."
    assert free.board.inbox("admin") == []  # nor did the goal ask it to hire a crew
    free.crew.schedule()
    assert free.board.get_task(task_id)["status"] == "working"
    free.retire_done()
    assert free.board.actor(agent)["status"] != "retired"  # at work
    post = finish(free, task_id, title="log(0) in the focal loss")["post"]
    assert (free.board.get_post(post)["type"], free.board.get_task(task_id)["status"]) == ("conclusion", "done")
    assert items(free) == [("conclusion", post)]  # no review first: the Admin reads it
    assert "worker-1, task t1, done: log(0) in the focal loss" in free.board.inbox("admin")[0]["subject"]
    free.tick()  # and the Admin's session starts, for what came in
    assert free.board.actor(agent)["status"] == "retired"
    assert start(free, title="Clamp p") == 2 and free.board.get_task(2)["assignee"] == "worker-2"  # a new agent


def test_only_the_admin_of_a_freehand_subforum_starts_agents_on_a_model_of_its_pool(free, tmp_path):
    with pytest.raises(Forbidden, match="Only the Admin starts agents"):
        route(free, Actor("viewer", "viewer"), "POST", "/api/start", {}, {"title": "x", "task": "y", "model": "m"})
    for wrong, why in (
        ({"title": ""}, "Give the task a title"), ({"task": " "}, "Give the task a title"),
        ({"title": "x" * (free.settings.title_chars + 1)}, "characters, the limit is"),
        ({"model": "gpt"}, "There is no model gpt"), ({"model": "m", "effort": "max"}, "does not suit m"),
    ):  # fmt: skip
        with pytest.raises(BoardError, match=why):
            Direct(free, ADMIN).post(
                "/api/start", {"title": "Clamp p", "task": "Clamp it.", "model": "claude", **wrong}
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


def test_the_admin_waits_for_what_comes_in_reads_it_whole_and_every_answer_ends_with_the_meter(free, monkeypatch):
    monkeypatch.setattr(freehand_module, "WAIT_POLL", 0.05)
    tools = FreehandTools(Direct(free, ADMIN))
    assert list(TOOLS) == [schema["function"]["name"] for schema in tools.schemas()]
    nothing = tools.call("wait", json.dumps({"seconds": 1}))
    assert nothing.startswith("Nothing new, and no agent works.\n\n[meter] $0.00 of $5 | 0.00 of 10 GPU-hours | 0")
    assert nothing.endswith("0 agent(s) at work | free now: every model of the pool.")  # its own accounts: all
    started = tools.call("start", json.dumps({"title": "Find the NaN", "task": "Find it.", "model": "claude"}))
    assert started.startswith("Started worker-1 on task t1.\n\n[meter]")
    free.crew.schedule()
    assert tools.call("wait", json.dumps({"seconds": 0.2})).startswith("Nothing new in 0 s: 1 agent(s) work.")
    long = "The loss turns NaN at step 312, where p is 0 and log(p) is -inf. " * 8
    route(free, Actor("worker-1", "member"), "POST", "/api/messages", {}, {"to": "admin", "body": long})
    heard = tools.call("wait", json.dumps({"seconds": 600}))
    assert heard.startswith("[message] #1 from worker-1: The loss turns NaN")
    assert long.strip() in heard  # whole, not the item's excerpt
    assert "1 agent(s) at work (claude 1)" in heard
    assert free.board.inbox("admin") == [] and float(free.board.get("admin_handled")) > 0  # read: closed
    assert tools.call("wait", json.dumps({"seconds": 601})).startswith(
        "Error: Wait more than 0 and at most 600 seconds, not 601.\n\n[meter]"
    )
    assert tools.call("agents", "{}").startswith("task t1 p2 work working worker-1 [worker]: Find the NaN")
    assert tools.call("stop_agent", json.dumps({"task": "t1", "reason": "Not needed"})).startswith("Cancelled task t1.")
    assert tools.call("fly", "{}") == "Error: there is no tool fly."
    with pytest.raises(Forbidden, match="Only the Admin of a freehand subforum"):
        route(free, Actor("worker-1", "member"), "GET", "/api/meter", {}, {})


def test_the_meter_says_what_is_spent_of_the_caps_and_what_is_free():
    found = {
        "usd": 1.234, "usd_cap": 5.0, "gpu_hours": 0.5, "gpu_cap": 0.0, "minutes": 42.4, "limit": 300.0,
        "status": "paused", "working": {"m": 2, "claude": 1}, "free": {"m": 0, "small": 1, "claude": 3},
    }  # fmt: skip
    assert meter_text(found) == (
        "[meter] $1.23 of $5 | 0.50 GPU-hours | 42 of 300 minutes | 3 agent(s) at work (claude 1, m 2) | free now: "
        "claude 3, small 1. The swarm is paused at a cap."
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
    with pytest.raises(BoardError, match="no Claude Code takes its seat"):
        desk.seat("ann", True)


def test_the_first_session_reads_the_goal_the_pool_and_the_caps_and_one_that_starts_again_where_it_stands(free):
    order = free.desk.order(free.config.models["claude"])
    assert (order["model"], order["budget"], order["freehand"]) == ("claude", 5.0, True)  # what is left of its cap
    assert order["compact_tokens"] == 400000  # the config's, as the form gave none
    text = order["briefing"]
    pool = "- m\n- small\n- claude, efforts low, medium, high, xhigh, max\n\n# Caps\n"
    assert text.startswith(f"# Goal\nFind the NaN\n\n# The pool\nThe models you may start agents on:\n{pool}")
    assert "# Caps\n[meter] $0.00 of $5 | 0.00 of 10 GPU-hours |" in text and "Where it stands" not in text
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
    assert f"#{post} log(0) in the focal loss (worker-1)" in stands
    came = f"# What came in for you\n[conclusion] worker-1, task t1, done: log(0) in the focal loss (#{post})\nChecked."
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


def test_a_freehand_subforum_opens_from_the_website_with_its_compaction(swarm, runner, tmp_path):  # noqa: F811
    daemon, _, url = swarm
    options = httpx.get(f"{url}/api/new", params={"token": runner.token}).json()
    assert options["compact_tokens"] == 400000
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
        ({"seat": True}, "your Claude Code takes no seat"),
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


def test_the_form_has_the_freehand_tick_and_the_crew_editor_a_freehand_mode():
    page = SITE.read_text()
    assert 'for (const tab of ["#/forums", "#/graph", "#/leaders"]) {' in page
    assert 'document.querySelector(`#tabs a[href="${tab}"]`).hidden = state.freehand;' in page
    assert 'document.getElementById("round").hidden = state.freehand;' in page
    assert ".pill[hidden] { display: none; }" in SITE.with_name("site.css").read_text()
    front = SITE.with_name("front.html").read_text()
    assert 'name="freehand"> Freehand: its Admin runs it as one session</label>' in front
    assert 'name="compact_k" type="number" min="100"' in front and 'id="freehand-compact"${given.freehand' in front
    assert 'compact_tokens: field("freehand").checked ? Math.round(1000 * Number(field("compact_k").value))' in front
    assert "editor.setFreehand(freehand.checked);" in front
    assert "${forum.freehand ? ' <span class=\"pill\">freehand</span>'" in front
    assert "${item.freehand ? ' <span class=\"pill\">freehand</span>'" in front


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to run the page's script")
def test_the_crew_editor_of_a_freehand_subforum_picks_the_admins_claude_model_alone(tmp_path):
    script = tmp_path / "crew.js"
    script.write_text(
        (SITE.parent / "crew.js").read_text()
        + """
const handlers = {};
const root = {innerHTML: "", isConnected: true, addEventListener: (type, handler) => { handlers[type] = handler; }};
const claude = ["low", "high", "max"];
const options = {roles: [{name: "worker", kinds: ["work"]}], specialists: [], models: [
  {name: "opus", backend: "claude", efforts: claude, effort: "medium", price: [4, 20]},
  {name: "fable", backend: "claude", efforts: claude, effort: "high", price: [10, 50]},
  {name: "glm", backend: "cern", efforts: ["low", "high"], effort: "high"},
  {name: "gemma", backend: "local", efforts: [], effort: null}],
  suggested: {mode: "quota", admin: {models: ["gemma", "glm"], effort: null}, agents: [], models: [{model: "local"}]}};
const editor = CrewEditor.mount(root, options, {settings: null, editable: true});
const pick = (field, value) => handlers.change({target: {dataset: {field}, value, type: "select-one", name: ""}});
const steps = [];
editor.setFreehand(true); steps.push(editor.value());
const html = root.innerHTML;
pick("admin-model", "opus"); steps.push(editor.value());
pick("admin-effort", "low"); steps.push(editor.value());
editor.setFreehand(false); steps.push(editor.value().mode);
process.stdout.write(JSON.stringify({steps, html}));
"""
    )
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, check=True, timeout=60)
    found = json.loads(done.stdout)
    quota = {"mode": "quota", "agents": [], "models": ["all"]}
    assert found["steps"] == [
        {**quota, "admin": {"models": ["fable"], "efforts": {}}},  # the most expensive Claude model, for a local one
        {**quota, "admin": {"models": ["opus"], "efforts": {}}},
        {**quota, "admin": {"models": ["opus"], "efforts": {"opus": "low"}}},
        "quota",
    ]
    html = found["html"]
    assert "<option>fable</option>" in html or ">fable" in html
    assert "glm" not in html and "gemma" not in html and 'data-field="admin-high"' not in html
    assert "Freehand: its Admin starts agents on every model of F9 AI" in html
