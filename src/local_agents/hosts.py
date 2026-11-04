"""GPU hosts: probe them, start the model server on demand, and pick one for a run."""

import dataclasses
import getpass
import json
import os
import shlex
import subprocess
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from local_agents import remote
from local_agents.log import logger
from local_agents.runs import Run, RunStore
from local_agents.tunnel import Tunnel

REMOTE_SCRIPT = Path(remote.__file__).read_bytes()  # sent to the hosts over ssh
SSH_TIMEOUT = 30.0  # seconds for one ssh command
PROBE_EVERY = 15.0  # seconds between checks that a starting server is still alive

# Host ranks, best first.
IDLE = 0  # the server runs and nobody uses it
SHARED = 1  # the server runs and has a free slot next to someone else's request
STARTING = 2  # a supervisor is loading the model
STARTABLE = 3  # the server is stopped and the GPU is free
BUSY = 4  # every slot of the server is taken, a request will queue
VERDICTS = {
    IDLE: "usable, a run starts at once",
    SHARED: "usable, a run shares the server with whoever uses it now",
    STARTING: "usable, a run waits for the model to load",
    STARTABLE: "usable, a run starts a server here first (1 to 3 min)",
    BUSY: "usable, a run waits for the current request to finish",
    None: "not usable now",
}


class HostUnavailable(RuntimeError):
    """A host cannot serve the model right now."""


def _check_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false, got {value!r}.")
    return value


@dataclass
class ServerConfig:
    """How to run the model server on a host, from the `server` section of the config."""

    binary: str
    model: str
    args: list[str]
    port: int = 8080
    env: dict[str, str] = field(default_factory=dict)
    idle_timeout: float = 600.0
    startup_timeout: float = 300.0
    poll_interval: float = 10.0
    yield_to_others: bool = True
    max_gpu_used_mib: int = 1000
    python: str = "python3"
    remote_dir: str = "/tmp/local-agents-{user}"  # noqa: S108  `start` checks that the directory is ours

    def __post_init__(self) -> None:
        if not isinstance(self.args, list):
            raise ValueError(f"server.args must be a list, got {self.args!r}.")
        if not isinstance(self.env, dict):
            raise ValueError(f"server.env must be a mapping, got {self.env!r}.")
        self.binary = str(self.binary)
        self.model = str(self.model)
        self.args = [str(arg) for arg in self.args]
        self.env = {str(key): str(value) for key, value in self.env.items()}
        self.port = int(self.port)
        self.idle_timeout = float(self.idle_timeout)
        self.startup_timeout = float(self.startup_timeout)
        self.poll_interval = float(self.poll_interval)
        self.yield_to_others = _check_bool(self.yield_to_others, "server.yield_to_others")
        self.max_gpu_used_mib = int(self.max_gpu_used_mib)
        self.python = str(self.python)
        self.remote_dir = str(self.remote_dir)
        if not 0 < self.port < 65536:
            raise ValueError(f"server.port {self.port} is not a valid port.")
        for name in ("idle_timeout", "startup_timeout", "poll_interval"):
            if getattr(self, name) <= 0:
                raise ValueError(f"server.{name} must be positive, got {getattr(self, name)}.")

    def command(self) -> list[str]:
        """Return the server command line, with `{model}` and `{port}` filled in."""
        command = [self.binary]
        for arg in self.args:
            # str.replace, not str.format: arguments may contain JSON braces.
            command.append(arg.replace("{model}", self.model).replace("{port}", str(self.port)))
        return command


@dataclass
class HostConfig:
    """One GPU host, from the `hosts` list of the config."""

    name: str
    ssh: str  # ssh destination, `host` or `user@host`
    server: ServerConfig

    def __post_init__(self) -> None:
        self.name = str(self.name)
        self.ssh = str(self.ssh)


@dataclass
class GpuInfo:
    """One GPU of a host."""

    index: int
    name: str
    used_mib: int
    total_mib: int
    utilization: int | None  # percent, None when the driver does not report it


@dataclass
class SlotState:
    """What one request slot of a llama.cpp server is doing. Fields are None when the server omits them."""

    id: int | None
    processing: bool
    task: int | None
    n_ctx: int | None
    prompt_tokens: int | None
    prompt_processed: int | None  # of the part of the prompt that was not cached
    prompt_cached: int | None
    generated: int | None

    def describe(self) -> str:
        """Return the phase of the request in this slot, in a few words."""
        prompt = self.prompt_tokens or 0
        read = (self.prompt_cached or 0) + (self.prompt_processed or 0)
        if not self.processing:
            return f"idle, the last request had a {prompt}-token prompt" if prompt else "idle"
        if read < prompt and not self.generated:
            return f"reading the prompt, {read} of {prompt} tokens"
        return f"generating, {self.generated or 0} tokens so far, after a {prompt}-token prompt"


@dataclass
class GpuProcess:
    """A compute process on the GPU of a host."""

    pid: int
    used_mib: int
    name: str
    user: str


@dataclass
class HostState:
    """What a probe found on a host."""

    healthy: bool = False  # the server answers /health
    connections: int = 0  # clients connected to the server
    clients: list[str] = field(default_factory=list)  # the user behind each connection
    supervised: bool = False  # the server was started by local-agents, so it stops when idle
    server_pid: int | None = None
    gpus: list[GpuInfo] = field(default_factory=list)
    processes: list[GpuProcess] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)  # server files that do not exist on the host
    logged_in: list[str] = field(default_factory=list)
    slots: list[SlotState] | None = None  # None when the server is down or has no /slots endpoint
    log: list[str] = field(default_factory=list)  # end of this user's server log, from `Host.probe(with_log=True)`
    gpu_error: str | None = None
    error: str | None = None  # the probe itself failed

    @classmethod
    def from_probe(cls, data: dict[str, Any]) -> Self:
        """Build the state from the JSON printed by `remote.py probe`."""
        gpus = []
        for gpu in data["gpus"]:
            gpus.append(GpuInfo(**gpu))
        processes = []
        for process in data["processes"]:
            processes.append(GpuProcess(**process))
        slots = None
        if data["slots"] is not None:
            slots = []
            for slot in data["slots"]:
                slots.append(SlotState(**slot))
        return cls(
            healthy=data["healthy"],
            connections=data["connections"],
            clients=data["clients"],
            slots=slots,
            log=data.get("log", []),  # only `inspect` returns it
            supervised=data["supervised"],
            server_pid=data["server_pid"],
            gpus=gpus,
            processes=processes,
            missing=data["missing"],
            logged_in=data["logged_in"],
            gpu_error=data["gpu_error"],
        )

    @property
    def gpu_used_mib(self) -> int:
        """Return the GPU memory in use, over all GPUs."""
        used = 0
        for gpu in self.gpus:
            used += gpu.used_mib
        return used

    @property
    def gpu_total_mib(self) -> int:
        """Return the GPU memory, over all GPUs."""
        total = 0
        for gpu in self.gpus:
            total += gpu.total_mib
        return total

    @property
    def capacity(self) -> int:
        """Return how many requests the server handles at once, 1 when it does not say."""
        return len(self.slots) if self.slots else 1

    @property
    def in_use(self) -> int:
        """Return how many slots are taken: one per connected client, or per request in progress if more.

        A run between two turns, while it runs a tool, may have no open connection. Another probe's
        short-lived health check can count as a client, so the count is capped at the number of slots.
        """
        processing = 0
        for slot in self.slots or []:
            if slot.processing:
                processing += 1
        return min(max(self.connections, processing), self.capacity)

    @property
    def owner(self) -> str:
        """Return who manages the server: this user's local-agent, which stops it when idle, or not."""
        return "managed by you" if self.supervised else "not managed by you"

    def others(self) -> list[GpuProcess]:
        """Return the GPU processes that are not the managed server."""
        others = []
        for process in self.processes:
            if process.pid != self.server_pid:
                others.append(process)
        return others

    def gpu_free(self, max_used_mib: int) -> bool:
        """Return whether nobody else uses the GPU."""
        return self.gpu_error is None and not self.others() and self.gpu_used_mib <= max_used_mib

    def rank(self, max_used_mib: int, reserved: int = 0) -> int | None:
        """Return how good the host is for a new run, lower is better, or None when it cannot serve.

        `reserved` counts your runs already placed on the host. They hold a slot even between two turns,
        when they have no connection open.
        """
        if self.error is not None:
            return None
        if self.healthy:
            used = min(max(self.in_use, reserved), self.capacity)
            if used == 0:
                return IDLE
            return SHARED if used < self.capacity else BUSY
        if reserved:
            return BUSY  # one of your runs is starting a server here, whose slots are not known yet
        if self.supervised:
            return STARTING
        if self.missing or not self.gpu_free(max_used_mib):
            return None
        return STARTABLE

    def describe(self, max_used_mib: int) -> str:
        """Return a short human-readable summary."""
        if self.error is not None:
            return f"unreachable: {self.error}"
        if self.healthy:
            return f"server up ({self.owner}), {self.in_use} of {self.capacity} slot(s) in use"
        if self.supervised:
            return "server starting"
        if self.missing:
            return f"missing {', '.join(self.missing)}"
        if self.gpu_error is not None:
            return self.gpu_error
        memory = f"{self.gpu_used_mib}/{self.gpu_total_mib} MiB used"
        if not self.gpu_free(max_used_mib):
            users = []
            for process in self.others():
                users.append(f"{process.user} ({process.name}, {process.used_mib} MiB)")
            return f"GPU busy, {memory}" + (f" by {', '.join(users)}" if users else "")
        return f"server stopped, GPU free ({memory})"

    def details(self, max_used_mib: int) -> list[str]:
        """Return the lines of a full report: server, GPUs, GPU processes, logged-in users and the verdict."""
        if self.error is not None:
            return [f"unreachable  {self.error}"]
        if self.healthy:
            lines = [f"server       up, {self.owner}, {self.in_use} of {self.capacity} slot(s) in use"]
        elif self.supervised:
            lines = ["server       starting, managed by you"]
        else:
            lines = ["server       stopped"]
        if self.clients:
            counts = []
            for user, count in sorted(Counter(self.clients).items()):
                counts.append(user if count == 1 else f"{user} ({count})")
            lines.append(f"clients      {', '.join(counts)}")
        for slot in self.slots or []:
            lines.append(f"slot {slot.id}       {slot.describe()}")
        if self.gpu_error is not None:
            lines.append(f"gpu          {self.gpu_error}")
        for gpu in self.gpus:
            busy = "" if gpu.utilization is None else f", {gpu.utilization} % busy"
            lines.append(f"gpu {gpu.index}        {gpu.name}, {gpu.used_mib}/{gpu.total_mib} MiB used{busy}")
        for process in self.processes:
            server = " (the model server)" if process.pid == self.server_pid else ""
            name = os.path.basename(process.name)
            lines.append(f"gpu process  {process.user}, pid {process.pid}, {process.used_mib} MiB, {name}{server}")
        if not self.processes and self.gpu_error is None:
            lines.append("gpu process  none")
        lines.append(f"logged in    {', '.join(self.logged_in) or 'nobody'}")
        if self.missing:
            lines.append(f"missing      {', '.join(self.missing)}")
        lines.append(f"verdict      {VERDICTS[self.rank(max_used_mib)]}")
        return lines


def _last_line(text: bytes) -> str:
    lines = text.decode(errors="replace").strip().splitlines()
    return lines[-1] if lines else "no error output"


class Host:
    """A GPU host reached over ssh, with the tunnel to its model server."""

    def __init__(self, config: HostConfig, ssh_options: list[str], state_dir: Path) -> None:
        self.config = config
        self.name = config.name
        self.server = config.server
        self.ssh_options = ssh_options
        self.remote_dir = config.server.remote_dir.replace("{user}", getpass.getuser())
        self.tunnel = Tunnel(config.ssh, ssh_options, config.server.port, state_dir, config.name)
        self.payload = remote.encode(
            {
                "port": self.server.port,
                "remote_dir": self.remote_dir,
                "command": self.server.command(),
                "env": self.server.env,
                "idle_timeout": self.server.idle_timeout,
                "poll_interval": self.server.poll_interval,
                "yield_to_others": self.server.yield_to_others,
                "paths": [self.server.binary, self.server.model],
            }
        )

    @property
    def root(self) -> str:
        """Return the local URL of the server, through the tunnel."""
        return self.tunnel.root

    def _ssh(self, command: str, stdin: bytes = b"") -> str:
        try:
            result = subprocess.run(
                ["ssh", *self.ssh_options, self.config.ssh, command],
                input=stdin,
                capture_output=True,
                timeout=SSH_TIMEOUT,
            )
        except subprocess.TimeoutExpired as e:
            raise HostUnavailable(f"ssh to {self.config.ssh} timed out after {SSH_TIMEOUT:.0f} s.") from e
        if result.returncode != 0:
            raise HostUnavailable(f"ssh to {self.config.ssh} failed: {_last_line(result.stderr)}")
        return result.stdout.decode()

    def _remote(self, command: str) -> str:
        """Run `remote.py command` on the host, with the script sent over stdin."""
        return self._ssh(shlex.join([self.server.python, "-", command, self.payload]), stdin=REMOTE_SCRIPT)

    def probe(self, with_log: bool = False) -> HostState:
        """Return the state of the host, with the end of your server log there if `with_log`."""
        try:
            return HostState.from_probe(json.loads(self._remote("inspect" if with_log else "probe")))
        except (HostUnavailable, json.JSONDecodeError) as e:
            return HostState(error=str(e))

    def start(self) -> None:
        """Launch the supervised server in a detached screen session on the host."""
        directory = shlex.quote(self.remote_dir)
        script = f"{self.remote_dir}/remote.py"
        launch = shlex.join(
            [
                "screen",
                "-dmS",
                f"local-agents-{self.server.port}",
                self.server.python,
                script,
                "supervise",
                self.payload,
            ]
        )
        # `test -O` refuses a directory that another user created in a shared /tmp.
        setup = f"mkdir -p -m 700 {directory} && test -O {directory} && cat > {shlex.quote(script)}"
        self._ssh(f"{setup} && {launch}", stdin=REMOTE_SCRIPT)

    def stop(self) -> str:
        """Stop the managed server and the tunnel, and return what happened."""
        result = self._remote("stop").strip()
        self.tunnel.close()
        return result

    def log_tail(self, lines: int = 5) -> str:
        """Return the last lines of the server log on the host."""
        log = shlex.quote(f"{self.remote_dir}/server-{self.server.port}.log")
        return self._ssh(f"tail -n {lines} {log}").strip()

    def ensure(self, state: HostState | None = None) -> None:
        """Make the server reachable through the tunnel, starting it when the GPU is free."""
        try:
            self.tunnel.open()
        except RuntimeError as e:
            raise HostUnavailable(f"{self.name}: {e}") from e
        if self.tunnel.healthy():
            return
        state = state or self.probe()
        if state.error is not None:
            raise HostUnavailable(f"{self.name} is unreachable: {state.error}")
        if state.healthy:
            # The server answers on the host, so the forward is broken.
            self.tunnel.close()
            self.tunnel.open()
        elif not state.supervised:
            if state.rank(self.server.max_gpu_used_mib) is None:
                raise HostUnavailable(f"{self.name}: {state.describe(self.server.max_gpu_used_mib)}.")
            logger.info(f"Starting the model server on {self.name}")
            self.start()
        self._wait_until_healthy()

    def _wait_until_healthy(self) -> None:
        timeout = self.server.startup_timeout
        start = time.monotonic()
        next_probe = start + PROBE_EVERY
        logger.info(f"Waiting for the model to load on {self.name}")
        while time.monotonic() - start < timeout:
            if self.tunnel.healthy(timeout=2):
                logger.info(f"Server on {self.name} is up after {time.monotonic() - start:.0f} s")
                return
            if time.monotonic() > next_probe:
                state = self.probe()
                if state.error is None and not state.healthy and not state.supervised:
                    raise HostUnavailable(f"The server on {self.name} stopped while starting: {self.log_tail()}")
                next_probe = time.monotonic() + PROBE_EVERY
            time.sleep(1)
        raise HostUnavailable(f"The server on {self.name} did not answer within {timeout:.0f} s.")


def host_report(hosts: list[Host], states: list[HostState]) -> list[dict[str, Any]]:
    """Return the probe results as JSON-ready dicts, with each host's name, tunnel and verdict."""
    report = []
    for host, state in zip(hosts, states, strict=True):
        running = host.tunnel.running()
        max_used = host.server.max_gpu_used_mib
        entry = {
            "name": host.name,
            "ssh": host.config.ssh,
            "tunnel_port": running[1] if running else None,
            "status": state.describe(max_used),
            "usable": state.rank(max_used) is not None,
            "slot_activity": [slot.describe() for slot in state.slots or []],
            "capacity": state.capacity,
            "in_use": state.in_use,
        }
        report.append({**entry, **dataclasses.asdict(state)})
    return report


def probe_all(hosts: list[Host]) -> list[HostState]:
    """Probe every host at once and return their states in order."""
    with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
        return list(pool.map(Host.probe, hosts))


def choose_host(hosts: list[Host], run: Run, store: RunStore) -> Host:
    """Pick the best host for `run`, record it in the run, start its server if needed, and return it.

    Your runs pick one at a time, under a lock, and count your runs already placed on a host as taking a
    slot there, so runs started together spread over the free slots. The lock covers the probe and the
    pick, not the server start, which can take minutes. A resumed run goes back to its previous host
    unless that host is busy, so the server can reuse the prompt it has cached.
    """
    preferred = run.host or None
    failed: set[str] = set()
    reasons: list[str] = []
    while True:
        remaining = []
        for host in hosts:
            if host.name not in failed:
                remaining.append(host)
        if not remaining:
            raise HostUnavailable(f"No host can serve the model. {'; '.join(reasons)}")
        with store.placement():
            placed = store.placed(exclude=run.id)
            candidates = []
            for index, (host, state) in enumerate(zip(remaining, probe_all(remaining), strict=True)):
                max_used = host.server.max_gpu_used_mib
                logger.debug(f"{host.name}: {state.describe(max_used)}, {placed.get(host.name, 0)} of your runs")
                rank = state.rank(max_used, placed.get(host.name, 0))
                if rank is None:
                    reasons.append(f"{host.name}: {state.describe(max_used)}")
                    continue
                if host.name == preferred and rank < BUSY:
                    rank = -1
                candidates.append((rank, index, host, state))
            if not candidates:
                raise HostUnavailable(f"No host can serve the model. {'; '.join(reasons)}")
            _, _, host, state = min(candidates, key=lambda candidate: candidate[:2])
            run.host = host.name
            store.save(run)  # from here on, the other runs count this one on its host
        try:
            host.ensure(state)
        except HostUnavailable as e:
            logger.warning(str(e))
            reasons.append(str(e))
            failed.add(host.name)
            continue
        logger.info(f"Using {host.name} ({state.describe(host.server.max_gpu_used_mib)})")
        return host
