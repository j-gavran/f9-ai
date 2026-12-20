import dataclasses
import os
import socket
import subprocess
import threading
import time
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

from f9_ai.agents.runs import Run, RunStore
from f9_ai.compute import hosts
from f9_ai.compute.hosts import (
    BUSY,
    IDLE,
    SHARED,
    STARTABLE,
    STARTING,
    TURNS,
    Aborted,
    GpuInfo,
    Host,
    HostState,
    HostUnavailable,
    Server,
    ServerState,
    SlotState,
    choose_server,
)
from f9_ai.config import load_config
from f9_ai.swarm import endpoint


def idle_with_two_slots() -> ServerState:
    slots = [SlotState(0, False, 1, 65536, 0, 0, 0, 0), SlotState(1, False, 2, 65536, 0, 0, 0, 0)]
    return ServerState(healthy=True, slots=slots)


def host_state(**servers: ServerState) -> HostState:
    return HostState(servers=servers, gpus=[GpuInfo(0, "RTX", 22000, 24564, 0)])


@pytest.fixture
def placement(config_file, monkeypatch):
    failing: set[str] = set()

    def probe(host: Host, with_log: bool = False) -> HostState:
        time.sleep(0.02)  # long enough for picks to overlap if the lock did not serialize them
        return host_state(m=idle_with_two_slots(), small=idle_with_two_slots())

    def ensure(server: Server, state: HostState | None = None, abort=None) -> None:
        if server.host.name in failing:
            raise HostUnavailable(f"{server.host.name} is broken")

    monkeypatch.setattr(hosts.Host, "probe", probe)
    monkeypatch.setattr(hosts.Server, "ensure", ensure)
    config = load_config(config_file())
    return config, config.make_hosts(), RunStore(config.state_dir / "runs"), failing


def new_run(index: int) -> Run:
    run = Run(id=f"20261104-1300{index:02d}-run-{index}", created="", mode="read", workdir="/w", messages=[])
    run.client = socket.gethostname()
    run.pid = os.getpid()
    return run


def place(config, host_list, store, run: Run, model: str = "m") -> str:
    return choose_server(host_list, config.model(model), run, store).host.name


def place_runs(store: RunStore, *where: str) -> None:
    """Save a running run of yours on m on each host of `where`, beside the runs saved before."""
    start = len(list(store.directory.glob("*.json"))) + 10
    for index, host in enumerate(where, start=start):
        run = new_run(index)
        run.host, run.model = host, "m"
        store.save(run)


def test_runs_spread_over_hosts_first_then_share_them(placement):
    config, host_list, store, _ = placement
    chosen = []
    for index in range(4):
        chosen.append(place(config, host_list, store, new_run(index)))
    assert chosen == ["a", "b", "a", "b"]


def test_a_model_runs_only_on_the_hosts_it_lists(placement):
    config, host_list, store, _ = placement
    run = new_run(1)
    assert place(config, host_list, store, run, "small") == "b"
    assert (run.host, run.model) == ("b", "small")


def test_runs_started_together_spread_over_the_slots(placement):
    config, host_list, store, _ = placement
    chosen = []

    def place_one(index: int) -> None:
        chosen.append(place(config, host_list, store, new_run(index)))

    threads = []
    for index in range(4):
        threads.append(threading.Thread(target=place_one, args=(index,)))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(chosen) == ["a", "a", "b", "b"]


def test_runs_of_another_model_hold_no_slot_of_this_one(placement):
    config, host_list, store, _ = placement
    for index in range(2):
        run = new_run(index)
        run.host, run.model = "b", "small"
        store.save(run)
    assert store.placed(exclude="none") == {("b", "small"): 2}
    assert place(config, host_list, store, new_run(5)) == "a"
    assert place(config, host_list, store, new_run(6)) == "b"  # small's runs do not count against m


def test_a_host_where_a_run_of_yours_starts_another_model_is_not_started_on(placement, monkeypatch):
    config, host_list, store, _ = placement
    stopped = HostState(servers={"m": ServerState(), "small": ServerState()}, gpus=[GpuInfo(0, "RTX", 15, 24564, 0)])
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: stopped)
    assert place(config, host_list, store, new_run(1), "small") == "b"  # its server starts there, and loads slowly
    only_b = [host for host in host_list if host.name == "b"]
    with pytest.raises(HostUnavailable, match="b: small loads there"):
        place(config, only_b, store, new_run(2))  # m would load next to it, on memory the probe saw free
    assert place(config, host_list, store, new_run(3)) == "a"


def test_a_server_to_start_leaves_alone_the_only_pc_of_another_model(config_file, monkeypatch):
    models = {
        "m": {"family": "f", "file": "/m.gguf", "port": 8080, "hosts": ["a", "b"], "args": []},
        "pinned": {"family": "g", "file": "/p.gguf", "port": 8081, "hosts": ["a"], "args": []},
        "pinned2": {"family": "g", "file": "/q.gguf", "port": 8082, "hosts": ["a"], "args": []},
    }
    config = load_config(config_file(models=models))
    servers = {"m": ServerState(), "pinned": ServerState(), "pinned2": ServerState()}
    stopped = HostState(servers=servers, gpus=[GpuInfo(0, "RTX", 15, 24564, 0)])
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: stopped)
    monkeypatch.setattr(hosts.Server, "ensure", lambda server, state=None, abort=None: None)
    store = RunStore(config.state_dir / "runs")
    host_list = config.make_hosts()
    assert place(config, host_list, store, new_run(1)) == "b"  # a, its first, is the only pc of pinned
    up = HostState(servers={**servers, "m": idle_with_two_slots()}, gpus=[GpuInfo(0, "RTX", 22000, 24564, 0)])
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: up)
    assert place(config, host_list, store, new_run(2)) == "a"  # a server that runs there already is still used
    on_a = {host.name: host for host in host_list}["a"].servers
    assert on_a["m"].settings()["idle_timeout"] == hosts.YIELD_IDLE  # and gives pinned's only pc up soon when idle
    usual = config.hosts[0].server.idle_timeout  # while pinned, with no other pc, keeps pinned2's as long as usual
    assert on_a["pinned"].settings()["idle_timeout"] == usual and on_a["pinned2"].settings()["idle_timeout"] == usual


def test_among_equal_pcs_the_model_s_first_choice_wins(config_file, monkeypatch):
    models = {"m": {"family": "f", "file": "/m.gguf", "port": 8080, "hosts": ["b", "a"], "args": []}}
    config = load_config(config_file(models=models))  # F9 AI's hosts list a first, the model b
    stopped = HostState(servers={"m": ServerState()}, gpus=[GpuInfo(0, "RTX", 15, 24564, 0)])
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: stopped)
    monkeypatch.setattr(hosts.Server, "ensure", lambda server, state=None, abort=None: None)
    store = RunStore(config.state_dir / "runs")
    assert place(config, config.make_hosts(), store, new_run(1)) == "b"  # a server to start
    up = host_state(m=idle_with_two_slots())
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: up)
    assert place(config, config.make_hosts(), store, new_run(2)) == "a"  # b holds that run, a is idle
    assert place(config, config.make_hosts(), RunStore(config.state_dir / "other"), new_run(3)) == "b"  # both idle


def test_finished_and_dead_runs_hold_no_slot(placement):
    config, host_list, store, _ = placement
    done = new_run(1)
    done.host, done.model, done.status = "a", "m", "done"
    store.save(done)
    dead_process = subprocess.Popen(["true"])
    dead_process.wait()
    dead = new_run(2)
    dead.host, dead.model = "a", "m"
    dead.pid = dead_process.pid
    store.save(dead)
    elsewhere = new_run(3)
    elsewhere.host, elsewhere.model = "a", "m"
    elsewhere.client = "another-machine"  # this machine cannot tell whether it runs, so it holds no slot
    store.save(elsewhere)
    assert store.placed(exclude="none") == {}
    assert place(config, host_list, store, new_run(4)) == "a"


def test_a_failing_host_is_skipped(placement):
    config, host_list, store, failing = placement
    failing.add("a")
    run = new_run(1)
    assert place(config, host_list, store, run) == "b"
    assert store.load(run.id).host == "b"
    failing.add("b")
    with pytest.raises(HostUnavailable, match="b is broken"):
        place(config, host_list, store, new_run(2))


def test_a_resumed_run_goes_back_to_its_host(placement):
    config, host_list, store, _ = placement
    run = new_run(1)
    run.host, run.model = "b", "m"
    assert place(config, host_list, store, run) == "b"


def test_runs_take_turns_on_a_slot_once_no_free_gpu_is_left(config_file):
    model = dataclasses.replace(load_config(config_file()).model("m"), agents_per_slot=2)
    one = host_state(m=ServerState(healthy=True, slots=[SlotState(0, False, 1, 65536, 0, 0, 0, 0)]))
    assert [one.rank(model, 1000, reserved=runs) for runs in (0, 1, 2)] == [IDLE, TURNS, BUSY]
    two = host_state(m=idle_with_two_slots())
    assert [two.rank(model, 1000, reserved=runs) for runs in (1, 2, 3, 4)] == [SHARED, TURNS, TURNS, BUSY]
    assert STARTABLE < TURNS < BUSY  # a free GPU first, where a run has a slot to itself


def test_reserved_runs_take_slots_in_the_ranking(config_file):
    model = load_config(config_file()).model("m")
    state = host_state(m=idle_with_two_slots())
    assert state.rank(model, 1000, reserved=1) == SHARED
    assert state.rank(model, 1000, reserved=2) == BUSY
    stopped = HostState(servers={"m": ServerState()}, gpus=[GpuInfo(0, "RTX", 15, 24564, 0)])
    assert stopped.rank(model, 1000, reserved=1) == BUSY  # a run of yours is starting its server
    assert HostState(servers={"m": ServerState(supervised=True)}).rank(model, 1000) == STARTING


def test_where_every_slot_is_taken_a_run_goes_where_the_server_answers_then_where_fewest_of_yours_are(
    config_file, tmp_path, monkeypatch
):
    config = load_config(config_file())
    host_list = config.make_hosts()
    states = {"a": host_state(m=ServerState(supervised=True)), "b": host_state(m=idle_with_two_slots())}
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: states[host.name])
    monkeypatch.setattr(hosts.Server, "ensure", lambda server, state=None, abort=None: None)
    store = RunStore(tmp_path / "loading")
    place_runs(store, "a", "b", "b")  # a loads for a run of yours; b answers, its two slots held by two
    assert place(config, host_list, store, new_run(1)) == "b"  # it starts at once, taking turns, and moves later
    states["a"] = host_state(m=idle_with_two_slots())
    store = RunStore(tmp_path / "answering")
    place_runs(store, "a", "a", "a", "b", "b")
    assert place(config, host_list, store, new_run(1)) == "b"  # of two full servers, the one with fewer of yours


def test_a_run_that_takes_turns_moves_at_a_turn_to_a_free_slot_on_another_pc(config_file, tmp_path, monkeypatch):
    config = load_config(config_file())
    host_list, model = config.make_hosts(), config.model("m")
    states = {"a": host_state(m=idle_with_two_slots()), "b": host_state(m=ServerState(supervised=True))}
    probed = []
    ensured = []
    broken: set[str] = set()

    def probe(host: Host, with_log: bool = False) -> HostState:
        probed.append(host.name)
        return states[host.name]

    def ensure(server: Server, state: HostState | None = None, abort=None, start: bool = True) -> None:
        ensured.append((server.host.name, start))
        if server.host.name in broken:
            raise HostUnavailable(f"m does not answer on {server.host.name} now.")

    monkeypatch.setattr(hosts.Host, "probe", probe)
    monkeypatch.setattr(hosts.Server, "ensure", ensure)
    store = RunStore(tmp_path / "runs")
    run = new_run(1)
    run.host, run.model = "a", "m"
    store.save(run)
    on_a, on_b = host_list[0].servers["m"], host_list[1].servers["m"]
    assert hosts.free_slot(host_list, model, run, store, on_a) == (on_a, False) and probed == []  # alone there
    place_runs(store, "a")
    assert hosts.free_slot(host_list, model, run, store, on_a) == (on_a, False)  # a slot of its own still
    place_runs(store, "a")  # the two slots of a are your other runs': it takes turns
    assert hosts.free_slot(host_list, model, run, store, on_a) == (on_a, True)  # b loads: no free slot yet
    states["b"] = host_state(m=idle_with_two_slots())
    place_runs(store, "b", "b")
    assert hosts.free_slot(host_list, model, run, store, on_a) == (on_a, True)  # b is as full
    store = RunStore(tmp_path / "moving")
    store.save(run)
    place_runs(store, "a", "a", "b")
    broken.add("b")
    assert hosts.free_slot(host_list, model, run, store, on_a) == (on_a, True)  # b does not answer through its tunnel
    broken.clear()
    assert hosts.free_slot(host_list, model, run, store, on_a) == (on_b, False)  # next to one of yours
    assert ensured == [("b", False), ("b", False)]  # never started for it: a slot that answers now, or none
    assert store.load(run.id).host == "b"  # the other runs count it there from now on


def test_the_endpoints_conversations_spread_over_the_slots_and_hold_them_while_they_go_on(placement, monkeypatch):
    config, _, _, failing = placement
    probed: list[str] = []
    probe = hosts.Host.probe

    def counted(host: Host, with_log: bool = False) -> HostState:
        probed.append(host.name)
        return probe(host, with_log)

    monkeypatch.setattr(hosts.Host, "probe", counted)
    now = [1000.0]
    monkeypatch.setattr(endpoint, "time", SimpleNamespace(monotonic=lambda: now[0]))
    places, model = endpoint.Places(config), config.models["m"]

    def where(key: str, tools: bool = True) -> str:
        with places.place(model, {}, key, tools) as server:
            if tools:  # its answer calls them
                places.served(key, server, {}, True)
            return str(server.host.name)

    def held() -> list[str]:
        return [found.host for found in places.store.recent(10)]

    with ExitStack() as stack:  # a session and its subagents, all at once
        chosen = []
        for key in ("main", "first", "second", "third"):
            server = stack.enter_context(places.place(model, {}, key, True))
            places.served(key, server, {}, True)
            chosen.append(server.host.name)
    assert chosen == ["a", "b", "a", "b"]  # a server each first, then the second slot of each
    probes = len(probed)
    assert where("second") == "a" and len(probed) == probes  # on its own server, which it holds: no probe
    now[0] += endpoint.QUIET_SECONDS - 1
    assert where("main") == "a" and sorted(held()) == ["a", "a", "b", "b"]  # their tools run: they hold their slots
    now[0] += 2
    assert where("next") == "b" and sorted(held()) == ["a", "b"]  # those quiet since have freed their slots
    with places.place(model, {}, "title", False) as title:  # without tools, such as for a session's title
        assert title.host.name == "a" and sorted(held()) == ["a", "b"]  # it holds no place
        assert where("other") == "a"  # next to main, as if the title's request were not there
    assert where("next", tools=False) == "b" and places.conversations["next"].held  # its own server, which it holds
    assert where("other") == "a" and places.conversations["next"].held  # its last answer called tools: it holds on
    now[0] += endpoint.QUIET_SECONDS + 1
    assert where("first") == "b"  # back to its pc, which may still cache it, though a is as free
    now[0] += endpoint.FORGET_SECONDS + endpoint.QUIET_SECONDS
    assert where("again") == "a" and list(places.conversations) == ["again"]  # the others are forgotten
    failing.update({"a", "b"})
    with pytest.raises(HostUnavailable), places.place(model, {}, "broken", True):
        pass
    assert held() == ["a"] and not places.conversations["broken"].held  # no place on a server that failed


def test_an_endpoints_conversation_asks_for_the_slot_that_caches_it_while_it_is_idle(placement, monkeypatch):
    config = placement[0]
    idle = {0: (7, 300), 1: (9, 1099)}
    monkeypatch.setattr(hosts.Server, "idle_slots", lambda self: dict(idle))
    places, model = endpoint.Places(config), config.models["m"]
    used = {"input_tokens": 900, "cache_read_input_tokens": 100, "output_tokens": 100}

    def turn(key: str) -> tuple[str, int | None]:
        with places.place(model, {}, key, True) as server:
            asked = places.slot(key, server)
            places.served(key, server, used, True)
            return server.host.name, asked

    assert turn("main") == ("a", None)  # its first request: llama.cpp chooses, and its usage tells the slot
    assert turn("main") == ("a", 1)  # the slot that holds the 1000 tokens it read and 99 of the 100 it wrote
    idle[1] = (12, 1099)  # another request was served there since
    assert turn("main") == ("a", None)  # it caches that one now: llama.cpp chooses
    assert places.conversations["main"].slot == ("a", 1, 12)  # it served this one, say
    del idle[1]  # another request takes it
    assert turn("main") == ("a", None)  # llama.cpp chooses rather than make it wait
    assert places.conversations["main"].slot is None  # no slot holds what it used
    idle[1] = (14, 1099)
    turn("main")
    places.conversations["main"].slot = ("b", 1, 14)  # a slot of another pc's server is none of this one
    assert turn("main") == ("a", None)


def test_an_endpoints_conversation_looks_for_a_free_slot_a_minute_after_it_is_placed(placement, monkeypatch):
    config = placement[0]
    now = [1000.0]
    monkeypatch.setattr(endpoint, "time", SimpleNamespace(monotonic=lambda: now[0]))
    looked: list[str] = []
    answers: list = [HostUnavailable("ssh to b.example timed out after 30 s."), (None, True), ("b", False)]

    def free_slot(hosts: list[Host], model, run: Run, store: RunStore, server: Server) -> tuple[Server, bool]:
        looked.append(server.host.name)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        moved, turns = answer
        return (server if moved is None else hosts[1].servers["m"]), turns

    monkeypatch.setattr(endpoint, "free_slot", free_slot)
    places, model = endpoint.Places(config), config.models["m"]

    def where() -> str:
        with places.place(model, {}, "main", True) as server:
            places.served("main", server, {}, True)  # it goes on, its tools run
            return str(server.host.name)

    assert where() == "a" and looked == []  # placed just now
    now[0] += hosts.MOVE_SECONDS
    assert where() == "a" and looked == ["a"]  # the look failed: it stays
    now[0] += 1
    assert where() == "a" and looked == ["a"]  # a minute between two looks
    now[0] += hosts.MOVE_SECONDS
    assert where() == "a" and looked == ["a", "a"]  # it takes turns, and no other pc has a free slot
    now[0] += hosts.MOVE_SECONDS
    assert where() == "b" and looked == ["a", "a", "a"]  # it moves
    now[0] += 4 * hosts.MOVE_SECONDS
    assert where() == "b" and len(looked) == 3  # a slot of its own: it looks no more


def test_a_sessions_first_request_and_its_titles_at_once_start_one_server_between_them(placement, monkeypatch):
    config = placement[0]
    stopped = HostState(servers={"m": ServerState()}, gpus=[GpuInfo(0, "RTX", 100, 24564, 0)])
    states = {"a": stopped, "b": stopped}
    started: list[str] = []

    def ensure(server: Server, state: HostState | None = None, abort=None, start: bool = True) -> None:
        started.append(server.host.name)
        states[server.host.name] = host_state(m=ServerState(supervised=True))  # it loads, for a minute or two

    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: states[host.name])
    monkeypatch.setattr(hosts.Server, "ensure", ensure)
    model = config.models["m"]
    for first, second in ((("title", False), ("main", True)), (("main", True), ("title", False))):
        states.update(a=stopped, b=stopped)
        started.clear()
        places = endpoint.Places(config)
        with places.place(model, {}, *first) as one, places.place(model, {}, *second) as other:
            assert one.host.name == other.host.name == "a" and started == ["a", "a"]  # one server, which loads
            with places.place(model, {}, "subagent", True) as server:
                assert server.host.name == "b"  # a loads for the main session: the subagent starts its own
    states.update(a=stopped, b=stopped)
    started.clear()
    places = endpoint.Places(config)
    place_runs(places.store, "b")  # the main session is placed on b, whose start has not begun yet
    with places.place(model, {}, "title", False) as server:
        assert server.host.name == "b" and started == ["b"]  # it joins b, which loads anyway: a stays stopped


def test_a_request_without_tools_shares_a_slot_of_your_full_server_rather_than_start_another(placement, monkeypatch):
    config = placement[0]
    stopped = HostState(servers={"m": ServerState()}, gpus=[GpuInfo(0, "RTX", 100, 24564, 0)])
    states = {"a": host_state(m=idle_with_two_slots()), "b": stopped}
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: states[host.name])
    places, model = endpoint.Places(config), config.models["m"]
    place_runs(places.store, "a", "a")  # your conversations hold both slots of a
    with places.place(model, {}, "title", False) as server:
        assert server.host.name == "a"  # a slot to share for a moment, not a server that loads for minutes
    with places.place(model, {}, "subagent", True) as server:
        assert server.host.name == "b"


def test_an_endpoints_conversation_placed_anew_without_tools_leaves_no_place_behind(placement):
    config = placement[0]
    places, model = endpoint.Places(config), config.models["m"]
    with places.place(model, {}, "main", True) as server:
        assert server.host.name == "a"
    with places.place(model, {"out": {"a": ["m"]}}, "main", False) as server:  # a master took a out of m since
        assert server.host.name == "b"
    assert places.store.recent(10) == [] and not places.conversations["main"].held


def test_a_new_endpoint_drops_the_places_it_held_before_its_runner_restarted_itself_with_its_pid(placement):
    config = placement[0]
    before = endpoint.Places(config)
    with before.place(config.models["m"], {}, "main", True):
        pass
    other = new_run(7)
    other.pid, other.host, other.model = os.getppid(), "b", "m"  # of another process of yours here, which runs
    before.store.save(other)
    assert len(before.store.recent(10)) == 2
    after = endpoint.Places(config)  # the same process, restarted: its pid is the same
    assert [run.pid for run in after.store.recent(10)] == [os.getppid()]


def test_an_endpoints_conversation_frees_its_place_at_once_after_an_answer_that_calls_no_tools(placement, monkeypatch):
    config = placement[0]
    now = [1000.0]
    monkeypatch.setattr(endpoint, "time", SimpleNamespace(monotonic=lambda: now[0]))
    places, model = endpoint.Places(config), config.models["m"]

    def turn(key: str, calls: bool | None) -> str:
        """Place a turn of conversation `key` whose answer calls tools or not, or fails: None."""
        with places.place(model, {}, key, True) as server:
            if calls is not None:
                places.served(key, server, {}, calls)
            return str(server.host.name)

    assert [turn(key, True) for key in ("one", "two", "three")] == ["a", "b", "a"]  # a full, b has a slot left
    assert turn("one", False) == "a"  # its last answer, such as a subagent's report: it frees its slot at once
    assert turn("four", True) == "a"  # beside three, though b has as many of yours
    assert sorted(found.host for found in places.store.recent(10)) == ["a", "a", "b"]  # one's place is gone
    assert turn("four", None) == "a"  # a request that brings no answer, such as one that failed, changes nothing
    assert turn("one", True) == "b"  # four holds on beside three: a is full


def test_an_endpoints_conversation_whose_client_hung_up_while_its_server_loads_waits_there_when_it_asks_again(
    placement, monkeypatch
):
    config = placement[0]
    stopped = HostState(servers={"m": ServerState()}, gpus=[GpuInfo(0, "RTX", 100, 24564, 0)])
    states = {"a": stopped, "b": stopped}
    started: list[str] = []

    def ensure(server: Server, state: HostState | None = None, abort=None, start: bool = True) -> None:
        if states[server.host.name] is stopped:
            started.append(server.host.name)
            states[server.host.name] = host_state(m=ServerState(supervised=True))  # it loads, for minutes
        if abort is not None and abort():
            raise Aborted(f"Stopped waiting for m on {server.host.name}.")

    probed: list[str] = []

    def probe(host: Host, with_log: bool = False) -> HostState:
        probed.append(host.name)
        return states[host.name]

    monkeypatch.setattr(hosts.Host, "probe", probe)
    monkeypatch.setattr(hosts.Server, "ensure", ensure)
    now = [1000.0]
    monkeypatch.setattr(endpoint, "time", SimpleNamespace(monotonic=lambda: now[0]))
    places, model = endpoint.Places(config), config.models["m"]

    def held() -> list[str]:
        return sorted(found.host for found in places.store.recent(10))

    with pytest.raises(Aborted), places.place(model, {}, "main", True, gone=lambda: True):
        pass  # its client gave up waiting, such as opencode after 5 minutes
    assert started == ["a"] and held() == ["a"]  # a loads on, its place kept for the client's next try
    with pytest.raises(Aborted), places.place(model, {}, "title", False, gone=lambda: True):
        pass
    assert held() == ["a"] and not places.conversations["title"].held  # one without tools holds none, given up or not
    with places.place(model, {}, "other", True) as server:  # another conversation meanwhile
        assert server.host.name == "b"
    now[0] += endpoint.QUIET_SECONDS - 1
    probed.clear()
    with places.place(model, {}, "main", True) as server:  # the client asks again
        assert server.host.name == "a" and started == ["a", "b"] and probed == []  # it waits for a: no third server
        places.served("main", server, {}, False)
    now[0] += 1
    with pytest.raises(Aborted), places.place(model, {}, "late", True, gone=lambda: True):
        pass
    assert held() == ["a"]  # main's answer freed its place, late's takes it
    now[0] += endpoint.QUIET_SECONDS + 1
    with places.place(model, {}, "next", True) as server:  # late's client never asked again: its place freed
        assert server.host.name == "a" and held() == ["a"] and started == ["a", "b"]
