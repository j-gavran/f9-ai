"""Helper that runs on a GPU host. The client sends it over ssh, so it uses the standard library only.

Usage, with PAYLOAD the base64-encoded JSON settings written by `local_agents.hosts`:

    python3 remote.py probe PAYLOAD      print the state of the host as JSON
    python3 remote.py inspect PAYLOAD    the same, plus the end of the server log
    python3 remote.py supervise PAYLOAD  run the model server, stop it when idle (run inside screen)
    python3 remote.py stop PAYLOAD       stop the supervised model server
"""

import base64
import fcntl
import http.client
import json
import logging
import os
import pwd
import shlex
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from types import FrameType
from typing import Any

logger = logging.getLogger("local_agents.remote")

STOP_GRACE = 30.0  # seconds between SIGTERM and SIGKILL when stopping the server
LOG_LINES = 40  # lines of the server log returned by `inspect`
LOG_TAIL_BYTES = 65536  # read from the end of the log, which grows with every request


class Stop(Exception):
    """Raised by the signal handlers to end supervision."""


def encode(settings: dict[str, Any]) -> str:
    """Return `settings` as a payload for the command line."""
    return base64.b64encode(json.dumps(settings).encode()).decode()


def decode(payload: str) -> dict[str, Any]:
    """Return the settings in `payload`."""
    settings: dict[str, Any] = json.loads(base64.b64decode(payload))
    return settings


def parse_gpus(text: str) -> list[dict[str, Any]]:
    """Parse `nvidia-smi --query-gpu=index,name,memory.used,memory.total,utilization.gpu` CSV output."""
    gpus = []
    for line in text.splitlines():
        if not line.strip():
            continue
        index, rest = line.split(",", 1)
        name, used, total, utilization = (part.strip() for part in rest.rsplit(",", 3))
        gpus.append(
            {
                "index": int(index),
                "name": name,
                "used_mib": int(used),
                "total_mib": int(total),
                "utilization": int(utilization) if utilization.isdigit() else None,  # "[N/A]" on some drivers
            }
        )
    return gpus


def parse_processes(text: str) -> list[dict[str, Any]]:
    """Parse `nvidia-smi --query-compute-apps=pid,used_memory,process_name` CSV output."""
    processes = []
    for line in text.splitlines():
        if not line.strip():
            continue
        pid, used, name = (part.strip() for part in line.split(",", 2))
        used_mib = int(used) if used.isdigit() else 0  # "[N/A]" on some drivers
        processes.append({"pid": int(pid), "used_mib": used_mib, "name": name, "user": _owner(int(pid))})
    return processes


def _user(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def _owner(pid: int) -> str:
    try:
        return _user(os.stat(f"/proc/{pid}").st_uid)
    except OSError:
        return "?"


def gpu_state() -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """Return the GPUs, the compute processes on them, and an error message if nvidia-smi failed."""
    queries = [
        "--query-gpu=index,name,memory.used,memory.total,utilization.gpu",
        "--query-compute-apps=pid,used_memory,process_name",
    ]
    outputs = []
    for query in queries:
        try:
            result = subprocess.run(
                ["nvidia-smi", query, "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=20,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as e:
            return [], [], f"nvidia-smi failed: {e}"
        outputs.append(result.stdout)
    return parse_gpus(outputs[0]), parse_processes(outputs[1]), None


def logged_in_users() -> list[str]:
    """Return the users logged in on this host, from `who`."""
    try:
        output = subprocess.run(["who"], capture_output=True, text=True, timeout=10, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    users = set()
    for line in output.splitlines():
        if line.split():
            users.add(line.split()[0])
    return sorted(users)


def count_connections(table: str, port: int) -> int:
    """Count the established connections to local `port` in a `/proc/net/tcp` table."""
    count = 0
    for line in table.splitlines()[1:]:
        fields = line.split()
        # fields[1] is the local address as HEXIP:HEXPORT, fields[3] the state, 01 is ESTABLISHED.
        if len(fields) > 3 and fields[3] == "01" and int(fields[1].rsplit(":", 1)[1], 16) == port:
            count += 1
    return count


def client_users(table: str, port: int) -> list[str]:
    """Return the owner of each established connection to `port` in a `/proc/net/tcp` table.

    The client side of a connection belongs to whoever connected: the user's ssh tunnel, or a program
    such as the review bot. fields[2] is the remote address, fields[7] the uid.
    """
    users = []
    for line in table.splitlines()[1:]:
        fields = line.split()
        if len(fields) > 7 and fields[3] == "01" and int(fields[2].rsplit(":", 1)[1], 16) == port:
            users.append(_user(int(fields[7])))
    return sorted(users)


def _tcp_tables() -> str:
    tables = []
    for table in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
        if table.exists():
            tables.append(table.read_text())
    return "\n".join(tables)


def connections(port: int) -> int:
    """Return how many clients are connected to the server on `port`."""
    return count_connections(_tcp_tables(), port)


def parse_slots(data: Any) -> list[dict[str, Any]] | None:
    """Return what each slot of a llama.cpp server is doing, from its `/slots` JSON."""
    if not isinstance(data, list):
        return None
    slots = []
    for slot in data:
        next_token = (slot.get("next_token") or [{}])[0]
        # Counters only: the prompts of other users stay on the server.
        slots.append(
            {
                "id": slot.get("id"),
                "processing": bool(slot.get("is_processing")),
                "task": slot.get("id_task"),
                "n_ctx": slot.get("n_ctx"),
                "prompt_tokens": slot.get("n_prompt_tokens"),
                "prompt_processed": slot.get("n_prompt_tokens_processed"),
                "prompt_cached": slot.get("n_prompt_tokens_cache"),
                "generated": next_token.get("n_decoded"),
            }
        )
    return slots


def slots(port: int) -> list[dict[str, Any]] | None:
    """Return the slots of the server on `port`, or None when it has no `/slots` endpoint."""
    url = f"http://127.0.0.1:{port}/slots"
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return parse_slots(json.load(response))
    except (OSError, http.client.HTTPException, ValueError):
        return None


def healthy(port: int) -> bool:
    """Return whether the server on `port` answers `/health` with 200."""
    url = f"http://127.0.0.1:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return bool(response.status == 200)
    except (OSError, http.client.HTTPException):
        return False


def _path(settings: dict[str, Any], kind: str) -> Path:
    suffix = {"lock": "lock", "state": "json", "log": "log"}[kind]
    name = "supervisor" if kind == "lock" else "server"
    return Path(settings["remote_dir"]) / f"{name}-{settings['port']}.{suffix}"


def read_state(settings: dict[str, Any]) -> dict[str, Any] | None:
    """Return the state file of the running supervisor, if there is one."""
    try:
        state: dict[str, Any] = json.loads(_path(settings, "state").read_text())
    except (OSError, ValueError):
        return None
    try:
        os.kill(int(state["pid"]), 0)
    except (ProcessLookupError, PermissionError):
        return None  # left behind by a supervisor that was killed
    return state


def probe(settings: dict[str, Any]) -> dict[str, Any]:
    """Return the state of this host."""
    port = int(settings["port"])
    tables = _tcp_tables()  # read before the health check opens a connection of its own
    gpus, processes, gpu_error = gpu_state()
    state = read_state(settings)
    missing = []
    for path in settings["paths"]:
        if path.startswith("/") and not os.path.exists(path):
            missing.append(path)
    is_healthy = healthy(port)
    return {
        "hostname": socket.gethostname(),
        "healthy": is_healthy,
        "connections": count_connections(tables, port),
        "clients": client_users(tables, port),
        "slots": slots(port) if is_healthy else None,
        "supervised": state is not None,
        "server_pid": state["server_pid"] if state else None,
        "gpus": gpus,
        "processes": processes,
        "missing": missing,
        "gpu_error": gpu_error,
        "logged_in": logged_in_users(),
    }


def inspect(settings: dict[str, Any]) -> dict[str, Any]:
    """Return the probe, plus the end of the log of the last server this user's supervisor ran."""
    result = probe(settings)
    lines: list[str] = []
    log = _path(settings, "log")
    if log.exists():
        with log.open("rb") as f:
            f.seek(max(0, log.stat().st_size - LOG_TAIL_BYTES))
            lines = f.read().decode(errors="replace").splitlines()[-LOG_LINES:]
    result["log"] = lines
    return result


def _raise_stop(signum: int, frame: FrameType | None) -> None:
    raise Stop(f"received {signal.Signals(signum).name}")


def _terminate(server: subprocess.Popen[bytes]) -> None:
    if server.poll() is not None:
        return
    os.killpg(server.pid, signal.SIGTERM)
    try:
        server.wait(STOP_GRACE)
    except subprocess.TimeoutExpired:
        os.killpg(server.pid, signal.SIGKILL)
        server.wait()


def _watch(server: subprocess.Popen[bytes], settings: dict[str, Any]) -> str:
    """Wait until the server should stop, and return why."""
    port = int(settings["port"])
    ready = False
    last_active = time.monotonic()
    while True:
        time.sleep(float(settings["poll_interval"]))
        code = server.poll()
        if code is not None:
            return f"the server exited with code {code}"
        # Idle time counts from when the model has loaded, which can take minutes from ceph.
        if not ready:
            ready = healthy(port)
            last_active = time.monotonic()
            if ready:
                logger.info("The server is ready")
            continue
        if connections(port) > 0:
            last_active = time.monotonic()
            continue
        idle = time.monotonic() - last_active
        if idle > float(settings["idle_timeout"]):
            return f"idle for {idle:.0f} s"
        if settings["yield_to_others"]:
            others = []
            for process in gpu_state()[1]:
                if process["pid"] != server.pid:
                    others.append(f"{process['user']} (pid {process['pid']}, {process['name']})")
            if others:
                return f"yielding the GPU to {', '.join(others)}"


def supervise(settings: dict[str, Any]) -> int:
    """Run the model server until it is idle, asked to stop, or another process wants the GPU."""
    directory = Path(settings["remote_dir"])
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = _path(settings, "lock").open("a")  # held, and so locked, for the life of this process
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0  # another supervisor already runs this server
    log = _path(settings, "log")
    log.write_bytes(b"")
    handler = logging.FileHandler(log)
    handler.setFormatter(logging.Formatter("%(asctime)s [supervisor] %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

    env = {**os.environ, **settings["env"]}
    with log.open("ab") as output:
        # A new session lets the whole server process group be stopped at once.
        server = subprocess.Popen(
            settings["command"],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
    _path(settings, "state").write_text(json.dumps({"pid": os.getpid(), "server_pid": server.pid}))
    logger.info(f"Started the server (pid {server.pid}): {shlex.join(settings['command'])}")
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, _raise_stop)
    try:
        reason = _watch(server, settings)
    except Stop as e:
        reason = str(e)
    finally:
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(signum, signal.SIG_IGN)
        _terminate(server)
        _path(settings, "state").unlink(missing_ok=True)
    logger.info(f"Stopped the server: {reason}")
    return 0


def stop(settings: dict[str, Any]) -> str:
    """Stop the supervised server and return what happened."""
    state = read_state(settings)
    if state is None:
        return "no managed server is running"
    os.kill(int(state["pid"]), signal.SIGTERM)
    deadline = time.monotonic() + STOP_GRACE + 10
    while time.monotonic() < deadline:
        if read_state(settings) is None:
            return "stopped the managed server"
        time.sleep(0.5)
    return "the managed server is still stopping"


def main(argv: list[str]) -> int:
    """Run the command in `argv` and return the exit code."""
    if len(argv) != 2 or argv[0] not in ("probe", "inspect", "supervise", "stop"):
        sys.stderr.write(__doc__ or "")
        return 2
    command, payload = argv
    settings = decode(payload)
    if command in ("probe", "inspect"):
        result = probe(settings) if command == "probe" else inspect(settings)
        sys.stdout.write(f"{json.dumps(result)}\n")
        return 0
    if command == "stop":
        sys.stdout.write(f"{stop(settings)}\n")
        return 0
    return supervise(settings)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
