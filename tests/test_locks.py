import contextlib
import fcntl
import json
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator

import pytest

from f9_swarm.agents import runs as runs_module
from f9_swarm.agents.runs import RunStore
from f9_swarm.compute import tunnel as tunnel_module
from f9_swarm.compute.tunnel import Tunnel
from f9_swarm.locks import held, local_locks


@pytest.fixture
def local(tmp_path, monkeypatch):
    """Return the local folder of the locks, in the test's own temporary folder."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    return local_locks()


def deadline(seconds):
    """Fail the test, rather than hang it, when a lock is waited for longer than `seconds`."""

    def ring(signum, frame):
        raise AssertionError(f"Still waiting for the lock after {seconds} s: it waits forever.")

    signal.signal(signal.SIGALRM, ring)
    signal.setitimer(signal.ITIMER_REAL, seconds)


def holding(path):
    """Return a file that holds the lock on `path`, as another process would: until it is closed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    other = path.open("a")
    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return other


def test_a_lock_is_waited_for_no_longer_than_it_should_be_held(local):
    assert local.is_relative_to(tempfile.gettempdir()) and (local.stat().st_mode & 0o777) == 0o700
    path = local / "tunnel.lock"
    other = holding(path)
    started = time.monotonic()
    deadline(10)
    with pytest.raises(TimeoutError, match=r"stayed locked by another process for 0\.5 s"), held(path, 0.5):
        pass
    signal.setitimer(signal.ITIMER_REAL, 0)
    assert 0.5 <= time.monotonic() - started < 3  # it gave up, rather than wait forever
    other.close()  # released, as by the end of its process
    with held(path, 0.5):
        with pytest.raises(TimeoutError):  # held now by this one
            with held(path, 0.2):
                pass


@contextlib.contextmanager
def forward(server: socket.socket, remote_port: int) -> Iterator[subprocess.Popen[bytes]]:
    """Listen on `server` and run a stand-in for the ssh process of a forward from its port to `remote_port`, by its
    command line.
    """
    server.bind(("127.0.0.1", 0))
    server.listen()
    spec = f"127.0.0.1:{server.getsockname()[1]}:127.0.0.1:{remote_port}"
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "-L", spec])
    try:
        yield process
    finally:
        process.kill()
        process.wait()


def test_a_tunnel_is_its_ssh_process_not_another_that_took_its_pid_after_a_restart(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    tunnel = Tunnel("pc12.example", [], 8090, state, "pc12-8090")
    with socket.socket() as server, forward(server, 8090) as ssh:
        port = server.getsockname()[1]
        tunnel.state_file.write_text(json.dumps({"pid": ssh.pid, "port": port}))
        assert tunnel.running() == (ssh.pid, port)
        other = Tunnel("pc12.example", [], 8089, state, "pc12-8089")  # the same forward's pid, another server's port
        other.state_file.write_text(json.dumps({"pid": ssh.pid, "port": port}))
        assert other.running() is None
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]) as stranger:
        tunnel.state_file.write_text(json.dumps({"pid": stranger.pid, "port": port}))  # its pid, another's now
        assert tunnel.running() is None and tunnel.close() is None
        assert stranger.poll() is None  # left alone
        stranger.kill()
    assert not tunnel.state_file.exists()  # and the stale state gone


def test_a_tunnel_is_opened_under_a_lock_on_the_local_disk_and_gives_up_on_a_stuck_one(local, tmp_path, monkeypatch):
    state = tmp_path / "state"  # the home, on AFS: no lock goes there any more
    tunnel = Tunnel("pc11.example", [], 8087, state, "pc11-8087")
    with socket.socket() as server, forward(server, 8087) as ssh:
        state.mkdir()
        tunnel.state_file.write_text(json.dumps({"pid": ssh.pid, "port": server.getsockname()[1]}))
        tunnel.open()  # its forward runs: nothing to start
        assert not list(state.glob("*.lock")) and (local / tunnel.lock_name).exists()
        monkeypatch.setattr(tunnel_module, "LOCK_TIMEOUT", 0.5)
        other = holding(local / tunnel.lock_name)  # held by a process that is stuck, or gone on a network disk
        deadline(10)
        with pytest.raises(RuntimeError, match=r"Another process opens the tunnel to pc11\.example: .* for 0\.5 s"):
            tunnel.open()
        signal.setitimer(signal.ITIMER_REAL, 0)
        other.close()
        tunnel.open()


def test_a_run_chooses_its_host_without_the_lock_when_another_holds_it_too_long(tmp_path, monkeypatch, caplog):
    store = RunStore(tmp_path / "runs")
    monkeypatch.setattr(runs_module, "PLACEMENT_SECONDS", 0.3)
    with store.placement():
        pass
    other = holding(tmp_path / "runs" / "placement.lock")
    chosen = []
    deadline(10)
    with store.placement():
        chosen.append("without the lock")
    signal.setitimer(signal.ITIMER_REAL, 0)
    assert chosen == ["without the lock"] and "chooses its host without the lock" in caplog.text
    with pytest.raises(ValueError, match="no host"), store.placement():
        raise ValueError("no host")  # what fails inside it still fails
    other.close()


def test_the_embedder_stays_up_and_a_model_may_keep_its_server_as_long_as_it_likes(config_file):
    from pathlib import Path

    from f9_swarm.config import load_config

    shipped = load_config(Path(__file__).resolve().parents[1] / "config.yaml")
    embedder = shipped.models["qwen3-embedding-0.6b"]
    assert embedder.idle_timeout == 0 and "--parallel" in embedder.args
    assert embedder.args[embedder.args.index("--parallel") + 1] == "1" and "-fa" in embedder.args
    pc11 = next(host for host in shipped.make_hosts() if host.name == "pc11")
    assert pc11.servers["qwen3-embedding-0.6b"].settings()["idle_timeout"] is None  # never stops for that
    pc10 = next(host for host in shipped.make_hosts() if host.name == "pc10")
    assert pc10.servers["granite-docling-258m"].settings()["idle_timeout"] == shipped.hosts[0].server.idle_timeout
    with pytest.raises(ValueError, match="idle_timeout must not be negative"):
        load_config(
            config_file(
                models={"m": {"family": "f", "file": "f", "port": 1, "hosts": [], "args": [], "idle_timeout": -1}}
            )
        )
