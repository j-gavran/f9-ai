"""Reach the model server, directly or through an SSH tunnel opened on demand."""

import os
import signal
import socket
import subprocess
import time

import httpx

from local_agents.log import logger
from local_agents.settings import LOCAL_PORT, REMOTE_PORT, SSH_HOST, STATE_DIR

DEFAULT_CONTEXT = 32768  # tokens, when the server does not report its context size
TUNNEL_TIMEOUT = 25.0  # seconds for a new tunnel to answer


class Endpoint:
    """Server URL, plus the SSH tunnel that leads to it.

    Without `base_url` the server is reached through a tunnel from `127.0.0.1:LOCAL_PORT` to
    `SSH_HOST:REMOTE_PORT`, authenticated with Kerberos. The tunnel is left running for later runs.
    """

    def __init__(self, base_url: str | None = None) -> None:
        self.tunneled = base_url is None
        if base_url is None:
            self.root = f"http://127.0.0.1:{LOCAL_PORT}"
        else:
            self.root = base_url.rstrip("/").removesuffix("/v1")
        self.pid_file = STATE_DIR / "tunnel.pid"
        self.log_file = STATE_DIR / "tunnel.log"

    def healthy(self, timeout: float = 5.0) -> bool:
        """Return whether the server answers `/health` with 200."""
        try:
            return httpx.get(f"{self.root}/health", timeout=timeout).status_code == 200
        except httpx.HTTPError:
            return False

    def port_open(self) -> bool:
        """Return whether something listens on the local tunnel port."""
        with socket.socket() as sock:
            sock.settimeout(1)
            return sock.connect_ex(("127.0.0.1", LOCAL_PORT)) == 0

    def tunnel_pid(self) -> int | None:
        """Return the pid of the tunnel started by this harness, if it still runs."""
        if not self.pid_file.is_file():
            return None
        pid = int(self.pid_file.read_text())
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            return None
        return pid

    def ensure(self) -> None:
        """Make sure the server answers, opening the tunnel if needed."""
        if self.healthy():
            return
        if not self.tunneled:
            raise RuntimeError(f"Server at {self.root} does not answer /health.")
        if self.port_open():
            raise RuntimeError(f"Port {LOCAL_PORT} is in use but {self.root}/health does not answer.")
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        command = [
            "ssh", "-N", "-L", f"127.0.0.1:{LOCAL_PORT}:127.0.0.1:{REMOTE_PORT}",
            "-o", "BatchMode=yes", "-o", "GSSAPIAuthentication=yes", "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3",
            SSH_HOST,
        ]  # fmt: skip
        logger.info(f"Opening ssh tunnel 127.0.0.1:{LOCAL_PORT} -> {SSH_HOST}:{REMOTE_PORT}")
        with self.log_file.open("ab") as log:
            # A new session keeps the tunnel alive after this process exits.
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True
            )
        self.pid_file.write_text(str(process.pid))
        deadline = time.monotonic() + TUNNEL_TIMEOUT
        while time.monotonic() < deadline:
            if self.healthy(timeout=2):
                return
            # ssh also exits when a concurrent run opened the same tunnel first, so check health once more.
            if process.poll() is not None and not self.healthy(timeout=2):
                raise RuntimeError(f"ssh exited with code {process.returncode}, see {self.log_file} and `klist`.")
            time.sleep(0.5)
        raise RuntimeError(f"Tunnel is up but {self.root}/health did not answer within {TUNNEL_TIMEOUT:.0f} s.")

    def stop_tunnel(self) -> int | None:
        """Stop the tunnel started by this harness and return its pid."""
        pid = self.tunnel_pid()
        if pid is not None:
            os.kill(pid, signal.SIGTERM)
        self.pid_file.unlink(missing_ok=True)
        return pid

    def model_info(self) -> tuple[str, int]:
        """Return the served model id and its context size in tokens."""
        response = httpx.get(f"{self.root}/v1/models", timeout=10)
        response.raise_for_status()
        model = response.json()["data"][0]
        n_ctx = (model.get("meta") or {}).get("n_ctx")  # reported by llama.cpp
        if n_ctx is None:
            logger.warning(f"Server does not report its context size, assuming {DEFAULT_CONTEXT} tokens")
            return model["id"], DEFAULT_CONTEXT
        return model["id"], int(n_ctx)
