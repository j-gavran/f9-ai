"""The pcs the users reserve: on the Compute page, with `f9-swarm complain`, or from their own Claude Code; the swarm
keeps off a reserved pc, stops its servers there, and its agents go on on other pcs.
"""

import argparse
import json
import time
from types import SimpleNamespace

import httpx
import openai
import pytest
from test_allocations import pool  # noqa: F401  the fixture
from test_daemon import ME, wait_for
from test_master import call, master, swarm  # noqa: F401  the fixtures

from f9_swarm.agents import model as model_module
from f9_swarm.agents.runs import Run, RunStore
from f9_swarm.cli import complain as complain_commands
from f9_swarm.cli import main as cli
from f9_swarm.compute.hosts import HostState, ServerState
from f9_swarm.config import load_config
from f9_swarm.swarm import member
from f9_swarm.swarm import pool as pool_module
from f9_swarm.swarm.allocations import Allocations, why_out
from f9_swarm.swarm.client import HubError
from f9_swarm.swarm.link import DaemonLink
from f9_swarm.swarm.pool import Pool, PoolExecutor, Runner, state_to_json
from f9_swarm.swarm.reservations import (
    MOST_MINUTES,
    Reservation,
    current,
    dump,
    held_text,
    load,
    minutes_of,
    pc_of,
    release,
    reserve,
    reserved_lines,
    when,
)
from f9_swarm.swarm.resources import AssistantTools

PCS = {"pc02": "f9pc02.ijs.si", "pc12": "f9pc12.ijs.si"}


def test_a_reservation_holds_from_now_and_one_of_a_pc_held_already_lasts_until_the_later_end():
    now = 1_000_000.0
    found, made = reserve([], "pc12", "bob", 30, now)
    assert made == Reservation("pc12", "bob", now, now + 1800) and found == [made]
    found, again = reserve(found, "pc12", "bob", 10, now + 60)  # a complaint while bob holds it: the later end
    assert again == made and found == [made]
    found, longer = reserve(found, "pc12", "bob", 60, now + 60)
    assert longer == Reservation("pc12", "bob", now, now + 3660) and found == [longer]
    found, carol = reserve(found, "pc12", "carol", 30, now + 120)  # two users may hold one pc
    assert current(found, now + 200) == [carol, longer]  # the earliest end first
    assert current(found, now + 1921) == [longer] and current(found, now - 1) == []
    found, later = reserve(found, "pc02", "bob", 5, now + 3000)
    assert found == [longer, later]  # those over go
    assert release(found, "pc12", "carol", now + 3000) is None  # over already
    assert release(found, "pc12", "bob", now + 3000) == [later]
    assert load(dump(found)) == found
    assert load("") == load("not json") == load("[1]") == load('{"pc": "a"}') == []
    assert load('[{"pc": "a"}, {"pc": "b", "user": "u", "since": 1, "until": "2"}]') == [Reservation("b", "u", 1, 2)]


def test_a_reservation_names_a_pc_by_its_name_address_or_number_for_one_minute_to_a_week():
    assert [pc_of(PCS, text) for text in ("12", "pc12", "f9pc12", "f9pc12.ijs.si", " 12 ")] == ["pc12"] * 5
    assert pc_of(PCS, "2") == pc_of(PCS, "02") == "pc02"
    for text in ("7", "pc7", "", "twelve"):
        with pytest.raises(ValueError, match="is not a GPU pc of the swarm: pc02, pc12"):
            pc_of(PCS, text)
    assert minutes_of(30) == minutes_of("30") == 30.0 and minutes_of(MOST_MINUTES) == MOST_MINUTES
    for value in (0, MOST_MINUTES + 1, "x", None, [30]):
        with pytest.raises(ValueError, match="A pc is reserved for"):
            minutes_of(value)


def test_the_end_of_a_reservation_reads_as_a_time_today_and_with_its_day_after():
    noon = time.mktime(time.strptime("2026-11-13 12:00", "%Y-%m-%d %H:%M"))
    assert when(noon + 3600, noon) == "13:00"
    assert when(noon + 86400, noon) == "Sat 14 Nov 12:00"
    made = Reservation("pc12", "bob", noon, noon + 1800)
    assert held_text(made, noon) == "bob reserved pc12 until 12:30"
    until = time.time() + 1800
    found = {
        "reservation": {"pc": "pc12", "user": "bob", "since": 0, "until": until},
        "servers": ["m"],
        "asked": ["bob"],
    }
    keeps = f"The swarm keeps off pc12 until {when(until)}: it starts nothing there."
    then = "Then it uses pc12 again only once its GPU is free."
    assert reserved_lines(found) == [keeps, "Its servers there stop now: m. Their agents go on on other pcs.", then]
    found["asked"] = []  # no runner reaches the pcs
    assert reserved_lines(found)[1].startswith(
        "Its servers there, m, stop once idle, or as a job of yours takes the GPU"
    )
    found["servers"] = []
    assert reserved_lines(found) == [keeps, then]


def test_a_reserved_pc_is_out_of_every_model_for_whatever_starts_a_server(pool, config_file):  # noqa: F811
    made = pool.reserve("a", "bob", 30)
    assert pool.out_now() == {"a": ["*"]} and pool.reservations_now() == [made]
    answer = pool.out_answer()
    assert answer["out"] == {"a": ["*"]} and answer["reserved"] == {"a": {"user": "bob", "until": made.until}}
    assert why_out(answer, "a", "m") == held_text(made)  # said to whoever names the pc
    assert pool.supply()["m"]["hosts"] == ["b"] and PoolExecutor(pool, "x", ME, pool.board).taken_out() == {"a": ["*"]}
    [token] = pool.runners
    assert pool.poll(token, {}, 0)["out"]["reserved"] == answer["reserved"]  # every runner hears it, at every poll
    pool.allocate(Allocations(out={"b": ["m"]}))  # the masters' allocations hold beside it
    assert pool.out_now() == {"b": ["m"], "a": ["*"]} and pool.allocations.out == {"b": ["m"]}
    config = load_config(config_file())
    assert Pool(config.models, pool.board).out_now() == {"b": ["m"], "a": ["*"]}  # on the board: across restarts
    assert not pool.unreserve("a", "carol") and pool.unreserve("a", "bob") and not pool.unreserve("a", "bob")
    assert pool.out_now() == {"b": ["m"]} and Pool(config.models, pool.board).reservations_now() == []
    pool.reserved = [Reservation("a", "bob", time.time() - 100, time.time() - 1)]  # over
    assert pool.out_now() == {"b": ["m"]} and pool.out_answer()["reserved"] == {}


def test_a_reservation_stops_the_servers_of_its_pc_and_any_the_probes_still_see_there(pool, config_file, monkeypatch):  # noqa: F811
    hosts = load_config(config_file()).make_hosts()
    [token] = pool.runners
    runner = pool.runners[token]
    seen = {
        "a": HostState(servers={"m": ServerState(healthy=True)}),
        "b": HostState(servers={"m": ServerState(healthy=True), "small": ServerState(supervised=True)}),
    }
    pool.poll(token, {"probe": [state_to_json(state) for state in seen.values()], "hosts": list(seen)}, 0)
    assert pool.keep_off(hosts) == []  # nothing reserved: nothing stops
    made = pool.reserve("b", "bob", 30)
    why = held_text(made)
    assert pool.clear("b", ["m", "small"], why) == [ME]
    assert runner.jobs == [{"kind": "stop_server", "host": "b", "model": name, "why": why} for name in ("m", "small")]
    runner.jobs.clear()
    assert pool.keep_off(hosts) == []  # asked just now: each at most every KEEP_OFF_SECONDS
    monkeypatch.setattr(pool_module, "KEEP_OFF_SECONDS", 0.0)
    assert pool.keep_off(hosts) == [("b", "m"), ("b", "small")]  # still up, or loading, there; a is not reserved
    assert runner.jobs == [{"kind": "stop_server", "host": "b", "model": name, "why": why} for name in ("m", "small")]
    away = Runner("carol", "laptop", {}, 0.0, {pool_module.LOCAL: "no Kerberos ticket"}, None)
    pool.runners[away.token] = away
    assert pool.keep_off(hosts) and away.jobs == []  # only a runner that reaches the pcs has a server to stop there
    assert pool.unreserve("b", "bob") and pool.keep_off(hosts) == [] and pool._kept_off == {}


def test_a_user_reserves_a_pc_on_the_website_and_releases_it_and_a_master_releases_any(master, capsys, monkeypatch):  # noqa: F811
    daemon = master.daemon
    reaching = Runner("bob", "pc9", {}, 0.0, {}, None)
    daemon.pool.runners[reaching.token] = reaching
    made = call(master, master.bob, "/api/reservations", {"pc": "b", "minutes": 30}).json()
    until = made["reservation"]["until"]
    assert made == {
        "reservation": {"pc": "b", "user": "bob", "since": made["reservation"]["since"], "until": until},
        "servers": [], "asked": ["bob"],
    }  # fmt: skip
    assert 1795 < until - time.time() <= 1800
    why = f"bob reserved b until {when(until)}"
    assert reaching.jobs == [{"kind": "stop_server", "host": "b", "model": name, "why": why} for name in ("m", "small")]
    monkeypatch.setattr(pool_module, "KEEP_OFF_SECONDS", 0.0)  # a server the probes still see there: at every round
    seen = [HostState(), HostState(servers={"m": ServerState(healthy=True)})]
    daemon.pool.poll(reaching.token, {"probe": [state_to_json(state) for state in seen], "hosts": ["a", "b"]}, 0)
    wait_for(lambda: {"kind": "stop_server", "host": "b", "model": "m", "why": why} in reaching.jobs)
    hosts = call(master, master.mine, "/api/compute").json()
    assert {host["name"]: [found["user"] for found in host["reserved"]] for host in hosts} == {"a": [], "b": ["bob"]}
    out = call(master, master.bob, "/api/out").json()
    assert out["out"] == {"b": ["*"]} and out["reserved"] == {"b": {"user": "bob", "until": until}}
    wrong = call(master, master.bob, "/api/reservations", {"pc": "7", "minutes": 30})
    assert wrong.status_code == 400 and wrong.json()["error"] == "7 is not a GPU pc of the swarm: a, b."
    long = call(master, master.bob, "/api/reservations", {"pc": "a", "minutes": MOST_MINUTES + 1})
    assert long.status_code == 400 and "1 minute to 7 days" in long.json()["error"]
    assert call(master, "nobody", "/api/reservations", {"pc": "a", "minutes": 30}).status_code == 403
    assert call(master, master.mine, "/api/reservations", {"pc": "a", "minutes": 60}).status_code == 200
    path = "/api/reservations/release"
    refused = call(master, master.bob, path, {"pc": "a", "user": ME})
    assert refused.status_code == 403 and "they release it, or a master does" in refused.json()["error"]
    none = call(master, master.bob, path, {"pc": "a"})
    assert none.status_code == 404 and none.json()["error"] == "bob holds no reservation of a now."
    assert call(master, master.mine, path, {"pc": "b", "user": "bob"}).json() == {"released": "b"}  # by a master
    assert call(master, master.mine, path, {"pc": "a"}).json() == {"released": "a"}
    assert daemon.pool.out_now() == {} and call(master, master.bob, "/api/out").json()["reserved"] == {}
    assert call(master, master.bob, "/api/reservations/stop", {"pc": "a"}).status_code == 404
    reasons = [event["reason"] for event in daemon.board.events(limit=20) if event["kind"] == "reservation"]
    assert reasons[-1] == f"{why}, for 30 minutes from now: the swarm keeps off it"
    assert reasons[:2] == [f"{ME} released the reservation of a", f"{ME} released the reservation of b by bob"]
    # `f9-swarm complain`: the same reservation, of 30 minutes.
    link = DaemonLink(master.config.daemon, [], master.config.state_dir, base=master.url)
    assert complain_commands.complain("2", link, master.bob) == 1  # no pc 2
    assert "2 is not a GPU pc of the swarm: a, b.\n" in capsys.readouterr().err  # the daemon's threads log there too
    assert complain_commands.complain("a", link, master.bob) == 0
    [held] = daemon.pool.reservations_now()
    assert (held.pc, held.user, round(held.until - held.since)) == ("a", "bob", 1800)
    assert capsys.readouterr().out == (
        f"The swarm keeps off a until {when(held.until)}: it starts nothing there.\n"
        "Then it uses a again only once its GPU is free.\n"  # no server of the swarm seen there
        "The Compute page of the website reserves a pc for longer, and releases it early.\n"
    )


def test_complain_needs_your_login(config_file, capsys):
    assert cli.main(["complain", "--pc", "12", "--config", str(config_file())]) == 1
    assert "You are not signed in to the swarm: run `f9-swarm login`." in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli.main(["complain", "--config", str(config_file())])  # which pc, it must say
    args = argparse.Namespace(pc="12")
    assert complain_commands.main(args, load_config(config_file())) == 1


def test_your_own_claude_code_reserves_a_pc_and_gives_it_back(config_file, tmp_path):
    config = load_config(config_file())
    posted = []
    until = time.time() + 1800

    class Daemon:
        def post(self, path, data):
            posted.append((path, data))
            if data["pc"] == "7":
                raise HubError("7 is not a GPU pc of the swarm: a, b.")
            if path.endswith("/release"):
                return {"released": "pc12"}
            reservation = {"pc": "pc12", "user": ME, "since": time.time(), "until": until}
            return {"reservation": reservation, "servers": ["m"], "asked": [ME]}

    tools = AssistantTools(config, tmp_path / "config.yaml", None)
    assert tools.call("reserve_pc", json.dumps({"pc": "12"})) == "Error: Log in first, with f9-swarm login."
    tools = AssistantTools(config, tmp_path / "config.yaml", Daemon())
    assert {"reserve_pc", "release_pc"} <= {schema["function"]["name"] for schema in tools.schemas()}
    said = tools.call("reserve_pc", json.dumps({"pc": "12"}))
    assert posted[-1] == ("/api/reservations", {"pc": "12", "minutes": 30})  # a complaint, by default
    assert said == (
        f"The swarm keeps off pc12 until {when(until)}: it starts nothing there. Its servers there stop now: m. Their "
        "agents go on on other pcs. Then it uses pc12 again only once its GPU is free. release_pc gives it back early."
    )
    tools.call("reserve_pc", json.dumps({"pc": "pc12", "minutes": 240}))
    assert posted[-1] == ("/api/reservations", {"pc": "pc12", "minutes": 240})
    assert tools.call("reserve_pc", json.dumps({"pc": "7"})) == "Error: 7 is not a GPU pc of the swarm: a, b."
    said = tools.call("release_pc", json.dumps({"pc": "12"}))
    assert said == "pc12 is the swarm's again: it uses it once its GPU is free."
    assert posted[-1] == ("/api/reservations/release", {"pc": "12"})


def test_an_agent_goes_on_on_another_pc_when_its_pc_is_reserved_rather_than_start_its_server_again(
    config_file, tmp_path, monkeypatch
):
    config = load_config(config_file())
    ensured = []
    servers = {
        name: SimpleNamespace(host=SimpleNamespace(name=name), ensure=lambda name=name: ensured.append(name))
        for name in ("a", "b")
    }
    chosen = []

    def choose(hosts, model, *args):
        chosen.append([host.name for host in hosts])
        return servers[hosts[0].name]

    monkeypatch.setattr(member, "choose_server", choose)
    monkeypatch.setattr(member, "ModelClient", lambda server, *args: SimpleNamespace(server=server, place=args[-1]))
    out: dict[str, list[str]] = {}
    run = Run.new("x", "none", tmp_path, "")
    client = member.local_client(config, config.models["m"], None, run, RunStore(tmp_path / "runs"), lambda: dict(out))
    assert client.server is servers["a"] and chosen == [["a", "b"]]
    assert client.place(servers["a"]) is servers["a"] and ensured == ["a"]  # still in: the same, started again
    out["a"] = ["*"]  # reserved since
    assert client.place(servers["a"]) is servers["b"] and chosen[-1] == ["b"] and ensured == ["a"]


def test_the_model_client_goes_on_where_it_is_placed_when_the_connection_drops(monkeypatch):
    old, new = (
        SimpleNamespace(root=f"http://{name}", model=SimpleNamespace(chat_template_kwargs=lambda effort: {}))
        for name in ("old", "new")
    )
    monkeypatch.setattr(model_module, "model_info", lambda root: (root, 1000 if root == "http://old" else 500))
    monkeypatch.setattr(model_module.time, "sleep", lambda seconds: None)
    tries = []

    def stream(self, messages, tools, think, max_tokens):
        tries.append(self.server.root)
        if len(tries) == 1:
            raise openai.APIConnectionError(request=httpx.Request("POST", "http://old/v1/chat/completions"))
        return "reply"

    monkeypatch.setattr(model_module.ModelClient, "_stream", stream)
    client = model_module.ModelClient(old, 100, place=lambda server: new)
    assert client.n_ctx == 1000 and client.chat([], []) == "reply" and tries == ["http://old", "http://new"]
    assert client.server is new and (client.model, client.n_ctx) == ("http://new", 500)  # its context, there
    ensured = []
    server = SimpleNamespace(ensure=lambda: ensured.append(True))
    assert model_module.again(server) is server and ensured == [True]  # by default: the same, started again
