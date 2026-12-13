"""F9 AI's masters steer the whole swarm: every subforum, process, server, runner and user, each action with a
reason that their log keeps and the subforum concerned hears.
"""

import argparse
import json
import threading
from types import SimpleNamespace

import httpx
import pytest
from test_daemon import ME, join, repository, sign_in, swarm, wait_for  # noqa: F401  the fixture

from f9_ai.cli import master as master_commands
from f9_ai.compute import hosts
from f9_ai.swarm import runner as runner_module
from f9_ai.swarm.client import HubClient, HubError
from f9_ai.swarm.link import FORUM_HEADER, DaemonConfig, DaemonLink
from f9_ai.swarm.pool import LOCAL, MAX_BUDGET, Process, Runner
from f9_ai.swarm.powers import Forbidden


@pytest.fixture
def master(swarm, tmp_path):  # noqa: F811  the fixture of test_daemon
    """Return the daemon, its URL, the token of the user running the tests, whom the config makes its master, and
    the token and subforum of bob, who is not.
    """
    daemon, config, url = swarm
    daemon.settings.masters = [ME]
    mine = sign_in(daemon)
    bob = daemon.board.user_token("bob")
    forum = join(daemon, config, bob, repository(tmp_path / "bob"))
    return SimpleNamespace(daemon=daemon, config=config, url=url, mine=mine, bob=bob, forum=forum)


def call(found, token, path, data=None):
    """Return the daemon's answer to a GET, or with `data` a POST, of `path` by the user of `token`."""
    if data is None:
        return httpx.get(f"{found.url}{path}", params={"token": token})
    return httpx.post(f"{found.url}{path}", params={"token": token}, json=data)


def logged(board):
    """Return what the masters' events on `board` say."""
    return [event["reason"] for event in board.events(limit=50) if event["kind"] == "master"]


def test_only_a_master_sees_and_steers_the_whole_swarm(master):
    daemon = master.daemon
    seen = call(master, master.mine, "/api/master").json()
    assert {forum["forum"]: forum["owner"] for forum in seen["forums"]} == {master.forum: "bob"}
    assert {user["name"]: user["master"] for user in seen["users"]} == {ME: True, "bob": False}
    assert seen["jobs"] == [] and seen["runners"] == [] and len(seen["hosts"]) == 2 and seen["log"] == []
    assert all("token" not in user for user in seen["users"])  # no master sees another's token
    assert call(master, master.bob, "/api/master").status_code == 403
    refused = call(master, master.bob, f"/api/master/forums/{master.forum}/pause", {"reason": "mine now"})
    assert refused.status_code == 403 and "masters" in refused.json()["error"]
    assert call(master, master.mine, "/api/user").json() == {"user": ME, "master": True}
    assert call(master, master.bob, "/api/user").json() == {"user": "bob", "master": False}
    assert call(master, master.mine, "/api/front").json()["master"] is True
    unsaid = call(master, master.mine, f"/api/master/forums/{master.forum}/pause", {"reason": "  "})
    assert unsaid.status_code == 400 and "Say why" in unsaid.json()["error"]
    daemon.settings.masters = None  # by default, the user the daemon runs as
    assert daemon.is_master(ME) and not daemon.is_master("bob")
    daemon.settings.masters = []
    assert not daemon.is_master(ME)


def test_a_master_pauses_resumes_stops_and_caps_any_subforum_and_its_owner_hears_why(master):
    daemon, forum = master.daemon, master.forum
    board = daemon.board.scope(forum)
    path = f"/api/master/forums/{forum}"
    paused = call(master, master.mine, f"{path}/pause", {"reason": "pc04 is needed for a training run"}).json()
    assert paused["status"] == "paused" and paused["paused_by"] == f"{ME}: pc04 is needed for a training run"
    state = call(master, master.bob, f"/f/{forum}/api/state").json()
    assert state["status"] == "paused" and state["paused_by"].endswith("training run")  # its owner sees why
    heard = f"F9 AI's master {ME} paused subforum {forum} of bob: the tasks that run finish, and nothing new starts"
    assert logged(board) == [f"{heard}: pc04 is needed for a training run"]
    assert logged(daemon.board) == logged(board)  # and the masters' log keeps it
    capped = call(master, master.mine, f"{path}/budget", {"budget_usd": 5, "reason": "a day's worth"}).json()
    assert capped["status"] == "paused" and board.get("budget_usd") == "5.0"  # a master's pause holds
    assert "set the caps of subforum" in logged(board)[0] and "budget_usd 5" in logged(board)[0]
    timed = {"time_limit_minutes": 90, "wrap_up_percent": 70, "reason": "a talk needs no more"}
    call(master, master.mine, f"{path}/budget", timed)
    assert (board.get("time_limit_minutes"), board.get("wrap_up_percent")) == ("90.0", "70.0")
    assert "time_limit_minutes 90, wrap_up_percent 70" in logged(board)[0]
    bad = call(master, master.mine, f"{path}/budget", {"wrap_up_percent": 150, "reason": "x"})
    assert bad.status_code == 400 and "at most 100" in bad.json()["error"]
    resumed = call(master, master.mine, f"{path}/resume", {"reason": "the run is over"}).json()
    assert resumed == {"forum": forum, "status": "running", "paused_by": ""}
    again = call(master, master.mine, f"{path}/resume", {"reason": "twice"})
    assert again.status_code == 400 and "not paused" in again.json()["error"]
    daemon.hubs[forum].pause("cap", "a cap")  # a pause not of a master, such as a cap's, a budget lifts
    board.set("paused_by", "")
    call(master, master.mine, f"{path}/budget", {"budget_usd": 9, "reason": "more"})
    assert board.get("status") == "running"
    call(master, master.mine, f"{path}/stop", {"reason": "it is done"})
    hub = daemon.hubs.get(forum)  # read once: the daemon's round may close it meanwhile
    assert hub is None or hub.stopping
    assert call(master, master.mine, "/api/master/forums/nope/pause", {"reason": "x"}).status_code == 404


def test_a_master_deletes_a_subforum_of_another_user_once_its_name_is_typed(master):
    daemon, forum = master.daemon, master.forum
    path = f"/api/master/forums/{forum}/delete"
    unsure = call(master, master.mine, path, {"reason": "abandoned"})
    assert unsure.status_code == 400 and f"Type the name of the subforum, {forum}" in unsure.json()["error"]
    assert call(master, master.mine, path, {"reason": "abandoned", "confirm": "other"}).status_code == 400
    deleted = call(master, master.mine, path, {"reason": "abandoned", "confirm": forum}).json()
    assert deleted["deleted"] == forum and forum not in daemon.board.forums()
    assert logged(daemon.board) == [f"F9 AI's master {ME} deleted subforum {forum} of bob: abandoned"]
    mine = join(daemon, master.config, master.mine, repository(daemon.forums.parent / "mine"))
    with pytest.raises(Forbidden, match="not yours"):
        daemon.delete_forum(mine, "bob", master=True)  # no one but a master deletes another's, even asking as one


def test_a_master_kills_the_processes_of_any_subforum_and_may_cancel_their_tasks(master):
    daemon, forum = master.daemon, master.forum
    pool, board = daemon.pool, daemon.board.scope(forum)
    task = board.add_task("Fix the loss", "Find where the loss goes NaN.", "nan-hunter")
    other = board.add_task("Check the scheduler", "Check the warm-up of the scheduler.", "scheduler-check")
    runner = Runner("bob", "pc9", {"claude": None}, None, quota_pct=50.0)
    pool.runners[runner.token] = runner
    for number in (task, other):
        pool.processes[f"{forum}/t{number}"] = Process(forum, f"t{number}", "claude", runner.token, "bob", owner="bob")
    jobs = call(master, master.mine, "/api/master").json()["jobs"]
    assert [(job["what"], job["user"], job["host"]) for job in jobs] == [
        (f"t{task} Fix the loss", "bob", "pc9"),
        (f"t{other} Check the scheduler", "bob", "pc9"),
    ]
    path = "/api/master/jobs/kill"
    killed = call(master, master.mine, path, {"key": f"{forum}/t{task}", "reason": "it loops"}).json()
    assert killed == {"killed": [f"{forum}/t{task}"], "cancelled": []}
    assert runner.jobs == [{"kind": "kill", "key": f"{forum}/t{task}"}]
    assert logged(board) == [f"F9 AI's master {ME} killed the process of task t{task} of subforum {forum}: it loops"]
    runner.jobs.clear()
    pool.processes[f"{forum}/t{task}"].code = -9
    ended = call(master, master.mine, path, {"forum": forum, "terminate": True, "cancel": True, "reason": "wrong plan"})
    assert ended.json() == {"killed": [f"{forum}/t{other}"], "cancelled": [f"{forum}/t{other}"]}
    assert runner.jobs == [{"kind": "terminate", "key": f"{forum}/t{other}"}]
    assert board.get_task(other)["status"] == "cancelled" and board.get_task(task)["status"] != "cancelled"
    assert "terminated the process of task" in logged(board)[0] and "and cancelled its task" in logged(board)[0]
    unnamed = call(master, master.mine, path, {"reason": "all"})
    assert unnamed.status_code == 400 and "Name the processes" in unnamed.json()["error"]
    assert call(master, master.mine, path, {"user": "carol", "reason": "x"}).status_code == 404


def test_a_master_stops_a_server_through_the_runner_whose_user_started_it(master, monkeypatch):
    daemon = master.daemon
    reaching = Runner("bob", "pc9", {}, None)
    away = Runner("carol", "laptop", {LOCAL: "no Kerberos ticket"}, None)
    for runner in (reaching, away):
        daemon.pool.runners[runner.token] = runner
    path = "/api/master/servers/stop"
    asked = call(master, master.mine, path, {"host": "b", "model": "small", "reason": "pc b is needed"}).json()
    assert asked == {"asked": ["bob"]} and away.jobs == []
    why = f"F9 AI's master {ME} asked: pc b is needed"  # the runner's log says it
    assert reaching.jobs == [{"kind": "stop_server", "host": "b", "model": "small", "why": why}]
    assert logged(daemon.board) == [f"F9 AI's master {ME} stopped the server of small on b: pc b is needed"]
    assert call(master, master.mine, path, {"host": "a", "model": "small", "reason": "x"}).status_code == 404
    stopped = []
    monkeypatch.setattr(hosts.Server, "stop", lambda server: stopped.append((server.host.name, server.name)) or "ok")
    runner_module.Runner.stop_server(SimpleNamespace(config=master.config), reaching.jobs[0])
    runner_module.Runner.stop_server(SimpleNamespace(config=master.config), {"host": "a", "model": "m"})
    assert stopped == [("b", "small"), ("a", "m")]  # its own server there, which only the runner of its user stops


def test_a_master_drains_and_disconnects_a_runner(master):
    daemon = master.daemon
    pool = daemon.pool
    runner = Runner("bob", "pc9", {"claude": None}, None, quota_pct=50.0)
    pool.runners[runner.token] = runner
    pool.set_budget({"claude": 2})
    path = "/api/master/runners/bob"
    assert call(master, master.mine, f"{path}/drain", {"reason": "pc9 reboots"}).json()["action"] == "drain"
    with pytest.raises(RuntimeError, match="No runner can take"):
        pool.start(master.forum, "bob", "t1", "m", [], {}, daemon.directory / "log", "claude", False)
    with pytest.raises(RuntimeError, match="No runner can take"):  # nor a wake of its user's Admin
        pool.start(master.forum, "bob", "wake", "m", [], {}, daemon.directory / "log", "claude", False, own=True)
    assert not pool.admits(master.forum, "bob", "claude", None)
    assert call(master, master.mine, "/api/master").json()["runners"][0]["draining"] is True
    call(master, master.mine, f"{path}/undrain", {"reason": "back"})
    assert pool.start(master.forum, "bob", "t1", "m", [], {}, daemon.directory / "log", "claude", False) == "bob"
    call(master, master.mine, f"{path}/disconnect", {"reason": "it runs an old checkout"})
    answer = pool.poll(runner.token, {}, 0)
    assert answer["stop"] and answer["why"].endswith("disconnected it: it runs an old checkout")
    assert runner.token not in pool.runners and pool.processes[f"{master.forum}/t1"].code is not None
    assert call(master, master.mine, f"{path}/drain", {"reason": "x"}).status_code == 404  # none is connected now
    assert [line for line in logged(daemon.board) if "runner of bob" in line][-1].endswith("pc9 reboots")


def test_a_master_signs_a_user_out_and_blocks_them_but_no_master(master):
    daemon = master.daemon
    path = "/api/master/users/bob"
    running = daemon.pool.hello("bob", "pc9", {}, None)
    call(master, master.mine, f"{path}/signout", {"reason": "the link leaked"})
    assert call(master, master.bob, "/api/user").status_code == 403  # the old token works no more
    answer = daemon.pool.poll(running.token, {}, 0)  # nor the runner, which polls with a token of its own
    assert answer["stop"] and answer["why"] == f"F9 AI's master {ME} signed bob out: the link leaked"
    assert logged(daemon.board)[0].startswith(f"F9 AI's master {ME} signed bob out: their links, sign-in and runner")
    users = {user["name"]: user for user in call(master, master.mine, "/api/master").json()["users"]}
    assert users["bob"]["signed_out"] > 0 and users[ME]["signed_out"] == 0
    renewed = daemon.board.user_token("bob")  # bob signs in again
    assert renewed != master.bob and call(master, renewed, "/api/user").json()["user"] == "bob"
    users = {user["name"]: user for user in call(master, master.mine, "/api/master").json()["users"]}
    assert users["bob"]["signed_out"] == 0
    runner = Runner("bob", "pc9", {}, None)
    daemon.pool.runners[runner.token] = runner
    blocked = call(master, master.mine, f"{path}/block", {"reason": "runs jobs on pc04 outside the swarm"}).json()
    assert blocked == {"user": "bob", "blocked": f"{ME}: runs jobs on pc04 outside the swarm"}
    refused = call(master, renewed, "/api/front")
    assert refused.status_code == 403 and "blocked bob" in refused.json()["error"] and runner.stop
    call(master, master.mine, f"{path}/unblock", {"reason": "sorted out"})
    assert call(master, renewed, "/api/user").status_code == 200
    mine = call(master, master.mine, f"/api/master/users/{ME}/block", {"reason": "x"})
    assert mine.status_code == 400 and "no one blocks" in mine.json()["error"]
    assert call(master, master.mine, "/api/master/users/carol/block", {"reason": "x"}).status_code == 404
    users = {user["name"]: user for user in call(master, master.mine, "/api/master").json()["users"]}
    assert users["bob"]["blocked"] == "" and users["bob"]["subforums"] == 1


def test_nobody_acts_as_the_admin_of_a_subforum_from_outside_its_website_a_master_neither(master):
    daemon, forum = master.daemon, master.forum
    reader = HubClient(0, master.mine, base=master.url, headers={FORUM_HEADER: forum, "X-F9-As": "admin"})
    assert reader.get("/api/me")["rank"] == "viewer"  # the master reads it, as everyone does
    with pytest.raises(HubError, match="may not post"):
        reader.post("/api/posts", {"type": "guidance", "title": "Profile first"})
    assert logged(daemon.board.scope(forum)) == []


def test_the_masters_are_a_list_of_user_names():
    assert DaemonConfig(masters=[" jang ", ""]).masters == ["jang"] and DaemonConfig().masters is None
    with pytest.raises(ValueError, match="a list of user names"):
        DaemonConfig(masters="jang")


def test_the_command_line_of_a_master_shows_the_swarm_and_acts_with_a_reason(master, capsys):
    link = DaemonLink(master.config.daemon, [], master.config.state_dir, base=master.url)

    def run(token=master.mine, **args):
        return master_commands._act(argparse.Namespace(**args), link, token)

    assert run(master_command="status") == 0
    shown = capsys.readouterr().out
    assert shown.startswith("Subforums\n") and master.forum in shown and "What the masters did" in shown
    assert run(master_command="pause", forum=master.forum, reason="pc04 is needed") == 0
    assert capsys.readouterr().out == f"Subforum {master.forum}: paused.\n"
    assert master.daemon.board.scope(master.forum).get("paused_by") == f"{ME}: pc04 is needed"
    run(master_command="caps", forum=master.forum, usd=4.0, gpu_hours=None, hours=2.0, wrap_up=None, reason="enough")
    assert master.daemon.board.scope(master.forum).get("budget_usd") == "4.0"
    assert master.daemon.board.scope(master.forum).get("time_limit_minutes") == "120.0"  # its time limit, too
    with pytest.raises(HubError, match="masters"):
        run(master.bob, master_command="status")
    run(master_command="delete", forum=master.forum, reason="done with it")  # its name, typed on the command line
    assert master.forum not in master.daemon.board.forums()


def test_a_master_sets_the_admin_of_any_subforum_as_its_owner_would(master, capsys):
    daemon, forum = master.daemon, master.forum
    path = f"/api/master/forums/{forum}/crew"
    set_ = call(master, master.mine, path, {"admin": {"model": "claude", "effort": "high"}, "reason": "it needs one"})
    assert set_.status_code == 200, set_.text
    crew = json.loads(daemon.board.scope(forum).get("crew"))
    assert crew == {"admin": {"model": "claude", "effort": "high"}, "models": ["local", "claude"]}  # the rest as it was
    assert logged(daemon.board.scope(forum)) == [
        f"F9 AI's master {ME} set the crew of subforum {forum}: its Admin on claude at effort high: it needs one"
    ]
    assert call(master, master.mine, "/api/master").json()["forums"][0]["admin"]["model"] == "claude"
    unsaid = call(master, master.mine, path, {"reason": "x"})
    assert unsaid.status_code == 400 and "Give the crew" in unsaid.json()["error"]
    link = DaemonLink(master.config.daemon, [], master.config.state_dir, base=master.url)
    args = argparse.Namespace(master_command="admin", forum=forum, model="claude", effort=None, reason="its own")
    assert master_commands._act(args, link, master.mine) == 0
    assert capsys.readouterr().out == f"The Admin of {forum} runs on claude.\n"
    assert json.loads(daemon.board.scope(forum).get("crew"))["admin"] == {"model": "claude", "effort": None}


def test_its_owner_from_its_page_or_a_master_wakes_the_admin_now(master):
    daemon, forum = master.daemon, master.forum
    board = daemon.board.scope(forum)
    assert httpx.post(f"{master.url}/f/{forum}/api/wake", params={"token": master.mine}).status_code == 403  # a reader
    woke = httpx.post(f"{master.url}/f/{forum}/api/wake", params={"token": master.bob})
    assert woke.status_code == 200 and board.get("wake_asked") == "bob"
    board.set("wake_asked", "")
    asked = call(master, master.mine, f"/api/master/forums/{forum}/wake", {"reason": "it sleeps on a blocker"})
    assert asked.status_code == 200 and board.get("wake_asked") == ME
    assert logged(board) == [f"F9 AI's master {ME} woke the Admin of subforum {forum}: it sleeps on a blocker"]
    link = DaemonLink(master.config.daemon, [], master.config.state_dir, base=master.url)
    args = argparse.Namespace(master_command="wake", forum=forum, reason="from the command line")
    assert master_commands._act(args, link, master.mine) == 0 and board.get("wake_asked") == ME


def test_a_master_sets_the_swarms_budget_of_agents_by_claude_and_cern_model(master, capsys):
    daemon = master.daemon
    overview = call(master, master.mine, "/api/master").json()
    assert overview["budget"] == {} and overview["max_budget"] == MAX_BUDGET  # none at first: no pledge made one
    assert [(model["name"], model["backend"], model["users"]) for model in overview["models"]] == [
        ("m", "local", ["F9"]), ("small", "local", ["F9"]), ("claude", "claude", []),
    ]  # fmt: skip
    path = "/api/master/budget"
    assert call(master, master.bob, path, {"reason": "mine", "budget": {"claude": 9}}).status_code == 403
    refused = call(master, master.mine, path, {"reason": "more", "budget": {"nope": 2}})
    assert refused.status_code == 400 and "no model of F9 AI that agents run on" in refused.json()["error"]
    assert call(master, master.mine, path, {"budget": {"claude": 4}}).status_code == 400  # without a reason
    done = call(master, master.mine, path, {"reason": "a busy week", "budget": {"claude": 4}}).json()
    assert done == {"budget": {"claude": 4}} and daemon.pool.budget == {"claude": 4}
    assert json.loads(daemon.board.swarm_setting("budget")) == {"claude": 4}  # kept for the daemon's next start
    assert logged(daemon.board)[0] == f"F9 AI's master {ME} set the agent budget to claude x4: a busy week"
    daemon.board.set_pledge("bob", 30.0, False)
    claude = [model for model in call(master, master.mine, "/api/master").json()["models"] if model["name"] == "claude"]
    assert claude[0]["users"] == []  # bob pledges it, but no runner of his gives it
    supply = call(master, master.bob, "/api/front").json()["supply"]["claude"]
    assert supply["users"] == ["bob"] and supply["givers"] == []
    runner = daemon.pool.hello("bob", "pc9", {}, None)
    claude = [model for model in call(master, master.mine, "/api/master").json()["models"] if model["name"] == "claude"]
    assert claude[0]["users"] == ["bob"]  # whose runner gives what it runs on now
    assert call(master, master.bob, "/api/front").json()["supply"]["claude"]["givers"] == ["bob"]
    daemon.pool.disconnect("bob", "done")
    daemon.pool.poll(runner.token, {}, 0)  # the runner hears it and leaves
    assert call(master, master.bob, "/api/front").json()["supply"]["claude"]["givers"] == []
    link = DaemonLink(master.config.daemon, [], master.config.state_dir, base=master.url)
    more = argparse.Namespace(master_command="budget", agents=["claude=6"], reason="more")  # the command line
    assert master_commands._act(more, link, master.mine) == 0 and daemon.pool.budget == {"claude": 6}
    assert capsys.readouterr().out == "The agent budget now: claude x6.\n"
    wrong = argparse.Namespace(master_command="budget", agents=["claude"], reason="more")
    assert master_commands._act(wrong, link, master.mine) == 2 and daemon.pool.budget == {"claude": 6}
    assert "Give each model as MODEL=N, such as claude-opus=4, not claude." in capsys.readouterr().err
    assert master_commands._act(argparse.Namespace(master_command="status"), link, master.mine) == 0
    assert "\nBudget: claude x6\n" in capsys.readouterr().out
    local = argparse.Namespace(master_command="budget", agents=["m=0", "small=2"], reason="only small")
    assert master_commands._act(local, link, master.mine) == 0 and daemon.pool.budget == {
        "claude": 6,
        "m": 0,
        "small": 2,
    }
    again = argparse.Namespace(master_command="budget", agents=["m=slots"], reason="m back")  # as many as its slots
    assert master_commands._act(again, link, master.mine) == 0 and daemon.pool.budget == {"claude": 6, "small": 2}
    capsys.readouterr()


def test_a_master_resets_every_cost_of_the_swarm_to_zero_once_reset_is_typed(master, capsys):
    daemon, forum = master.daemon, master.forum
    board = daemon.board.scope(forum)
    board.record_usage(
        "w1", "claude", "claude", input_tokens=1000, output_tokens=100, usd=1.5, runner="bob", extra_usd=0.5
    )
    board.record_gpu("pc01", 3600.0, True, 90, 200.0)
    gone = join(daemon, master.config, master.bob, repository(daemon.forums.parent / "gone"), goal="An old goal")
    daemon.board.scope(gone).record_usage("w2", "claude", "claude", output_tokens=10, usd=0.25, runner="bob")
    call(master, master.mine, f"/api/master/forums/{gone}/delete", {"reason": "over", "confirm": gone})
    assert daemon.costs()["total"]["usd"] == 1.75 and gone in daemon.board.forum_names()  # its name kept by its books
    path = "/api/master/costs/reset"
    assert call(master, master.bob, path, {"reason": "mine", "confirm": "reset"}).status_code == 403
    unsure = call(master, master.mine, path, {"reason": "a new month"})
    assert unsure.status_code == 400 and "Type reset to clear every cost of F9 AI" in unsure.json()["error"]
    assert daemon.costs()["total"]["usd"] == 1.75  # nothing cleared yet
    done = call(master, master.mine, path, {"reason": "a new month", "confirm": "reset"}).json()
    assert done == {"reset": True, "calls": 2, "gpu": 1}
    costs = daemon.costs()
    assert costs["total"] == {"usd": 0, "gpu_hours": 0, "kwh": 0, "tokens": 0}  # the Costs tab, all zero
    assert costs["by_forum"] == costs["by_model"] == costs["by_user"] == []
    assert board.spend()["usd"] == 0 and board.spend()["gpu_hours"] == 0  # the subforum's own costs, and its caps
    assert gone in daemon.board.forum_names()  # a deleted subforum's name stays taken
    heard = f"F9 AI's master {ME} reset every cost of F9 AI to zero (2 calls and 1 records of GPU time cleared)"
    assert logged(daemon.board)[0].startswith(heard) and logged(daemon.board)[0].endswith(": a new month")
    assert logged(board)[0] == logged(daemon.board)[0]  # the open subforum hears it: its caps count anew
    seen = call(master, master.mine, "/api/master").json()
    assert {user["name"]: user["usd"] for user in seen["users"]}["bob"] == 0.0
    link = DaemonLink(master.config.daemon, [], master.config.state_dir, base=master.url)
    board.record_usage("w1", "claude", "claude", output_tokens=1, usd=0.5, runner="bob")
    args = argparse.Namespace(master_command="reset-costs", reason="again")
    assert master_commands._act(args, link, master.mine) == 0  # the command is the word
    assert capsys.readouterr().out == "Every cost of F9 AI is zero now: 1 calls and 0 GPU records cleared.\n"
    assert daemon.costs()["total"]["usd"] == 0


def test_a_master_restarts_a_runner_once_it_runs_nothing(master):
    daemon = master.daemon
    pool = daemon.pool
    old = Runner("bob", "pc9", {"claude": None}, None, quota_pct=50.0)  # of a version from before restarts
    pool.runners[old.token] = old
    pool.set_budget({"claude": 2})
    path = "/api/master/runners/bob/restart"
    refused = call(master, master.mine, path, {"reason": "the new code"})
    assert refused.status_code == 400 and "bob restarts it once, with `f9-ai runner stop`" in refused.json()["error"]
    old.restarts = True
    assert pool.start(master.forum, "bob", "t1", "m", [], {}, daemon.directory / "log", "claude", False) == "bob"
    assert call(master, master.mine, path, {"reason": "the new code"}).json()["action"] == "restart"
    assert not pool.admits(master.forum, "bob", "claude", None) and pool._newest([old]) is None  # no new work
    listed = call(master, master.mine, "/api/master").json()["runners"]
    assert [runner["restarting"] for runner in listed if runner["user"] == "bob"] == [True]
    key = f"{master.forum}/t1"
    assert not pool.poll(old.token, {"running": [key]}, 0)["restart"]  # its task handed over first
    assert not pool.poll(old.token, {"running": [key]}, 0)["restart"]  # and it runs
    answer = pool.poll(old.token, {"exits": {key: 0}}, 0)
    assert answer["restart"] and not answer["stop"] and answer["why"].endswith("restarts it: the new code")
    assert old.token not in pool.runners  # its hello signs it in again, on the code of now
    assert [line for line in logged(daemon.board) if "runner of bob" in line][-1].endswith("the new code")


def test_a_runner_restarts_itself_when_a_master_asks(master, monkeypatch):
    monkeypatch.setattr(runner_module, "readiness", lambda config: {})
    config = master.config
    running = runner_module.Runner(
        config, DaemonLink(config.daemon, [], config.state_dir, base=master.url), master.mine
    )
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: any(runner.user == ME for runner in master.daemon.pool.runners.values()))
        [mine] = [runner for runner in master.daemon.pool.runners.values() if runner.user == ME]
        assert mine.restarts  # it says it can
        assert call(master, master.mine, f"/api/master/runners/{ME}/restart", {"reason": "a deploy"}).status_code == 200
        thread.join(30)
        assert not thread.is_alive() and running.restarting  # stopped, to start again
        assert "out" in running.out()  # the pcs out of models, as the daemon said at its last poll
    finally:
        running.stop()
        thread.join(10)
    started = []

    class Again:
        def __init__(self, *args):
            self.restarting = False

        def run(self):
            self.restarting = True  # a master asked

        def stop(self):
            pass

    monkeypatch.setattr(runner_module, "Runner", Again)
    monkeypatch.setattr(runner_module, "user_token", lambda config: "token")
    monkeypatch.setattr(runner_module, "load_config", lambda path: config)
    monkeypatch.setattr(runner_module.os, "execv", lambda path, args: started.append(args))
    assert runner_module.main(["my.yaml"]) == 0
    assert started == [[runner_module.sys.executable, "-m", "f9_ai.swarm.runner", "my.yaml"]]  # the same command


def test_the_daemon_says_which_pcs_are_out_of_models_now_to_users_and_subagents(master):
    daemon = master.daemon
    daemon.pool.allocations.out = {"a": ["m"]}
    answer = call(master, master.bob, "/api/out")
    assert answer.status_code == 200 and answer.json() == {
        "out": {"a": ["m"]},
        "hours": {},
        "closed": [],
        "reserved": {},
    }
    assert call(master, "not a token", "/api/out").status_code == 403


def test_a_call_the_daemon_does_not_answer_in_time_says_so_and_goes_once(master, monkeypatch):
    from f9_ai.swarm import link as link_module

    link = DaemonLink(master.config.daemon, [], master.config.state_dir, base=master.url)
    monkeypatch.setattr(link_module, "RETRY_WAIT", 0.0)
    sent = []

    def request(method, url, **kwargs):
        sent.append(kwargs["timeout"])
        raise link_module.httpx.ReadTimeout("timed out")

    monkeypatch.setattr(link._client, "request", request)
    with pytest.raises(HubError, match="gave no answer to /api/user within 60 s"):
        link.call("GET", "/api/user", master.mine)
    assert sent == [60.0]  # not sent again: it may have been done
    sent.clear()
    with pytest.raises(HubError, match="gave no answer"):
        link.forward("POST", "/api/knowledge/documents", {}, b"{}")
    assert sent == [link_module.FORWARD_SECONDS]  # a runner passes a call on as long as its process waits
    answers = [link_module.httpx.ConnectTimeout("no route"), link_module.httpx.Response(200, json={"user": "me"})]

    def connect(method, url, **kwargs):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(link._client, "request", connect)
    assert link.call("GET", "/api/user", master.mine) == {"user": "me"}  # a connection that did not open: again


def test_the_runners_proxy_answers_an_error_of_the_daemon_as_an_error(monkeypatch):
    def forward(method, path, headers, body):
        raise HubError("The F9 AI daemon gave no answer to /api/x within 1800 s.")

    proxy = runner_module.Proxy(SimpleNamespace(forward=forward))
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    try:
        answer = httpx.post(f"http://127.0.0.1:{proxy.server_address[1]}/api/x", json={})
        assert answer.status_code == 502 and "within 1800 s" in answer.json()["error"]  # not a dropped connection
    finally:
        proxy.shutdown()


def test_any_user_adds_a_skill_to_the_library_and_its_author_or_a_master_changes_or_removes_it(master):
    skill = {"name": "kahan", "description": "Sum floats exactly.", "instructions": "Use math.fsum."}
    assert call(master, master.bob, "/api/skills", skill).json() == {"skill": "kahan", "new": True}
    listed = call(master, master.mine, "/api/skills").json()["skills"]
    assert [(found["name"], found["author"], found["instructions"]) for found in listed] == [
        ("kahan", "bob", "Use math.fsum.")
    ]
    changed = {**skill, "instructions": "Use math.fsum, never sum."}
    assert call(master, master.bob, "/api/skills", changed).json() == {"skill": "kahan", "new": False}
    carol = master.daemon.board.user_token("carol")  # neither its author nor a master
    refused = call(master, carol, "/api/skills", {**skill, "description": "Mine now."})
    assert refused.status_code == 400 and refused.json()["error"] == (
        "The skill kahan is bob's: only they or a master change it."
    )
    refused = call(master, carol, "/api/skills/remove", {"name": "kahan"})
    assert refused.status_code == 400 and "only they or a master remove it" in refused.json()["error"]
    assert call(master, master.mine, "/api/skills", {**skill, "description": "Exact sums."}).json()["new"] is False
    assert master.daemon.board.skill("kahan")["author"] == "bob"  # a master's change keeps its author
    bad = call(master, master.bob, "/api/skills", {**skill, "name": "a b"})
    assert bad.status_code == 400 and "Skill name 'a b'" in bad.json()["error"]
    empty = call(master, master.bob, "/api/skills", {**skill, "name": "other", "instructions": "  "})
    assert empty.status_code == 400 and empty.json()["error"] == "Skill other needs a description and instructions."
    assert call(master, master.mine, "/api/skills/remove", {"name": "kahan"}).json() == {"removed": "kahan"}
    assert call(master, master.bob, "/api/skills").json() == {"skills": []}
    gone = call(master, master.bob, "/api/skills/remove", {"name": "kahan"})
    assert gone.status_code == 400 and gone.json()["error"] == "No skill kahan."
    assert call(master, master.bob, "/api/skills/kahan", skill).status_code == 404
