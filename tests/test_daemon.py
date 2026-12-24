"""One swarm for every user: the daemon holds the board and a hub per subforum, the runners run the work."""

import datetime as dt
import getpass
import json
import logging
import os
import re
import shutil
import signal
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from test_crew import FakeProcess, make_swarm

from f9_ai.atlas.search import AtlasConfig
from f9_ai.cds import CdsConfig
from f9_ai.cern.gateway import CernModel, GatewayError
from f9_ai.cli import daemon as cli_daemon
from f9_ai.cli import main as cli
from f9_ai.compute import hosts
from f9_ai.compute.hosts import HostState
from f9_ai.config import load_config
from f9_ai.gitlab import GitLabConfig
from f9_ai.indico import IndicoConfig
from f9_ai.swarm import branches, forums
from f9_ai.swarm import daemon as daemon_module
from f9_ai.swarm import executor as executor_module
from f9_ai.swarm import runner as runner_module
from f9_ai.swarm.admin import meter_text
from f9_ai.swarm.board import BoardError
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.daemon import Swarm
from f9_ai.swarm.lifecycle import time_left
from f9_ai.swarm.link import FORUM_HEADER, DaemonConfig, DaemonLink, ask
from f9_ai.swarm.mcp import Session
from f9_ai.swarm.pool import (
    GONE,
    MAX_BUDGET,
    RERANK,
    Pool,
    check_budget,
    check_pledge,
    load_budget,
    pledge_text,
    state_to_json,
)
from f9_ai.swarm.powers import Actor
from f9_ai.swarm.runner import Runner

ME = getpass.getuser()
CLAUDE = SimpleNamespace(backend="claude", family="c")  # a Claude model, as the pool tells one
OPUS = SimpleNamespace(backend="claude", family="opus")  # and another
CREW = {"admin": {"model": "claude"}, "models": ["local", "claude"]}  # its Admin starts agents on every model


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for(check, seconds=10.0):
    """Wait until `check()` is true, and fail after `seconds`."""
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("timed out")
        time.sleep(0.05)


def repository(path: Path) -> Path:
    """Make a git repository with one commit in `path`."""
    path.mkdir(parents=True)
    git = ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / "calc.py").write_text("x = 1\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "Start"], check=True)
    return path


@pytest.fixture
def swarm(config_file, tmp_path, monkeypatch, fake_claude):
    """Return a running daemon, its config and the URL of its API, with the probes of the hosts failing."""
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: HostState(error="no ssh in tests"))
    monkeypatch.setattr(daemon_module, "prepare_shared", lambda: None)
    monkeypatch.setattr(executor_module, "popen", FakeProcess)
    # What the website shows every user is made anew at each request, as a test reads it right after a change.
    monkeypatch.setattr(daemon_module, "FRONT_SECONDS", 0.0)
    monkeypatch.setattr(daemon_module, "COSTS_SECONDS", 0.0)
    login = tmp_path / "claude-login"  # a Claude login for the runners' readiness, never the real one
    login.mkdir()
    (login / ".credentials.json").write_text("{}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(login))
    FakeProcess.started = []
    home = Path(tempfile.mkdtemp(prefix="f9d", dir="/tmp"))  # short: a socket's path has at most 107 characters
    (tmp_path / "forums").mkdir()
    port = free_port()
    command, _ = fake_claude
    path = config_file(
        claude={"command": str(command)},
        swarm={"dir": str(tmp_path / "swarms"), "refresh": 0.1},
        cern={"private_dir": str(tmp_path / "private")},
        daemon={"host": socket.gethostname(), "dir": str(home), "port": port, "forums": str(tmp_path / "forums"),
                "poll_seconds": 1, "masters": []},  # no master but in the tests of the masters
    )  # fmt: skip
    config = load_config(path)
    daemon = Swarm(config, path)
    thread = threading.Thread(target=daemon.run, daemon=True)
    thread.start()
    wait_for(lambda: (home / "daemon.json").exists() and (home / "login.sock").exists())  # its logins: a thread
    yield daemon, config, f"http://127.0.0.1:{port}"
    daemon.stop()
    thread.join(timeout=10)
    shutil.rmtree(home, ignore_errors=True)


def sign_in(daemon: Swarm) -> str:
    """Return the token of the user running the tests, from the login socket."""
    return json.loads(ask(daemon.directory / "login.sock"))["token"]


def join(
    daemon: Swarm, config, token: str, workdir: Path | None, goal: str = "Find the NaN", crew=CREW, **settings
) -> str:  # fmt: skip
    """Open a subforum for `goal` with the user of `token`, on `workdir` or without a folder, its folder made as their
    runner makes it, and pick its `crew` on its website, unless it is None. The test plays its Admin: the hub wakes
    none.
    """
    words = "-".join(re.findall(r"[a-z0-9]+", goal.lower()))[:40].strip("-")
    forum = f"f-{words}-{len(daemon.board.forums())}"  # unique among the test's subforums
    forums.make_folder(daemon.forums / forum, workdir, config.files)
    url = f"http://127.0.0.1:{config.daemon.port}"
    daemon.join(daemon.user(token), {"forum": forum, "goal": goal, "source": str(workdir or ""), **settings})
    daemon.board.scope(forum).set("wake_retry", str(time.time() + 86400))  # the test plays its Admin: none wakes
    if crew is not None:
        answer = httpx.post(f"{url}/f/{forum}/api/crew/settings", params={"token": token}, json=crew)
        assert answer.status_code == 200, answer.text
    return forum


def start_agent(hub, title: str = "Find the NaN", name: str = "worker-1", model: str = "claude") -> int:
    """Start an agent of subforum `hub` on a task, as its Admin does, and return the task."""
    data = {"name": name, "title": title, "task": f"{title}.", "model": model}
    return int(hub.start_agent(Actor("admin", "admin"), data)["task"])


def admin_of(daemon: Swarm, url: str, forum: str) -> HubClient:
    """Return a client of subforum `forum` as its Admin, by the Admin's own token, as its wakes have it."""
    return HubClient(0, daemon.board.scope(forum).token("admin"), base=url)


@pytest.fixture
def runner(swarm):
    """Return a runner of the user running the tests, who pledges half the week of their Claude subscription, running
    in a thread; the masters' budget gives Claude two agents at once.
    """
    daemon, config, url = swarm
    token = sign_in(daemon)
    daemon.board.set_pledge(ME, 50.0, False)
    daemon.pool.set_budget({"claude": 2})
    link = DaemonLink(config.daemon, [], config.state_dir, base=url)
    running = Runner(config, link, token)
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    wait_for(lambda: daemon.pool.runners)
    yield running
    running.stop()
    thread.join(timeout=10)


def test_a_user_signs_in_by_the_login_socket(swarm):
    daemon, config, url = swarm
    health = DaemonLink(config.daemon, [], config.state_dir, base=url).call("GET", "/health", "")  # no token: no header
    assert health["ok"] and health["forums"] == 0
    first = json.loads(ask(daemon.directory / "login.sock"))
    assert first["user"] == ME
    assert json.loads(ask(daemon.directory / "login.sock"))["token"] == first["token"]
    assert daemon.board.user_of(first["token"]) == ME


def test_a_user_opens_a_subforum_whose_admin_is_the_hubs(swarm, tmp_path):
    daemon, config, url = swarm
    token = sign_in(daemon)
    forum = join(daemon, config, token, repository(tmp_path / "proj"))
    board = daemon.board.scope(forum)
    assert board.get("owner") == ME and board.get("status") == "running" and board.get("run_on") == "any"
    assert board.get("workdir") == str(daemon.forums / forum / "repo") and board.get("source") == str(tmp_path / "proj")
    repo = daemon.forums / forum / "repo"
    shared = subprocess.run(["git", "-C", str(repo), "config", "core.sharedRepository"], capture_output=True, text=True)
    assert shared.stdout.strip() == "group"  # every runner's user writes in the copy
    assert (repo / ".git" / "objects").stat().st_mode & 0o2070 == 0o2070
    goal = board.get_post(int(board.get("goal_post")))
    assert (
        goal["body"] == "Find the NaN" and goal["topics"] == [] and board.get("topics") == ""
    )  # its posts have theirs
    assert {actor["name"] for actor in board.actors()} == {"admin", ME}
    assert forum in daemon.hubs
    # Its owner is its user, from a terminal as on the website: its Admin is the hub's alone, by its own token.
    owner = HubClient(0, token, base=url, headers={FORUM_HEADER: forum, "X-F9-As": "admin"})  # asks in vain
    assert owner.get("/api/me")["rank"] == "user"
    assert owner.post("/api/posts", {"type": "question", "title": "Start with the loss?"})["id"]
    assert httpx.get(f"{url}/f/{forum}/api/me", params={"token": token}).json()["rank"] == "user"
    assert admin_of(daemon, url, forum).get("/api/me")["rank"] == "admin"
    with pytest.raises(BoardError, match="already, or was"):
        daemon.join(ME, {"forum": forum, "goal": "Again"})
    gone = httpx.post(f"{url}/join", params={"token": token}, json={"forum": "other", "goal": "Again"})
    assert gone.status_code == 404  # a subforum opens on the website alone


def test_others_read_a_subforum_and_its_owner_alone_writes_and_acts_in_it(swarm, tmp_path):
    daemon, config, url = swarm
    mine = sign_in(daemon)
    theirs = daemon.board.user_token("bob")
    forum = join(daemon, config, theirs, repository(tmp_path / "proj"))
    reader = httpx.get(f"{url}/f/{forum}/api/state", params={"token": mine})
    assert reader.status_code == 200 and reader.json()["owner"] == "bob"
    refused = httpx.post(f"{url}/f/{forum}/api/posts", params={"token": mine}, json={"type": "question", "title": "Hi"})
    assert refused.status_code == 403
    allowed = httpx.post(
        f"{url}/f/{forum}/api/posts", params={"token": theirs}, json={"type": "question", "title": "Hi"}
    )
    assert allowed.status_code == 200
    stranger = HubClient(0, mine, base=url, headers={FORUM_HEADER: forum})  # in another's subforum: a reader
    assert stranger.get("/api/me")["rank"] == "viewer"
    with pytest.raises(HubError, match="may not post"):
        stranger.post("/api/posts", {"type": "question", "title": "Hi"})
    page = httpx.get(f"{url}/f/{forum}/")
    assert page.status_code == 200 and f'const BASE = "/f/{forum}";' in page.text and "{{style}}" not in page.text
    assert httpx.get(f"{url}/api/front", params={"token": "nope"}).status_code == 403


def test_a_slow_request_is_logged_with_its_path_and_never_its_token(swarm, monkeypatch, caplog):
    daemon, _, url = swarm
    token = daemon.board.user_token(ME)
    monkeypatch.setattr(daemon_module, "SLOW_SECONDS", 3600.0)
    assert httpx.get(f"{url}/api/front", params={"token": token}).status_code == 200
    assert "GET /api/front took" not in caplog.text  # a quick one is not
    monkeypatch.setattr(daemon_module, "SLOW_SECONDS", 0.0)
    assert httpx.get(f"{url}/api/front", params={"token": token}).status_code == 200
    assert "GET /api/front took " in caplog.text and token not in caplog.text
    caplog.clear()
    hello = {"user": ME, "host": "pc", "ready": {}, "cern_ends": 0}
    runner = httpx.post(f"{url}/runner/hello", params={"token": token}, json=hello).json()["runner"]
    assert httpx.post(f"{url}/runner/poll", params={"token": runner}, json={"wait": 0}).status_code == 200
    assert "/runner/poll" not in caplog.text  # a runner's poll waits for work on purpose


def test_a_runner_runs_the_tasks_of_a_subforum_on_its_pledge(swarm, runner, tmp_path):
    daemon, config, _ = swarm
    forum = join(daemon, config, runner.token, repository(tmp_path / "proj"))
    hub = daemon.hubs[forum]
    task = start_agent(hub)
    wait_for(lambda: FakeProcess.started)
    process = FakeProcess.started[-1]
    assert process.command[-4:] == [str(daemon.forums / forum), str(task), "claude", str(daemon.config_file)]
    assert process.env["F9_AI_API"] == runner.api and "F9_AI_SANDBOX" not in process.env
    assert process.env["TMPDIR"].startswith(f"/tmp/f9-ai-{ME}/scratch/")
    assert hub.board.get_task(task)["status"] == "working"
    assert daemon.pool.where(forum, f"t{task}") == ME
    # The agent reaches the API through the runner.
    worker = HubClient(0, process.env["F9_AI_TOKEN"], base=runner.api)
    assert worker.get("/api/me")["name"] == hub.board.get_task(task)["assignee"]
    process.code = 1  # it dies before it reports
    wait_for(lambda: hub.board.get_task(task)["attempts"] == 2)  # its agent runs it again


def test_the_tasks_of_another_users_subforum_run_sandboxed(swarm, runner, tmp_path):
    daemon, config, _ = swarm
    forum = join(daemon, config, daemon.board.user_token("bob"), repository(tmp_path / "proj"))
    hub = daemon.hubs[forum]
    start_agent(hub)
    wait_for(lambda: FakeProcess.started)
    assert FakeProcess.started[-1].env["F9_AI_SANDBOX"] == str(daemon.forums / forum)
    assert FakeProcess.started[-1].env["F9_AI_HIDE"] == str(config.cern.private())  # wherever it is


def test_the_agents_of_a_subforum_without_a_folder_run_sandboxed_on_its_owners_runner_too(swarm, runner, tmp_path):
    daemon, config, _ = swarm
    forum = join(daemon, config, runner.token, None, goal="Digest the new papers")  # a repository of its own
    hub = daemon.hubs[forum]
    task = start_agent(hub, "Digest the new papers")
    wait_for(lambda: FakeProcess.started)
    assert daemon.pool.where(forum, f"t{task}") == ME  # its owner's runner: sandboxed all the same
    assert FakeProcess.started[-1].env["F9_AI_SANDBOX"] == str(daemon.forums / forum)
    assert FakeProcess.started[-1].env["F9_AI_HIDE"] == str(config.cern.private())
    # The Admin's wake, on its owner's account, has the Admin's tools alone: unconfined, as in any subforum.
    hub.crew.executor.start("wake", "f9_ai.swarm.wake", [], {}, tmp_path / "wake.log", model="claude", owner=True)
    wait_for(lambda: len(FakeProcess.started) == 2)
    assert "F9_AI_SANDBOX" not in FakeProcess.started[-1].env


def test_a_subforum_that_runs_on_its_owners_runner_waits_for_it(swarm, runner, tmp_path):
    daemon, config, _ = swarm
    forum = join(daemon, config, daemon.board.user_token("bob"), repository(tmp_path / "proj"), run_on="owner")
    hub = daemon.hubs[forum]
    task = start_agent(hub)
    time.sleep(0.5)
    assert FakeProcess.started == [] and hub.board.get_task(task)["status"] == "assigned"
    assert [event for event in hub.board.events() if event["kind"] == "retry"] == []  # the pool refused, no start
    assert not hub.crew.executor.can_run()  # bob runs no runner: his checks wait too


def test_the_front_page_draws_what_the_swarm_does_now(swarm, runner, tmp_path):
    daemon, config, url = swarm
    forum = join(daemon, config, runner.token, repository(tmp_path / "a"), goal="Find the NaN")
    hub = daemon.hubs[forum]
    task = start_agent(hub)
    hub.crew.hire("admin", "worker-2", "claude")  # started, its task not given yet
    names = ["worker-1", "worker-2"]
    wait_for(lambda: FakeProcess.started)
    board = daemon.board.scope(forum)
    board.record_usage("w1", "m", "local", input_tokens=900, output_tokens=100, role="worker", requests=3)
    agent = daemon.subagents.start(
        ME, {"task": "Read the papers.", "model": "claude", "mode": "none", "client": "VS Code"}
    )
    daemon.board.keep_session("0123456789abcdef", ME, "mcp", "VS Code", calls=2)
    found = httpx.get(f"{url}/api/activity", params={"token": runner.token}).json()
    [mine] = found["forums"]
    working = hub.board.get_task(task)["assignee"]
    assert {(agent["name"], agent["working"]) for agent in mine["crew"]} == {(name, name == working) for name in names}
    assert {agent["tier"] for agent in mine["crew"]} == {"claude"} and not mine["admin_awake"]  # idle ones too
    assert mine["tasks"] == {"working": 1} and mine["time"]["phase"] == "none"
    assert found["today"]["tokens"]["local"] == 1000 and found["today"]["requests"] == 3
    assert [(job["forum"], job["what"], job["tier"]) for job in found["running"]] == [
        (forum, "task", "claude"), (f"~{ME}", "agent", "claude")
    ]  # fmt: skip  # what runs now, in every subforum and without a board
    [subagent] = found["subagents"]
    assert (subagent["user"], subagent["client"], subagent["status"]) == (ME, "VS Code", "running") == (
        ME, agent["client"], agent["status"]
    )  # fmt: skip
    assert [(session["user"], session["client"], session["calls"]) for session in found["sessions"]] == [
        (ME, "VS Code", 2)
    ]
    [claude] = [row for row in found["models"] if row["model"] == "claude"]
    assert (claude["tier"], claude["capacity"], claude["running"]) == ("claude", 2, 2)  # its waiting: a wake, by timing
    assert [found_runner["user"] for found_runner in found["runners"]] == [ME]
    assert httpx.get(f"{url}/api/activity", params={"token": "nope"}).status_code == 403
    page = httpx.get(f"{url}/").text
    assert "async function viewHome()" in page and "return viewHome();" in page  # the home page of the website
    assert (
        '<a href="#/" data-view="">Home</a><a href="#/knowledge"' in page and "#/posts" not in page
    )  # no posts of all


def test_how_busy_each_model_is_leaves_out_a_local_model_the_masters_budget_stops(swarm, monkeypatch):
    daemon, _, _ = swarm
    monkeypatch.setattr(daemon_module, "capacity_of", lambda model, report, out, skip: 2)  # two slots, up or free
    assert {row["model"]: row["capacity"] for row in daemon.loads() if row["tier"] == "local"} == {"m": 2, "small": 2}
    daemon.pool.set_budget({"m": 0, "small": 1})  # the masters keep the crews on small, an agent at a time
    assert {row["model"]: row["capacity"] for row in daemon.loads() if row["tier"] == "local"} == {"small": 1}


def test_the_front_page_draws_the_history_of_any_range(swarm, runner, tmp_path):
    daemon, config, url = swarm
    forum = join(daemon, config, runner.token, repository(tmp_path / "a"), goal="Find the NaN")
    board = daemon.board.scope(forum)
    own = daemon.board.scope(f"~{ME}")
    board.record_usage("w1", "m", "local", input_tokens=900, output_tokens=100, role="worker", requests=3)
    board.record_usage(
        "w2", "claude", "claude", input_tokens=50, cached_tokens=40, output_tokens=10, usd=0.25, requests=1
    )
    board.record_usage("admin", "gone-model", "admin", output_tokens=7)  # a model no longer in the config
    board.record_usage("admin", "claude", "admin", output_tokens=3)  # as an Admin's is kept: the same model as w2's
    own.record_usage(ME, "m", "local", input_tokens=20, role="session", client="VS Code", requests=1)
    board.record_gpu("pc01", 7200.0, True, 80, 200.0)
    own.record_gpu("m", 3600.0, True, None, 100.0)  # your subagents and chats on the GPU pcs
    board.update_task(board.add_task("Fix it", "", "w1"), status="done")
    board.update_task(board.add_task("Break it", "", "w2"), status="failed")
    board.add_task("Still at work", "", "w3")  # neither done nor failed: not counted
    post = board.post("w1", "conclusion", "It was the fp16 softmax", task=1)
    board.set_verdict(post, "accepted")
    board.record_tools("w1", {"read_file": 3, "post": 1, "aos_search": 1}, "board")
    board.record_tools("w2", {"swarm/post": 2, "atlas/aos_search": 2}, "board")  # as the board kept a Claude agent's
    board.record_tools("admin", {"admin/search": 1, "admin/accept": 1}, "board")  # and the Admin's, at first
    own.record_tools(ME, {"knowledge_search": 2}, "mcp", "VS Code")
    bob = {"mcp__f9-ai__indico_search": 3, "knowledge_search": 1}  # as Claude Code names a tool of an MCP server
    daemon.board.scope("~bob").record_tools("bob", bob, "mcp", "Claude Code")
    own.record_tools(ME, {"read_file": 2}, "session", "f9-ai run")  # as your runner's endpoint counted them
    now = time.time()
    daemon.board.keep_subagent({"id": "a1", "user": ME, "model": "claude", "mode": "none", "client": "VS Code",
                                "runner": ME, "status": "failed", "created": now, "started": now, "ended": now,
                                "files": 2})  # fmt: skip
    daemon.board.keep_subagent({"id": "a2", "user": ME, "model": "m", "mode": "none", "client": "VS Code",
                                "runner": ME, "status": "done", "created": now - 5 * 86400, "started": now - 5 * 86400,
                                "ended": now, "files": 0})  # fmt: skip  # started days ago, done today
    daemon.board.keep_session("0123456789abcdef", ME, "mcp", "VS Code", calls=2)
    pc = {"host": "pc01", "utilization": 50, "used_mib": 1000, "total_mib": 8000, "swarm_mib": 900, "power_w": 100.0}
    gone = {"model": "gone-model", "running": 0, "capacity": 4, "waiting": 0}  # taken out of the config since
    daemon.board.record_samples([pc], [{"model": "m", "running": 1, "capacity": 2, "waiting": 1}, gone])
    midnight = dt.datetime.now(dt.UTC).astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    start = (midnight - dt.timedelta(days=29)).timestamp()
    end = (midnight + dt.timedelta(days=1)).timestamp()

    def history(**params: Any) -> httpx.Response:
        return httpx.get(f"{url}/api/history", params={"token": runner.token, **params})

    days = history(**{"from": start, "to": end, "step": 86400}).json()
    assert len(days["buckets"]) == 30 and days["buckets"][-1]["start"] == midnight.timestamp()  # today, last
    today = days["buckets"][-1]
    assert today["tokens"] == {"local": 1020, "cern": 0, "claude": 103, "other": 7} and today["own"] == 20
    assert today["sources"] == {"board": 1110, "subagent": 0, "session": 20, "mcp": 0}  # where the tokens came from
    assert (today["usd"], today["requests"], today["gpu_hours"], today["kwh"]) == (0.25, 5, 3.0, 0.5)
    assert today["gpu_own"] == 1.0  # of them outside the boards
    assert today["requests_by"] == {"local": 4, "cern": 0, "claude": 1, "other": 0}  # by where they ran
    assert today["usd_by"] == {"local": 0.0, "cern": 0.0, "claude": 0.25, "other": 0.0}
    assert (today["done"], today["failed"], today["accepted"], today["subagents"]) == (2, 2, 1, 1)  # with subagents
    assert (today["done_own"], today["failed_own"]) == (1, 1)
    assert today["own_by"] == {"local": 20, "cern": 0, "claude": 0, "other": 0}  # outside the boards, by where it ran
    assert (today["own_requests"], today["own_clients"], today["opened"]) == (1, {"VS Code": 1}, 1)
    assert set(days) == {"start", "end", "step", "buckets", "load", "pcs", "breakdowns"}  # what the page draws
    assert today["tools"] == {"board": 11, "agent": 0, "mcp": 6, "session": 2}
    assert today["slots"] == {"running": 1.0, "capacity": 2.0, "waiting": 1.0}  # of the GPU pcs' models
    found = days["breakdowns"]  # by user, model, subforum and tool: in the range, of all time, by source and by step
    assert [(row["name"], row["total"], row["board"], row["session"], row["all_time"]) for row in found["users"]] == [
        (ME, 1130, 1110, 20, 1130),
    ]  # fmt: skip
    assert [(row["name"], row["own"]) for row in found["forums"]] == [
        (forum, False),
        (f"{ME}, outside the boards", True),
    ]
    [claude] = [row for row in found["models"] if row["name"] == "claude"]
    assert (claude["total"], claude["tier"], claude["cells"][-1], claude["cells"][0]) == (
        103,
        "claude",
        [103, 0, 0, 0],
        None,
    )
    tools = {row["name"]: row for row in found["tools"]}
    assert {name: row["total"] for name, row in tools.items()} == {
        "read_file": 5, "post": 3, "aos_search": 3, "knowledge_search": 3, "indico_search": 3, "board_search": 1,
        "accept": 1,
    }  # fmt: skip  # one name a tool, of any server
    assert (tools["knowledge_search"]["mcp"], tools["read_file"]["board"]) == (3, 3)  # MCP clients', an agent's
    assert (tools["read_file"]["session"], tools["knowledge_search"]["session"]) == (2, 0)  # a run's, of its own
    # How people use MCP: each user with the tools they called most, each tool with who called it most.
    assert [(row["name"], row["total"], row["mcp"], row["top"], row["all_time"]) for row in found["mcp_users"]] == [
        ("bob", 4, 4, [["indico_search", 3], ["knowledge_search", 1]], 4), (ME, 2, 2, [["knowledge_search", 2]], 2),
    ]  # fmt: skip
    assert found["mcp_users"][0]["cells"][-1] == [0, 0, 0, 4] and found["mcp_users"][0]["cells"][0] is None
    assert {row["name"]: (row["total"], row["top"]) for row in found["mcp_tools"]} == {
        "indico_search": (3, [["bob", 3]]), "knowledge_search": (3, [[ME, 2], ["bob", 1]]),
    }  # fmt: skip
    assert {(row["name"], row["tier"]) for row in found["models"]} == {
        ("m", "local"),
        ("claude", "claude"),
        ("gone-model", "other"),
    }  # one row a model, whatever tier it was kept under, as an Admin's
    assert days["pcs"][0]["host"] == "pc01" and days["pcs"][0]["cells"][-1]["utilization"] == 50.0
    assert [row for row in days["load"] if row["model"] == "m"] == [{"model": "m", "tier": "local", "cells": [None] * 29 + [
        {"running": 1.0, "capacity": 2.0, "waiting": 1.0, "most": 1.0}]}]  # fmt: skip  # beside the daemon's own samples
    assert "gone-model" not in {row["model"] for row in days["load"]}  # nor in the slots of the GPU pcs above
    hour = now // 60 * 60 + 60
    minutes = history(**{"from": hour - 3600, "to": hour, "step": 60}).json()
    assert len(minutes["buckets"]) == 60 and minutes["buckets"][-1]["end"] == hour  # an hour, by the minute
    assert sum(sum(bucket["tokens"].values()) for bucket in minutes["buckets"]) == 1130  # the same tokens
    before = history(**{"from": start - 86400, "to": start, "step": 3600}).json()
    assert sum(sum(bucket["tokens"].values()) for bucket in before["buckets"]) == 0  # a day before them: none
    assert before["breakdowns"] == {
        "users": [], "models": [], "forums": [], "tools": [], "mcp_users": [], "mcp_tools": [],
    }  # fmt: skip
    assert history(**{"from": start, "to": end, "step": 7}).json()["error"].startswith("A step is one of")
    assert history(**{"from": end, "to": start, "step": 3600}).status_code == 400  # it ends before it starts
    assert "at most 400 steps" in history(**{"from": now - 3 * 86400, "to": now, "step": 60}).json()["error"]
    assert history(**{"from": now - 500 * 86400, "to": now, "step": 86400}).status_code == 400
    assert history(**{"to": now, "step": 60}).status_code == 400
    assert history(**{"from": start, "to": end, "step": 86400, "token": "nope"}).status_code == 403
    board.record_usage("w1", "m", "local", input_tokens=5)
    again = history(**{"from": start, "to": end, "step": 86400}).json()
    assert again["buckets"][-1]["tokens"]["local"] == 1020  # a range is made again at most once a minute


def test_the_daemon_hears_what_runs_without_a_board(swarm, runner):
    daemon, _, url = swarm
    usage = {"input_tokens": 10, "cache_read_input_tokens": 5, "output_tokens": 2, "x": "y"}
    runner.used("m", "VS Code", usage, 1.5, {"Read": 2, "knowledge_search": 1, "x": "y"})  # its results, as counted
    used = daemon.board._all(
        "SELECT forum, actor, model, tier, input_tokens, cached_tokens, output_tokens, role, client, requests, runner"
        " FROM usage"
    )
    assert used == [
        {"forum": f"~{ME}", "actor": ME, "model": "m", "tier": "local", "input_tokens": 10, "cached_tokens": 5,
         "output_tokens": 2, "role": "session", "client": "VS Code", "requests": 1, "runner": ME},
    ]  # fmt: skip  # a request of your endpoint, as your own use without a board
    with pytest.raises(HubError, match="is no model of the endpoints"):
        runner.used("claude", "VS Code", {"output_tokens": 2}, 1.0, {"Read": 1})
    session = Session(HubClient(0, runner.token, base=url))
    session.opened("Visual Studio Code")
    session.called("knowledge_search")
    session.called("knowledge_search")
    session.closed()
    sessions = daemon.board._all("SELECT user, kind, client, calls, ended FROM sessions")
    assert [{**row, "ended": bool(row["ended"])} for row in sessions] == [
        {"user": ME, "kind": "mcp", "client": "VS Code", "calls": 2, "ended": True}
    ]  # fmt: skip
    tools = daemon.board._all("SELECT forum, tool, calls, via, client FROM tools")
    assert tools == [
        {"forum": f"~{ME}", "tool": "read_file", "calls": 2, "via": "session", "client": "VS Code"},
        {"forum": f"~{ME}", "tool": "knowledge_search", "calls": 1, "via": "session", "client": "VS Code"},
        {"forum": f"~{ME}", "tool": "knowledge_search", "calls": 2, "via": "mcp", "client": "VS Code"},
    ]  # fmt: skip  # the tool calls of VS Code's chat on the swarm's model, as its endpoint saw them, then of its MCP
    bob = HubClient(0, daemon.board.user_token("bob"), base=url)
    bob.post("/api/mcp", {"session": session.id, "event": "beat", "tools": {"knowledge_search": 5}})
    assert daemon.board._all("SELECT user, calls FROM sessions") == [{"user": ME, "calls": 2}]  # yours, not bob's
    bad = httpx.post(f"{url}/api/mcp", params={"token": runner.token}, json={"session": "../x", "event": "open"})
    assert bad.status_code == 400
    daemon._sampled = 0.0
    daemon.sample()
    latest = "SELECT model, running, capacity, waiting FROM load WHERE time = (SELECT MAX(time) FROM load)"
    assert daemon.board._all(latest) == [
        {"model": "claude", "running": 0, "capacity": 2, "waiting": 0}
    ]  # fmt: skip  # the models with slots, or pledges, now; no pc while no runner probed them
    assert daemon.board._all("SELECT host FROM pcs") == []
    samples = len(daemon.board._all("SELECT model FROM load"))
    daemon.sample()  # once a minute at most
    assert len(daemon.board._all("SELECT model FROM load")) == samples


def test_every_page_has_the_subforums_their_topics_and_the_runners(swarm, runner, tmp_path):
    daemon, config, url = swarm
    first = join(daemon, config, runner.token, repository(tmp_path / "a"), goal="Find the NaN")
    second = join(
        daemon, config, daemon.board.user_token("bob"), repository(tmp_path / "b"), goal="Speed up the loader"
    )
    daemon.hubs[second].post(Actor("admin", "admin"), {"type": "guidance", "title": "Profile first", "topics": ["io"]})
    front = httpx.get(f"{url}/api/front", params={"token": runner.token}).json()
    assert front["user"] == ME and "threads" not in front  # the posts are each subforum's own, and a topic's
    assert {forum["forum"] for forum in front["forums"]} == {first, second}
    assert {forum["owner"] for forum in front["forums"]} == {ME, "bob"}
    assert front["runners"][0]["user"] == ME and (front["runners"][0]["quota_pct"], front["runners"][0]["cern"]) == (
        50.0,
        False,
    )
    assert front["budget"] == {"claude": 2} and front["pledges"][ME]["quota_pct"] == 50.0
    assert "io" in {item["topic"] for item in front["topics"]}
    page = httpx.get(f"{url}/")
    assert page.status_code == 200 and "{{style}}" not in page.text and "/api/front" in page.text
    assert "{{header}}" not in page.text and 'id="subbar"' in page.text and 'data-view="compute"' in page.text
    assert "function hostDetails(" in page.text and 'data-host="${esc(host.name)}"' in page.text  # a pc opens
    inside = httpx.get(f"{url}/f/{first}/").text  # a subforum has the same bar, and its own under it
    assert 'data-view="compute"' in inside and '<nav id="tabs">' in inside and "Timeline</a>" in inside
    assert httpx.get(f"{url}/api/user", params={"token": runner.token}).json() == {"user": ME, "master": False}
    hosts = httpx.get(f"{url}/api/compute", params={"token": runner.token}).json()
    assert [host["name"] for host in hosts] == ["a", "b"]
    for host in hosts:  # before the runner's first probe, or as it saw them, which it does at once on a busy pc
        assert "no runner probed it yet" in host["status"] or "no ssh in tests" in host["status"], host
    assert httpx.get(f"{url}/api/compute", params={"token": "nope"}).status_code == 403


def test_a_closed_subforum_keeps_its_board(swarm, runner, tmp_path):
    daemon, config, url = swarm
    forum = join(daemon, config, runner.token, repository(tmp_path / "proj"))
    owner = HubClient(0, runner.token, base=url, headers={FORUM_HEADER: forum})  # its owner stops it, as on its page
    owner.post("/api/stop", {"reason": "done"})
    wait_for(lambda: (daemon.forums / forum / "report.md").is_file())
    assert forum not in daemon.hubs and owner.get("/api/state")["status"] == "stopped"
    assert httpx.get(f"{url}/f/{forum}/api/threads", params={"token": runner.token}).status_code == 200


def test_a_subforum_that_ends_gives_its_accepted_work_into_the_checkout_it_came_from(
    swarm, runner, tmp_path, monkeypatch
):
    daemon, config, url = swarm
    monkeypatch.setattr(runner_module, "SYNC_SECONDS", 0.0)
    checkout = repository(tmp_path / "proj")
    forum = join(daemon, config, runner.token, checkout, source_host=runner.host)  # as the runner made its copy
    board = daemon.board.scope(forum)
    tree = branches.integration_tree(daemon.forums / forum)
    wait_for(tree.is_dir)  # its hub checked out the integration branch
    (tree / "calc.py").write_text("x = 2\n")  # its accepted work
    subprocess.run(
        ["git", "-C", str(tree), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "Fix"], check=True
    )
    assert (checkout / "calc.py").read_text() == "x = 1\n"  # nothing goes back while it runs
    owner = HubClient(0, runner.token, base=url, headers={FORUM_HEADER: forum})
    owner.post("/api/stop", {"reason": "done"})
    wait_for(lambda: board.get("given_back"))
    assert (checkout / "calc.py").read_text() == "x = 2\n"  # in your files, as a change you commit when you want
    said = [event["reason"] for event in board.events(limit=50) if event["kind"] == "given"]
    assert said == [f"Its accepted work is applied in {checkout}: calc.py"]  # on its log


def test_the_work_of_a_stopped_subforum_goes_back_once_no_merge_waits(swarm, runner, tmp_path, monkeypatch):
    daemon, config, url = swarm
    monkeypatch.setattr(runner_module, "SYNC_SECONDS", 0.0)
    checkout = repository(tmp_path / "proj")
    forum = join(daemon, config, runner.token, checkout, source_host=runner.host)
    board = daemon.board.scope(forum)
    tree = branches.integration_tree(daemon.forums / forum)
    wait_for(tree.is_dir)
    (tree / "calc.py").write_text("x = 2\n")
    subprocess.run(
        ["git", "-C", str(tree), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "Fix"], check=True
    )
    board.keep("merges", json.dumps([{"post": 1, "decider": "admin", "closes": None}]))  # a merge still to do
    owner = HubClient(0, runner.token, base=url, headers={FORUM_HEADER: forum})
    owner.post("/api/stop", {"reason": "done"})
    wait_for(lambda: board.get("status") == "stopped")
    time.sleep(2.5)  # the runner polls every second meanwhile
    assert not board.get("given_back") and (checkout / "calc.py").read_text() == "x = 1\n"
    board.keep("merges", "")
    wait_for(lambda: board.get("given_back"))
    assert (checkout / "calc.py").read_text() == "x = 2\n"


def test_the_merges_a_subforum_left_as_the_daemon_stopped_while_it_closed_go_at_the_next_start(swarm, tmp_path):
    daemon, config, url = swarm
    token = sign_in(daemon)
    forum = join(daemon, config, token, repository(tmp_path / "proj"))
    board = daemon.board.scope(forum)
    HubClient(0, token, base=url, headers={FORUM_HEADER: forum}).post("/api/stop", {"reason": "done"})
    wait_for(lambda: board.get("status") == "stopped")
    board.keep("merges", json.dumps([{"post": 4, "decider": "admin", "closes": None}]))  # its shutdown cut off
    again = Swarm(config, daemon.config_file)  # the daemon of the next start, which has no hub to do them
    again.load()
    assert forum not in again.hubs and board.get("merges") == ""  # so its work goes back to its owner
    said = [event["reason"] for event in board.events() if event["kind"] == "merge"]
    assert said == ["The daemon stopped before the work of #4 was merged: it stays on its branches."]


def test_a_signal_has_the_daemon_write_the_stack_of_every_thread(swarm):
    daemon, _, _ = swarm
    os.kill(os.getpid(), signal.SIGUSR1)  # as `kill -USR1` of the daemon's process
    stacks = daemon.directory / "stacks.txt"
    wait_for(lambda: "serve_logins" in stacks.read_text() and "serve_forever" in stacks.read_text())


def test_its_owners_reply_or_new_goal_opens_a_closed_subforum_again(swarm, runner, tmp_path, monkeypatch):
    daemon, config, url = swarm
    forum = join(daemon, config, runner.token, repository(tmp_path / "proj"), time_limit_minutes=60)
    board = daemon.board.scope(forum)
    goal = int(board.get("goal_post"))
    owner = HubClient(0, runner.token, base=url, headers={FORUM_HEADER: forum})
    hub = daemon.hubs[forum]
    release = threading.Event()
    shutdown = hub.shutdown
    monkeypatch.setattr(hub, "shutdown", lambda: (release.wait(10), shutdown()))
    rounds = threading.Event()  # the daemon's rounds, which take a stopping hub off and close it, wait meanwhile
    tick = daemon.tick
    monkeypatch.setattr(daemon, "tick", lambda: tick() if rounds.is_set() else None)
    owner.post("/api/stop", {"reason": "done"})
    assert hub.stopping and forum in daemon.hubs
    for _ in range(2):  # asked to stop, then stopping: its shutdown would undo a new start
        with pytest.raises(HubError, match="still closing"):
            owner.post("/api/posts", {"type": "guidance", "title": "Go on", "reply_to": goal})
        rounds.set()
        wait_for(lambda: forum not in daemon.hubs)
    assert len(board.thread(goal)) == 1  # nothing written
    release.set()
    wait_for(lambda: not daemon._closing[forum].is_alive())
    assert board.get("status") == "stopped"
    board.set("created", str(time.time() - 3 * 3600))  # its hour from its start ran out long ago
    board.set("time_told", "over 60")  # and its Admin heard so
    bob = daemon.board.user_token("bob")  # another user reads it, and opens nothing
    for path, data in [("posts", {"type": "question", "title": "Hi"}), ("goal", {"text": "Mine now"})]:
        assert httpx.post(f"{url}/f/{forum}/api/{path}", params={"token": bob}, json=data).status_code == 403
    assert forum not in daemon.hubs
    # Its owner's reply on its website opens it again, with its time limit from now and its Admin woken at once.
    answer = httpx.post(
        f"{url}/f/{forum}/api/posts", params={"token": runner.token},
        json={"type": "guidance", "title": "Go on with the 1L channel", "reply_to": goal},
    )  # fmt: skip
    assert answer.status_code == 200, answer.text
    reply = answer.json()["id"]
    assert forum in daemon.hubs and board.get("status") == "running" and board.get("closed") == ""
    found = time_left(board)
    assert found["used"] < 1 and found["phase"] == "plan" and board.get("time_told") == ""  # told again in time
    items = {item["kind"]: item for item in board.inbox()}
    assert items["reopened"]["post"] == reply and items["user"]["post"] == reply
    assert any(event["kind"] == "reopen" for event in board.events("swarm"))
    time.sleep(0.5)  # rounds of its hub: the old time would have closed it
    state = httpx.get(f"{url}/f/{forum}/api/state", params={"token": bob}).json()
    assert forum in daemon.hubs and abs(state["started"] - time.time()) < 60  # what its page counts the time from
    # Closed again, its owner's new goal opens it again too, from a terminal as on the website.
    owner.post("/api/stop", {"reason": "done again"})
    wait_for(lambda: forum not in daemon.hubs and not daemon._closing[forum].is_alive())
    new = owner.post("/api/goal", {"text": "Find the NaN and the inf"})["id"]
    assert forum in daemon.hubs and int(board.get("goal_post")) == new
    assert [item["post"] for item in board.inbox() if item["kind"] == "reopened"] == [reply, new]


def test_a_subforum_has_no_caps_unless_it_is_given_some(swarm, tmp_path):
    daemon, config, _ = swarm
    token = sign_in(daemon)
    board = daemon.board.scope(join(daemon, config, token, repository(tmp_path / "proj")))
    assert (board.get("budget_usd"), board.get("budget_gpu_hours")) == ("0.0", "0.0")
    capped = join(
        daemon, config, token, repository(tmp_path / "other"), "Find the bug", budget_usd=0, budget_gpu_hours=4
    )
    assert daemon.board.scope(capped).get("budget_gpu_hours") == "4.0"
    assert (board.get("time_limit_minutes"), board.get("wrap_up_percent")) == ("0.0", "80.0")  # no time limit
    timed = join(
        daemon, config, token, repository(tmp_path / "timed"), "Refine it", time_limit_minutes=120, wrap_up_percent=75
    )
    assert daemon.board.scope(timed).get("time_limit_minutes") == "120.0"  # from the form's hours, or --hours
    assert daemon.board.scope(timed).get("wrap_up_percent") == "75.0"
    with pytest.raises(BoardError, match="above 0 and at most 100"):
        join(
            daemon,
            config,
            token,
            repository(tmp_path / "bad"),
            "Refine it",
            time_limit_minutes=60,
            wrap_up_percent=500,
        )
    with pytest.raises(BoardError, match="must not be negative, 0 for none"):
        join(daemon, config, token, repository(tmp_path / "third"), "Find the leak", budget_usd=-1)


def test_a_deleted_subforum_is_yours_no_more_and_the_board_link_needs_none(swarm, capsys, monkeypatch):
    daemon, config, _ = swarm
    monkeypatch.setattr(cli_daemon, "start_runner", lambda config, config_file: True)
    options = ["--config", str(daemon.config_file)]
    assert cli.main(["login", *options]) == 0
    forums.set_current(config, f"{ME}-find-the-nan-1234")  # its owner deleted it on the website since
    capsys.readouterr()
    assert forums.current(config) is None
    assert cli.main(["board", *options]) == 0
    out = capsys.readouterr().out
    assert out.count("http://") == 1 and "/?token=" in out and "/f/" not in out  # the front page
    assert cli.main(["status", *options]) == 1
    captured = capsys.readouterr()
    assert "Name the subforum with --swarm: its name, on F9 AI's website." in captured.out + captured.err


def test_the_commands_read_a_subforum_and_talk_to_its_admin_when_its_owner_allows_it(
    swarm, tmp_path, capsys, monkeypatch
):
    daemon, config, url = swarm
    token = sign_in(daemon)
    options = ["--config", str(daemon.config_file)]
    for gone in (["start", "Find the NaN"], ["post", "guidance", "Hi"], ["hire", "worker", "--model", "m"], ["stop"]):
        with pytest.raises(SystemExit):  # a subforum opens, and is steered, on the website alone
            cli.main([*gone, *options])
        assert f"invalid choice: '{gone[0]}'" in capsys.readouterr().err
    forum = join(daemon, config, token, repository(tmp_path / "proj"))
    forums.set_current(config, forum)
    assert cli.main(["status", *options]) == 0
    out = capsys.readouterr().out
    assert f"swarm    {forum}, running" in out and "talk     none from outside its website" in out
    assert cli.main(["board", *options]) == 0
    out = capsys.readouterr().out
    assert out.count("http://") == 1 and "/?token=" in out and "/f/" not in out  # the front page alone
    assert cli.main(["talk", forum, "Look at the loss", "--wait", "0", *options]) == 1  # its owner did not allow it
    assert "takes no messages from outside its website" in capsys.readouterr().err
    board, hub, admin = daemon.board.scope(forum), daemon.hubs[forum], admin_of(daemon, url, forum)
    board.set("external", "1")
    assert cli.main(["talk", forum, "Look at the loss first", "--wait", "0", *options]) == 3
    out = capsys.readouterr().out
    assert f"Sent as {ME}, message #" in out and "No answer yet" in out
    [item] = [found for found in board.inbox() if found["kind"] == "message"]
    assert f"from {ME}, from outside the website: Look at the loss first" in item["subject"]
    admin.post("/api/messages", {"to": ME, "body": "On it: the loss first."})
    assert not [found for found in board.inbox() if found["kind"] == "message"]  # answered
    assert cli.main(["talk", forum, *options]) == 0
    out = capsys.readouterr().out
    assert f"{ME}: Look at the loss first" in out and "admin: On it: the loss first." in out

    def answer():
        wait_for(lambda: any(found["body"] == "And the scheduler?" for found in board.messages(ME, other="admin")))
        admin.post("/api/messages", {"to": ME, "body": "The scheduler is next."})

    monkeypatch.setattr("f9_ai.cli.swarm.TALK_POLL", 0.05)
    thread = threading.Thread(target=answer)
    thread.start()
    assert cli.main(["talk", forum, "And the scheduler?", "--wait", "20", *options]) == 0  # it waits for the answer
    thread.join()
    assert "admin: The scheduler is next." in capsys.readouterr().out
    # Another user talks as a guest of its board, by their name, and reads their own conversation alone.
    guest = HubClient(0, daemon.board.user_token("bob"), base=url, headers={FORUM_HEADER: forum})
    assert guest.get("/api/talk") == {"as": "bob", "messages": []} and board.actor("bob") is None
    sent = guest.post("/api/talk", {"text": "Is the scheduler checked?"})
    assert sent["as"] == "bob" and board.actor("bob")["rank"] == "guest" and not board.actor("bob")["model"]
    admin.post("/api/messages", {"to": "bob", "body": "Next."})
    assert [found["body"] for found in guest.get("/api/talk")["messages"]] == ["Next.", "Is the scheduler checked?"]
    assert guest.get("/api/me")["rank"] == "viewer"  # on its board, it reads as everyone does
    with pytest.raises(HubError, match="to the Admin needs a text"):
        guest.post("/api/talk", {"text": "  "})
    board.set("external", "")
    with pytest.raises(HubError, match="did not allow external communication"):
        guest.post("/api/talk", {"text": "Again?"})
    assert hub.guest_name("admin") == "guest-admin" and hub.guest_name(ME) == f"guest-{ME}"  # names taken already


def fake_meaning(text):
    """Return a fake vector of `text` for the embedding tests: along the loss or the loader, whatever its words."""
    lower = text.lower()
    return struct.pack("3f", float("loss" in lower or "nan" in lower), float("loader" in lower), 0.05)


def test_a_runner_embeds_for_the_daemon_which_keeps_the_vectors_of_its_board(swarm, monkeypatch, tmp_path):
    daemon, config, url = swarm
    monkeypatch.setattr(
        runner_module,
        "embed",
        lambda config, texts, query=False, out=None, bulk=False: [fake_meaning(t) for t in texts],
    )
    monkeypatch.setattr(
        runner_module, "rerank", lambda config, query, texts, out=None: [float(len(text)) for text in texts]
    )
    monkeypatch.setattr(runner_module, "readiness", lambda config: {RERANK: None})  # it reaches the GPU pcs, reranks
    looked = []  # it looks for the servers of searches at its first poll, which says which pcs are out
    monkeypatch.setattr(runner_module, "find_servers", lambda config, out: looked.append(out))
    token = sign_in(daemon)
    running = Runner(config, DaemonLink(config.daemon, [], config.state_dir, base=url), token)
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: daemon.pool.runners)
        [registered] = daemon.pool.runners.values()
        daemon.pool.poll(registered.token, {"ready": {RERANK: None}, "cern_ends": None}, 0)
        taken = []
        result = daemon.pool.result
        monkeypatch.setattr(daemon.pool, "result", lambda *args: taken.append(args[1]) or result(*args))
        vectors = daemon.pool.embed(["the loss is NaN", "the loader"])
        assert vectors == [fake_meaning("the loss is NaN"), fake_meaning("the loader")]
        assert len(taken) == 1  # sent back at once, not with the runner's next poll
        assert daemon.pool.rerank("the loss", ["a", "bbb"]) == [1.0, 3.0] and len(taken) == 2  # its scores, at once
        assert looked == [{}]  # once, for all the polls that brought these
        board = daemon.board.scope("x")
        post = board.post("worker-1", "finding", "The loss is NaN")
        task = board.add_task("Fix the loader", "", "worker-1")
        assert daemon.embed_round("fake") == 3.0
        assert board.vector_of("post", post) == fake_meaning("The loss is NaN\n\n")
        assert board.vector_of("task", task) == fake_meaning("Fix the loader\n\n")
        embedded: list[str] = []
        embed = daemon.pool.embed
        monkeypatch.setattr(
            daemon.pool, "embed", lambda texts, query=False, **kw: embedded.extend(texts) or embed(texts)
        )
        assert daemon.embed_round("fake") == 3.0 and embedded == []  # nothing new
        assert daemon.embed_round("renamed") == 3.0  # another model in the config: everything again
        assert embedded == ["The loss is NaN\n\n", "Fix the loader\n\n"]
        assert board.vector_of("post", post) == fake_meaning("The loss is NaN\n\n")
        monkeypatch.setattr(daemon.pool, "embed", embed)
        monkeypatch.setattr(daemon_module, "BULK_BATCH", 3)  # a backlog: 3 waiting or more
        sent = []

        def embedder(config, texts, query=False, out=None, bulk=False):
            sent.append((len(texts), bulk))
            return [fake_meaning(text) for text in texts]

        monkeypatch.setattr(runner_module, "embed", embedder)
        for text in ("one", "two", "three", "four"):
            board.post("worker-1", "finding", text)
        daemon.embed_round("renamed")
        daemon.embed_round("renamed")
        assert sent == [(3, True), (1, False)]  # on the bulk pcs too while a backlog waits, then as ever
        large = [bytes([number % 256]) * 4096 for number in range(2048)]  # a whole backlog, of 1024 numbers each
        monkeypatch.setattr(runner_module, "embed", lambda config, texts, query=False, out=None, bulk=False: large)
        assert daemon.pool.embed(["text"] * 2048, bulk=True) == large  # 11 MB: more than a request may be
        monkeypatch.setattr(daemon.pool, "embed", lambda texts, query=False, **kw: None)
        board.post("worker-1", "finding", "Another")
        assert daemon.embed_round("fake") == 60.0  # no runner embeds now: it waits longer
    finally:
        running.stop()
        thread.join(timeout=10)


def test_the_daemon_takes_up_the_subforums_it_ran(swarm, tmp_path):
    daemon, config, _ = swarm
    forum = join(daemon, config, sign_in(daemon), repository(tmp_path / "proj"))
    again = Swarm(config, daemon.config_file)
    again.load()
    assert forum in again.hubs


def pledged(tmp_path, agents=1):
    """Return a pool of one Claude model, with a runner of the user running the tests, who pledges half the week of
    their Claude subscription; the masters' budget gives the model `agents` at once.
    """
    board = Board_(tmp_path)
    pool = Pool({"claude": CLAUDE}, board)
    board.set_pledge(ME, 50.0, False)
    pool.set_budget({"claude": agents})
    return pool, pool.hello(ME, "pc", {}, None)


def test_the_pool_shares_a_model_fairly_between_users_then_between_their_subforums(tmp_path):
    pool, _ = pledged(tmp_path, 4)

    def start(forum, owner, key, own=False):
        assert own or pool.admits(forum, owner, "claude", None)
        pool.start(forum, owner, key, "m", [], {}, tmp_path / "log", "claude", False, own=own)

    for forum, key in (("a", "t1"), ("a", "t2"), ("c", "t3"), ("c", "t4")):
        start(forum, ME, key)  # two subforums of one user
    start("a", ME, "wake", own=True)  # its Admin's wake, on its own account: outside the shares
    assert not pool.admits("b", "bob", "claude", None)  # the pledge is taken: b waits
    pool.processes["a/t1"].code = 0
    assert not pool.admits("c", ME, "claude", None)  # bob waits with none: his turn first
    start("b", "bob", "t5")
    assert not pool.admits("b", "bob", "claude", None)  # taken again: b waits, with one
    pool.processes["a/t2"].code = 0
    assert not pool.admits("a", ME, "claude", None)  # a holds none, but its user two, and bob one: bob first
    start("b", "bob", "t6")
    pool.processes["c/t3"].code = 0
    assert not pool.admits("c", ME, "claude", None)  # a, of the same user, waits with fewer: its turn
    start("a", ME, "t7")
    with pytest.raises(RuntimeError, match="runs already"):
        pool.start("a", ME, "t7", "m", [], {}, tmp_path / "log", "claude", False)


def test_a_runner_lives_through_polls_that_time_out_as_the_daemon_restarts(swarm, runner, monkeypatch):
    daemon, _, _ = swarm
    monkeypatch.setattr(runner_module, "RETRY_SECONDS", 0.05)
    request = runner.link.request
    cut = []

    def timing_out(method, path, *args, **kwargs):
        if path == "/runner/poll" and len(cut) < 2:
            cut.append(path)
            raise httpx.ReadTimeout("timed out")  # the daemon stopped while the poll waited
        return request(method, path, *args, **kwargs)

    monkeypatch.setattr(runner.link, "request", timing_out)
    wait_for(lambda: len(cut) == 2)
    seen = next(iter(daemon.pool.runners.values())).seen
    wait_for(lambda: any(found.seen > seen for found in daemon.pool.runners.values()))  # it polls on


def test_a_runner_that_goes_silent_takes_its_processes_with_it(tmp_path):
    pool, runner = pledged(tmp_path)
    pool.start("a", ME, "t1", "m", [], {}, tmp_path / "log", "claude", False)
    answer = pool.poll(runner.token, {"running": []}, 0)
    assert [job["kind"] for job in answer["jobs"]] == ["start"]
    runner.seen -= 1000
    pool.upkeep()
    assert pool.code("a", "t1") == GONE and not pool.runners
    assert pool.poll(runner.token, {}, 0) is None  # it says hello again


def test_a_second_runner_of_a_user_takes_over_and_the_first_stops(tmp_path):
    pool, first = pledged(tmp_path)
    pool.hello(ME, "pc18", {}, None)
    assert pool.poll(first.token, {}, 0) is None
    assert [runner.host for runner in pool.runners.values()] == ["pc18"] and first.host == "pc"


def test_a_process_the_runner_runs_and_the_pool_does_not_know_is_killed(tmp_path):
    pool, runner = pledged(tmp_path)
    answer = pool.poll(runner.token, {"running": ["a/t9"]}, 0)
    assert answer["jobs"] == [{"kind": "kill", "key": "a/t9"}]


def test_a_pledge_is_a_share_of_a_claude_week_and_the_cern_models_and_the_budget_names_their_models(config_file):
    assert check_pledge("40", True) == (40.0, True) and check_pledge(0, False) == (0.0, False)  # 0: no Claude
    for share, cern, why in (
        (101, False, "0 to 100 percent"), (-1, False, "0 to 100"), (True, False, "0 to 100"), ("half", False, "a percent"),
        (50, "yes", "true or false"),
    ):  # fmt: skip
        with pytest.raises(ValueError, match=why):
            check_pledge(share, cern)
    both = {"quota_pct": 40.0, "cern": True}
    assert pledge_text(both) == "40% of the week of the Claude subscription and the CERN models"
    assert pledge_text({"quota_pct": 0.0, "cern": False}) == "nothing but the GPU pcs"
    models = load_config(config_file()).models
    assert check_budget(models, {"claude": "5"}) == {"claude": 5} and check_budget(models, {"claude": 0}) == {}
    assert check_budget(models, {"m": "1", "small": 0}) == {"m": 1, "small": 0}  # a local model at 0 runs none
    for budget, why in (
        ({"nope": 1}, "no model of F9 AI that agents run on"),
        ({"claude": MAX_BUDGET + 1}, "0 to 100 agents"), ({"claude": -1}, "0 to 100"), ({"claude": True}, "number of"),
        ({"claude": "lots"}, "number of agents"), ([], "maps each model agents run on"),
    ):  # fmt: skip
        with pytest.raises(ValueError, match=why):
            check_budget(models, budget)
    assert load_budget(models, '{"claude": 3, "gone": 2, "m": 1}') == {"claude": 3, "m": 1}  # a model gone goes
    assert load_budget(models, "not json") == {} == load_budget(models, "")


def test_a_runner_gives_the_pledge_its_user_sets_and_a_change_counts_at_once(swarm, runner):
    daemon, _, url = swarm
    found = daemon.pool.runner(runner.runner)
    assert (found.quota_pct, found.cern) == (50.0, False)  # the board's, at its hello
    mine = httpx.get(f"{url}/api/pledge", params={"token": runner.token}).json()
    assert (mine["pledge"]["quota_pct"], mine["pledge"]["cern"], mine["runner"]["host"]) == (50.0, False, runner.host)
    assert mine["budget"] == {"claude": 2}  # the masters' budget: how many agents of each model run, for everyone
    answer = httpx.post(f"{url}/api/pledge", params={"token": runner.token}, json={"quota_pct": 30})
    assert answer.status_code == 200 and answer.json()["pledge"]["quota_pct"] == 30.0
    assert daemon.pool.runner(runner.runner).quota_pct == 30.0 and not daemon.board.pledge_of(ME)["cern"]
    # Its user pledges Claude, so their runner reads the quota: here a login without a token, which it says.
    wait_for(lambda: (daemon.pool.runner(runner.runner).quota or {}).get("error"))
    assert daemon.pool.runner(runner.runner).quota == {
        "read": 0.0,
        "windows": {},
        "error": "Claude Code is not logged in here",
    }
    kept = httpx.post(f"{url}/api/pledge", params={"token": runner.token}, json={"cern": True}).json()["pledge"]
    assert (kept["quota_pct"], kept["cern"]) == (30.0, True) and daemon.pool.runner(
        runner.runner
    ).cern  # the share kept
    none = httpx.post(f"{url}/api/pledge", params={"token": runner.token}, json={"quota_pct": 0})  # no Claude
    assert none.status_code == 200 and daemon.pool.runner(runner.runner).quota_pct == 0.0
    refused = httpx.post(f"{url}/api/pledge", params={"token": runner.token}, json={"quota_pct": 101})
    assert refused.status_code == 400 and "0 to 100 percent" in refused.json()["error"]
    assert daemon.board.pledge_of(ME)["quota_pct"] == 0.0 == daemon.pool.listing()[0]["quota_pct"]
    assert daemon.pool.listing()[0]["cern"] is True
    assert httpx.get(f"{url}/api/pledge", params={"token": "nope"}).status_code == 403
    httpx.post(f"{url}/api/pledge", params={"token": runner.token}, json={"quota_pct": 50, "cern": False})
    daemon.board.set_pledge("bob", 20.0, False)
    supply = httpx.get(f"{url}/api/front", params={"token": runner.token}).json()["supply"]
    assert supply["claude"] == {
        "backend": "claude", "agents": 2, "users": ["bob", ME], "givers": [ME], "online": 2, "running": 0, "free": 2,
        "why": None,
    }  # fmt: skip  # the budget's agents, on every pledge of Claude; given now by the runners that run, not bob's
    assert supply["m"]["users"] == ["F9"] and supply["m"]["hosts"] == ["a", "b"] and "small" in supply
    assert supply["m"]["agents"] == 2  # one slot on each of its two pcs
    daemon.pool.set_budget({})
    supply = httpx.get(f"{url}/api/front", params={"token": runner.token}).json()["supply"]
    assert (supply["claude"]["online"], supply["claude"]["why"]) == (0, "the masters' budget gives it no agent")


def test_login_asks_what_you_pledge_and_starts_your_runner(swarm, capsys, monkeypatch, tmp_path):
    daemon, config, _ = swarm
    config.cern.private_dir = str(tmp_path / "private")  # no token of ATLAS Search there
    (tmp_path / "private").mkdir()
    started = []
    monkeypatch.setattr(cli_daemon, "start_runner", lambda config, config_file: started.append(1) or True)
    answers = iter(["", "", "", "", ""])  # nothing pledged, no ATLAS Search, no Indico, no GitLab and no CDS
    asked = []

    def ask(question):
        asked.append(question)
        return next(answers)

    assert cli_daemon.login(config, daemon.config_file, ask) == 0  # nothing is pledged unless you say so
    share = (
        "How much of the week of your Claude subscription do you pledge to F9 AI, in percent? Its agents then work "
        "on every user's subforums. 0 for none"
    )
    assert asked[0] == f"{share} [0]: "
    assert asked[1] == "Add ATLAS Search, the ATLAS OpenSearch knowledge base, for ATLAS members alone? [y/N] "
    assert asked[2] == "Add your Indico API token, for the protected Indico events you can see? [y/N] "
    assert asked[3] == "Add a GitLab token, for your agents to read the merge requests you can see, read only? [y/N] "
    assert asked[4] == "Add your CERN login, for the CDS records you can see, such as ATLAS's internal notes? [y/N] "
    del asked[-4:]
    assert daemon.board.pledge_of(ME) == {**daemon.board.pledge_of(ME), "quota_pct": 0.0, "cern": False} and started
    out = capsys.readouterr().out
    assert out.startswith("F9 AI\nSigned in to F9 AI as ")  # its name first, plain when not to a terminal
    assert "You pledge nothing but the GPU pcs" in out and "Your runner started" in out
    assert "ATLAS Search is not added; `f9-ai login` asks again." in out
    assert "Indico is not added; `f9-ai login` asks again." in out
    assert "GitLab is not added; `f9-ai login` asks again." in out
    assert "CDS is not added; `f9-ai login` asks again." in out
    answers = iter(["half", "101", "40%", "", "", "", ""])  # a share of the week, a percent
    assert cli_daemon.login(config, daemon.config_file, ask) == 0
    del asked[-4:]  # ATLAS Search, Indico, GitLab and CDS, asked last
    assert asked[-3:] == [f"{share} [0]: "] * 3 and daemon.board.pledge_of(ME)["quota_pct"] == 40.0
    out = capsys.readouterr().out
    assert out.count("Give a percent from 0, for none, to 100.") == 2
    assert "You pledge 40% of the week of the Claude subscription." in out
    config.models["glm"] = CernModel(name="glm", family="glm", id="glm-x", context=32768)  # and a CERN model
    answers = iter(["", "maybe", "y", "", "", "", ""])  # again: what you pledged is the default
    assert cli_daemon.login(config, daemon.config_file, ask) == 0
    del asked[-4:]
    cern = "Pledge your CERN AI Gateway models to F9 AI, on your key and tunnel? [y/N] "
    assert asked[-3:] == [f"{share} [40]: ", cern, cern] and daemon.board.pledge_of(ME)["cern"] is True
    out = capsys.readouterr().out
    assert "Not usable from here yet: No CERN API key in " in out and "Answer y or n." in out  # it waits for one
    assert "$CERN_API_KEY. A pledge of it waits for that." in out  # one full stop
    assert "You pledge 40% of the week of the Claude subscription and the CERN models." in out
    answers = iter(["0", "n", "", "", "", ""])  # and 0 and no mean none
    assert cli_daemon.login(config, daemon.config_file, ask) == 0
    assert asked[-5] == cern.replace("[y/N]", "[Y/n]")
    assert (daemon.board.pledge_of(ME)["quota_pct"], daemon.board.pledge_of(ME)["cern"]) == (0.0, False)
    assert "You pledge nothing but the GPU pcs" in capsys.readouterr().out


def test_login_stops_at_a_claude_pledge_without_claude_code(swarm, capsys, monkeypatch, tmp_path):
    daemon, config, _ = swarm
    config.cern.private_dir = str(tmp_path / "private")
    (tmp_path / "private").mkdir()
    monkeypatch.setattr(config.claude, "command", "no-claude-here")  # Claude Code is not installed on this machine
    started = []
    monkeypatch.setattr(cli_daemon, "start_runner", lambda config, config_file: started.append(1) or True)
    answers = iter(["25"])
    asked = []

    def ask(question):
        asked.append(question)
        return next(answers)

    with pytest.raises(ValueError, match="no `no-claude-here` command") as stopped:
        cli_daemon.login(config, daemon.config_file, ask)
    assert str(stopped.value).startswith("You pledge 25% of your Claude week, but Claude Code is not installed here")
    assert "`curl -fsSL https://claude.ai/install.sh | bash`" in str(stopped.value) and "or pledge 0." in str(
        stopped.value
    )
    assert len(asked) == 1 and not started  # asked nothing more, and started no runner
    assert daemon.board.pledge_of(ME)["quota_pct"] == 0.0  # nothing sent: the pledge stays as it was
    assert "Not usable from here yet" not in capsys.readouterr().out  # said once, as the login stops
    answers = iter(["0", "", "", "", ""])  # none of the Claude week needs no Claude Code
    assert cli_daemon.login(config, daemon.config_file, ask) == 0 and started


def test_a_runner_stops_at_once_when_its_daemon_is_gone(swarm, tmp_path, monkeypatch):
    daemon, config, url = swarm
    state = tmp_path / "runner.json"
    running = Runner(config, DaemonLink(config.daemon, [], config.state_dir, base=url), sign_in(daemon), state)
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    wait_for(state.exists)  # signed in, and polling
    gone = f"http://127.0.0.1:{free_port()}"  # nothing answers there, as when the daemon's machine is down
    tries = []

    def base(again: bool = False) -> str:
        tries.append(again)
        return gone

    monkeypatch.setattr(running.link, "base", base)
    wait_for(lambda: True in tries)  # it polls in vain, and would wait two minutes for the daemon to come back
    asked = time.monotonic()
    running.stop()
    thread.join(timeout=30)
    assert not thread.is_alive() and time.monotonic() - asked < 10  # neither its poll nor its bye waits on
    assert not state.exists()  # so `f9-ai runner stop` sees it gone


def test_a_runner_that_was_taken_over_leaves_the_state_file_of_the_new_one(swarm, tmp_path):
    daemon, config, url = swarm
    state = tmp_path / "runner.json"
    running = Runner(config, DaemonLink(config.daemon, [], config.state_dir, base=url), sign_in(daemon), state)
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    wait_for(state.exists)
    newer = {"pid": os.getpid() + 1, "api": "", "started": time.time()}  # the runner that took over wrote its own
    state.write_text(json.dumps(newer))
    running.stop()  # as the daemon tells it to, at its next poll
    thread.join(timeout=30)
    assert not thread.is_alive() and json.loads(state.read_text()) == newer  # so `f9-ai login` sees the new one run


def test_runner_stop_kills_a_runner_that_does_not_stop_in_time(config_file, capsys, monkeypatch, tmp_path):
    daemon = {"host": "f9pc12.ijs.si", "dir": str(tmp_path / "daemon"), "forums": str(tmp_path / "forums")}
    config = load_config(config_file(daemon=daemon))
    state = runner_module.state_file(config)
    state.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(cli_daemon, "START_SECONDS", 1.0)

    def runner(ignores_sigterm: bool, taken_over: bool = False) -> subprocess.Popen:
        """Start a stand-in of a runner, reaped as it ends, as init reaps a runner whose command ended; one
        `taken_over` sees another runner write the state file as it stops.
        """
        code = "import json, signal, sys, time\n"
        if ignores_sigterm:
            code += "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        if taken_over:
            newer = f"open({str(state)!r}, 'w').write(json.dumps({{'pid': 1}}))"
            code += f"signal.signal(signal.SIGTERM, lambda *_: ({newer}, sys.exit(0)))\n"
        code += "print('up', flush=True)\ntime.sleep(60)\n"
        process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
        assert process.stdout is not None and process.stdout.readline() == "up\n"
        threading.Thread(target=process.wait, daemon=True).start()
        state.write_text(json.dumps({"pid": process.pid}))
        return process

    willing = runner(ignores_sigterm=False)
    assert cli_daemon.runner("stop", config, Path("config.yaml")) == 0
    assert "Your runner stopped" in capsys.readouterr().out and willing.wait(5) == -signal.SIGTERM
    stuck = runner(ignores_sigterm=True)
    assert cli_daemon.runner("stop", config, Path("config.yaml")) == 0
    out = capsys.readouterr().out
    assert "did not stop within 1 s, so it was killed" in out and "Your runner stopped" not in out
    assert stuck.wait(5) == -signal.SIGKILL and not state.exists()
    replaced = runner(ignores_sigterm=False, taken_over=True)
    assert cli_daemon.runner("stop", config, Path("config.yaml")) == 0
    assert replaced.wait(5) == 0 and json.loads(state.read_text()) == {"pid": 1}  # that of the one that took over


def Board_(tmp_path):
    from f9_ai.swarm.board import Board

    return Board(tmp_path / "board.db")


def test_the_board_is_backed_up_once_a_day_through_the_daemons_disk_while_in_use_and_the_latest_copies_kept(
    swarm, tmp_path, monkeypatch, caplog
):
    daemon, _, _ = swarm
    monkeypatch.setattr(daemon, "tick", lambda: None)  # its rounds would back up beside the test's
    time.sleep(2 * daemon.config.swarm.refresh)  # a round under way ends
    folder = tmp_path / "backups"
    monkeypatch.setattr(daemon.settings, "backups", str(folder))
    monkeypatch.setattr(daemon.settings, "keep_backups", 2)
    daemon.board.user_token("bob")
    daemon._backed_up = 0.0
    made: list[Path | None] = []
    done = threading.Event()

    def back_up() -> None:
        made.append(daemon.back_up())
        done.set()

    with daemon.board._lock:  # a request that writes meanwhile: the copy waits for none
        threading.Thread(target=back_up, daemon=True).start()
        assert done.wait(10)
    first = made[0]
    assert first is not None and daemon._moving is not None
    daemon._moving.join(10)
    assert first.stat().st_mode & 0o777 == 0o600 and folder.stat().st_mode & 0o777 == 0o700
    copy = sqlite3.connect(first)
    assert copy.execute("SELECT name FROM users").fetchall() == [("bob",)]
    copy.close()
    assert not (daemon.directory / ".board-backup.db").exists() and sorted(folder.iterdir()) == [first]
    assert daemon.back_up() is None  # once a day
    daemon._backed_up = 0.0  # the daemon restarted
    assert daemon.back_up() is None  # the copy of before is less than a day old
    day_before = time.time() - daemon_module.BACKUP_SECONDS - 60
    os.utime(first, (day_before, day_before))
    for stamp in ("20200101-000000", "20200102-000000"):
        (folder / f"board-{stamp}.db").write_text("old")
        os.utime(folder / f"board-{stamp}.db", (day_before, day_before))
    daemon._backed_up = 0.0
    time.sleep(1.1)  # a new name
    second = daemon.back_up()
    assert second is not None and daemon._moving is not None
    daemon._moving.join(10)
    assert sorted(folder.glob("board-*.db")) == [first, second]  # the two latest
    for old in folder.glob("board-*.db"):
        os.utime(old, (day_before, day_before))

    def broken(source: Path, target: Path) -> None:
        target.write_text("half")
        raise OSError("No space left on device")

    monkeypatch.setattr(daemon_module.shutil, "copyfile", broken)
    daemon._backed_up = 0.0
    time.sleep(1.1)
    with caplog.at_level(logging.WARNING, logger="f9_ai"):
        assert daemon.back_up() is not None and daemon._moving is not None
        daemon._moving.join(10)
    assert "The backup of the board failed: No space left on device" in caplog.text
    assert sorted(folder.iterdir()) == [first, second]  # no half copy left behind
    assert not (daemon.directory / ".board-backup.db").exists()


def test_a_daemon_that_does_not_run_is_told_quickly(config_file, tmp_path):
    config = load_config(config_file())
    settings = DaemonConfig(socket.gethostname(), str(tmp_path), free_port(), str(tmp_path))
    link = DaemonLink(settings, [], config.state_dir)
    started = time.monotonic()
    with pytest.raises(HubError, match="its owner starts it with `f9-ai daemon start`"):
        link.call("GET", "/health", "", retry=0.5)
    assert time.monotonic() - started < 10


def test_a_tunnel_takes_the_port_it_prefers_when_it_is_free():
    from f9_ai.compute.tunnel import local_port

    free = free_port()
    assert local_port(free) == free
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        busy = taken.getsockname()[1]
        assert local_port(busy) != busy
    assert local_port(None) > 0


def test_claude_is_ready_on_a_runner_only_with_a_login(tmp_path, monkeypatch, fake_claude):
    from f9_ai.swarm.runner import claude_login

    command, _ = fake_claude
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    assert "no `nope` command here" in str(claude_login("nope"))
    assert "not logged in here" in str(claude_login(str(command)))
    (tmp_path / "claude-config").mkdir()
    (tmp_path / "claude-config" / ".credentials.json").write_text("{}")
    assert claude_login(str(command)) is None
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a key")
    assert claude_login(str(command)) is None


def test_a_runner_renews_your_kerberos_ticket_and_afs_token_every_hour(config_file, tmp_path, monkeypatch):
    ran = tmp_path / "ran.txt"

    def command(name, code=0, said=""):
        path = tmp_path / name
        path.write_text(f'#!/bin/sh\necho {name} "$@" >> {ran}\necho "{said}" >&2\nexit {code}\n')
        path.chmod(0o755)
        return str(path)

    kinit, aklog = command("kinit"), command("aklog")
    monkeypatch.setattr(runner_module, "RENEW_COMMANDS", ((kinit, "-R"), (aklog,)))
    assert runner_module.renew_login() is None
    assert ran.read_text().splitlines() == ["kinit -R", "aklog"]  # the ticket first, then a token with it
    expired = command("expired", 1, "kinit: Ticket expired while renewing credentials")
    monkeypatch.setattr(runner_module, "RENEW_COMMANDS", ((expired, "-R"), (aklog,)))
    assert runner_module.renew_login() == f"`{expired} -R` failed: kinit: Ticket expired while renewing credentials"
    assert ran.read_text().splitlines()[-1] == "expired -R"  # and no token without the ticket
    monkeypatch.setattr(runner_module, "RENEW_COMMANDS", ((str(tmp_path / "nowhere"), "-R"), (aklog,)))
    assert runner_module.renew_login() is None and ran.read_text().splitlines()[-1] == "aklog"  # not here: left out
    renewals = []
    monkeypatch.setattr(runner_module, "renew_login", lambda: renewals.append(1) or "it failed")
    said = []
    monkeypatch.setattr(runner_module.logger, "warning", said.append)
    running = runner_module.Runner(load_config(config_file()), None, "")
    running._ready_at = time.time()  # no readiness in these reports
    running.report()
    running.report()  # within the hour: none again
    wait_for(lambda: len(said) == 1)
    assert renewals == [1] and said[0].startswith("Your Kerberos ticket and AFS token were not renewed: it failed.")
    running._renewed = time.time() - runner_module.RENEW_SECONDS - 1  # an hour later
    running.report()
    wait_for(lambda: len(renewals) == 2)


def test_a_runner_gives_its_cern_models_only_while_the_gateway_answers(tmp_path, monkeypatch):
    from types import SimpleNamespace

    def model(name: str) -> CernModel:
        return CernModel(
            name=name, family="glm", id=name, context=8192, max_tokens=4096, efforts=[], effort=None, request={}
        )

    cern = SimpleNamespace(private=lambda: tmp_path)  # no token of ATLAS Search
    config = SimpleNamespace(
        models={"a": model("a"), "b": model("b")}, cern=cern, claude=None, atlas=AtlasConfig(), indico=IndicoConfig(),
        gitlab=GitLabConfig(), cds=CdsConfig(), swarm=SimpleNamespace(code_dir=""),
    )  # fmt: skip
    monkeypatch.setattr(runner_module, "ready", lambda settings, found: None)  # a key and a running tunnel
    monkeypatch.setattr(runner_module, "proxy_url", lambda settings: "http://127.0.0.1:1")
    asked = []
    monkeypatch.setattr(runner_module.vpn, "reachable", lambda settings, timeout: asked.append(timeout) or False)
    found = runner_module.readiness(config)
    assert found["a"] == found["b"] == runner_module.NO_ANSWER and asked == [runner_module.ANSWER_SECONDS]  # once
    monkeypatch.setattr(runner_module.vpn, "reachable", lambda settings, timeout: True)
    assert runner_module.readiness(config)["a"] is None
    monkeypatch.setattr(runner_module, "ready", lambda settings, found: "No CERN API key")
    assert runner_module.readiness(config)["b"] == "No CERN API key"  # without asking the gateway
    assert runner_module.readiness(config)[runner_module.TUNNEL] is None  # its way to CERN, which needs no key

    def no_tunnel(settings):
        raise GatewayError("The eduVPN session is over: sign in again with `f9-ai cern vpn login`.")

    monkeypatch.setattr(runner_module, "proxy_url", no_tunnel)
    assert runner_module.readiness(config)[runner_module.TUNNEL].startswith("The eduVPN session is over")


def test_a_subforum_has_no_crew_until_its_owner_picks_one_on_its_website(swarm, tmp_path):
    daemon, config, url = swarm
    token = sign_in(daemon)
    forum = join(daemon, config, token, repository(tmp_path / "proj"), crew=None)
    hub = daemon.hubs[forum]
    settings = f"{url}/f/{forum}/api/crew/settings"
    shown = httpx.get(settings, params={"token": token}).json()
    assert shown["settings"] is None and shown["editable"] and shown["offers"] == [] and shown["admin"] is None
    assert shown["suggested"] == {"admin": {"model": "claude", "effort": None}, "models": ["local"]}  # nobody pledges
    daemon.board.set_pledge(ME, 50.0, False)
    daemon.pool.set_budget({"claude": 2})
    shown = httpx.get(settings, params={"token": token}).json()
    assert shown["suggested"]["models"] == ["local", {"model": "claude", "agents": 2}]
    assert [model["name"] for model in shown["models"]] == ["m", "small", "claude"]
    assert shown["models"][2]["efforts"] == ["low", "medium", "high", "xhigh", "max"] and shown["supply"]["m"][
        "users"
    ] == ["F9"]
    assert "roles" not in shown and "mode" not in shown["suggested"]
    assert httpx.get(f"{url}/f/{forum}/api/state", params={"token": token}).json()["crew_set"] is False
    with pytest.raises(BoardError, match="no crew yet: its owner picks the models"):
        start_agent(hub, model="m")
    bob = daemon.board.user_token("bob")
    assert httpx.get(settings, params={"token": bob}).json()["editable"] is False
    assert httpx.post(settings, params={"token": bob}, json=CREW).status_code == 403
    admin = admin_of(daemon, url, forum)
    with pytest.raises(HubError, match="Only the owner of the subforum sets its crew"):
        admin.post("/api/crew/settings", CREW)  # the Admin starts agents on the crew's models, and never sets them
    for wrong, why in (
        ({"admin": None}, "Pick the Admin's model"), ({"admin": {"model": "nope"}}, "local chat or CERN model, not nope"),
        ({"models": []}, "Pick at least one model"), ({"models": ["gpt"]}, "names gpt, which is not in models"),
        ({"mode": "explicit", "agents": [{"role": "worker", "model": "m"}]}, "has admin and models, not agents, mode"),
    ):  # fmt: skip  # the last, a crew of the roles that are gone
        refused = httpx.post(settings, params={"token": token}, json={**CREW, **wrong})
        assert refused.status_code == 400 and why in refused.json()["error"]
    crew = {**CREW, "models": ["local", {"model": "claude", "agents": 1}]}
    answer = httpx.post(settings, params={"token": token}, json=crew)
    assert answer.status_code == 200, answer.text
    offers = [(offer["model"], offer["agents"]) for offer in answer.json()["offers"]]
    assert offers == [("m", None), ("small", None), ("claude", 1)]
    assert answer.json()["admin"] == {"model": "claude", "effort": None}
    start_agent(hub, model="claude")
    with pytest.raises(BoardError, match=r"may have 1 agent\(s\) on claude, and has 1"):
        start_agent(hub, title="Read the data", name="reader", model="claude")
    retire = f"{url}/f/{forum}/api/crew/retire"
    assert httpx.post(retire, params={"token": bob}, json={"agent": "worker-1"}).status_code == 403
    retired = httpx.post(retire, params={"token": token}, json={"agent": "worker-1"})
    assert retired.status_code == 200 and retired.json()["agents"] == []  # its owner retires it on the website
    start_agent(hub, title="Read the data", name="reader", model="claude")  # which leaves the room to the Admin
    reasons = [event["reason"] for event in hub.board.events() if event["kind"] == "crew"]
    assert reasons == ["The crew is set: the Admin on claude, agents on the local models, claude x1."]
    assert httpx.get(f"{url}/f/{forum}/api/state", params={"token": token}).json()["crew_set"] is True
    page = httpx.get(f"{url}/f/{forum}/").text
    assert "const CrewEditor" in page and "{{scripts}}" not in page and 'href="#/crew"' in page
    assert '<details ${kept("briefing")}>' in page  # open sections stay open as the page draws them again
    assert "const TableSort" in page and "TableSort.apply(" in page  # its tables sort by any column
    assert 'id="crew-button" href="#/crew">Crew</a>' in page and '<a href="#/crew">Crew</a>' not in page  # no tab
    again = Swarm(config, daemon.config_file)  # the crew is on the board: it stays when the daemon starts again
    again.load()
    assert [offer.model for offer in again.hubs[forum].crew.offers()] == ["m", "small", "claude"]
    assert again.hubs[forum].config.crew.admin is not None


def test_a_subforum_opens_from_the_website_its_folder_made_by_your_runner(swarm, runner, tmp_path):
    daemon, config, url = swarm
    options = httpx.get(f"{url}/api/new", params={"token": runner.token}).json()
    assert options["runner"]["host"] == runner.host and options["crew"]["suggested"]["admin"]["model"] == "claude"
    assert (options["budget_usd"], options["budget_gpu_hours"]) == (0.0, 0.0)  # no caps unless given
    assert (options["time_limit_minutes"], options["wrap_up_percent"]) == (0.0, 80.0)  # no time limit unless given
    front = httpx.get(f"{url}/").text
    assert "const CrewEditor" in front and 'href="#/new"' in front and 'href="#/pledge"' in front
    assert "const SORTS" in front and "threads.slice().sort(SORTS[sort])" in front  # Hot, New, Top and Active
    assert "const TableSort" in front and "TableSort.apply(" in front
    for gone in ('name="topics"', 'name="check"', 'name="finding_checks"', 'name="freehand"'):  # none of them now
        assert gone not in front
    assert 'class="busy"' in front and "running.map(" in front  # a pc's load as a bar, and what runs on it
    crew = {"admin": {"model": "claude", "effort": "high"}, "models": [{"model": "m", "agents": 1}]}
    data = {
        "title": "Fix the  NaN", "description": "Find why the loss is NaN; done when a test shows it fixed.",
        "workdir": str(repository(tmp_path / "proj")), "crew": crew, "budget_usd": 3, "name": "nan-hunt",
        "external": True, "compact_tokens": 250000,
    }  # fmt: skip
    opened = httpx.post(f"{url}/api/forums", params={"token": runner.token}, json=data, timeout=60)
    assert opened.status_code == 200, opened.text
    forum = opened.json()["forum"]
    assert forum == "nan-hunt" and forums.current(config) == forum  # its name, and the runner made it yours
    board = daemon.board.scope(forum)
    goal = board.get_post(int(board.get("goal_post")))
    assert (goal["title"], goal["body"]) == ("Fix the NaN", data["description"])
    assert board.get("goal") == f"Fix the NaN\n\n{data['description']}"
    assert float(board.get("budget_usd")) == 3.0
    assert board.get("external") == "1" and daemon.hubs[forum].state()["external"]  # the form's box, ticked
    assert 'name="external"> Allow external communication</label>' in front  # what it does, on hover
    assert "can message its Admin with f9-ai talk NAME" in front and "optimized prompts" not in front
    page = httpx.get(f"{url}/f/{forum}/").text  # its owner's caps and stop, and what its side panel tells
    assert 'id="forum-caps"' in page and 'id="stop-forum"' in page and "f9-ai talk" in page
    assert board.get("source") == str(tmp_path / "proj") and (daemon.forums / forum / "repo" / ".git").is_dir()
    hub = daemon.hubs[forum]
    assert hub.crew.agents() == []  # the Admin starts each agent it wants on a task of its own
    assert [(offer.model, offer.agents) for offer in hub.crew.offers()] == [("m", 1)]
    assert hub.config.crew.admin is not None and (hub.config.crew.admin.model, hub.config.crew.admin.effort) == (
        "claude", "high")  # fmt: skip
    assert board.get("compact_tokens") == "250000"  # where Claude Code compacts its Admin's session
    assert hub.desk.order(hub.config.models["claude"])["compact_tokens"] == 250000
    bare = {**data, "workdir": "", "title": "Notes", "name": "notes"}  # without a folder: a repository of its own
    alone = httpx.post(f"{url}/api/forums", params={"token": runner.token}, json=bare, timeout=60).json()["forum"]
    repo = daemon.forums / alone / "repo"
    log = subprocess.run(["git", "-C", str(repo), "log", "--format=%s"], capture_output=True, text=True, check=True)
    assert log.stdout == f"The repository of subforum {alone}\n"
    assert daemon.board.scope(alone).get("run_on") == "any" and daemon.board.scope(alone).get("source") == ""
    shared = subprocess.run(["git", "-C", str(repo), "config", "core.sharedRepository"], capture_output=True, text=True)
    assert shared.stdout.strip() == "group"
    (daemon.forums / "half-0000").mkdir()  # a folder of the subforums takes its name too
    folders = set((daemon.forums).iterdir())
    for wrong, why in (
        ({"title": ""}, "a title"), ({"description": " "}, "Describe the goal"), ({"workdir": "proj"}, "full path"),
        ({"workdir": str(tmp_path / "nope")}, "is no folder"), ({"crew": {"models": ["local"]}},
        "Pick the Admin's model"), ({"compact_tokens": 50000}, "tokens of context or more"),
        ({"name": ""}, "A subforum's name is 3 to 64"),
        ({"name": "Nan Hunt"}, "A subforum's name is 3 to 64"), ({"name": "nan-hunt"}, "is called nan-hunt already"),
        ({"name": "half-0000"}, "is called half-0000 already"),
        ({"seat": True}, "Claude Code no longer plays the Admin"),  # as an f9-ai mcp that started before still asks
    ):  # fmt: skip
        refused = httpx.post(
            f"{url}/api/forums", params={"token": runner.token}, json={**data, "name": "other", **wrong}, timeout=60
        )
        assert refused.status_code == 400 and why in refused.json()["error"]
    assert set(daemon.forums.iterdir()) == folders  # a refused one leaves no folder
    idle = Runner(config, DaemonLink(config.daemon, [], config.state_dir, base=url), runner.token)
    half = daemon.forums / "half-0001"
    idle.folder({"id": "j1", "forum": half.name, "directory": str(half), "workdir": "", "files": {"x": "/nope.yaml"}})
    assert idle.results["j1"][0] == "fail" and not half.exists() and not idle.making  # nor does one half made
    theirs = httpx.post(
        f"{url}/api/forums", params={"token": daemon.board.user_token("bob")}, json={**data, "name": "bobs"}, timeout=60
    )
    assert "Your runner does not run" in theirs.json()["error"]


def test_a_subforum_s_tasks_take_their_share_of_what_the_gpus_draw(swarm, tmp_path):
    daemon, config, url = swarm
    token = sign_in(daemon)
    forum = join(daemon, config, token, repository(tmp_path / "a"), goal="Find the NaN")
    hub = daemon.hubs[forum]
    for model in ("m", "small"):
        task = hub.board.add_task(f"Work on {model}", "", f"on-{model}")
        hub.board.update_task(task, status="working", model=model)

    def server(busy: bool) -> hosts.ServerState:
        return hosts.ServerState(healthy=True, slots=[hosts.SlotState(0, busy, None, None, None, None, None, None)])

    # m works on a, which draws 300 W, and waits on b, at 100 W: its task draws what a does. small, which still loads on
    # a, has no slot in use on b at the probe: its task draws what b does.
    a = HostState(
        servers={"m": server(True), "small": hosts.ServerState(healthy=False)},
        gpus=[hosts.GpuInfo(0, "gpu", 9000, 24000, 90, 300.0)],
    )
    b = HostState(
        servers={"m": server(False), "small": server(False)}, gpus=[hosts.GpuInfo(0, "gpu", 9000, 24000, 0, 100.0)]
    )
    daemon.pool.probe = (time.time(), [state_to_json(a), state_to_json(b)], ["a", "b"])
    hub._last_meter = time.time() - 3600
    hub.meter()
    spend = hub.board.spend()
    assert spend["gpu_hours"] == pytest.approx(2.0, abs=0.01) and spend["kwh"] == pytest.approx(0.4, abs=0.01)
    assert {row["host"]: round(row["kwh"], 2) for row in spend["by_host"]} == {"m": 0.3, "small": 0.1}
    # A model no probe saw serving takes its GPU time, without the energy.
    daemon.pool.probe = (time.time(), [state_to_json(HostState(error="down"))] * 2, ["a", "b"])
    hub._last_meter = time.time() - 3600
    hub.meter()
    assert hub.board.spend()["kwh"] == pytest.approx(0.4, abs=0.01)
    assert hub.board.spend()["gpu_hours"] == pytest.approx(4.0, abs=0.01)
    costs = httpx.get(f"{url}/api/costs", params={"token": token}).json()
    assert costs["total"]["kwh"] == pytest.approx(0.4, abs=0.01) and costs["by_forum"][0]["kwh"] == pytest.approx(
        0.4, abs=0.01
    )


def test_a_topic_shows_its_threads_of_every_subforum_and_of_one_tag_if_asked(swarm, runner, tmp_path):
    daemon, config, url = swarm
    forum = join(daemon, config, runner.token, repository(tmp_path / "a"))
    admin = Actor("admin", "admin")
    posts = (
        ("An old one", "guidance", ["io"]),
        ("Profile first", "finding", ["io"]),
        ("Then cache", "guidance", ["io"]),
        ("Unrelated", "guidance", []),
        ("Newer", "finding", []),
    )
    for title, kind, topics in posts:
        daemon.hubs[forum].post(admin, {"type": kind, "title": title, "body": "Why.", "topics": topics})
    front = httpx.get(f"{url}/api/front", params={"token": runner.token}).json()
    assert "io" in {item["topic"] for item in front["topics"]}
    found = httpx.get(f"{url}/api/topic", params={"token": runner.token, "topic": "io"}).json()
    assert [thread["title"] for thread in found["threads"]] == ["Then cache", "Profile first", "An old one"]
    assert found["types"] == {"guidance": 2, "finding": 1} and "body" not in found["threads"][0]
    tagged = httpx.get(f"{url}/api/topic", params={"token": runner.token, "topic": "io", "type": "guidance"}).json()
    assert [thread["title"] for thread in tagged["threads"]] == ["Then cache", "An old one"]
    assert tagged["types"] == found["types"]  # every tag of the topic, to pick another
    assert httpx.get(f"{url}/api/topic", params={"token": "nope", "topic": "io"}).status_code == 403


def test_the_front_page_has_the_costs_of_every_subforum_and_outside_the_boards(swarm, tmp_path, monkeypatch):
    daemon, config, url = swarm
    token = sign_in(daemon)
    mine = join(daemon, config, token, repository(tmp_path / "a"), goal="Find the NaN")
    theirs = join(
        daemon, config, daemon.board.user_token("bob"), repository(tmp_path / "b"), goal="Speed up the loader"
    )
    daemon.board.scope(mine).record_usage("worker-1", "claude", "claude", input_tokens=1000, usd=1.5, runner=ME)
    daemon.board.scope(theirs).record_usage("worker-1", "claude", "claude", output_tokens=500, usd=0.5, runner="bob")
    daemon.board.scope(theirs).record_usage("worker-2", "m", "local", output_tokens=200, runner=ME)
    daemon.board.scope(theirs).record_gpu("m", 7200, True, None, 100.0)
    daemon.board.scope(f"~{ME}").record_usage(ME, "m", "local", output_tokens=100, role="session", runner=ME)
    monkeypatch.setattr(daemon.pool, "meter", lambda: {(f"~{ME}", "m"): 3600.0, (theirs, "m"): 1800.0})
    daemon.meter(fresh=False)  # your chats' slots on the GPU pcs, and the wakes of bob's Admin there
    costs = httpx.get(f"{url}/api/costs", params={"token": token}).json()
    assert costs["total"] == {"usd": 2.0, "gpu_hours": 3.5, "kwh": 0.2, "tokens": 1800}  # no probe: no power known
    assert [(row["forum"], row["owner"], row["usd"]) for row in costs["by_forum"]] == [
        (mine, ME, 1.5),
        (theirs, "bob", 0.5),
        (f"~{ME}", ME, 0.0),
    ]
    assert (costs["by_forum"][2]["status"], costs["by_forum"][2]["gpu_hours"]) == ("outside", 1.0)  # outside the boards
    assert costs["by_forum"][1]["gpu_hours"] == 2.5 and costs["by_forum"][0]["status"] == "running"
    assert [(row["model"], row["usd"]) for row in costs["by_model"]] == [("claude", 2.0), ("m", 0.0)]
    assert [(row["user"], row["usd"]) for row in costs["by_user"]] == [(ME, 1.5), ("bob", 0.5)]
    session = {"session": "0123456789abcdef", "event": "open", "client": "Claude Code"}
    HubClient(0, token, base=url).post("/api/mcp", session)  # an MCP client of yours, open now
    daemon.show_now()
    front = httpx.get(f"{url}/api/front", params={"token": token}).json()
    assert "spend" not in front  # on the Costs page, not on the side of every page
    assert front["mcp"] == [{"user": ME, "clients": ["Claude Code"], "sessions": 1, "calls": 0, "open": 1, "tools": []}]
    assert httpx.get(f"{url}/api/costs", params={"token": "nope"}).status_code == 403


def counted(cached) -> list[int]:
    """Return the list that grows by one each time `cached` makes its value."""
    made: list[int] = []
    make = cached.make

    def counting() -> Any:
        made.append(1)
        return make()

    cached.make = counting
    return made


def test_what_every_user_sees_is_made_once_for_many_requests_at_once_and_anew_after_a_change(swarm, tmp_path):
    daemon, config, url = swarm
    token = sign_in(daemon)
    join(daemon, config, token, repository(tmp_path / "proj"))
    for cached in (daemon._front, daemon._forums, daemon._activity, daemon._costs):
        cached.seconds = 60.0  # as on F9 AI, where the fixture's are made anew at each request
    fronts, lists = counted(daemon._front), counted(daemon._forums)
    daemon.show_now()
    paths = ["/api/front", "/api/activity", "/api/forums", "/api/costs"] * 6
    with ThreadPoolExecutor(len(paths)) as pool:
        answers = list(pool.map(lambda path: httpx.get(f"{url}{path}", params={"token": token}, timeout=30), paths))
    assert {answer.status_code for answer in answers} == {200}
    assert (len(fronts), len(lists)) == (1, 1)  # the front page, the now and the costs all list the subforums
    daemon.board.set_pledge(ME, 30.0, False)  # behind the website's back: shown once made anew
    assert httpx.get(f"{url}/api/front", params={"token": token}).json()["pledges"] == {}
    httpx.post(f"{url}/api/pledge", params={"token": token}, json={"quota_pct": 40})  # on the website: shown at once
    assert httpx.get(f"{url}/api/front", params={"token": token}).json()["pledges"][ME]["quota_pct"] == 40.0
    assert len(fronts) == 2


def test_a_runners_poll_names_the_copies_of_its_users_subforums_without_listing_every_subforum(swarm, tmp_path):
    daemon, config, url = swarm
    token = sign_in(daemon)
    proj = repository(tmp_path / "proj")
    forum = join(daemon, config, token, proj)
    join(daemon, config, daemon.board.user_token("bob"), repository(tmp_path / "theirs"))
    lists = counted(daemon._forums)
    hello = httpx.post(f"{url}/runner/hello", params={"token": token}, json={"host": "pc1", "cern_ends": None})
    answer = httpx.post(f"{url}/runner/poll", params={"token": hello.json()["runner"]}, json={"wait": 0}).json()
    assert answer["sources"] == [{"forum": forum, "source": str(proj), "repo": str(daemon.forums / forum / "repo")}]
    assert answer["finished"] == [] and lists == []  # bob's is not its user's; and no list of every subforum


def test_a_range_of_history_asked_for_by_many_at_once_is_made_once(swarm, monkeypatch):
    daemon, _, _ = swarm
    made = []
    history = daemon._history

    def slow(*args: Any) -> dict[str, Any]:
        made.append(args)
        time.sleep(0.3)
        return history(*args)

    monkeypatch.setattr(daemon, "_history", slow)
    end = time.time() // 3600 * 3600
    with ThreadPoolExecutor(6) as pool:
        found = list(pool.map(lambda _: daemon.history(end - 86400, end, 3600), range(6)))
    assert len(made) == 1 and all(each is found[0] for each in found)
    assert daemon.history(end - 86400, end, 3600) is found[0] and len(made) == 1  # and kept for HISTORY_SECONDS


def test_a_repository_without_a_commit_is_copied_with_a_first_one_to_branch_from(config_file, tmp_path):
    empty = tmp_path / "project"
    subprocess.run(["git", "init", "-q", str(empty)], check=True)  # git init, and no commit yet
    (tmp_path / "forums").mkdir()
    assert forums.make_folder(tmp_path / "forums" / "talk", empty, {})
    repo = tmp_path / "forums" / "talk" / "repo"
    head = subprocess.run(["git", "-C", str(repo), "log", "--format=%s"], capture_output=True, text=True, check=True)
    assert head.stdout == "The repository of subforum talk\n"  # the work branches from it
    left = subprocess.run(["git", "-C", str(empty), "rev-parse", "-q", "--verify", "HEAD"], capture_output=True)
    assert left.returncode != 0  # the folder itself stays as it is


def test_a_copy_of_a_repository_has_its_submodules_and_so_have_the_worktrees_of_the_work(tmp_path):
    from f9_ai.swarm.branches import drop, start_integration, worktree

    def git(path, *args):
        command = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "protocol.file.allow=always"]
        return subprocess.run([*command, "-C", str(path), *args], capture_output=True, text=True, check=True).stdout

    lib, project = tmp_path / "lib", tmp_path / "project"
    for path in (lib, project):
        git(tmp_path, "init", "-q", str(path))
    (lib / "lib.txt").write_text("lib v1\n")
    git(lib, "add", "-A")
    git(lib, "commit", "-qm", "lib")
    (project / "main.txt").write_text("main\n")
    git(project, "add", "-A")
    git(project, "commit", "-qm", "main")
    git(project, "submodule", "-q", "add", str(lib), "deps/lib")
    git(project, "commit", "-qm", "the library")
    (tmp_path / "forums").mkdir()
    directory = tmp_path / "forums" / "subs"
    assert forums.make_folder(directory, project, {})
    repo = directory / "repo"
    assert (repo / "deps" / "lib" / "lib.txt").read_text() == "lib v1\n"  # from your folder's checkout of it
    project.rename(tmp_path / "gone")  # the runners of others never read your folder: the copy has the submodules
    lib.rename(tmp_path / "gone-lib")
    start_integration(repo, directory)
    assert (directory / "worktrees" / "integration" / "deps" / "lib" / "lib.txt").is_file()
    path, _ = worktree(repo, directory, {"id": 3, "kind": "work", "parent": None}, "worker-1")
    assert (path / "deps" / "lib" / "lib.txt").read_text() == "lib v1\n"  # its agent builds and runs with them
    drop(repo, path)
    assert not path.exists()  # and the worktree goes with them when its task ends


def test_a_subforum_is_named_with_lower_case_letters_digits_and_dashes_and_no_other_subforum_had_its_name():
    assert forums.check_name(" loss-nan ", []) == "loss-nan"
    for wrong in ("ab", "Loss", "loss-", "-loss", "1loss", "loss_nan", "a" * 65):
        with pytest.raises(ValueError, match="3 to 64 lower case letters"):
            forums.check_name(wrong, [])
    with pytest.raises(ValueError, match="called loss-nan already"):
        forums.check_name("loss-nan", ["loss-nan"])


def test_the_pledges_of_agents_by_model_turn_once_into_shares_and_the_masters_budget(tmp_path, config_file):
    path = tmp_path / "board.db"
    old = sqlite3.connect(path)  # a board of before: agents at once by model, and dollars of extra usage
    old.execute(
        "CREATE TABLE pledges (name TEXT PRIMARY KEY, models TEXT NOT NULL DEFAULT '{}', updated REAL NOT NULL,"
        " quota_pct REAL NOT NULL DEFAULT 50, extra_usd REAL NOT NULL DEFAULT 0)"
    )
    rows = [
        ("ann", '{"claude": 3, "glm": 2}', 40.0, 5.0), ("bob", '{"glm": 1}', 50.0, 0.0), ("carol", "{}", 50.0, 0.0),
        ("dave", '{"claude": 2, "glm": 0}', 70.0, 0.0),
    ]  # fmt: skip
    old.executemany("INSERT INTO pledges (name, models, updated, quota_pct, extra_usd) VALUES (?, ?, 0, ?, ?)", rows)
    old.commit()
    old.close()
    board = Board_(tmp_path)
    glm = CernModel(name="glm", family="glm", id="glm-x", context=32768)
    models = {**load_config(config_file()).models, "glm": glm}
    pool = Pool(models, board)
    assert pool.budget == {"claude": 5, "glm": 3}  # the masters' budget starts from what was pledged in all
    turned = {user: (pledge["quota_pct"], pledge["cern"]) for user, pledge in board.pledges().items()}
    assert turned == {"ann": (40.0, True), "bob": (0.0, True), "carol": (0.0, False), "dave": (70.0, False)}
    assert board._all("SELECT DISTINCT models, extra_usd FROM pledges") == [{"models": "{}", "extra_usd": 0.0}]
    board.set_pledge("bob", 20.0, True)
    pool.set_budget({"claude": 1})
    again = Pool(models, board)  # the daemon starts again: nothing turns twice
    assert again.budget == {"claude": 1} and board.pledge_of("bob")["quota_pct"] == 20.0
    (tmp_path / "new").mkdir()
    fresh = Board_(tmp_path / "new")  # a board made new: its pledges are shares from the start
    fresh.set_pledge("ann", 30.0, False)
    assert Pool(models, fresh).budget == {} and fresh.pledge_of("ann")["quota_pct"] == 30.0


def test_the_front_page_shows_each_user_of_mcp_of_the_last_day_once_with_the_tools_they_called(swarm):
    daemon, _, _ = swarm
    board = daemon.board

    def told(user, session, client, tools, event="ping"):
        """Have the MCP client `client` of `user` tell its tool calls since it last told, as `f9-ai mcp` does."""
        daemon.mcp(user, {"session": session * 16, "client": client, "tools": tools, "event": event})

    told(ME, "0", "VS Code", {"mcp__f9-ai__knowledge_search": 2}, "close")
    told(ME, "1", "Claude Code", {"mcp__f9-ai__indico_read": 1})
    told(ME, "2", "Claude Code", {"mcp__f9-ai__knowledge_search": 1})
    told("bob", "3", "Claude Code", {"mcp__f9-ai__models": 1})
    told("carol", "4", "Claude Code", {"mcp__f9-ai__knowledge_search": 9})
    told("dave", "5", "Claude Code", {"mcp__f9-ai__aos_search": 50})
    board._db.execute("UPDATE sessions SET seen = seen - 90000 WHERE user = 'carol'")  # a day and more ago
    board._db.execute("UPDATE tools SET time = time - 90000 WHERE actor IN ('carol', 'dave')")
    board._db.execute("UPDATE sessions SET seen = seen - 600 WHERE user = 'bob'")  # quiet for ten minutes: over
    told("dave", "5", "Claude Code", {"mcp__f9-ai__aos_search": 1})  # a session of yesterday, open still
    assert sorted(daemon.mcp_users(), key=lambda found: ["bob", "dave", ME].index(found["user"])) == [
        {"user": "bob", "clients": ["Claude Code"], "sessions": 1, "calls": 1, "open": 0, "tools": [["models", 1]]},
        {"user": "dave", "clients": ["Claude Code"], "sessions": 1, "calls": 1, "open": 1, "tools": [["aos_search", 1]]},
        {"user": ME, "clients": ["Claude Code", "VS Code"], "sessions": 3, "calls": 4, "open": 2,
         "tools": [["knowledge_search", 3], ["indico_read", 1]]},
    ]  # fmt: skip  # the calls of the day alone, which its tools add up to


def test_the_masters_budget_caps_the_agents_of_a_local_model_and_at_0_its_agents_wait(tmp_path, config_file):
    pool = Pool(load_config(config_file()).models, Board_(tmp_path))
    runner = pool.hello(ME, "pc", {}, None)  # it reaches the GPU pcs
    assert pool.supply()["m"]["agents"] == 2 and pool.supply()["m"]["budget"] is None  # a slot on each of its pcs
    pool.set_budget({"m": 1, "small": 0})
    found = pool.supply()
    assert (found["m"]["agents"], found["m"]["budget"], found["m"]["why"]) == (1, 1, None)  # at most one
    assert (found["small"]["agents"], found["small"]["why"]) == (0, "the masters' budget gives it no agent")
    assert pool.admits("a", ME, "m", 2) and not pool.admits("a", ME, "small", 1)
    pool.start("a", ME, "t1", "m", [], {}, tmp_path / "log", "m", False)
    assert not pool.admits("b", "bob", "m", 2)  # its one agent runs: the slot left waits
    pool.start("a", ME, "wake", "m", [], {}, tmp_path / "log", "m", True, own=True)  # its owner's own: no budget's
    with pytest.raises(RuntimeError, match="No runner can take a process on small"):
        pool.start("a", ME, "t2", "m", [], {}, tmp_path / "log", "small", False)
    pool.lease(runner.token, "m", 4)  # a slot for its user's own session, such as their chat: the cap counts agents
    assert pool._paid("m") == 1 and runner.token in pool.runners
    pool.set_budget({})  # no cap: their slots again
    assert pool.admits("b", "bob", "m", 4) and pool.supply()["small"]["why"] is None


def test_the_admins_meter_has_no_free_agent_on_a_local_model_the_masters_budget_stops(
    config_file, tmp_path, monkeypatch
):
    hub = make_swarm(config_file, tmp_path, monkeypatch, crew={"admin": {"model": "claude"}, "models": ["local"]})
    supply = {
        "m": {"backend": "local", "agents": 1, "hosts": ["a", "b"], "online": True, "budget": 1, "free": 1, "why": None},
        "small": {"backend": "local", "agents": 0, "hosts": ["b"], "online": True, "budget": 0, "free": 0,
                  "why": "the masters' budget gives it no agent"},
    }  # fmt: skip
    monkeypatch.setattr(hub.crew.executor, "supply", lambda: supply)  # as the daemon's pool says it
    assert hub.desk.meter()["free"] == {"m": 1, "small": 0}
    assert meter_text(hub.desk.meter()).endswith("| free now: m 1.")  # its agents wait for room on small
    hub.board.close()


def test_the_pool_says_why_the_runners_of_a_pledged_model_do_not_give_it(tmp_path):
    board = Board_(tmp_path)
    glm = CernModel(name="glm", family="glm", id="glm-x", context=32768)
    pool = Pool({"glm": glm}, board)
    board.set_pledge("bob", 0.0, True)
    pool.set_budget({"glm": 2})
    runner = pool.hello("bob", "pc17", {"glm": "The eduVPN tunnel to CERN does not run on this machine"}, None)
    assert pool.supply()["glm"] == {
        "backend": "cern", "agents": 2, "users": ["bob"], "givers": ["bob"], "online": 0, "running": 0, "free": 0,
        "why": "The eduVPN tunnel to CERN does not run on this machine",
    }  # fmt: skip
    runner.ready["glm"] = None  # its tunnel runs now
    assert pool.supply()["glm"]["online"] == 2 and pool.supply()["glm"]["why"] is None
    pool.start("x", "bob", "t1", "m", [], {}, tmp_path / "log", "glm", False)
    pool.start("x", "bob", "wake", "m", [], {}, tmp_path / "log", "glm", False, own=True)  # its own: no pledge's
    assert (pool.supply()["glm"]["running"], pool.supply()["glm"]["free"]) == (1, 1)  # of every subforum's agents


def test_the_admins_wake_runs_on_its_owners_account_without_a_pledge(tmp_path):
    board = Board_(tmp_path)
    pool = Pool({"claude": CLAUDE, "opus": OPUS}, board)
    board.set_pledge(ME, 0.0, False)  # no Claude of yours for the swarm
    board.set_pledge("bob", 50.0, False)
    pool.set_budget({"claude": 1, "opus": 2})
    pool.hello("bob", "pc17", {}, None)
    runner = pool.hello(ME, "pc18", {}, 1800000000.0)
    with pytest.raises(RuntimeError, match="No runner can take"):
        pool.start("a", ME, "t1", "m", [], {}, tmp_path / "log", "opus", True)  # an agent of yours needs your pledge
    assert pool.start("a", ME, "wake", "m", [], {}, tmp_path / "log", "opus", True, own=True) == ME  # the wake not
    assert pool.processes["a/wake"].runner == runner.token  # on the owner's runner, never on bob's
    assert pool.start("a", ME, "wake2", "m", [], {}, tmp_path / "log", "claude", True, own=True) == ME
    assert pool.admits("a", ME, "claude", None)  # a wake leaves the pledge to the agents
    runner.ready["opus"] = "Claude Code is not logged in here"
    with pytest.raises(RuntimeError, match="No runner can take"):  # bob's runner has opus, and never takes it
        pool.start("a", ME, "wake3", "m", [], {}, tmp_path / "log", "opus", False, own=True)


def test_an_owner_deletes_a_subforum_of_theirs_and_what_it_spent_stays(swarm, tmp_path):
    daemon, config, url = swarm
    token = sign_in(daemon)
    forum = join(daemon, config, token, repository(tmp_path / "a"))
    other = join(daemon, config, daemon.board.user_token("bob"), repository(tmp_path / "b"), goal="Speed up the loader")
    daemon.board.scope(forum).record_usage("worker-1", "claude", "claude", usd=0.5, runner=ME)
    daemon.hubs[forum].post(Actor("admin", "admin"), {"type": "guidance", "title": "Look at the loss"})
    bob = daemon.board.user_token("bob")
    assert httpx.post(f"{url}/f/{forum}/api/delete", params={"token": bob}).status_code == 403  # not his
    assert 'id="delete-forum"' in httpx.get(f"{url}/f/{forum}/").text
    answer = httpx.post(f"{url}/f/{forum}/api/delete", params={"token": token}, json={}, timeout=60)
    assert answer.status_code == 200 and answer.json() == {"deleted": forum, "left": []}
    assert forum not in daemon.board.forums() and forum not in daemon.hubs and not (daemon.forums / forum).exists()
    assert other in daemon.board.forums() and other in daemon.hubs
    assert daemon.board.scope(forum).get("goal") == "" and daemon.board.scope(forum).actors() == []
    assert daemon.board.scope(forum).search("loss") == [] and daemon.board.scope(forum).threads() == []
    daemon.board._db.execute("INSERT INTO posts_fts(posts_fts, rank) VALUES ('integrity-check', 1)")  # the index too
    costs = httpx.get(f"{url}/api/costs", params={"token": token}).json()
    assert costs["total"]["usd"] == 0.5 and costs["by_forum"][0] == {
        **costs["by_forum"][0],
        "forum": forum,
        "status": "deleted",
    }
    assert httpx.get(f"{url}/f/{forum}/api/state", params={"token": token}).status_code == 404
    assert httpx.post(f"{url}/f/{forum}/api/delete", params={"token": token}).status_code == 404


def test_the_pledges_page_shows_until_when_each_users_cern_pledge_lasts(swarm):
    daemon, _, url = swarm
    token = sign_in(daemon)
    runner = daemon.pool.hello(ME, "pc18", {}, None)
    assert daemon.pool.listing()[0]["cern_ends"] is None  # never signed in to CERN's eduVPN
    daemon.pool.poll(runner.token, {"ready": {}, "cern_ends": 1800000000.0}, 0)  # its session, with its readiness
    assert [found["cern_ends"] for found in daemon.front(ME)["runners"]] == [1800000000.0]
    page = httpx.get(f"{url}/", params={"token": token}).text
    assert "<th>CERN models</th>" in page and "runner.cern_ends" in page and 'id="notice"' not in page
    assert "no answer from CERN" in page  # its runner's check that the gateway answers
    assert "<th>Claude subscription</th>" in page and "the account's ${label}" in page and "runner.quota_why" in page
    assert "<th>Extra usage</th>" not in page and "extra_usd" not in page  # F9 AI pays nothing beyond a subscription
    assert 'name="quota" type="number" min="0" max="100"' in page  # your pledge's share of the week, 0 for none
    assert "percent of the week of your Claude subscription, 0 for none" in page
    assert "The share counts what F9 AI itself used" not in page and "; F9 AI used ${Math.round(" in page
    assert 'name="cern" type="checkbox"' in page and "cern: given ? given.checked" in page  # your CERN models or not
