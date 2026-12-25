import getpass
import http.server
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import openai
import pytest

from f9_ai.agents import model as model_module
from f9_ai.agents.model import Reply
from f9_ai.compute import hosts, remote
from f9_ai.compute.hosts import (
    BUSY,
    IDLE,
    SHARED,
    STARTABLE,
    STARTING,
    GpuInfo,
    GpuProcess,
    Host,
    HostState,
    HostUnavailable,
    LocalModel,
    ServerConfig,
    ServerState,
    SlotState,
)
from f9_ai.config import load_config

FAKE_SERVER = Path(__file__).with_name("fake_server.py")
BINARY = "/ceph/llama.cpp/llama-server"
MODEL = LocalModel(name="m", family="f", file="/ceph/m.gguf", port=8080, hosts=["a"], args=[], vram_mib=0)
SMALL = LocalModel(name="small", family="g", file="/ceph/small.gguf", port=8081, hosts=["a"], args=[], vram_mib=2000)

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
    gpus = remote.parse_gpus(
        "0, NVIDIA GeForce RTX 4090, 22491, 24564, 3, 301.5\n1, Tesla, X, 15, 81920, [N/A], [N/A]\n"
    )
    assert gpus[0] == {
        "index": 0,
        "name": "NVIDIA GeForce RTX 4090",
        "used_mib": 22491,
        "total_mib": 24564,
        "utilization": 3,
        "power_w": 301.5,
    }
    assert (gpus[1]["name"], gpus[1]["utilization"], gpus[1]["power_w"]) == ("Tesla, X", None, None)
    processes = remote.parse_processes(f"4242, 22468, {BINARY}\n4343, [N/A], python, train.py\n", [BINARY])
    assert (processes[0]["pid"], processes[0]["used_mib"], processes[0]["swarm"]) == (4242, 22468, True)
    assert (processes[1]["used_mib"], processes[1]["name"], processes[1]["swarm"]) == (0, "python, train.py", False)


def test_another_llama_server_build_is_someone_elses_job():
    processes = remote.parse_processes("4242, 22468, /home/anja/llama.cpp/llama-server\n", [BINARY])
    assert processes[0]["swarm"] is False


def test_payload_round_trip():
    settings = {"remote_dir": "/tmp/x", "servers": [{"port": 8080, "command": ["a", '{"b": 1}']}]}
    assert remote.decode(remote.encode(settings)) == settings


def state(used: int = 15, servers: dict | None = None, processes: list | None = None, **kwargs: object) -> HostState:
    gpus = [GpuInfo(0, "NVIDIA GeForce RTX 4090", used, 24564, 0)]
    return HostState(servers=servers or {"m": ServerState()}, gpus=gpus, processes=processes or [], **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("host_state", "rank", "text"),
    [
        (state(servers={"m": ServerState(healthy=True)}), IDLE, "m up (not managed by you), 0 of 1 slot(s) in use"),
        (
            state(servers={"m": ServerState(healthy=True, connections=2, supervised=True)}),
            BUSY,
            "m up (managed by you), 1 of 1 slot(s) in use",
        ),
        (state(servers={"m": ServerState(supervised=True)}), STARTING, "m starting"),
        (
            state(servers={"m": ServerState(healthy=True, supervised=True, supervisor="bob")}),
            IDLE,
            "m up (managed by bob), 0 of 1 slot(s) in use",
        ),
        (state(servers={"m": ServerState(supervised=True, supervisor="bob")}), STARTING, "m starting"),  # bob's loads
        (state(used=15), STARTABLE, "servers stopped, GPU free (15/24564 MiB used)"),
        # Memory no job of others holds, such as a desktop's: only a model that needs the whole GPU cannot start.
        (
            state(used=3000),
            None,
            "servers stopped, GPU free for models that fit (3000/24564 MiB used, by no job of others)",
        ),
        (
            state(used=900, processes=[GpuProcess(7, 900, "python", "anja")]),
            None,
            "GPU busy, 900/24564 MiB used by anja (python, 900 MiB)",
        ),
        (
            state(used=409, processes=[GpuProcess(7, 386, "python", "anja")], others_max_mib=500),
            STARTABLE,
            "servers stopped, GPU free enough (409/24564 MiB used, by anja (python, 386 MiB))",
        ),
        (
            state(used=900, processes=[GpuProcess(7, 900, "python", "anja")], others_max_mib=500),
            None,
            "GPU busy, 900/24564 MiB used by anja (python, 900 MiB)",
        ),
        (
            state(used=400, processes=[GpuProcess(7, 0, "python", "anja")], others_max_mib=500),
            None,
            "GPU busy, 400/24564 MiB used by anja (python, 0 MiB)",
        ),  # the driver does not say how much: it could be anything
        (state(servers={"m": ServerState(missing=["/ceph/m.gguf"])}), None, "m missing /ceph/m.gguf"),
        (state(gpu_error="nvidia-smi failed: no GPU"), None, "nvidia-smi failed: no GPU"),
        (HostState(error="ssh failed"), None, "unreachable: ssh failed"),
    ],
)
def test_rank_and_describe(host_state, rank, text):
    assert host_state.rank(MODEL, 1000) == rank
    assert host_state.describe(1000) == text


def test_a_small_model_shares_the_gpu_with_another_swarm_server():
    big_one_up = state(
        used=21000,
        servers={"m": ServerState(healthy=True, supervised=True, server_pid=7), "small": ServerState()},
        processes=[GpuProcess(7, 21000, BINARY, "me", swarm=True)],
    )
    assert big_one_up.rank(SMALL, 1000) == STARTABLE  # 3564 MiB free is enough for 2000
    full = state(used=23000, servers={"small": ServerState()}, processes=[GpuProcess(7, 23000, BINARY, "me", True)])
    assert full.rank(SMALL, 1000) is None
    someone = state(used=3000, servers={"small": ServerState()}, processes=[GpuProcess(8, 3000, "python", "anja")])
    assert someone.rank(SMALL, 1000) is None  # room enough, but someone else is using the GPU


def test_a_server_gives_the_gpu_up_when_the_jobs_of_others_grow_past_the_limit():
    mine = {"pid": 1, "used_mib": 23000, "name": BINARY, "user": "me", "swarm": True}
    notebook = {"pid": 2, "used_mib": 386, "name": "python", "user": "anja", "swarm": False}
    assert remote.crowding([mine, notebook], 1, 500) == []  # an idle notebook: the server stays
    training = {**notebook, "pid": 3, "used_mib": 200}
    assert remote.crowding([mine, notebook, training], 1, 500) == [
        "anja (pid 2, python, 386 MiB)",
        "anja (pid 3, python, 200 MiB)",
    ]  # together they take more
    assert remote.crowding([mine, {**notebook, "used_mib": 0}], 1, 500) == ["anja (pid 2, python, 0 MiB)"]
    assert remote.crowding([mine], 1, 500) == []


def test_a_gpu_that_loads_one_model_is_not_started_on_for_another():
    big = state(servers={"m": ServerState(), "small": ServerState(supervised=True)})  # small loads, its memory not
    assert big.rank(MODEL, 1000) is None and big.loading(MODEL) == "small"  # all taken yet: m waits for it
    assert big.rank(SMALL, 1000) == STARTING  # while the model that loads is there to be used
    placed = state(servers={"m": ServerState(), "small": ServerState()})
    assert placed.rank(MODEL, 1000, coming={"small"}) is None  # a run of yours starts small there
    assert placed.rank(MODEL, 1000, coming={"m"}) == STARTABLE and placed.rank(MODEL, 1000) == STARTABLE
    up = state(used=2000, servers={"m": ServerState(), "small": ServerState(healthy=True)})
    assert up.loading(MODEL, {"small"}) is None  # once small is up, its memory shows in the probe: m, which needs
    assert up.rank(MODEL, 1000, coming={"small"}) is None  # the whole GPU, does not fit next to it
    assert up.rank(SMALL, 1000) == IDLE


def test_a_server_of_its_own_kind_starts_its_program_and_needs_the_pcs_ram():
    engine = LocalModel(
        name="engine", family="big", file="/ceph/big.gguf", port=8090, hosts=["a"], args=["{port}"], vram_mib=0,
        binary="/ceph/engine-serve.sh", gpu_process="/ceph/engine/build/engine", ram_mib=48000,
    )  # fmt: skip
    assert engine.command("/opt/llama-server") == ["/ceph/engine-serve.sh", "8090"]  # its launcher, not llama.cpp
    roomy = state(servers={"engine": ServerState()}, ram_available_mib=56000)
    assert roomy.rank(engine, 1000) == STARTABLE
    busy = state(servers={"engine": ServerState()}, ram_available_mib=30000)  # someone's job holds the RAM
    assert (
        busy.rank(engine, 1000) is None and busy.why_not(engine, 1000) == "30 GB of RAM available, engine needs 48 GB"
    )
    assert (
        state(servers={"engine": ServerState()}).rank(engine, 1000) is None
    )  # a probe that cannot tell starts nothing
    assert state(ram_available_mib=10).rank(MODEL, 1000) == STARTABLE  # a model that sets no ram_mib takes no look
    kept = state(servers={"engine": ServerState()}, ram_available_mib=56000, min_ram_available_mib=8192)
    assert kept.rank(engine, 1000) is None  # it would leave the pc's owner less than they keep, and stop at once
    assert kept.why_not(engine, 1000) == "56 GB of RAM available, engine needs 56 GB"
    kept.ram_available_mib = 56192
    assert kept.rank(engine, 1000) == STARTABLE
    assert state(ram_available_mib=10, min_ram_available_mib=8192).rank(MODEL, 1000) == STARTABLE
    found = remote.parse_processes("4242, 23000, /ceph/engine/build/engine\n", [BINARY, "/ceph/engine/build/engine"])
    assert found[0]["swarm"] is True  # its engine on the GPU is a server of the swarm, not someone else's job
    with pytest.raises(ValueError, match="ram_mib must not be negative"):
        LocalModel(name="x", family="f", file="/x", port=1, hosts=[], args=[], ram_mib=-1)


def test_a_pc_may_set_the_ram_of_the_prompt_caches_of_its_servers():
    model = LocalModel(
        name="m", family="f", file="/m.gguf", port=8080, hosts=["a"],
        args=["--model", "{model}", "--port", "{port}", "--cache-ram", "16384", "-c", "4096"],
    )  # fmt: skip
    assert model.command("/opt/llama-server")[5:7] == ["--cache-ram", "16384"]  # the model's own
    assert model.command("/opt/llama-server", 0)[5:7] == ["--cache-ram", "0"]  # the pc's, in its place
    bare = LocalModel(name="b", family="f", file="/b.gguf", port=8081, hosts=["a"], args=["--port", "{port}"])
    assert bare.command("/opt/llama-server", 2048)[-2:] == ["--cache-ram", "2048"]  # added where the model sets none
    engine = LocalModel(
        name="engine", family="big", file="/ceph/big.gguf", port=8090, hosts=["a"], args=["{port}"], vram_mib=0,
        binary="/ceph/engine-serve.sh",
    )  # fmt: skip
    assert engine.command("/opt/llama-server", 0) == ["/ceph/engine-serve.sh", "8090"]  # not for a program of its own
    build = LocalModel(
        name="build", family="f", file="/b.gguf", port=8091, hosts=["a"], args=["--cache-ram", "16384"],
        binary="/ceph/other-llama/llama-server",
    )  # fmt: skip
    assert build.command("/opt/llama-server", 0) == ["/ceph/other-llama/llama-server", "--cache-ram", "0"]  # its args
    with pytest.raises(ValueError, match="cache_ram_mib must be 0"):
        ServerConfig(binary="/opt/llama-server", cache_ram_mib=-1)


def test_a_port_serving_another_model_is_not_usable():
    other = state(servers={"m": ServerState(healthy=True, model="other-model")})
    assert other.rank(MODEL, 1000) is None
    by_file = state(servers={"m": ServerState(healthy=True, model="/data0/models/m.gguf")})
    assert by_file.rank(MODEL, 1000) == IDLE  # a hand-started server reports its file, not the alias
    by_alias = state(servers={"m": ServerState(healthy=True, model="m")})
    assert by_alias.rank(MODEL, 1000) == IDLE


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


def fake_settings(
    tmp_path: Path, port: int, delay: str = "0", idle_timeout: float | None = 600, paths=None, min_ram_mib: int = 0
) -> dict:
    server: dict[str, object] = {
        "name": "m",
        "port": port,
        "command": [sys.executable, str(FAKE_SERVER), str(port), delay],
        "env": {},
        "idle_timeout": idle_timeout,
        "poll_interval": 0.2,
        "yield_to_others": False,
        "others_max_mib": 500,
        "min_ram_available_mib": min_ram_mib,
        "paths": paths or [],
    }
    return {"remote_dir": str(tmp_path / "remote"), "programs": [BINARY], "servers": [server]}


def test_supervisor_leaves_the_ram_to_the_pcs_owner_with_a_client_connected_too(tmp_path):
    port = free_port()
    settings = fake_settings(tmp_path, port, min_ram_mib=10**9)  # more than any pc has: its owner needs the RAM
    server = settings["servers"][0]
    supervisor = subprocess.Popen([sys.executable, str(Path(remote.__file__)), "supervise", remote.encode(settings)])
    try:
        assert wait_for(lambda: remote.read_state(settings, server) is not None and _accepts(port), 5)
        with socket.create_connection(("127.0.0.1", port)):  # an agent connected does not keep it up
            supervisor.wait(timeout=10)
    finally:
        supervisor.kill()
    assert remote.read_state(settings, server) is None
    assert "Stopped the server: leaving the RAM to the pc's owner" in remote._path(settings, server, "log").read_text()


def test_a_server_that_may_not_start_says_it_is_for_the_ram(config_file, monkeypatch):
    config = load_config(config_file())
    server = config.make_hosts()[0].servers["m"]
    server.model.ram_mib = 40960
    state = HostState(servers={"m": ServerState()}, gpus=[GpuInfo(0, "RTX", 100, 24564, 0)], ram_available_mib=6000)
    monkeypatch.setattr(hosts.Tunnel, "open", lambda self: None)
    monkeypatch.setattr(hosts.Tunnel, "healthy", lambda self, *args, **kwargs: False)
    with pytest.raises(HostUnavailable, match="cannot start m: 6 GB of RAM available, m needs 41 GB"):
        server.ensure(state)  # not "GPU free enough": the run that wanted it goes on on another pc


def test_work_that_waits_for_no_start_hears_at_once_that_a_server_does_not_answer(config_file, monkeypatch):
    config = load_config(config_file())
    server = config.make_hosts()[0].servers["m"]
    done = []
    monkeypatch.setattr(hosts.Tunnel, "open", lambda self: None)
    monkeypatch.setattr(hosts.Tunnel, "healthy", lambda self, *args, **kwargs: False)
    monkeypatch.setattr(type(server.host), "probe", lambda self: done.append("probe"))
    monkeypatch.setattr(type(server), "start", lambda self: done.append("start"))
    with pytest.raises(HostUnavailable, match=f"m does not answer on {server.host.name} now"):
        server.ensure(start=False)
    assert done == []  # neither looked at on the pc nor started


def test_a_server_holds_the_pc_to_its_ram_floor_only_for_a_model_with_a_ram_mib(config_file):
    config = load_config(config_file())
    server = config.make_hosts()[0].servers["m"]
    server.host.settings.min_ram_available_mib = 8192
    assert server.settings()["min_ram_available_mib"] == 0  # a server that holds little RAM never stops for it
    server.model.ram_mib = 40960  # what the pc must have free to start it: well above the floor, so it waits
    assert server.settings()["min_ram_available_mib"] == 8192


def test_supervisor_stops_the_server_after_it_is_idle(tmp_path):
    port = free_port()
    settings = fake_settings(tmp_path, port, idle_timeout=1.5, paths=[sys.executable, "/nonexistent/model.gguf"])
    server = settings["servers"][0]
    script = str(Path(remote.__file__))
    payload = remote.encode(settings)
    supervisor = subprocess.Popen([sys.executable, script, "supervise", payload])
    try:
        assert wait_for(lambda: remote.read_state(settings, server) is not None and _accepts(port), 5)
        server_pid = remote.read_state(settings, server)["server_pid"]
        # A connected client keeps the server alive past the idle timeout.
        with socket.create_connection(("127.0.0.1", port)):
            # A second supervisor for the same server exits at once.
            assert subprocess.run([sys.executable, script, "supervise", payload], timeout=5).returncode == 0
            probe = subprocess.run([sys.executable, script, "probe", payload], capture_output=True, timeout=30)
            found = json.loads(probe.stdout)
            mine = found["servers"]["m"]
            assert (mine["supervised"], mine["server_pid"], mine["connections"]) == (True, server_pid, 1)
            assert mine["supervisor"] == getpass.getuser() and remote.supervisors()[port] == getpass.getuser()
            # Another user's probe reads no state file of this supervisor, and sees it all the same.
            theirs = remote.encode({**settings, "remote_dir": str(tmp_path / "theirs")})
            seen = json.loads(
                subprocess.run([sys.executable, script, "probe", theirs], capture_output=True, timeout=30).stdout
            )
            other = seen["servers"]["m"]
            assert (other["supervised"], other["supervisor"], other["server_pid"]) == (True, getpass.getuser(), None)
            assert mine["missing"] == ["/nonexistent/model.gguf"]
            assert mine["model"] is None  # the fake server has no /v1/models
            assert isinstance(found["logged_in"], list)
            assert mine["clients"] == [getpass.getuser()]  # the owner of this test's connection
            inspected = subprocess.run([sys.executable, script, "inspect", payload], capture_output=True, timeout=30)
            assert "Started the server" in "\n".join(json.loads(inspected.stdout)["servers"]["m"]["log"])
            time.sleep(2.5)
            assert supervisor.poll() is None
        # Once the client is gone, the server stops after idle_timeout.
        supervisor.wait(timeout=10)
    finally:
        supervisor.kill()
    assert remote.read_state(settings, server) is None
    assert not _alive(server_pid)
    log = (tmp_path / "remote" / f"server-{port}.log").read_text()
    assert "Stopped the server: idle for" in log
    remote_dir = tmp_path / "remote"
    assert f"Runs in {remote_dir}, home {remote_dir}" in log  # never in a home on AFS, which once hung CUDA's start


def test_a_server_without_an_idle_timeout_stays_up_until_it_is_stopped(tmp_path):
    port = free_port()
    settings = fake_settings(tmp_path, port, idle_timeout=None)  # as the embedder of the board
    supervisor = subprocess.Popen([sys.executable, remote.__file__, "supervise", remote.encode(settings)])
    try:
        assert wait_for(lambda: remote.read_state(settings, settings["servers"][0]) is not None and _accepts(port), 5)
        time.sleep(1.5)  # idle all along, with polls every 0.2 s
        assert supervisor.poll() is None and _accepts(port)
        assert remote.stop(settings) == "stopped the managed server"
        assert supervisor.wait(timeout=10) == 0
    finally:
        supervisor.kill()


def test_stop_command_stops_the_supervisor(tmp_path):
    port = free_port()
    settings = fake_settings(tmp_path, port)
    supervisor = subprocess.Popen([sys.executable, remote.__file__, "supervise", remote.encode(settings)])
    try:
        assert wait_for(lambda: remote.read_state(settings, settings["servers"][0]) is not None, 5)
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
    settings = fake_settings(tmp_path, port, delay="2.5", idle_timeout=1.0)  # loads for 2.5 s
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


def test_a_server_kept_by_a_run_stays_up_without_a_client_until_its_keep_file_is_old(tmp_path):
    port = free_port()
    settings = fake_settings(tmp_path, port, idle_timeout=1.0)
    server = settings["servers"][0]
    keep = remote._path(settings, server, "keep")
    supervisor = subprocess.Popen([sys.executable, remote.__file__, "supervise", remote.encode(settings)])
    try:
        assert wait_for(lambda: remote.read_state(settings, server) is not None and _accepts(port), 5)
        keep.touch()  # by a run that waits on a long tool call, with no connection open
        time.sleep(2.5)  # well past the idle timeout
        assert supervisor.poll() is None
        old = time.time() - remote.KEPT_SECONDS - 1
        os.utime(keep, (old, old))  # its run has ended: no touch for minutes
        supervisor.wait(timeout=10)
    finally:
        supervisor.kill()
    assert "Stopped the server: idle for" in remote._path(settings, server, "log").read_text()


def test_a_kept_server_still_gives_the_gpu_up_to_the_jobs_of_others(tmp_path, monkeypatch):
    settings = fake_settings(tmp_path, free_port())
    server = {**settings["servers"][0], "poll_interval": 0, "yield_to_others": True}
    keep = remote._path(settings, server, "keep")
    keep.parent.mkdir(parents=True)
    keep.touch()
    job = {"pid": 4242, "user": "ana", "name": "python", "used_mib": 9000, "swarm": False}
    monkeypatch.setattr(remote, "healthy", lambda port: True)
    monkeypatch.setattr(remote, "connections", lambda port: 0)
    monkeypatch.setattr(remote, "gpu_state", lambda programs: ([], [job], None))
    found = []
    process = SimpleNamespace(pid=1, poll=lambda: None)
    watching = threading.Thread(target=lambda: found.append(remote._watch(process, settings, server)), daemon=True)
    watching.start()
    watching.join(5)
    assert found == ["yielding the GPU to ana (pid 4242, python, 9000 MiB)"]  # at once, kept or not


def test_a_run_keeps_its_server_up_by_the_file_its_supervisor_reads(config_file, monkeypatch):
    server = load_config(config_file()).make_hosts()[0].servers["m"]
    sent = []
    monkeypatch.setattr(hosts.Host, "ssh", lambda host, command, stdin=b"": sent.append(command) or "")
    server.keep()
    keep = remote._path({"remote_dir": server.host.remote_dir}, server.settings(), "keep")
    assert sent == [f"touch {keep} 2>/dev/null || true"]


def test_your_ssh_commands_to_a_pc_go_over_one_connection_kept_in_a_folder_of_yours_alone(
    config_file, tmp_path, monkeypatch
):
    monkeypatch.setattr(hosts, "CONTROL_DIR", str(tmp_path / "ssh-{user}"))
    sent = []

    def run(argv, **kwargs):
        sent.append(argv)
        return subprocess.CompletedProcess(argv, 0, b"done", b"")

    monkeypatch.setattr(hosts.subprocess, "run", run)
    host = load_config(config_file()).make_hosts()[0]
    assert host.ssh("true") == "done"
    folder = tmp_path / f"ssh-{getpass.getuser()}"
    assert sent[0][-2:] == [host.config.ssh, "true"] and stat.S_IMODE(folder.stat().st_mode) == 0o700
    options = " ".join(sent[0])
    assert f"-o ControlMaster=auto -o ControlPath={folder}/%C -o ControlPersist={hosts.KEEP_SSH_SECONDS}" in options
    folder.chmod(0o755)  # open to others: a socket of another user there could take the commands
    assert hosts.kept_connection() == []
    folder.rmdir()
    folder.symlink_to(tmp_path)  # not a folder, but a link, such as one another user made in /tmp
    assert hosts.kept_connection() == []
    host.ssh("true")
    assert "ControlMaster=auto" not in sent[-1]  # it logs in, as before


def test_details_report_the_servers_gpu_users_and_verdicts():
    managed = state(
        used=22500,
        servers={"m": ServerState(healthy=True, supervised=True, server_pid=7, connections=1)},
        processes=[GpuProcess(7, 22400, BINARY, "jang", swarm=True)],
        logged_in=["anja", "jang"],
    )
    assert managed.details([MODEL], 1000) == [
        "m              up, managed by you, 1 of 1 slot(s) in use",
        "gpu 0          NVIDIA GeForce RTX 4090, 22500/24564 MiB used, 0 % busy",
        "gpu process    jang, pid 7, 22400 MiB, llama-server (a swarm server)",
        "logged in      anja, jang",
        "verdict        m: usable, a run waits for the current request to finish",
    ]
    busy = state(used=9000, processes=[GpuProcess(8, 9000, "python3", "lesi")])
    assert busy.details([MODEL], 1000)[2:] == [
        "gpu process    lesi, pid 8, 9000 MiB, python3",
        "logged in      nobody",
        "verdict        m: not usable now",
    ]
    assert state().details([MODEL], 1000)[2] == "gpu process    none"
    assert HostState(error="ssh failed").details([MODEL], 1000) == ["unreachable    ssh failed"]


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
    server = ServerState(
        healthy=True,
        connections=3,
        clients=["jang", "anja", "jang"],
        slots=[SlotState(0, True, 2, 131072, 900, 900, 0, 40)],
    )
    lines = state(servers={"m": server}).details([MODEL], 1000)
    assert lines[1] == "  clients      anja, jang (2)"
    assert lines[2] == "  slot 0       generating, 40 tokens so far, after a 900-token prompt"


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
    server = ServerState(healthy=True, connections=connections, slots=two_slots(*processing))
    host_state = state(servers={"m": server})
    assert host_state.rank(MODEL, 1000) == rank
    assert host_state.describe(1000).endswith(text)


def test_chat_template_kwargs_fill_in_the_effort():
    model = LocalModel(
        name="m",
        family="f",
        file="/m",
        port=1,
        hosts=[],
        args=[],
        template_kwargs={"effort": "{effort}", "think": True},
    )
    assert model.chat_template_kwargs("medium") == {"effort": "medium", "think": True}
    assert model.chat_template_kwargs(None) == {"think": True}
    # Without thinking: its lowest effort, and the switch off; a template may refuse the switch next to a higher one.
    assert model.chat_template_kwargs("high", think=False) == {"effort": "low", "think": True, "enable_thinking": False}
    assert model.chat_template_kwargs(None, think=False) == {"think": True, "enable_thinking": False}


def test_a_request_without_thinking_goes_at_the_lowest_effort_of_the_model(monkeypatch):
    model = LocalModel(
        name="m",
        family="f",
        file="/m",
        port=1,
        hosts=[],
        args=[],
        template_kwargs={"reasoning_effort": "{effort}"},
        efforts=["off", "low", "high"],
        effort="high",
    )
    monkeypatch.setattr(model_module, "model_info", lambda root: ("m", 1000))
    sent = []
    monkeypatch.setattr(model_module, "stream_reply", lambda *args, **kwargs: sent.append(args[-1]) or Reply())
    server = SimpleNamespace(
        root="http://pc", model=model, slot_for=lambda slot: None, slot_served=lambda *tokens: None
    )
    client = model_module.ModelClient(server, 100, effort="high")
    client.chat([], [])
    client.chat([], [], think=False)  # such as an agent's notes, before it hands its work off
    assert sent == [
        {"chat_template_kwargs": {"reasoning_effort": "high"}},
        {"chat_template_kwargs": {"reasoning_effort": "off", "enable_thinking": False}},
    ]


class Slots(http.server.ThreadingHTTPServer):
    """A llama.cpp server's /slots, as it answers by default: no prompts, only what each slot does."""

    daemon_threads = True

    def __init__(self, slots: list[dict]) -> None:
        super().__init__(("127.0.0.1", 0), SlotsHandler)
        self.slots = slots


class SlotsHandler(http.server.BaseHTTPRequestHandler):
    server: Slots

    def do_GET(self) -> None:
        data = json.dumps(self.server.slots).encode()
        self.send_response(200 if self.path == "/slots" else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):  # noqa: A002  the signature of the base class
        pass


def test_a_server_tells_the_slot_a_conversation_asks_for_and_the_one_that_served_it(config_file, monkeypatch):
    slots = [
        {"id": 0, "n_ctx": 8192, "is_processing": False, "id_task": 7, "n_prompt_tokens": 1099},
        {"id": 1, "n_ctx": 8192, "is_processing": False, "id_task": 9, "n_prompt_tokens": 1060},
        {"id": 2, "n_ctx": 8192, "is_processing": True, "id_task": 11, "n_prompt_tokens": 1100},
        {"id": 3, "n_ctx": 8192, "is_processing": False},  # it served nothing yet
    ]
    fake = Slots(slots)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    try:
        server = load_config(config_file()).make_hosts()[0].servers["m"]
        monkeypatch.setattr(hosts.Server, "root", property(lambda self: f"http://127.0.0.1:{fake.server_address[1]}"))
        assert server.idle_slots() == {0: (7, 1099), 1: (9, 1060), 3: (-1, 0)}
        assert server.slot_for(None) is None and server.slot_for((0, 7)) == 0
        assert server.slot_for((0, 6)) is None  # it served another request since: that one's transcript is there
        assert server.slot_for((2, 11)) is None  # busy: a request that asks for it would wait
        assert server.slot_served(1000, 100) == (0, 7)  # it holds the 1000 tokens read and 99 of the 100 written
        assert server.slot_served(1000, 60) == (1, 9)  # and this one those of a shorter answer
        slots[1]["n_prompt_tokens"] = 1099
        assert server.slot_served(1000, 100) == (1, 9)  # as near: the task that came last
        assert server.slot_served(2000, 100) is None and server.slot_served(0, 0) is None  # none holds them
        monkeypatch.setattr(hosts.Server, "root", property(lambda self: "http://127.0.0.1:1"))
        assert server.idle_slots() == {} and server.slot_for((0, 7)) is None  # a server that does not answer: none
    finally:
        fake.shutdown()


def test_the_model_client_asks_for_the_slot_that_caches_its_transcript_while_it_is_idle(config_file, monkeypatch):
    server = load_config(config_file()).make_hosts()[0].servers["m"]
    idle = {0: (7, 300), 1: (9, 1099)}
    monkeypatch.setattr(hosts.Server, "idle_slots", lambda self: dict(idle))
    monkeypatch.setattr(hosts.Server, "root", property(lambda self: "http://pc"))
    monkeypatch.setattr(model_module, "model_info", lambda root: ("m", 8192))
    sent = []

    def reply(*args, **kwargs):
        sent.append(args[-1])
        return Reply(prompt_tokens=1000, completion_tokens=100)

    monkeypatch.setattr(model_module, "stream_reply", reply)
    client = model_module.ModelClient(server, 100)
    client.chat([], [])
    assert sent[-1] is None and client.slot == (1, 9)  # llama.cpp chose: slot 1 holds what it read and wrote
    client.chat([], [])
    assert sent[-1] == {"id_slot": 1}  # its next request asks for it
    idle[1] = (12, 1099)  # another request was served there since
    client.chat([], [])
    assert sent[-1] is None and client.slot == (1, 12)  # it caches that one now: llama.cpp chooses
    del idle[1]  # another request takes it
    client.chat([], [])
    assert sent[-1] is None and client.slot is None  # llama.cpp chooses rather than make it wait
    client.slot = (0, 7)
    client._go_on(load_config(config_file()).make_hosts()[1].servers["m"])
    assert client.slot is None  # a slot of another pc's server is none of this one


def test_tools_the_model_may_not_call_stay_in_the_request_with_tool_choice_none():
    sent: list[dict] = []

    def create(**request):
        sent.append(request)
        return iter([])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    tools = [{"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}]
    assert model_module.stream_reply(client, "m", [], tools, 100, None).seconds > 0
    model_module.stream_reply(client, "m", [], tools, 100, None, calls=False)  # such as for the closing reply
    model_module.stream_reply(client, "m", [], [], 100, None, calls=False)
    assert [request["tools"] for request in sent[:2]] == [tools, tools]  # the same prompt for the server
    assert [request["tool_choice"] for request in sent] == [openai.omit, "none", openai.omit]


def test_the_limit_on_the_jobs_of_others_reaches_the_probe_and_the_supervisor(config_file, monkeypatch):
    config = load_config(
        config_file(server={"binary": "/opt/llama-server", "others_max_mib": 300, "min_ram_available_mib": 8192})
    )
    host = config.make_hosts()[0]
    probed = {"servers": {}, "gpus": [], "processes": [], "logged_in": [], "gpu_error": None, "ram_available_mib": 0}
    monkeypatch.setattr(Host, "remote", lambda self, command, servers: json.dumps(probed))
    assert host.probe().others_max_mib == 300  # what the start of a server goes by
    assert host.probe().min_ram_available_mib == 8192  # and the RAM the pc keeps for its owner
    assert host.servers["m"].settings()["others_max_mib"] == 300  # what its supervisor goes by


def test_a_server_that_runs_out_of_memory_loading_starts_again_with_less_context(tmp_path):
    port = free_port()
    settings = fake_settings(tmp_path, port)
    server = settings["servers"][0]
    server["command"] = [*server["command"], "-c", "4096"]
    server["env"] = {"FAKE_MAX_CONTEXT": "3000"}
    server["contexts"] = [[4096, 0], [2048, 0], [1024, 0]]  # any free memory holds them: it starts with 4096
    supervisor = subprocess.Popen([sys.executable, remote.__file__, "supervise", remote.encode(settings)])
    try:
        assert wait_for(lambda: _accepts(port), 10)
        log = (tmp_path / "remote" / f"server-{port}.log").read_text()
        assert "Out of GPU memory at a context of 4096: trying 2048" in log
        assert "1024" not in log  # 2048 fits
        assert remote.stop(settings) == "stopped the managed server"
    finally:
        supervisor.kill()


def test_the_context_follows_the_free_memory_and_the_start_rule_the_smallest(config_file):
    assert remote.with_context(["llama-server", "-c", "163840", "-ub", "2048"], 131072) == [
        "llama-server", "-c", "131072", "-ub", "2048",
    ]  # fmt: skip
    assert remote.ran_out_of_memory("CUDA error: out of memory") and not remote.ran_out_of_memory("ready")
    model = LocalModel(
        name="q", family="f", file="/q.gguf", port=8080, hosts=["a"], args=["-c", "163840"], vram_mib=24200,
        fallbacks=[{"context": 98304, "vram_mib": 21800}, {"context": 131072, "vram_mib": 22900}],
    )  # fmt: skip
    assert (model.context, model.fallbacks, model.least_vram_mib) == (163840, [(131072, 22900), (98304, 21800)], 21800)
    beside_a_job = state(used=409, servers={"q": ServerState()}, processes=[GpuProcess(7, 386, "python", "anja")])
    beside_a_job.others_max_mib = 500
    assert beside_a_job.rank(model, 1000) == STARTABLE  # 24155 MiB free: not for 160k, but for 128k
    assert state(used=3000, servers={"q": ServerState()}).rank(model, 1000) is None  # 21564 free: not even 96k
    for wrong in (
        {"args": ["-c", "163840"], "fallbacks": [{"context": 200000, "vram_mib": 1}]},
        {"args": [], "fallbacks": [{"context": 1024, "vram_mib": 1}]},
        {"args": ["-c", "4096"], "fallbacks": [{"context": 1024}]},
    ):
        with pytest.raises(ValueError, match="fallbacks"):
            LocalModel(name="q", family="f", file="/q.gguf", port=8080, hosts=["a"], vram_mib=24200, **wrong)
    config = load_config(config_file(server={"binary": "/opt/llama-server"}))
    host = config.make_hosts()[0]
    assert host.servers["m"].settings()["contexts"] == []  # no fallbacks: the args as they are


def test_a_run_stops_waiting_for_a_loading_server_it_no_longer_needs(config_file, monkeypatch):
    config = load_config(config_file())
    server = config.make_hosts()[0].servers["m"]
    monkeypatch.setattr(hosts, "PROBE_EVERY", 0.0)
    monkeypatch.setattr(hosts.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(server.host.settings, "startup_timeout", 2.0)  # a wait that never asks fails fast
    monkeypatch.setattr(server.tunnel, "healthy", lambda timeout=2: False)
    starting = HostState(servers={"m": ServerState(supervised=True)}, gpus=[])
    monkeypatch.setattr(hosts.Host, "probe", lambda host, with_log=False: starting)
    asked = []

    def abort():
        asked.append(len(asked))
        return len(asked) == 3

    with pytest.raises(hosts.Aborted, match="the run no longer needs it"):
        server._wait_until_healthy(abort)
    assert len(asked) == 3  # asked at each probe, and the wait ended at the first yes
