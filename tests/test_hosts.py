import getpass
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from local_agents import remote
from local_agents.hosts import BUSY, IDLE, SHARED, STARTABLE, STARTING, GpuInfo, GpuProcess, HostState, SlotState

FAKE_SERVER = Path(__file__).with_name("fake_server.py")

TCP_TABLE = """  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 0100007F:1F90 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 1 1
   1: 0100007F:1F90 0100007F:D2F4 01 00000000:00000000 00:00000000 00000000  1000        0 2 1
   2: 0100007F:D2F4 0100007F:1F90 01 00000000:00000000 00:00000000 00000000  1000        0 3 1
   3: 0100007F:1F90 0100007F:D2F6 06 00000000:00000000 00:00000000 00000000  1000        0 4 1
"""


def test_count_connections_counts_established_server_sockets_only():
    # Port 0x1F90 = 8080: one listener, one established server side, its client side, one TIME_WAIT.
    assert remote.count_connections(TCP_TABLE, 8080) == 1
    assert remote.count_connections(TCP_TABLE, 9000) == 0


def test_parse_nvidia_smi():
    gpus = remote.parse_gpus("0, NVIDIA GeForce RTX 4090, 22491, 24564, 3\n1, Tesla, X, 15, 81920, [N/A]\n")
    assert gpus[0] == {
        "index": 0,
        "name": "NVIDIA GeForce RTX 4090",
        "used_mib": 22491,
        "total_mib": 24564,
        "utilization": 3,
    }
    assert (gpus[1]["name"], gpus[1]["utilization"]) == ("Tesla, X", None)
    processes = remote.parse_processes("4242, 22468, /usr/bin/llama-server\n4343, [N/A], python, train.py\n")
    assert processes[0]["pid"] == 4242
    assert processes[0]["used_mib"] == 22468
    assert processes[1]["used_mib"] == 0
    assert processes[1]["name"] == "python, train.py"


def test_payload_round_trip():
    settings = {"port": 8080, "command": ["a", '{"b": 1}']}
    assert remote.decode(remote.encode(settings)) == settings


def state(used: int = 15, **kwargs: object) -> HostState:
    gpus = [GpuInfo(0, "NVIDIA GeForce RTX 4090", used, 24564, 0)]
    return HostState(gpus=gpus, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("host_state", "rank", "text"),
    [
        (state(healthy=True), IDLE, "server up (not managed by you), 0 of 1 slot(s) in use"),
        (
            state(healthy=True, connections=2, supervised=True),
            BUSY,
            "server up (managed by you), 1 of 1 slot(s) in use",
        ),
        (state(supervised=True), STARTING, "server starting"),
        (state(used=15), STARTABLE, "server stopped, GPU free (15/24564 MiB used)"),
        (state(used=3000), None, "GPU busy, 3000/24564 MiB used"),
        (
            state(used=900, processes=[GpuProcess(7, 900, "python", "anja")]),
            None,
            "GPU busy, 900/24564 MiB used by anja (python, 900 MiB)",
        ),
        (state(missing=["/ceph/model.gguf"]), None, "missing /ceph/model.gguf"),
        (state(gpu_error="nvidia-smi failed: no GPU"), None, "nvidia-smi failed: no GPU"),
        (HostState(error="ssh failed"), None, "unreachable: ssh failed"),
    ],
)
def test_rank_and_describe(host_state, rank, text):
    assert host_state.rank(1000) == rank
    assert host_state.describe(1000) == text


def test_own_server_does_not_make_the_gpu_busy():
    host_state = state(supervised=True, server_pid=7, used=900, processes=[GpuProcess(7, 900, "llama", "me")])
    assert host_state.gpu_free(1000)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(condition, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.1)
    return False


def test_supervisor_stops_the_server_after_it_is_idle(tmp_path):
    port = free_port()
    settings = {
        "port": port,
        "remote_dir": str(tmp_path / "remote"),
        "command": [sys.executable, str(FAKE_SERVER), str(port), "0"],
        "env": {},
        "idle_timeout": 1.5,
        "poll_interval": 0.2,
        "yield_to_others": False,
        "paths": [sys.executable, "/nonexistent/model.gguf"],
    }
    script = str(Path(remote.__file__))
    payload = remote.encode(settings)
    supervisor = subprocess.Popen([sys.executable, script, "supervise", payload])
    try:
        assert wait_for(lambda: remote.read_state(settings) is not None and _accepts(port), 5)
        server_pid = remote.read_state(settings)["server_pid"]
        # A connected client keeps the server alive past the idle timeout.
        with socket.create_connection(("127.0.0.1", port)):
            # A second supervisor for the same server exits at once.
            assert subprocess.run([sys.executable, script, "supervise", payload], timeout=5).returncode == 0
            probe = subprocess.run([sys.executable, script, "probe", payload], capture_output=True, timeout=30)
            found = json.loads(probe.stdout)
            assert (found["supervised"], found["server_pid"], found["connections"]) == (True, server_pid, 1)
            assert found["missing"] == ["/nonexistent/model.gguf"]
            assert isinstance(found["logged_in"], list)
            assert found["clients"] == [getpass.getuser()]  # the owner of this test's connection
            inspected = subprocess.run([sys.executable, script, "inspect", payload], capture_output=True, timeout=30)
            assert "Started the server" in "\n".join(json.loads(inspected.stdout)["log"])
            time.sleep(2.5)
            assert supervisor.poll() is None
        # Once the client is gone, the server stops after idle_timeout.
        supervisor.wait(timeout=10)
    finally:
        supervisor.kill()
    assert remote.read_state(settings) is None
    assert not _alive(server_pid)
    assert "Stopped the server: idle for" in (tmp_path / "remote" / f"server-{port}.log").read_text()


def test_stop_command_stops_the_supervisor(tmp_path):
    port = free_port()
    settings = {
        "port": port,
        "remote_dir": str(tmp_path / "remote"),
        "command": [sys.executable, str(FAKE_SERVER), str(port), "0"],
        "env": {},
        "idle_timeout": 600,
        "poll_interval": 0.2,
        "yield_to_others": False,
        "paths": [],
    }
    supervisor = subprocess.Popen([sys.executable, remote.__file__, "supervise", remote.encode(settings)])
    try:
        assert wait_for(lambda: remote.read_state(settings) is not None, 5)
        assert remote.stop(settings) == "stopped the managed server"
        assert supervisor.wait(timeout=10) == 0
    finally:
        supervisor.kill()
    assert remote.stop(settings) == "no managed server is running"


def _accepts(port: int) -> bool:
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _alive(pid: int) -> bool:
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"  # a zombie counts as gone
    except OSError:
        return False


def test_idle_time_counts_only_once_the_model_has_loaded(tmp_path):
    port = free_port()
    settings = {
        "port": port,
        "remote_dir": str(tmp_path / "remote"),
        "command": [sys.executable, str(FAKE_SERVER), str(port), "2.5"],  # loads for 2.5 s
        "env": {},
        "idle_timeout": 1.0,
        "poll_interval": 0.2,
        "yield_to_others": False,
        "paths": [],
    }
    start = time.monotonic()
    supervisor = subprocess.Popen([sys.executable, remote.__file__, "supervise", remote.encode(settings)])
    try:
        supervisor.wait(timeout=15)
    finally:
        supervisor.kill()
    assert time.monotonic() - start > 3.5  # loading plus the idle timeout, not the idle timeout alone
    log = (tmp_path / "remote" / f"server-{port}.log").read_text()
    assert "The server is ready" in log
    assert "Stopped the server: idle for" in log


def test_details_report_the_gpu_its_users_and_the_verdict():
    managed = state(
        used=22500,
        healthy=True,
        supervised=True,
        server_pid=7,
        connections=1,
        processes=[GpuProcess(7, 22400, "/ceph/llama.cpp/llama-server", "jang")],
        logged_in=["anja", "jang"],
    )
    assert managed.details(1000) == [
        "server       up, managed by you, 1 of 1 slot(s) in use",
        "gpu 0        NVIDIA GeForce RTX 4090, 22500/24564 MiB used, 0 % busy",
        "gpu process  jang, pid 7, 22400 MiB, llama-server (the model server)",
        "logged in    anja, jang",
        "verdict      usable, a run waits for the current request to finish",
    ]
    busy = state(used=9000, processes=[GpuProcess(8, 9000, "python3", "lesi")])
    assert busy.details(1000)[2:] == [
        "gpu process  lesi, pid 8, 9000 MiB, python3",
        "logged in    nobody",
        "verdict      not usable now",
    ]
    assert state().details(1000)[2] == "gpu process  none"
    assert HostState(error="ssh failed").details(1000) == ["unreachable  ssh failed"]


def test_client_users_names_who_is_connected():
    uid = os.getuid()
    table = TCP_TABLE.replace("  1000        0 3 1", f"  {uid}        0 3 1")
    assert remote.client_users(table, 8080) == [getpass.getuser()]
    assert remote.client_users(TCP_TABLE, 9000) == []


def test_parse_slots_keeps_counters_only():
    raw = [
        {
            "id": 0,
            "is_processing": True,
            "id_task": 15600,
            "n_ctx": 131072,
            "n_prompt_tokens": 33516,
            "n_prompt_tokens_processed": 3027,
            "n_prompt_tokens_cache": 29692,
            "prompt": "secret prompt text",
            "next_token": [{"n_decoded": 797, "n_remain": 31971}],
        }
    ]
    slots = remote.parse_slots(raw)
    assert slots == [
        {
            "id": 0,
            "processing": True,
            "task": 15600,
            "n_ctx": 131072,
            "prompt_tokens": 33516,
            "prompt_processed": 3027,
            "prompt_cached": 29692,
            "generated": 797,
        }
    ]
    assert remote.parse_slots({"error": "slots are disabled"}) is None


@pytest.mark.parametrize(
    ("slot", "text"),
    [
        (SlotState(0, False, 1, 131072, 0, 0, 0, 0), "idle"),
        (SlotState(0, False, 1, 131072, 900, 0, 0, 12), "idle, the last request had a 900-token prompt"),
        (SlotState(0, True, 2, 131072, 33516, 1000, 20000, 0), "reading the prompt, 21000 of 33516 tokens"),
        (
            SlotState(0, True, 2, 131072, 33516, 3824, 29692, 797),
            "generating, 797 tokens so far, after a 33516-token prompt",
        ),
    ],
)
def test_slot_phases(slot, text):
    assert slot.describe() == text


def test_details_show_clients_and_slots():
    busy = state(
        healthy=True,
        connections=3,
        clients=["jang", "anja", "jang"],
        slots=[SlotState(0, True, 2, 131072, 900, 900, 0, 40)],
    )
    lines = busy.details(1000)
    assert lines[1] == "clients      anja, jang (2)"
    assert lines[2] == "slot 0       generating, 40 tokens so far, after a 900-token prompt"


def two_slots(*processing: bool) -> list[SlotState]:
    slots = []
    for index, busy in enumerate(processing):
        slots.append(SlotState(index, busy, index, 65536, 900, 900, 0, 10 if busy else 0))
    return slots


@pytest.mark.parametrize(
    ("connections", "processing", "rank", "text"),
    [
        (0, (False, False), IDLE, "0 of 2 slot(s) in use"),
        (1, (True, False), SHARED, "1 of 2 slot(s) in use"),
        (0, (True, False), SHARED, "1 of 2 slot(s) in use"),  # a request whose client the probe missed
        (2, (True, True), BUSY, "2 of 2 slot(s) in use"),
    ],
)
def test_a_second_user_shares_a_server_with_a_free_slot(connections, processing, rank, text):
    host_state = state(healthy=True, connections=connections, slots=two_slots(*processing))
    assert host_state.rank(1000) == rank
    assert host_state.describe(1000).endswith(text)
