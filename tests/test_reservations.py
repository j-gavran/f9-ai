"""The pcs the users reserve: from now or from a time to come, on the Compute page, with `f9-ai complain`, or from
their own Claude Code; the swarm keeps off a pc while its reservation holds, stops its servers there, and its agents
go on on other pcs.
"""

import argparse
import datetime as dt
import json
import threading
import time
from types import SimpleNamespace

import httpx
import openai
import pytest
from test_allocations import pool  # noqa: F401  the fixture
from test_daemon import ME, wait_for
from test_master import call, master, swarm  # noqa: F401  the fixtures

from f9_ai.agents import model as model_module
from f9_ai.agents.runs import Run, RunStore
from f9_ai.cli import complain as complain_commands
from f9_ai.cli import main as cli
from f9_ai.compute.hosts import HostState, HostUnavailable, ServerState
from f9_ai.config import load_config
from f9_ai.swarm import member
from f9_ai.swarm import pool as pool_module
from f9_ai.swarm.allocations import Allocations, why_out
from f9_ai.swarm.client import HubError
from f9_ai.swarm.link import DaemonLink
from f9_ai.swarm.pool import Pool, PoolExecutor, Runner, state_to_json
from f9_ai.swarm.reservations import (
    AHEAD_DAYS,
    MOST_MINUTES,
    Reservation,
    ahead,
    current,
    dump,
    held_text,
    load,
    minutes_of,
    next_of,
    pc_of,
    release,
    reserve,
    reserved_lines,
    span_text,
    start_of,
    times_of,
    when,
)
from f9_ai.swarm.resources import AssistantTools

PCS = {"pc02": "f9pc02.ijs.si", "pc12": "f9pc12.ijs.si"}
HOUR = 3600.0
KEEP = member.keep  # the keeping of a run's server itself: a fixture keeps the runs of every other test from it


def test_a_users_reservations_of_a_pc_that_overlap_or_meet_are_one_and_those_to_come_wait():
    now = 1_000_000.0
    found, made = reserve([], "pc12", "bob", now, now + 1800, now)
    assert (made.pc, made.user, made.since, made.until) == ("pc12", "bob", now, now + 1800) and found == [made]
    found, again = reserve(found, "pc12", "bob", now + 60, now + 660, now + 60)  # a complaint while bob holds it
    assert again == made and found == [made]  # the later end, the same reservation
    found, longer = reserve(found, "pc12", "bob", now + 60, now + 3660, now + 60)
    assert (longer.id, longer.since, longer.until) == (made.id, now, now + 3660) and found == [longer]
    found, carol = reserve(found, "pc12", "carol", now + 120, now + 1920, now + 120)  # two users may hold one pc
    found, later = reserve(found, "pc12", "bob", now + 5 * HOUR, now + 6 * HOUR, now + 120)  # one to come, apart
    assert later.id != longer.id and current(found, now + 200) == [carol, longer]  # the earliest end first
    assert ahead(found, now + 200) == [longer, carol, later]  # the earliest start first, those to come too
    assert current(found, now + 5 * HOUR) == [later] and current(found, now - 1) == []
    found, joined = reserve(found, "pc12", "bob", now + 3660, now + 5 * HOUR, now + 200)  # meets both of bob's
    assert (joined.id, joined.since, joined.until) == (longer.id, now, now + 6 * HOUR) and found == [carol, joined]
    assert next_of(found, "pc12", "bob", now + 300) == joined and next_of(found, "pc02", "bob", now) is None
    found, other = reserve(found, "pc02", "bob", now + 7 * HOUR, now + 8 * HOUR, now + 300)
    assert next_of(found, "pc02", "bob", now + 300) == other  # none holds now: the next
    assert release(found, "nope", now + 300) is None
    left, gone = release(found, other.id, now + 300) or ([], None)
    assert gone == other and left == [joined, carol]  # the earliest start first
    assert release(found, carol.id, now + 2000) is None  # over already
    assert load(dump(found)) == found
    assert load("") == load("not json") == load("[1]") == load('{"pc": "a"}') == []
    [kept] = load('[{"pc": "a"}, {"pc": "b", "user": "u", "since": 1, "until": "2"}]')
    assert (kept.pc, kept.user, kept.since, kept.until) == ("b", "u", 1.0, 2.0) and len(kept.id) == 8  # one id made


def test_a_reservation_names_a_pc_by_its_name_address_or_number_and_starts_within_thirty_days():
    assert [pc_of(PCS, text) for text in ("12", "pc12", "f9pc12", "f9pc12.ijs.si", " 12 ")] == ["pc12"] * 5
    assert pc_of(PCS, "2") == pc_of(PCS, "02") == "pc02"
    for text in ("7", "pc7", "", "twelve"):
        with pytest.raises(ValueError, match="is not a GPU pc of F9 AI: pc02, pc12"):
            pc_of(PCS, text)
    assert minutes_of(30) == minutes_of("30") == 30.0 and minutes_of(MOST_MINUTES) == MOST_MINUTES
    for value in (0, MOST_MINUTES + 1, "x", None, [30]):
        with pytest.raises(ValueError, match="A pc is reserved for"):
            minutes_of(value)
    now = 1_000_000.0
    assert start_of(None, now) == start_of("", now) == start_of(now - 600, now) == now  # none, or past: now
    assert start_of(now + HOUR, now) == now + HOUR and start_of(str(now + 60), now) == now + 60
    assert start_of(now + AHEAD_DAYS * 86400, now) == now + AHEAD_DAYS * 86400
    with pytest.raises(ValueError, match="at most 30 days ahead"):
        start_of(now + AHEAD_DAYS * 86400 + 1, now)
    with pytest.raises(ValueError, match="starts at a time"):
        start_of("tomorrow", now)
    night = now + 2 * HOUR  # such as from 23:00 today until 08:00 tomorrow
    assert times_of(night, None, night + 9 * HOUR, now) == (night, night + 9 * HOUR)
    assert times_of(None, 30, None, now) == (now, now + 1800) and times_of(night, "60", "", now) == (
        night,
        night + HOUR,
    )
    assert times_of(now - HOUR, None, now + HOUR, now) == (now, now + HOUR)  # one asked from a time past: from now
    for end in (night, night + 59, night + 60 * MOST_MINUTES + 1, now - 1):
        with pytest.raises(ValueError, match="ends 1 minute to 7 days after it starts, and after now"):
            times_of(night, None, end, now)
    with pytest.raises(ValueError, match="ends at a time"):
        times_of(night, None, "morning", now)


def test_when_a_reservation_holds_reads_as_times_of_today_and_with_their_day_after():
    noon = time.mktime(time.strptime("2026-11-13 12:00", "%Y-%m-%d %H:%M"))
    assert when(noon + HOUR, noon) == "13:00" and when(noon + 86400, noon) == "Sat 14 Nov 12:00"
    made = Reservation("r1", "pc12", "bob", noon, noon + 1800)
    assert span_text(made, noon) == "until 12:30" and held_text(made, noon) == "bob reserved pc12 until 12:30"
    coming = Reservation("r2", "pc12", "bob", noon + 21 * HOUR, noon + 29 * HOUR)  # tomorrow 09:00 to 17:00
    assert span_text(coming, noon) == "from Sat 14 Nov 09:00 until 17:00"
    assert span_text(Reservation("r3", "pc12", "bob", noon + 21 * HOUR, noon + 45 * HOUR), noon) == (
        "from Sat 14 Nov 09:00 until Sun 15 Nov 09:00"
    )
    until = time.time() + 1800
    found = {
        "reservation": {"id": "r1", "pc": "pc12", "user": "bob", "since": time.time() - 1, "until": until},
        "servers": ["m"], "asked": ["bob"],
    }  # fmt: skip
    keeps = f"F9 AI keeps off pc12 until {when(until)}: it starts nothing there."
    then = "Then it uses pc12 again only once its GPU is free."
    assert reserved_lines(found) == [keeps, "Its servers there stop now: m. Their agents go on on other pcs.", then]
    found["asked"] = []  # no runner reaches the pcs
    assert reserved_lines(found)[1].startswith(
        "Its servers there, m, stop once idle, or as a job of yours takes the GPU"
    )
    found["servers"] = []
    assert reserved_lines(found) == [keeps, then]
    found["reservation"] = {
        "id": "r2",
        "pc": "pc12",
        "user": "bob",
        "since": noon + 21 * HOUR,
        "until": noon + 29 * HOUR,
    }
    assert reserved_lines(found, noon) == [
        "F9 AI keeps off pc12 from Sat 14 Nov 09:00 until 17:00: it starts nothing there then, and its servers there "
        "stop as it begins.",
        then,
    ]


def test_a_pc_is_out_of_every_model_while_its_reservation_holds_for_whatever_starts_a_server(pool, config_file):  # noqa: F811
    now = time.time()
    made = pool.reserve("a", "bob", now, now + 1800)
    coming = pool.reserve("b", "carol", now + HOUR, now + 2 * HOUR)  # to come: b is in until then
    assert pool.out_now() == {"a": ["*"]}
    assert pool.reservations_ahead() == [made, coming]
    answer = pool.out_answer()
    assert answer["out"] == {"a": ["*"]} and answer["reserved"] == {"a": {"user": "bob", "until": made.until}}
    assert why_out(answer, "a", "m") == held_text(made)  # said to whoever names the pc
    assert pool.supply()["m"]["hosts"] == ["b"] and PoolExecutor(pool, "x", ME, pool.board).taken_out() == {"a": ["*"]}
    [token] = pool.runners
    assert pool.poll(token, {}, 0)["out"]["reserved"] == answer["reserved"]  # every runner hears it, at every poll
    pool.allocate(Allocations(out={"b": ["m"]}))  # the masters' allocations hold beside it
    assert pool.out_now() == {"b": ["m"], "a": ["*"]} and pool.allocations.out == {"b": ["m"]}
    config = load_config(config_file())
    assert Pool(config.models, pool.board).reservations_ahead() == [made, coming]  # on the board: across restarts
    assert pool.next_reservation("a", "bob") == made and pool.reservation(coming.id) == coming
    assert pool.unreserve("nope") is None and pool.unreserve(made.id) == made and pool.unreserve(made.id) is None
    assert pool.out_now() == {"b": ["m"]} and Pool(config.models, pool.board).reservations_ahead() == [coming]
    pool.reserved = [Reservation("r9", "a", "bob", now - 100, now - 1)]  # over
    assert pool.out_now() == {"b": ["m"]} and pool.out_answer()["reserved"] == {} and pool.reservation("r9") is None


def test_a_reservation_stops_the_servers_of_its_pc_as_it_begins_and_any_the_probes_still_see_there(
    pool,  # noqa: F811  the fixture
    config_file,
    monkeypatch,
):
    hosts = load_config(config_file()).make_hosts()
    [token] = pool.runners
    runner = pool.runners[token]
    seen = {
        "a": HostState(servers={"m": ServerState(healthy=True)}),
        "b": HostState(servers={"m": ServerState(healthy=True), "small": ServerState(supervised=True)}),
    }
    pool.poll(token, {"probe": [state_to_json(state) for state in seen.values()], "hosts": list(seen)}, 0)
    now = time.time()
    coming = pool.reserve("a", "carol", now + HOUR, now + 2 * HOUR)
    assert pool.keep_off(hosts) == []  # nothing holds now: nothing stops
    made = pool.reserve("b", "bob", now, now + 1800)
    why = held_text(made)
    assert pool.clear("b", ["m", "small"], why) == [ME]
    assert runner.jobs == [{"kind": "stop_server", "host": "b", "model": name, "why": why} for name in ("m", "small")]
    runner.jobs.clear()
    assert pool.keep_off(hosts) == []  # asked just now: each at most every KEEP_OFF_SECONDS
    monkeypatch.setattr(pool_module, "KEEP_OFF_SECONDS", 0.0)
    assert pool.keep_off(hosts) == [("b", "m"), ("b", "small")]  # still up, or loading, there; a's is to come
    assert runner.jobs == [{"kind": "stop_server", "host": "b", "model": name, "why": why} for name in ("m", "small")]
    away = Runner("carol", "laptop", {pool_module.LOCAL: "no Kerberos ticket"}, None)
    pool.runners[away.token] = away
    assert pool.keep_off(hosts) and away.jobs == []  # only a runner that reaches the pcs has a server to stop there
    assert pool.unreserve(made.id) and pool.keep_off(hosts) == []
    pool.reserved = [Reservation(coming.id, "a", "carol", now - 1, coming.until)]  # carol's begins
    runner.jobs.clear()
    assert pool.keep_off(hosts) == [("a", "m")]  # as it begins
    assert runner.jobs == [{"kind": "stop_server", "host": "a", "model": "m", "why": held_text(pool.reserved[0])}]
    assert pool.unreserve(coming.id) and pool.keep_off(hosts) == [] and pool._kept_off == {}


def test_a_user_reserves_a_pc_on_the_website_from_now_or_later_and_a_master_releases_any(master, capsys, monkeypatch):  # noqa: F811
    daemon = master.daemon
    reaching = Runner("bob", "pc9", {}, None)
    daemon.pool.runners[reaching.token] = reaching
    made = call(master, master.bob, "/api/reservations", {"pc": "b", "minutes": 30}).json()
    held = made["reservation"]
    assert made == {"reservation": held, "servers": [], "asked": ["bob"]}
    assert (held["pc"], held["user"]) == ("b", "bob") and 1795 < held["until"] - time.time() <= 1800
    why = f"bob reserved b until {when(held['until'])}"
    assert reaching.jobs == [{"kind": "stop_server", "host": "b", "model": name, "why": why} for name in ("m", "small")]
    monkeypatch.setattr(pool_module, "KEEP_OFF_SECONDS", 0.0)  # a server the probes still see there: at every round
    seen = [HostState(), HostState(servers={"m": ServerState(healthy=True)})]
    daemon.pool.poll(reaching.token, {"probe": [state_to_json(state) for state in seen], "hosts": ["a", "b"]}, 0)
    wait_for(lambda: {"kind": "stop_server", "host": "b", "model": "m", "why": why} in reaching.jobs)
    # One to come: the pc is the swarm's until it begins, and nothing stops now.
    reaching.jobs.clear()
    start = time.time() + 2 * HOUR
    later = call(master, master.bob, "/api/reservations", {"pc": "a", "start": start, "minutes": 480}).json()
    coming = later["reservation"]
    assert (coming["since"], coming["until"]) == (start, start + 480 * 60) and later["servers"] == later["asked"] == []
    assert reaching.jobs == [] or all(job["host"] == "b" for job in reaching.jobs)  # b's round, no stop on a
    hosts = {host["name"]: host for host in call(master, master.mine, "/api/compute").json()}
    assert [found["id"] for found in hosts["b"]["reserved"]] == [held["id"]] and hosts["b"]["upcoming"] == []
    assert hosts["a"]["reserved"] == [] and [found["id"] for found in hosts["a"]["upcoming"]] == [coming["id"]]
    out = call(master, master.bob, "/api/out").json()
    assert out["out"] == {"b": ["*"]} and out["reserved"] == {"b": {"user": "bob", "until": held["until"]}}
    wrong = call(master, master.bob, "/api/reservations", {"pc": "7", "minutes": 30})
    assert wrong.status_code == 400 and wrong.json()["error"] == "7 is not a GPU pc of F9 AI: a, b."
    long = call(master, master.bob, "/api/reservations", {"pc": "a", "minutes": MOST_MINUTES + 1})
    assert long.status_code == 400 and "1 minute to 7 days" in long.json()["error"]
    far = call(master, master.bob, "/api/reservations", {"pc": "a", "minutes": 60, "start": time.time() + 31 * 86400})
    assert far.status_code == 400 and "at most 30 days ahead" in far.json()["error"]
    backwards = call(master, master.bob, "/api/reservations", {"pc": "a", "start": start, "end": start - HOUR})
    assert backwards.status_code == 400 and "ends 1 minute to 7 days after it starts" in backwards.json()["error"]
    night = {"pc": "b", "start": start + 20 * HOUR, "end": start + 29 * HOUR}  # a night, from 23:00 until 08:00
    overnight = call(master, master.bob, "/api/reservations", night).json()["reservation"]
    assert (overnight["since"], overnight["until"]) == (night["start"], night["end"]) and overnight["id"] != held["id"]
    hosts = {host["name"]: host for host in call(master, master.mine, "/api/compute").json()}
    assert [found["id"] for found in hosts["b"]["upcoming"]] == [overnight["id"]]
    assert (
        call(master, master.bob, "/api/reservations/release", {"id": overnight["id"]}).json()["reservation"]
        == overnight
    )
    assert call(master, "nobody", "/api/reservations", {"pc": "a", "minutes": 30}).status_code == 403
    mine = call(master, master.mine, "/api/reservations", {"pc": "a", "minutes": 60}).json()["reservation"]
    path = "/api/reservations/release"
    refused = call(master, master.bob, path, {"id": mine["id"]})
    assert refused.status_code == 403 and "they release it, or a master does" in refused.json()["error"]
    gone = call(master, master.bob, path, {"id": "nope"})
    assert (
        gone.status_code == 404 and gone.json()["error"] == "No such reservation now: it is over, or released already."
    )
    none = call(master, master.bob, path, {"pc": "b", "user": ME})
    assert none.status_code == 404 and none.json()["error"] == f"{ME} holds no reservation of b now, nor one to come."
    assert call(master, master.bob, path, {"pc": "a"}).json() == {"released": "a", "reservation": coming}  # its next
    assert call(master, master.mine, path, {"id": held["id"]}).json()["released"] == "b"  # a master's, of bob's
    assert call(master, master.mine, path, {"pc": "a"}).json()["reservation"] == mine
    assert daemon.pool.out_now() == {} and daemon.pool.reservations_ahead() == []
    assert call(master, master.bob, "/api/reservations/stop", {"pc": "a"}).status_code == 404
    reasons = [event["reason"] for event in daemon.board.events(limit=20) if event["kind"] == "reservation"][::-1]
    assert reasons[:2] == [
        f"{why}: F9 AI keeps off it",
        f"bob reserved a {span_text(Reservation(**coming))}: F9 AI keeps off it",
    ]
    assert f"bob reserved b {span_text(Reservation(**overnight))}: F9 AI keeps off it" in reasons
    assert f"bob released their reservation of b {span_text(Reservation(**overnight))}" in reasons
    assert reasons[-3:] == [
        f"bob released their reservation of a {span_text(Reservation(**coming))}",
        f"{ME} released bob's reservation of b until {when(held['until'])}",
        f"{ME} released their reservation of a until {when(mine['until'])}",
    ]
    # `f9-ai complain`: the same reservation, of 30 minutes from now.
    link = DaemonLink(master.config.daemon, [], master.config.state_dir, base=master.url)
    assert complain_commands.complain("2", link, master.bob) == 1  # no pc 2
    assert "2 is not a GPU pc of F9 AI: a, b.\n" in capsys.readouterr().err  # the daemon's threads log there too
    assert complain_commands.complain("a", link, master.bob) == 0
    [kept] = daemon.pool.reservations_ahead()  # the others were released
    assert (kept.pc, kept.user, round(kept.until - kept.since)) == ("a", "bob", 1800)
    assert capsys.readouterr().out == (
        f"F9 AI keeps off a until {when(kept.until)}: it starts nothing there.\n"
        "Then it uses a again only once its GPU is free.\n"  # no server of the swarm seen there
        "The Compute page of the website reserves a pc for longer, or for later, and releases it early.\n"
    )


def test_complain_needs_your_login(config_file, capsys):
    assert cli.main(["complain", "--pc", "12", "--config", str(config_file())]) == 1
    assert "You are not signed in to F9 AI: run `f9-ai login`." in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli.main(["complain", "--config", str(config_file())])  # which pc, it must say
    args = argparse.Namespace(pc="12")
    assert complain_commands.main(args, load_config(config_file())) == 1


def test_your_own_claude_code_reserves_a_pc_from_now_or_for_a_night_and_gives_it_back(config_file, tmp_path):
    config = load_config(config_file())
    posted = []
    until = time.time() + 1800
    held = {"id": "r1", "pc": "pc12", "user": ME, "since": time.time() - 1, "until": until}
    night = dt.datetime.now().astimezone().replace(hour=23, minute=0, second=0, microsecond=0) + dt.timedelta(days=1)
    coming = {"id": "r2", "pc": "pc12", "user": ME, "since": night.timestamp(), "until": night.timestamp() + 9 * HOUR}

    class Daemon:
        def post(self, path, data):
            posted.append((path, data))
            if data["pc"] == "7":
                raise HubError("7 is not a GPU pc of F9 AI: a, b.")
            reservation = coming if data.get("start") or data["pc"] == "13" else held
            if path.endswith("/release"):
                return {"released": "pc12", "reservation": reservation}
            return {"reservation": reservation, "servers": [] if data.get("start") else ["m"], "asked": [ME]}

    tools = AssistantTools(config, tmp_path / "config.yaml", None)
    assert tools.call("reserve_pc", json.dumps({"pc": "12"})) == "Error: Log in first, with f9-ai login."
    tools = AssistantTools(config, tmp_path / "config.yaml", Daemon())
    assert {"reserve_pc", "release_pc"} <= {schema["function"]["name"] for schema in tools.schemas()}
    said = tools.call("reserve_pc", json.dumps({"pc": "12"}))
    assert posted[-1] == ("/api/reservations", {"pc": "12", "minutes": 30, "start": None, "end": None})  # a complaint
    assert said == (
        f"F9 AI keeps off pc12 until {when(until)}: it starts nothing there. Its servers there stop now: m. Their "
        "agents go on on other pcs. Then it uses pc12 again only once its GPU is free. release_pc gives it back early, "
        "or cancels it."
    )
    tools.call("reserve_pc", json.dumps({"pc": "pc12", "minutes": 240}))
    assert posted[-1][1]["minutes"] == 240
    asked = {"pc": "12", "start": night.strftime("%Y-%m-%d %H:%M"), "end": (night + dt.timedelta(hours=9)).isoformat()}
    said = tools.call("reserve_pc", json.dumps(asked))  # a night, by the local clock
    assert posted[-1][1] == {"pc": "12", "minutes": 30, "start": night.timestamp(), "end": night.timestamp() + 9 * HOUR}
    assert said.startswith(f"F9 AI keeps off pc12 {span_text(Reservation(**coming))}: it starts nothing there then")
    wrong = tools.call("reserve_pc", json.dumps({"pc": "12", "start": "tonight"}))
    assert wrong == "Error: The start is a time as YYYY-MM-DD HH:MM, not 'tonight'."
    assert tools.call("reserve_pc", json.dumps({"pc": "7"})) == "Error: 7 is not a GPU pc of F9 AI: a, b."
    said = tools.call("release_pc", json.dumps({"pc": "12"}))
    assert said == "pc12 is F9 AI's again: it uses it once its GPU is free."
    assert posted[-1] == ("/api/reservations/release", {"pc": "12"})
    said = tools.call("release_pc", json.dumps({"pc": "13"}))  # none holds now: the next is cancelled
    assert said == f"Your reservation of pc12 {span_text(Reservation(**coming))} is cancelled."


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
    monkeypatch.setattr(
        member, "ModelClient", lambda server, *args: SimpleNamespace(server=server, place=args[-2], move=args[-1])
    )
    kept = []
    monkeypatch.setattr(member, "keep", lambda client, run: kept.append((client, run)))
    out: dict[str, list[str]] = {}
    run = Run.new("x", "none", tmp_path, "")
    client = member.local_client(config, config.models["m"], None, run, RunStore(tmp_path / "runs"), lambda: dict(out))
    assert client.server is servers["a"] and chosen == [["a", "b"]]
    wait_for(lambda: kept == [(client, run)])  # in a thread of its own, while the run runs
    assert client.place(servers["a"]) is servers["a"] and ensured == ["a"]  # still in: the same, started again
    out["a"] = ["*"]  # reserved since
    assert client.place(servers["a"]) is servers["b"] and chosen[-1] == ["b"] and ensured == ["a"]


def test_a_run_whose_server_may_not_start_again_goes_on_on_another_pc(config_file, tmp_path, monkeypatch):
    config = load_config(config_file())

    def refuse() -> None:
        raise HostUnavailable("a cannot start m: 6 GB of RAM available, m needs 40 GB.")

    servers = {
        "a": SimpleNamespace(host=SimpleNamespace(name="a"), ensure=refuse),
        "b": SimpleNamespace(host=SimpleNamespace(name="b"), ensure=lambda: None),
    }
    chosen = []

    def choose(hosts, model, *args):
        chosen.append([host.name for host in hosts])
        return servers["a"] if len(chosen) == 1 else servers["b"]

    monkeypatch.setattr(member, "choose_server", choose)
    monkeypatch.setattr(
        member, "ModelClient", lambda server, *args: SimpleNamespace(server=server, place=args[-2], move=args[-1])
    )
    run = Run.new("x", "none", tmp_path, "")
    client = member.local_client(config, config.models["m"], None, run, RunStore(tmp_path / "runs"), dict)
    assert client.server is servers["a"]
    assert client.place(servers["a"]) is servers["b"] and len(chosen) == 2  # its pc's owner needs the RAM: another


def test_a_run_looks_for_a_free_slot_a_minute_after_it_is_placed_until_it_has_one(config_file, tmp_path, monkeypatch):
    config = load_config(config_file())
    a, b = (SimpleNamespace(host=SimpleNamespace(name=name), ensure=lambda: None) for name in ("a", "b"))
    monkeypatch.setattr(member, "choose_server", lambda hosts, model, *args: a)
    monkeypatch.setattr(
        member, "ModelClient", lambda server, *args: SimpleNamespace(server=server, place=args[-2], move=args[-1])
    )
    now = [1000.0]
    monkeypatch.setattr(member.time, "monotonic", lambda: now[0])
    answers: list = [HostUnavailable("ssh to a.example timed out after 30 s."), (a, True), (b, False), (a, False)]
    looked = []

    def free_slot(hosts, model, run, store, server):
        looked.append(server.host.name)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(member, "free_slot", free_slot)
    run = Run.new("x", "none", tmp_path, "")
    client = member.local_client(config, config.models["m"], None, run, RunStore(tmp_path / "runs"), dict)
    assert client.move(a) is a and looked == []  # placed just now
    now[0] += member.MOVE_SECONDS
    assert client.move(a) is a and looked == ["a"]  # the look failed: it stays
    now[0] += 1
    assert client.move(a) is a and looked == ["a"]  # a minute between two looks
    now[0] += member.MOVE_SECONDS
    assert client.move(a) is a and looked == ["a", "a"]  # it takes turns, and no other pc has a free slot
    now[0] += member.MOVE_SECONDS
    assert client.move(a) is b and looked == ["a", "a", "a"]  # it moves
    now[0] += 100 * member.MOVE_SECONDS
    assert client.move(b) is b and len(looked) == 3  # a slot of its own: it looks no more
    assert client.place(None) is a  # placed anew, as when its pc was reserved: it may take turns there
    assert client.move(a) is a and len(looked) == 3
    now[0] += member.MOVE_SECONDS
    assert client.move(a) is a and looked == ["a", "a", "a", "a"]


def test_a_run_keeps_its_server_up_every_minute_while_it_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(member, "KEEP_SECONDS", 0.01)
    run = Run.new("x", "none", tmp_path, "")
    touched = []

    def touch() -> None:
        touched.append(len(touched))
        if len(touched) == 1:
            raise HostUnavailable("ssh to a.example timed out after 30 s.")
        if len(touched) == 3:
            run.status = "done"

    server = SimpleNamespace(name="m", host=SimpleNamespace(name="a"), keep=touch)
    thread = threading.Thread(target=KEEP, args=(SimpleNamespace(server=server), run), daemon=True)
    thread.start()
    thread.join(10)
    assert not thread.is_alive() and len(touched) == 3  # it ends with the run; a touch that failed costs that one alone


def test_the_model_client_goes_on_where_its_run_moves_before_a_request(monkeypatch):
    old, new = (SimpleNamespace(root=f"http://{name}") for name in ("old", "new"))
    monkeypatch.setattr(model_module, "model_info", lambda root: (root, 1000 if root == "http://old" else 500))
    tries = []

    def stream(self, messages, tools, think, max_tokens, calls):
        tries.append(self.server.root)
        return "reply"

    monkeypatch.setattr(model_module.ModelClient, "_stream", stream)
    moves = [old, new]
    client = model_module.ModelClient(old, 100, move=lambda server: moves.pop(0))
    assert client.chat([], []) == "reply" and client.chat([], []) == "reply"
    assert tries == ["http://old", "http://new"] and (client.model, client.n_ctx) == ("http://new", 500)


def test_the_model_client_asks_again_when_an_answer_breaks_off(monkeypatch):
    server = SimpleNamespace(root="http://pc")
    monkeypatch.setattr(model_module, "model_info", lambda root: (root, 1000))
    monkeypatch.setattr(model_module.time, "sleep", lambda seconds: None)
    failures = []
    tries = []

    def stream(self, messages, tools, think, max_tokens, calls):
        tries.append(self.server.root)
        if failures:
            raise failures.pop(0)
        return "reply"

    monkeypatch.setattr(model_module.ModelClient, "_stream", stream)
    client = model_module.ModelClient(server, 100, place=lambda server: server)
    request = httpx.Request("POST", "http://pc/v1/chat/completions")
    broken = openai.APIError("The model produced output that does not match the expected format", request, body=None)
    failures[:] = [broken] * 3
    assert client.chat([], []) == "reply" and len(tries) == 4
    failures[:] = [broken] * 4  # no more than ATTEMPTS
    with pytest.raises(openai.APIError, match="does not match the expected format"):
        client.chat([], [])
    refused = openai.BadRequestError("bad", response=httpx.Response(400, request=request), body=None)
    for error in (openai.APIError("the request exceeds the context size", request, body=None), refused):
        tries.clear()
        failures[:] = [error]
        with pytest.raises(type(error)):  # the same request would fail again
            client.chat([], [])
        assert len(tries) == 1


def test_the_model_client_goes_on_where_it_is_placed_when_the_connection_drops(monkeypatch):
    old, new = (SimpleNamespace(root=f"http://{name}") for name in ("old", "new"))
    monkeypatch.setattr(model_module, "model_info", lambda root: (root, 1000 if root == "http://old" else 500))
    monkeypatch.setattr(model_module.time, "sleep", lambda seconds: None)
    tries = []

    def stream(self, messages, tools, think, max_tokens, calls):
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
