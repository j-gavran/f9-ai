"""SSH port forwards from this machine to the model server on a GPU host."""

import json
import os
import signal
import socket
import subprocess
import time
from pathlib import Path

import httpx

from f9_swarm.locks import held, local_locks
from f9_swarm.log import logger

OPEN_TIMEOUT = 20.0  # seconds for ssh to log in and bind the local port
LOCK_TIMEOUT = 2 * OPEN_TIMEOUT + 10  # seconds a process waits while another opens the same tunnel


def port_open(port: int) -> bool:
    """Return whether something listens on local `port`."""
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def local_port(preferred: int | None = None) -> int:
    """Return `preferred` when it is free on this machine, else another local port that is free right now."""
    if preferred:
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", preferred))
            except OSError:
                pass
            else:
                return preferred
    return free_port()


def free_port() -> int:
    """Return a local port that is free right now."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


class Tunnel:
    """A persistent `ssh -L` forward from a free local port to `127.0.0.1:remote_port` on `target`.

    The forward is left running after this process exits, so later runs reuse it. Its pid and local
    port are kept in a state file per user and client machine, because home directories are shared.
    """

    def __init__(
        self,
        target: str,
        ssh_options: list[str],
        remote_port: int,
        state_dir: Path,
        name: str,
        preferred_port: int | None = None,
    ) -> None:
        self.target = target
        self.ssh_options = ssh_options
        self.remote_port = remote_port
        self.preferred_port = preferred_port  # the local port it takes when free, for links that stay the same
        prefix = f"tunnel-{socket.gethostname().split('.')[0]}-{name}"
        self.state_file = state_dir / f"{prefix}.json"
        self.log_file = state_dir / f"{prefix}.log"
        self.lock_name = f"{prefix}.lock"  # on the local disk: the openers are this machine's processes

    def running(self) -> tuple[int, int] | None:
        """Return the pid and local port of the forward, if it runs: by the command line of its process, as after a
        restart of the machine another process may have its pid, which `close` would then kill.
        """
        try:
            state = json.loads(self.state_file.read_text())
            pid, port = int(state["pid"]), int(state["port"])
            command = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if f"127.0.0.1:{port}:127.0.0.1:{self.remote_port}".encode() not in command:
            return None
        return pid, port

    @property
    def root(self) -> str:
        """Return the local URL of the forwarded server."""
        running = self.running()
        if running is None:
            raise RuntimeError(f"The tunnel to {self.target} is not open.")
        return f"http://127.0.0.1:{running[1]}"

    def healthy(self, timeout: float = 5.0) -> bool:
        """Return whether the server answers `/health` with 200 through the tunnel."""
        if self.running() is None:
            return False
        try:
            return httpx.get(f"{self.root}/health", timeout=timeout).status_code == 200
        except httpx.HTTPError:
            return False

    def open(self) -> None:
        """Start the forward unless it already runs. One process of this machine opens it at a time; one that
        waits for another longer than an opening takes gives up, with a RuntimeError.
        """
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            with held(local_locks() / self.lock_name, LOCK_TIMEOUT):
                self._open()
        except TimeoutError as e:
            raise RuntimeError(f"Another process opens the tunnel to {self.target}: {e}") from e

    def _open(self) -> None:
        """Start the forward unless it already runs, under the lock of its opener."""
        running = self.running()
        if running is not None:
            if port_open(running[1]):
                return
            self.close()  # the ssh process lost its forward
        port = local_port(self.preferred_port)
        command = [
            "ssh", "-N", "-L", f"127.0.0.1:{port}:127.0.0.1:{self.remote_port}",
            *self.ssh_options,
            "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
            self.target,
        ]  # fmt: skip
        logger.debug(f"Opening ssh tunnel 127.0.0.1:{port} -> {self.target}:{self.remote_port}")
        with self.log_file.open("ab") as log:
            # A new session keeps the forward alive after this process exits.
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True
            )
        deadline = time.monotonic() + OPEN_TIMEOUT
        while not port_open(port):
            if process.poll() is not None:
                raise RuntimeError(f"ssh to {self.target} exited with code {process.returncode}, see {self.log_file}.")
            if time.monotonic() > deadline:
                process.terminate()
                raise RuntimeError(f"ssh to {self.target} did not open a tunnel within {OPEN_TIMEOUT:.0f} s.")
            time.sleep(0.2)
        self.state_file.write_text(json.dumps({"pid": process.pid, "port": port}))

    def close(self) -> int | None:
        """Stop the forward and return its pid."""
        running = self.running()
        if running is not None:
            os.kill(running[0], signal.SIGTERM)
        self.state_file.unlink(missing_ok=True)
        return running[0] if running else None
