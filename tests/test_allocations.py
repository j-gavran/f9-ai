"""What F9 AI's masters allocate: weights, caps and reserves of users and subforums on the models, subforums
kept off the GPU pcs, and pcs taken out of models; and how the pool, the hubs and the agents keep to them.
"""

import argparse
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from test_daemon import ME
from test_master import call, logged, master, swarm  # noqa: F401  the fixtures

from f9_ai.agents.runs import Run, RunStore
from f9_ai.cli import master as master_commands
from f9_ai.config import load_config
from f9_ai.swarm import member
from f9_ai.swarm.allocations import (
    SETTING,
    Allocations,
    hosts_for,
    leaving_out,
    span_of,
    taken_out,
    why_out,
    within,
)
from f9_ai.swarm.board import Board
from f9_ai.swarm.client import HubError
from f9_ai.swarm.hub import route
from f9_ai.swarm.link import DaemonLink
from f9_ai.swarm.pool import ATLAS, Pool, PoolExecutor
from f9_ai.swarm.powers import Actor


@pytest.fixture
def pool(config_file, tmp_path):
    """Return a pool of the test models, with a runner of the user running the tests that reaches the GPU pcs and
    pledges half the week of their Claude subscription; the masters' budget gives Claude four agents at once.
    """
    config = load_config(config_file())
    board = Board(tmp_path / "board.db", 100, 1500)
    board.set_pledge(ME, 50.0, False)
    found = Pool(config.models, board)
    found.set_budget({"claude": 4})
    found.hello(ME, "pc", {}, None)
    yield found
    board.close()


def run(pool, forum, owner, key, model="m"):
    """Start process `key` of subforum `forum` of `owner` on `model`, as the crew does once the pool admits it."""
    pool.start(forum, owner, key, "f9_ai.swarm.member", [], {}, pool.board.path, model, False)


def test_the_allocations_load_tolerantly_and_say_what_holds_for_whom():
    rules = Allocations(
        weights={"user:bob": 2.0}, caps={"forum:x|m": 1, "user:bob|*": 3}, reserves={"forum:y|m": 2},
        no_gpu=["z"], out={"a": ["m"], "b": ["*"]},
    )  # fmt: skip
    assert Allocations.load(rules.dump()) == rules and Allocations.load("") == Allocations()
    assert Allocations.load("not json") == Allocations() and Allocations.load("[1]") == Allocations()
    assert rules.weight("user", "bob") == 2.0 and rules.weight("forum", "x") == 1.0
    assert rules.caps_on("x", "bob", "m") == [("forum:x", "m", 1), ("user:bob", "*", 3)]
    assert rules.caps_on("x", "carol", "small") == [] and rules.reserves_on("m") == [("forum:y", 2)]
    assert rules.taken_out("a", "m") and not rules.taken_out("a", "small") and rules.taken_out("b", "small")
    assert taken_out({"b": ["*"]}, "b", "m") and not taken_out({}, "b", "m")


def at(hour, minute=0):
    """Return the moment of today at `hour`:`minute`, by the local clock, as the daemon reads the hours of a pc."""
    moment = time.localtime()
    return time.mktime((moment.tm_year, moment.tm_mon, moment.tm_mday, hour, minute, 0, 0, 0, -1))


def window(start, end):
    """Return the hours HH:MM-HH:MM from `start` to `end` seconds from now."""
    return "-".join(time.strftime("%H:%M", time.localtime(time.time() + offset)) for offset in (start, end))


def test_a_pc_takes_agents_only_its_hours_and_is_out_of_every_model_the_rest_of_the_day():
    assert span_of("23:00-07:00") == (1380, 420) and span_of(" 08:30-17:00 ") == (510, 1020)
    for wrong in ("23:00", "24:00-07:00", "7:00-8:00", "08:00-08:00", "late"):
        assert span_of(wrong) is None
    assert within((1380, 420), 0) and within((1380, 420), 1400) and not within((1380, 420), 720)
    assert within((510, 1020), 600) and not within((510, 1020), 1020)  # up to its end, not at it
    rules = Allocations(out={"a": ["m"]}, hours={"pc17": "23:00-07:00"})
    assert not rules.closed("pc17", at(23, 30)) and not rules.closed("pc17", at(6, 59)) and rules.closed("pc17", at(7))
    assert rules.closed("pc17", at(12)) and not rules.closed("a", at(12))  # a pc without hours takes them any hour
    assert rules.out_now(at(12)) == {"a": ["m"], "pc17": ["*"]} and rules.out_now(at(1)) == {"a": ["m"]}
    assert Allocations.load(rules.dump()) == rules
    assert Allocations.load('{"hours": {"pc17": "late"}}').hours == {}  # no hours: left out
    now = Allocations(hours={"x": window(3600, 7200), "y": window(-3600, 3600)})
    assert now.taken_out("x", "m") and not now.taken_out("y", "m") and now.as_dict()["closed"] == ["x"]


def test_a_subforum_kept_off_the_gpus_or_at_its_cap_waits_without_holding_up_the_others(pool):
    pool.allocate(Allocations(no_gpu=["x"], caps={"forum:y|m": 1, "user:bob|*": 1}))
    assert not pool.admits("x", ME, "m", 4) and pool.admits("x", ME, "claude", None)  # Claude and CERN alone
    assert pool.admits("y", ME, "m", 4)
    run(pool, "y", ME, "t1")
    assert not pool.admits("y", ME, "m", 4) and pool.admits("y", ME, "small", 4)  # its cap is on m alone
    assert ("y", "m") not in pool.demand  # nobody waits for it: it waits for its cap
    assert pool.admits("w", "bob", "small", 4)
    run(pool, "w", "bob", "t2", "small")
    assert not pool.admits("v", "bob", "claude", None)  # bob's cap holds on every model, in all his subforums
    assert Allocations.load(pool.board.swarm_setting(SETTING)) == pool.allocations  # kept on the board
    assert Pool(pool.models, pool.board).allocations == pool.allocations  # and read again after a restart


def test_a_reserve_keeps_free_slots_for_its_holder_while_it_wants_them(pool):
    pool.allocate(Allocations(reserves={"forum:y|m": 3}))
    assert pool.admits("x", "bob", "m", 4)  # y wants none of m yet: its reserve keeps nothing
    run(pool, "y", ME, "t1")
    run(pool, "y", ME, "t2")  # y holds two of its three
    assert pool.admits("x", "bob", "m", 4)  # two slots free, one kept for y
    run(pool, "x", "bob", "t3")
    assert not pool.admits("x", "bob", "m", 4)  # the last one is kept for y, though bob holds less
    assert pool.admits("y", ME, "m", 4)  # y, below its reserve, goes first, though bob waits with less
    run(pool, "y", ME, "t4")
    pool.processes["x/t3"].code = 0
    assert pool.admits("x", "bob", "m", 4)  # y holds its reserve: the free slot is anyone's


def test_a_weight_gives_a_user_or_a_subforum_more_of_a_model_when_others_wait(pool):
    run(pool, "x", "alice", "t1")
    run(pool, "x", "alice", "t2")
    run(pool, "y", "bob", "t3")
    pool.demand[("y", "m")] = (time.time(), "bob")  # bob waits, with one
    assert not pool.admits("x", "alice", "m", 8)  # alice holds two: bob's turn first
    pool.allocate(Allocations(weights={"user:alice": 2.0}))
    assert pool.admits("x", "alice", "m", 8)  # for her weight, two count as one
    run(pool, "x", "alice", "t4")
    run(pool, "z", "alice", "t5")  # a second subforum of hers
    pool.demand[("z", "m")] = (time.time(), "alice")
    pool.allocate(Allocations(weights={"user:alice": 4.0, "forum:x": 3.0}))
    assert pool.admits("x", "alice", "m", 8)  # x holds three, z one: for its weight x goes on


def test_a_pc_taken_out_of_a_model_takes_no_new_agent_of_it(pool, config_file, tmp_path, monkeypatch):
    assert pool.supply()["m"]["hosts"] == ["a", "b"] and pool.supply()["m"]["free"] == 2
    run(pool, "x", "bob", "t9")
    assert (pool.supply()["m"]["running"], pool.supply()["m"]["free"]) == (1, 1)  # of every subforum's agents
    pool.processes["x/t9"].code = 0
    pool.allocate(Allocations(out={"a": ["m"]}))
    assert pool.supply()["m"]["hosts"] == ["b"] and pool.supply()["small"]["hosts"] == ["b"]
    assert PoolExecutor(pool, "x", ME, pool.board).taken_out() == {"a": ["m"]}
    config = load_config(config_file())
    chosen = []
    monkeypatch.setattr(member, "choose_server", lambda hosts, model, *args: chosen.append([h.name for h in hosts]))
    monkeypatch.setattr(member, "ModelClient", lambda *args: "client")
    store = RunStore(tmp_path / "runs")
    member.connect(config, "m", None, Run.new("x", "none", tmp_path, ""), store, out=lambda: {"a": ["m"]})
    member.connect(config, "small", None, Run.new("x", "none", tmp_path, ""), store, out=lambda: {"a": ["m"]})
    member.connect(config, "m", None, Run.new("x", "none", tmp_path, ""), store, out=lambda: {"b": ["*"]})
    assert chosen == [["b"], ["a", "b"], ["a"]]  # out of m alone, or of every model; which serve small, it picks
    client = SimpleNamespace(get=lambda path: {"out": {"a": ["m"]}})
    assert member.taken(client) == {"a": ["m"]}


def test_two_agents_take_turns_on_each_slot_of_a_model_that_shares_them(pool, config_file, tmp_path, monkeypatch):
    from test_crew import ROLES, make_swarm

    pool.models["m"].agents_per_slot = 2
    assert (pool.supply()["m"]["agents"], pool.supply()["m"]["free"]) == (4, 4)  # one slot on each of a and b
    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {})
    m = hub.config.models["m"]
    m.agents_per_slot = 2
    assert hub.crew.capacity(m) == 4  # before a probe
    hub.crew.hosts_report = [
        {"name": name, "error": None, "servers": [{"name": "m", "healthy": True, "capacity": 1, "usable": True}]}
        for name in ("a", "b")
    ]  # fmt: skip
    assert hub.crew.capacity(m) == 4 and hub.crew.slots_up(m) == 4
    hub.board.close()


def test_the_crew_counts_no_slot_on_a_pc_taken_out_of_a_model(config_file, tmp_path, monkeypatch):
    from test_crew import ROLES, make_swarm

    hub = make_swarm(config_file, tmp_path, monkeypatch, ROLES, {})
    m = hub.config.models["m"]
    assert hub.crew.capacity(m) == 2  # one slot on each of a and b, before a probe
    monkeypatch.setattr(hub.crew.executor, "taken_out", lambda: {"a": ["m"]})
    assert hub.crew.capacity(m) == 1 and hub.crew.free_gpus([m]) == {"b": ["m"]}
    hub.crew.hosts_report = [
        {"name": name, "error": None, "servers": [{"name": "m", "healthy": True, "capacity": 4, "usable": True}]}
        for name in ("a", "b")
    ]  # fmt: skip
    assert hub.crew.capacity(m) == 4 and hub.crew.slots_up(m) == 4  # b alone
    hub.board.close()


def test_a_master_allocates_with_a_reason_and_everyone_reads_the_allocations(master, capsys):  # noqa: F811  the fixture
    daemon, forum = master.daemon, master.forum
    path = "/api/master/allocations"
    weighed = call(master, master.mine, f"{path}/weight", {"who": "user:bob", "weight": 2, "reason": "a deadline"})
    assert weighed.status_code == 200 and weighed.json()["weights"] == {"user:bob": 2.0}
    capped = call(
        master, master.mine, f"{path}/cap", {"who": f"forum:{forum}", "model": "m", "agents": 1, "reason": "x"}
    )
    assert capped.json()["caps"] == {f"forum:{forum}|m": 1}
    assert logged(daemon.board.scope(forum)) == [
        f"F9 AI's master {ME} capped forum:{forum} at 1 agent(s) at once on m: x"
    ]  # the subforum concerned hears of it
    call(
        master, master.mine, f"{path}/reserve", {"who": f"forum:{forum}", "model": "small", "agents": 2, "reason": "x"}
    )
    call(master, master.mine, f"{path}/gpu", {"forum": forum, "allowed": False, "reason": "it runs on Claude"})
    taken = call(
        master, master.mine, f"{path}/pc", {"pc": "a", "model": "m", "out": True, "reason": "a's owner trains"}
    )
    rules = taken.json()
    assert (
        rules["reserves"] == {f"forum:{forum}|small": 2} and rules["no_gpu"] == [forum] and rules["out"] == {"a": ["m"]}
    )
    assert daemon.pool.allocations == Allocations.load(json.dumps(rules))
    agent = Actor("worker-1", "member")  # the agents of every subforum read the pcs taken out, and start on none
    assert route(daemon.hubs[forum], agent, "GET", "/api/allocations", {}, {}) == {"out": {"a": ["m"]}}
    assert call(master, master.bob, "/api/front").json()["allocations"] == rules  # every user reads them
    assert call(master, master.mine, "/api/master").json()["allocations"] == rules
    for wrong, why in (
        (("weight", {"who": "user:carol", "weight": 2}), "Name a user of F9 AI"),
        (("weight", {"who": "user:bob", "weight": 0}), "more than 0"),
        (("cap", {"who": "user:bob", "model": "nope", "agents": 1}), "nope is no model of F9 AI"),
        (("reserve", {"who": "user:bob", "model": "claude", "agents": 1}), "a model of the GPU pcs"),
        (("cap", {"who": "user:bob", "model": "m", "agents": 101}), "0 to 100 agents"),
        (("pc", {"pc": "a", "model": "small", "out": True}), "a serves no small"),
    ):  # fmt: skip
        refused = call(master, master.mine, f"{path}/{wrong[0]}", {**wrong[1], "reason": "x"})
        assert refused.status_code == 400 and why in refused.json()["error"], refused.text
    assert call(master, master.mine, f"{path}/pc", {"pc": "nope", "reason": "x"}).status_code == 404
    assert (
        call(master, master.bob, f"{path}/weight", {"who": "user:bob", "weight": 9, "reason": "me"}).status_code == 403
    )
    call(master, master.mine, f"{path}/cap", {"who": f"forum:{forum}", "model": "m", "agents": None, "reason": "lift"})
    call(master, master.mine, f"{path}/weight", {"who": "user:bob", "weight": 1, "reason": "over"})
    call(
        master, master.mine, f"{path}/reserve", {"who": f"forum:{forum}", "model": "small", "agents": 0, "reason": "x"}
    )
    call(master, master.mine, f"{path}/gpu", {"forum": forum, "allowed": True, "reason": "x"})
    back = call(master, master.mine, f"{path}/pc", {"pc": "a", "model": "m", "out": False, "reason": "done"}).json()
    assert back == Allocations().as_dict()  # all lifted
    link = DaemonLink(master.config.daemon, [], master.config.state_dir, base=master.url)
    args = argparse.Namespace(master_command="alloc", alloc_command="pc", pc="b", model="*", state="out", reason="cold")
    assert master_commands._act(args, link, master.mine) == 0
    assert capsys.readouterr().out == "The allocations now:\n  pc b: out of every model\n"
    assert httpx.get(f"{master.url}/api/master", params={"token": master.mine}).json()["allocations"]["out"] == {
        "b": ["*"]
    }
    # A pc that takes agents only some hours of the day: out of every model the rest of it, as the agents read it.
    later = window(3600, 7200)
    start, end = later.split("-")
    hours = call(master, master.mine, f"{path}/hours", {"pc": "a", "start": start, "end": end, "reason": "its owner"})
    assert hours.status_code == 200 and hours.json()["hours"] == {"a": later} and hours.json()["closed"] == ["a"]
    assert route(daemon.hubs[forum], agent, "GET", "/api/allocations", {}, {})["out"]["a"] == ["*"]
    refused = call(master, master.mine, f"{path}/hours", {"pc": "a", "start": "25:00", "end": end, "reason": "x"})
    assert refused.status_code == 400 and "Give the hours as HH:MM to HH:MM" in refused.json()["error"]
    gone = {"pc": "nope", "start": "23:00", "end": "07:00", "reason": "x"}
    assert call(master, master.mine, f"{path}/hours", gone).status_code == 404
    args = argparse.Namespace(master_command="alloc", alloc_command="hours", pc="a", span="23:00-07:00", reason="night")
    assert master_commands._act(args, link, master.mine) == 0
    now = "no new agents now" if daemon.pool.allocations.closed("a") else "takes agents now"
    assert capsys.readouterr().out == (
        "The allocations now:\n  pc b: out of every model\n"
        f"  pc a: takes agents only 23:00-07:00, out of every model the rest of the day ({now})\n"
    )
    args = argparse.Namespace(master_command="alloc", alloc_command="hours", pc="a", span="any", reason="any hour")
    assert master_commands._act(args, link, master.mine) == 0
    assert daemon.pool.allocations.hours == {} and "a" not in daemon.pool.allocations.out_now()


def test_the_pool_counts_the_subforums_that_share_a_model(pool):
    assert pool.sharers("m", "x") == 1  # alone
    run(pool, "x", ME, "t1")
    run(pool, "y", "bob", "t2")
    run(pool, "z", "bob", "t3", "small")  # another model
    pool.start("w", ME, "wake", "f9_ai.swarm.wake", [], {}, pool.board.path, "m", False, own=True)
    assert pool.sharers("m", "x") == 2 and pool.sharers("m", "v") == 3  # not the Admin's wake, which is outside
    assert PoolExecutor(pool, "x", ME, pool.board).sharers("m") == 2  # what its crew sees
    pool.demand[("u", "m")] = (time.time(), "carol")  # u waits for it
    assert pool.sharers("m", "x") == 3
    pool.processes["y/t2"].code = 0
    pool.demand[("u", "m")] = (time.time() - 3600, "carol")  # no longer
    assert pool.sharers("m", "x") == 1


def test_the_agents_of_an_owner_who_added_atlas_search_run_where_there_is_room_and_read_it_on_her_runner(pool):
    pool.board.set_pledge("bob", 80.0, False)
    pool.board.set_pledge("dave", 30.0, False)
    pool.hello("bob", "pc2", {}, None)  # no token
    pool.hello("dave", "pc3", {ATLAS: None}, None)
    week = {"seven_day": {"seen": 10.0, "swarm": 10.0, "resets": time.time() + 86400}}
    for runner in pool.runners.values():
        if runner.user != "bob":
            runner.swarm = {"read": time.time(), "windows": week}  # F9 AI used 10% of their weeks, none of his
    pool.hello("carol", "pc4", {ATLAS: None}, None)  # she pledges nothing: her agents run elsewhere
    assert pool.atlas_user("carol") and pool.atlas_user("dave") and not pool.atlas_user("bob")
    assert not pool.atlas_user(ME)  # no runner of its says so, as one of before the token
    pool.hello("frank", "pc5", {ATLAS: "no token of ATLAS Search"}, None)
    assert not pool.atlas_user("frank")  # its runner says why not
    assert PoolExecutor(pool, "w", "carol", pool.board).atlas() is True
    assert pool.start("w", "carol", "t1", "f9_ai.swarm.member", [], {}, pool.board.path, "claude", False) == "bob"
    assert pool.serves("carol", "atlas") and not pool.serves("bob", "atlas")  # carol's runner reads it, for her agents


def test_whatever_starts_a_server_leaves_out_the_pcs_out_of_its_model_now(pool, config_file):
    config = load_config(config_file())
    noon = time.mktime(time.strptime("2026-11-13 12:00", "%Y-%m-%d %H:%M"))
    found = Allocations(out={"a": ["m"]}, hours={"b": "23:00-07:00"}).out_answer(noon)
    assert found == {"out": {"a": ["m"], "b": ["*"]}, "hours": {"b": "23:00-07:00"}, "closed": ["b"]}
    assert [host.name for host in hosts_for(config, "m", found["out"])] == []  # a out of m, b of all till 23:00
    assert [host.name for host in hosts_for(config, "small", found["out"])] == ["a"]
    assert why_out(found, "b", "m") == "b takes F9 AI's work only 23:00-07:00, as F9 AI's masters allow it"
    assert why_out(found, "a", "m") == "F9 AI's masters took a out of m"
    assert leaving_out(config, "small", found["out"]).swarm.skip_hosts == [*config.swarm.skip_hosts, "b"]
    assert leaving_out(config, "small", {}) is config  # for the embedder and Docling, which look over the pcs
    pool.allocate(Allocations(out={"a": ["*"]}))
    [token] = pool.runners
    assert pool.poll(token, {}, 0)["out"]["out"] == {"a": ["*"]}  # every runner hears it, at every poll


def test_a_server_starts_on_no_pc_out_of_its_model(config_file, monkeypatch, capsys):
    from f9_ai.cli import main as cli
    from f9_ai.compute import hosts

    path = config_file(daemon={"login_first": True})
    started = []
    monkeypatch.setattr(hosts.Server, "ensure", lambda server: started.append((server.host.name, server.name)))
    monkeypatch.setattr(hosts.Server, "root", property(lambda server: "http://127.0.0.1:1"))
    found = {"out": {"b": ["*"]}, "hours": {"b": "23:00-07:00"}, "closed": ["b"]}
    monkeypatch.setattr(cli, "user_client", lambda config: SimpleNamespace(get=lambda path: found))
    assert cli.main(["server", "start", "b", "--config", str(path)]) == 1
    assert started == [] and "b takes F9 AI's work only 23:00-07:00" in capsys.readouterr().err
    assert cli.main(["server", "start", "a", "--config", str(path)]) == 0 and started == [("a", "m")]
    monkeypatch.setattr(cli, "user_client", lambda config: None)
    with pytest.raises(SystemExit):  # the daemon says which pcs are out
        cli.main(["server", "start", "a", "--config", str(path)])

    def silent(path):
        raise HubError("The F9 AI daemon on pc12 does not answer")

    monkeypatch.setattr(cli, "user_client", lambda config: SimpleNamespace(get=silent))
    with pytest.raises(SystemExit):
        cli.main(["server", "start", "a", "--config", str(path)])
    assert "does not answer" in capsys.readouterr().err  # an error, not a traceback
