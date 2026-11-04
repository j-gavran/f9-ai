import json
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from local_agents import remote
from local_agents.hosts import BUSY, IDLE, STARTABLE, STARTING, GpuProcess, HostState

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
    assert remote.parse_gpus("22491, 24564\n") == [{"used_mib": 22491, "total_mib": 24564}]
    processes = remote.parse_processes("4242, 22468, /usr/bin/llama-server\n4343, [N/A], python, train.py\n")
    assert processes[0]["pid"] == 4242
    assert processes[0]["used_mib"] == 22468
    assert processes[1]["used_mib"] == 0
    assert processes[1]["name"] == "python, train.py"


def test_payload_round_trip():
    settings = {"port": 8080, "command": ["a", '{"b": 1}']}
    assert remote.decode(remote.encode(settings)) == settings


def state(**kwargs: object) -> HostState:
    return HostState(gpu_total_mib=24564, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("host_state", "rank", "text"),
    [
        (state(healthy=True), IDLE, "server up (not managed by you), 0 client(s) connected"),
        (
            state(healthy=True, connections=2, supervised=True),
            BUSY,
            "server up (managed by you), 2 client(s) connected",
        ),
        (state(supervised=True), STARTING, "server starting"),
        (state(gpu_used_mib=15), STARTABLE, "server stopped, GPU free (15/24564 MiB used)"),
        (state(gpu_used_mib=3000), None, "GPU busy, 3000/24564 MiB used"),
        (
            state(gpu_used_mib=900, processes=[GpuProcess(7, 900, "python", "anja")]),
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
    host_state = state(supervised=True, server_pid=7, gpu_used_mib=900, processes=[GpuProcess(7, 900, "llama", "me")])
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
