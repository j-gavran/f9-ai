"""Helper that runs on a GPU host. The client sends it over ssh, so it uses the standard library only.

Usage, with PAYLOAD the base64-encoded JSON settings written by `f9_ai.compute.hosts`:

    python3 remote.py probe PAYLOAD      print the state of the host and of its model servers as JSON
    python3 remote.py inspect PAYLOAD    the same, plus the end of each server log
    python3 remote.py supervise PAYLOAD  run the first server of the payload, stop it when idle (run inside screen)
    python3 remote.py stop PAYLOAD       stop the first server of the payload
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

logger = logging.getLogger("f9_ai.compute.remote")

STOP_GRACE = 30.0  # seconds between SIGTERM and SIGKILL when stopping the server
LOG_LINES = 40  # lines of the server log returned by `inspect`
LOG_TAIL_BYTES = 65536  # read from the end of the log, which grows with every request
METRICS_PREFIX = "llamacpp:"  # of the names of a llama.cpp server's metrics
# A server is in use while a run placed on it touched its keep file this recently: such a run, waiting on a long tool
# call, has no connection open, and touches it every minute.
KEPT_SECONDS = 180.0


class Stop(Exception):
    """Raised by the signal handlers to end supervision."""


def encode(settings: dict[str, Any]) -> str:
    """Return `settings` as a payload for the command line."""
    return base64.b64encode(json.dumps(settings).encode()).decode()


def decode(payload: str) -> dict[str, Any]:
    """Return the settings in `payload`."""
    settings: dict[str, Any] = json.loads(base64.b64decode(payload))
    return settings


def _number(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None  # "[N/A]" on some drivers


def parse_gpus(text: str) -> list[dict[str, Any]]:
    """Parse `nvidia-smi --query-gpu=index,name,memory.used,memory.total,utilization.gpu,power.draw` CSV output."""
    gpus = []
    for line in text.splitlines():
        if not line.strip():
            continue
        index, rest = line.split(",", 1)
        name, used, total, utilization, power = (part.strip() for part in rest.rsplit(",", 4))
        busy = _number(utilization)
        gpus.append(
            {
                "index": int(index),
                "name": name,
                "used_mib": int(used),
                "total_mib": int(total),
                "utilization": None if busy is None else int(busy),
                "power_w": _number(power),
            }
        )
    return gpus


def parse_processes(text: str, programs: list[str]) -> list[dict[str, Any]]:
    """Parse `nvidia-smi --query-compute-apps=pid,used_memory,process_name` CSV output.

    A process that runs one of `programs` is a model server of the swarm, whoever started it, so the servers on
    one GPU do not take each other for someone else's job.
    """
    ours = {os.path.realpath(program) for program in programs}
    processes = []
    for line in text.splitlines():
        if not line.strip():
            continue
        pid, used, name = (part.strip() for part in line.split(",", 2))
        used_mib = int(used) if used.isdigit() else 0  # "[N/A]" on some drivers
        processes.append(
            {
                "pid": int(pid),
                "used_mib": used_mib,
                "name": name,
                "user": _owner(int(pid)),
                "swarm": os.path.realpath(name) in ours,
            }
        )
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


def available_ram_mib() -> int | None:
    """Return the RAM available on this host for new programs, in MiB, from /proc/meminfo; None when it cannot tell."""
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def gpu_state(programs: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """Return the GPUs, the compute processes on them, and an error message if nvidia-smi failed."""
    queries = [
        "--query-gpu=index,name,memory.used,memory.total,utilization.gpu,power.draw",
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
    return parse_gpus(outputs[0]), parse_processes(outputs[1], programs), None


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


def parse_metrics(text: str) -> dict[str, float] | None:
    """Return the counters and gauges of a llama.cpp server's Prometheus `/metrics` text, by name, or None when it
    has none. Those with labels, such as the drafted tokens accepted at each position, are left out.
    """
    found = {}
    for line in text.splitlines():
        name, _, value = line.partition(" ")
        number = _number(value) if name.startswith(METRICS_PREFIX) and "{" not in name else None
        if number is not None:
            found[name.removeprefix(METRICS_PREFIX)] = number
    return found or None


def metrics(port: int) -> dict[str, float] | None:
    """Return the counters of the server on `port`, with the `time` they were read, or None when it serves none, as
    llama.cpp's server without --metrics. Strata's gives those of llama.cpp's names at an address of their own.
    """
    for path in ("/metrics", "/metrics/prometheus"):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as response:
                found = parse_metrics(response.read().decode(errors="replace"))
        except (OSError, http.client.HTTPException):
            return None
        if found is not None:
            found["time"] = time.time()
            return found
    return None


def _get(port: int, path: str) -> Any:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as response:
        return json.load(response)


def slots(port: int) -> list[dict[str, Any]] | None:
    """Return the slots of the server on `port`, or None when it has no `/slots` endpoint."""
    try:
        return parse_slots(_get(port, "/slots"))
    except (OSError, http.client.HTTPException, ValueError):
        return None


def served_model(port: int) -> str | None:
    """Return the id of the model the server on `port` serves, from `/v1/models`."""
    try:
        return str(_get(port, "/v1/models")["data"][0]["id"])
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError):
        return None


def healthy(port: int) -> bool:
    """Return whether the server on `port` answers `/health` with 200."""
    url = f"http://127.0.0.1:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=3) as response:
            return bool(response.status == 200)
    except (OSError, http.client.HTTPException):
        return False


def _path(settings: dict[str, Any], server: dict[str, Any], kind: str) -> Path:
    suffix = {"lock": "lock", "state": "json", "log": "log", "keep": "keep"}[kind]
    name = "supervisor" if kind == "lock" else "server"
    return Path(settings["remote_dir"]) / f"{name}-{server['port']}.{suffix}"


def read_state(settings: dict[str, Any], server: dict[str, Any]) -> dict[str, Any] | None:
    """Return the state file of the running supervisor of `server`, if there is one."""
    try:
        state: dict[str, Any] = json.loads(_path(settings, server, "state").read_text())
    except (OSError, ValueError):
        return None
    try:
        os.kill(int(state["pid"]), 0)
    except (ProcessLookupError, PermissionError):
        return None  # left behind by a supervisor that was killed
    return state


def supervisors() -> dict[int, str]:
    """Return the user whose supervisor runs the server on each port, whoever started it, from the processes: so that
    one user's probe sees the servers of every user, those that still load too. A process this user may not read, as
    on a pc that hides the processes of others, is left out.
    """
    found: dict[int, str] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
        except OSError:
            continue  # it ended, or is hidden
        # python3 /tmp/f9-ai-USER/remote.py supervise PAYLOAD, as Server.start runs it; not the screen around it
        if len(argv) != 4 or argv[2] != b"supervise" or not argv[1].endswith(b"/remote.py"):
            continue
        try:
            port = int(decode(argv[3].decode())["servers"][0]["port"])
        except (ValueError, KeyError, IndexError, TypeError):
            continue
        found[port] = _owner(int(entry.name))
    return found


def probe_server(
    settings: dict[str, Any], server: dict[str, Any], tables: str, managed: dict[int, str]
) -> dict[str, Any]:
    """Return the state of one model server, whose supervisor, if any, `managed` names by its port."""
    port = int(server["port"])
    state = read_state(settings, server)
    supervisor = managed.get(port) or (_user(os.getuid()) if state is not None else None)
    missing = []
    for path in server["paths"]:
        if path.startswith("/") and not os.path.exists(path):
            missing.append(path)
    is_healthy = healthy(port)
    return {
        "healthy": is_healthy,
        "model": served_model(port) if is_healthy else None,
        "connections": count_connections(tables, port),
        "clients": client_users(tables, port),
        "slots": slots(port) if is_healthy else None,
        "metrics": metrics(port) if is_healthy else None,
        "supervised": supervisor is not None,  # by anyone's supervisor
        "supervisor": supervisor,
        "server_pid": state["server_pid"] if state else None,  # of this user's own
        "missing": missing,
    }


def probe(settings: dict[str, Any]) -> dict[str, Any]:
    """Return the state of this host and of its model servers."""
    tables = _tcp_tables()  # read before the health checks open connections of their own
    gpus, processes, gpu_error = gpu_state(settings["programs"])
    managed = supervisors()
    servers = {}
    for server in settings["servers"]:
        servers[server["name"]] = probe_server(settings, server, tables, managed)
    return {
        "hostname": socket.gethostname(),
        "gpus": gpus,
        "processes": processes,
        "gpu_error": gpu_error,
        "logged_in": logged_in_users(),
        "ram_available_mib": available_ram_mib(),
        "servers": servers,
    }


def inspect(settings: dict[str, Any]) -> dict[str, Any]:
    """Return the probe, plus the end of the log of the last server this user's supervisor ran, per server."""
    result = probe(settings)
    for server in settings["servers"]:
        lines: list[str] = []
        log = _path(settings, server, "log")
        if log.exists():
            with log.open("rb") as f:
                f.seek(max(0, log.stat().st_size - LOG_TAIL_BYTES))
                lines = f.read().decode(errors="replace").splitlines()[-LOG_LINES:]
        result["servers"][server["name"]]["log"] = lines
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


def _watch(process: subprocess.Popen[bytes], settings: dict[str, Any], server: dict[str, Any]) -> str:
    """Wait until the server should stop, and return why."""
    port = int(server["port"])
    keep = _path(settings, server, "keep")
    ready = False
    last_active = time.monotonic()
    while True:
        time.sleep(float(server["poll_interval"]))
        code = process.poll()
        if code is not None:
            return f"the server exited with code {code}" + ("" if ready else " while loading")
        # Idle time counts from when the model has loaded, which can take minutes from ceph.
        if not ready:
            ready = healthy(port)
            last_active = time.monotonic()
            if ready:
                logger.info("The server is ready")
            continue
        floor = int(server["min_ram_available_mib"])  # 0: no check
        available = available_ram_mib() if floor else None
        if available is not None and available < floor:  # with clients connected too: the pc's owner comes first
            return f"leaving the RAM to the pc's owner: {available} MiB available, under {floor}"
        if connections(port) > 0:
            last_active = time.monotonic()
            continue
        try:  # a run placed on it waits on a long tool call: it is no idle server, but still gives the GPU up
            if time.time() - keep.stat().st_mtime < KEPT_SECONDS:
                last_active = time.monotonic()
        except FileNotFoundError:
            pass
        idle = time.monotonic() - last_active
        limit = server["idle_timeout"]  # None: it never stops for that
        if limit is not None and idle > float(limit):
            return f"idle for {idle:.0f} s"
        if server["yield_to_others"]:
            others = crowding(gpu_state(settings["programs"])[1], process.pid, int(server["others_max_mib"]))
            if others:
                return f"yielding the GPU to {', '.join(others)}"


def crowding(processes: list[dict[str, Any]], own: int, limit: int) -> list[str]:
    """Return the jobs of others that a server gives the GPU up for: all of them, when together they take more
    than `limit` MiB of GPU memory, or one takes an amount the driver does not report; else none.
    """
    others = []
    used = 0
    unknown = False
    for found in processes:
        if found["pid"] != own and not found["swarm"]:
            others.append(f"{found['user']} (pid {found['pid']}, {found['name']}, {found['used_mib']} MiB)")
            used += found["used_mib"]
            unknown = unknown or found["used_mib"] == 0
    return others if unknown or used > limit else []


def supervise(settings: dict[str, Any]) -> int:
    """Run the first server of `settings` until it is idle, asked to stop, or someone else wants the GPU or the RAM."""
    server = settings["servers"][0]
    directory = Path(settings["remote_dir"])
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = _path(settings, server, "lock").open("a")  # held, and so locked, for the life of this process
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return 0  # another supervisor already runs this server
    log = _path(settings, server, "log")
    log.write_bytes(b"")
    handler = logging.FileHandler(log)
    handler.setFormatter(logging.Formatter("%(asctime)s [supervisor] %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

    # It runs in the folder of this pc, with its home there too: CUDA's cache in a home on AFS once hung its start.
    env = {**os.environ, "HOME": str(directory), **server["env"]}
    contexts = [(int(context), int(vram)) for context, vram in server.get("contexts") or []]
    if contexts:
        gpus = gpu_state(settings["programs"])[0]
        free = gpus[0]["total_mib"] - gpus[0]["used_mib"] if gpus else 0
        # The largest context the free GPU memory holds; the smallest when none fits, for a try.
        fitting = [entry for entry in contexts if entry[1] <= free] or contexts[-1:]
        contexts = contexts[contexts.index(fitting[0]) :]
    command = list(server["command"])
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, _raise_stop)
    while True:
        if contexts:
            command = with_context(command, contexts[0][0])
        start = log.stat().st_size
        with log.open("ab") as output:
            # A new session lets the whole server process group be stopped at once.
            process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, env=env, cwd=directory,
                start_new_session=True,
            )  # fmt: skip
        state = {"pid": os.getpid(), "server_pid": process.pid}
        _path(settings, server, "state").write_text(json.dumps(state))
        logger.info(f"Started the server (pid {process.pid}): {shlex.join(command)}")
        try:
            reason = _watch(process, settings, server)
        except Stop as e:
            reason = str(e)
        finally:
            _terminate(process)
        with log.open("rb") as written:
            written.seek(start)
            output_text = written.read().decode("utf-8", "replace")
        if reason.endswith("while loading") and len(contexts) > 1 and ran_out_of_memory(output_text):
            logger.info(f"Out of GPU memory at a context of {contexts[0][0]}: trying {contexts[1][0]}")
            contexts = contexts[1:]
            continue
        break
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, signal.SIG_IGN)
    _path(settings, server, "state").unlink(missing_ok=True)
    logger.info(f"Stopped the server: {reason}")
    return 0


def with_context(command: list[str], context: int) -> list[str]:
    """Return `command` with its context, the value of -c or --ctx-size, set to `context`."""
    command = list(command)
    for flag in ("-c", "--ctx-size"):
        if flag in command[:-1]:
            command[command.index(flag) + 1] = str(context)
    return command


def ran_out_of_memory(output: str) -> bool:
    """Return whether a server's output says it ran out of GPU memory."""
    lowered = output.lower()
    return "out of memory" in lowered or "failed to allocate" in lowered


def stop(settings: dict[str, Any]) -> str:
    """Stop the first server of `settings` and return what happened."""
    server = settings["servers"][0]
    state = read_state(settings, server)
    if state is None:
        return "no managed server is running"
    os.kill(int(state["pid"]), signal.SIGTERM)
    deadline = time.monotonic() + STOP_GRACE + 10
    while time.monotonic() < deadline:
        if read_state(settings, server) is None:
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
