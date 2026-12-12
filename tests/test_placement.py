import dataclasses
import os
import socket
import subprocess
import threading
import time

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
