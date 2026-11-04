import os
import socket
import subprocess
import threading
import time

import pytest
import yaml

from local_agents import hosts
from local_agents.config import load_config
from local_agents.hosts import BUSY, SHARED, STARTING, GpuInfo, Host, HostState, HostUnavailable, SlotState, choose_host
from local_agents.runs import Run, RunStore

CONFIG = {
    "server": {"binary": "/opt/llama-server", "model": "/m.gguf", "args": []},
    "hosts": [{"name": "a", "ssh": "a.example"}, {"name": "b", "ssh": "b.example"}],
}


def idle_with_two_slots() -> HostState:
    slots = [SlotState(0, False, 1, 65536, 0, 0, 0, 0), SlotState(1, False, 2, 65536, 0, 0, 0, 0)]
    return HostState(healthy=True, gpus=[GpuInfo(0, "RTX", 22000, 24564, 0)], slots=slots)


@pytest.fixture
def placement(tmp_path, monkeypatch):
    failing: set[str] = set()

    def probe(host: Host, with_log: bool = False) -> HostState:
        time.sleep(0.02)  # long enough for picks to overlap if the lock did not serialize them
        return idle_with_two_slots()

    def ensure(host: Host, state: HostState | None = None) -> None:
        if host.name in failing:
            raise HostUnavailable(f"{host.name} is broken")

    monkeypatch.setattr(hosts.Host, "probe", probe)
    monkeypatch.setattr(hosts.Host, "ensure", ensure)
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({**CONFIG, "state_dir": str(tmp_path / "state")}))
    config = load_config(path)
    host_list = [Host(host, config.ssh_options, config.state_dir) for host in config.hosts]
    return host_list, RunStore(config.state_dir / "runs"), failing


def new_run(index: int) -> Run:
    run = Run(id=f"20261104-1300{index:02d}-run-{index}", created="", mode="read", workdir="/w", messages=[])
    run.client = socket.gethostname()
    run.pid = os.getpid()
    return run


def test_runs_spread_over_hosts_first_then_share_them(placement):
    host_list, store, _ = placement
    chosen = []
    for index in range(4):
        chosen.append(choose_host(host_list, new_run(index), store).name)
    assert chosen == ["a", "b", "a", "b"]


def test_runs_started_together_spread_over_the_slots(placement):
    host_list, store, _ = placement
    chosen = []

    def place(index: int) -> None:
        chosen.append(choose_host(host_list, new_run(index), store).name)

    threads = []
    for index in range(4):
        threads.append(threading.Thread(target=place, args=(index,)))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(chosen) == ["a", "a", "b", "b"]


def test_finished_and_dead_runs_hold_no_slot(placement):
    host_list, store, _ = placement
    done = new_run(1)
    done.host = "a"
    done.status = "done"
    store.save(done)
    dead_process = subprocess.Popen(["true"])
    dead_process.wait()
    dead = new_run(2)
    dead.host = "a"
    dead.pid = dead_process.pid
    store.save(dead)
    elsewhere = new_run(3)
    elsewhere.host = "a"
    elsewhere.client = "another-machine"  # this machine cannot tell whether it runs, so it holds no slot
    store.save(elsewhere)
    assert store.placed(exclude="none") == {}
    assert choose_host(host_list, new_run(4), store).name == "a"


def test_a_failing_host_is_skipped(placement):
    host_list, store, failing = placement
    failing.add("a")
    run = new_run(1)
    assert choose_host(host_list, run, store).name == "b"
    assert store.load(run.id).host == "b"
    failing.add("b")
    with pytest.raises(HostUnavailable, match="b is broken"):
        choose_host(host_list, new_run(2), store)


def test_a_resumed_run_goes_back_to_its_host(placement):
    host_list, store, _ = placement
    run = new_run(1)
    run.host = "b"
    assert choose_host(host_list, run, store).name == "b"


def test_reserved_runs_take_slots_in_the_ranking():
    state = idle_with_two_slots()
    assert state.rank(1000, reserved=1) == SHARED
    assert state.rank(1000, reserved=2) == BUSY
    stopped = HostState(gpus=[GpuInfo(0, "RTX", 15, 24564, 0)])
    assert stopped.rank(1000, reserved=1) == BUSY  # a run of yours is starting its server
    assert HostState(supervised=True).rank(1000) == STARTING
