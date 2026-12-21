"""GPU hosts: probe them, start model servers on demand, and pick one for a run."""

import dataclasses
import getpass
import json
import os
import shlex
import stat
import subprocess
import time
from collections import Counter
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

import httpx

from f9_ai.agents.runs import Run, RunStore
from f9_ai.compute import remote
from f9_ai.compute.speeds import since_start
from f9_ai.compute.tunnel import Tunnel
from f9_ai.log import logger

REMOTE_SCRIPT = Path(remote.__file__).read_bytes()  # sent to the hosts over ssh
SSH_TIMEOUT = 30.0  # seconds for one ssh command
KEEP_SSH_SECONDS = 1800  # an ssh connection to a pc stays open this long after its last command, for the next
# The sockets of those connections: on local disk, as AFS keeps none; `kept_connection` checks that it is yours alone.
CONTROL_DIR = "/tmp/f9-ai-ssh-{user}"  # noqa: S108
PROBE_EVERY = 15.0  # seconds between checks that a starting server is still alive
YIELD_IDLE = 120.0  # seconds idle before a server stops on another model's only pc, when its own model has others
MOVE_SECONDS = 60.0  # how often a run, or a conversation of your endpoint, that takes turns looks for a free slot
SLOTS_SECONDS = 2.0  # a look at the slots of a server, before and after a request
KINDS = ("chat", "embedding", "rerank", "document")

# Ranks of a host for one model, best first.
IDLE = 0  # the server runs and nobody uses it
SHARED = 1  # the server runs and has a free slot next to someone else's request
STARTING = 2  # a supervisor is loading the model
STARTABLE = 3  # the server is stopped and the GPU has room for it
TURNS = 4  # every slot is taken, but a run may take turns on one with another run: the model's agents_per_slot
BUSY = 5  # the server holds as many runs as it takes, a request will queue
VERDICTS = {
    IDLE: "usable, a run starts at once",
    SHARED: "usable, a run shares the server with whoever uses it now",
    STARTING: "usable, a run waits for the model to load",
    STARTABLE: "usable, a run starts a server here first (1 to 3 min)",
    TURNS: "usable, a run takes turns on a slot with another run",
    BUSY: "usable, a run waits for the current request to finish",
    None: "not usable now",
}


class HostUnavailable(RuntimeError):
    """A host cannot serve the model right now."""


class Aborted(RuntimeError):
    """The run that waits for a server to load no longer needs it, such as one whose task was cancelled."""


def _check_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be true or false, got {value!r}.")
    return value


@dataclass
class ServerConfig:
    """How model servers run on a host, from the `server` section of the config."""

    binary: str
    env: dict[str, str] = field(default_factory=dict)
    idle_timeout: float = 600.0
    startup_timeout: float = 300.0
    poll_interval: float = 10.0
    yield_to_others: bool = True
    max_gpu_used_mib: int = 1000
    others_max_mib: int = 500  # GPU memory the jobs of others may take, all together, with a server next to them
    python: str = "python3"
    remote_dir: str = "/tmp/f9-ai-{user}"  # noqa: S108  `start` checks that the directory is ours
    # MiB of RAM for the prompt caches of each llama.cpp server, instead of the --cache-ram of the models' args; 0
    # turns them off, on a pc whose owner needs its RAM. None keeps the models' own.
    cache_ram_mib: int | None = None
    # MiB of RAM a pc keeps available: a server of a model with a ram_mib stops when less is left, its clients
    # connected or not, as the pc's owner needs it, and starts again there once the pc has its ram_mib. 0: no check.
    min_ram_available_mib: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.env, dict):
            raise ValueError(f"server.env must be a mapping, got {self.env!r}.")
        self.binary = str(self.binary)
        self.env = {str(key): str(value) for key, value in self.env.items()}
        self.idle_timeout = float(self.idle_timeout)
        self.startup_timeout = float(self.startup_timeout)
        self.poll_interval = float(self.poll_interval)
        self.yield_to_others = _check_bool(self.yield_to_others, "server.yield_to_others")
        self.max_gpu_used_mib = int(self.max_gpu_used_mib)
        self.others_max_mib = int(self.others_max_mib)
        if self.others_max_mib < 0:
            raise ValueError(f"server.others_max_mib must not be negative, got {self.others_max_mib}.")
        self.python = str(self.python)
        self.remote_dir = str(self.remote_dir)
        if self.cache_ram_mib is not None:
            self.cache_ram_mib = int(self.cache_ram_mib)
            if self.cache_ram_mib < 0:
                raise ValueError(
                    f"server.cache_ram_mib must be 0, which turns the caches off, or more, not {self.cache_ram_mib}."
                )
        self.min_ram_available_mib = int(self.min_ram_available_mib)
        if self.min_ram_available_mib < 0:
            raise ValueError(
                f"server.min_ram_available_mib must be 0, for no check, or more, not {self.min_ram_available_mib}."
            )
        for name in ("idle_timeout", "startup_timeout", "poll_interval"):
            if getattr(self, name) <= 0:
                raise ValueError(f"server.{name} must be positive, got {getattr(self, name)}.")


LOCAL_EFFORTS = ("low", "medium", "high")  # what the chat templates of local models take, unless a model says others


@dataclass
class LocalModel:
    """A model served by llama.cpp on the GPU hosts, from the `models` section of the config."""

    name: str
    family: str  # the line it belongs to, which the lists of models show
    file: str  # the model file, as seen from the hosts
    port: int  # of its server on each host, bound to 127.0.0.1
    hosts: list[str]  # the hosts that may serve it, best first
    args: list[str]  # the server command line after the binary, with {model}, {port} and {name} filled in
    kind: str = "chat"  # chat; embedding; rerank; or document, a model that reads the pages of PDFs for Docling
    vram_mib: int = 0  # GPU memory the server takes, 0 when it needs the GPU to itself
    # Sent to the chat template with every request, with {effort} filled in, such as the switch for thinking.
    template_kwargs: dict[str, Any] = field(default_factory=dict)
    effort: str | None = None  # its default reasoning effort, for a template that reads one; else None
    # The efforts its chat template takes, lowest first, as it names them: LOCAL_EFFORTS unless it takes others.
    efforts: list[str] = field(default_factory=lambda: list(LOCAL_EFFORTS))
    backend: str = "local"
    # Smaller contexts, each with the GPU memory it takes, for a GPU with less free than vram_mib, such as one
    # shared with a desktop or a small job: [{context: 131072, vram_mib: 22900}, ...].
    fallbacks: list[Any] = field(default_factory=list)
    # A server of its own kind, such as another engine's or another build of llama.cpp: the program that starts it,
    # instead of the server section's binary, and the program its server then runs on the GPU, when that is another one.
    binary: str | None = None
    gpu_process: str | None = None
    ram_mib: int = 0  # RAM the pc must have available for its server to start, 0 for no check
    # Agents that share each slot of its server, taking turns on it: while one runs a tool, another thinks, and the
    # transcript of the one that waits stays in RAM, in the server's --cache-ram. 1: a slot each.
    agents_per_slot: int = 1
    # Seconds without a client before its server stops, instead of the server section's; 0 for never, for a server
    # that every user needs at once, such as the board's embedder. It still gives the GPU up to others' jobs.
    idle_timeout: float | None = None
    # Of an embedding model: pcs that serve it too for a long batch, such as the whole knowledge base embedded anew,
    # each where its GPU has room, its server stopping soon when idle; and how many of its numbers to keep of each
    # vector, the first, for a model trained to be cut so (0 for all of them).
    bulk_hosts: list[str] = field(default_factory=list)
    dims: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.args, list) or not isinstance(self.hosts, list) or not isinstance(self.bulk_hosts, list):
            raise ValueError(f"models.{self.name}.args, hosts and bulk_hosts must be lists.")
        if not isinstance(self.fallbacks, list):
            raise ValueError(f"models.{self.name}.fallbacks must be a list of contexts with their vram_mib.")
        if not isinstance(self.template_kwargs, dict):
            raise ValueError(f"models.{self.name}.template_kwargs must be a mapping.")
        self.name = str(self.name)
        self.family = str(self.family)
        self.file = str(self.file)
        self.port = int(self.port)
        self.hosts = [str(host) for host in self.hosts]
        self.bulk_hosts = [str(host) for host in self.bulk_hosts]
        self.dims = int(self.dims)
        self.args = [str(arg) for arg in self.args]
        self.kind = str(self.kind)
        self.vram_mib = int(self.vram_mib)
        self.binary = None if self.binary is None else str(self.binary)
        self.gpu_process = None if self.gpu_process is None else str(self.gpu_process)
        self.ram_mib = int(self.ram_mib)
        self.agents_per_slot = int(self.agents_per_slot)
        if self.agents_per_slot < 1:
            raise ValueError(f"models.{self.name}.agents_per_slot must be 1 or more, got {self.agents_per_slot}.")
        self.idle_timeout = None if self.idle_timeout is None else float(self.idle_timeout)
        if self.idle_timeout is not None and self.idle_timeout < 0:
            raise ValueError(f"models.{self.name}.idle_timeout must not be negative.")
        if self.ram_mib < 0:
            raise ValueError(f"models.{self.name}.ram_mib must not be negative.")
        if not self.family:
            raise ValueError(f"models.{self.name}.family must be set.")
        if not 0 < self.port < 65536:
            raise ValueError(f"models.{self.name}.port {self.port} is not a valid port.")
        if self.kind not in KINDS:
            raise ValueError(f"models.{self.name}.kind '{self.kind}' is not one of {', '.join(KINDS)}.")
        if self.vram_mib < 0:
            raise ValueError(f"models.{self.name}.vram_mib must not be negative.")
        if (self.bulk_hosts or self.dims) and self.kind != "embedding":
            raise ValueError(f"models.{self.name} is no embedding model, which alone takes bulk_hosts and dims.")
        if self.dims < 0:
            raise ValueError(f"models.{self.name}.dims must not be negative.")
        if set(self.bulk_hosts) & set(self.hosts):
            raise ValueError(f"models.{self.name}.bulk_hosts must leave out its hosts.")
        if not isinstance(self.efforts, list) or not self.efforts:
            raise ValueError(f"models.{self.name}.efforts must be a list of the efforts its chat template takes.")
        if not all(isinstance(effort, str) for effort in self.efforts):
            raise ValueError(
                f"models.{self.name}.efforts must be names: quote off and on, which YAML reads as false and true."
            )
        self.effort = None if self.effort is None else str(self.effort)
        if self.effort is not None and self.effort not in self.efforts:
            raise ValueError(f"models.{self.name}.effort '{self.effort}' is not one of {', '.join(self.efforts)}.")
        fallbacks = []
        for entry in self.fallbacks:
            if not isinstance(entry, dict) or set(entry) != {"context", "vram_mib"}:
                raise ValueError(f"models.{self.name}.fallbacks takes entries of context and vram_mib, not {entry!r}.")
            fallbacks.append((int(entry["context"]), int(entry["vram_mib"])))
        self.fallbacks = sorted(fallbacks, reverse=True)
        if self.fallbacks:
            if self.context is None or self.vram_mib == 0:
                raise ValueError(f"models.{self.name} needs -c in its args and a vram_mib to have fallbacks.")
            if self.fallbacks[0][0] >= self.context or any(vram >= self.vram_mib for _, vram in self.fallbacks):
                raise ValueError(f"models.{self.name}.fallbacks must take less context and memory than its args.")

    @property
    def context(self) -> int | None:
        """Return the context of its args (their -c), or None when they do not set one."""
        for flag in ("-c", "--ctx-size"):
            if flag in self.args[:-1]:
                return int(self.args[self.args.index(flag) + 1])
        return None

    @property
    def least_vram_mib(self) -> int:
        """Return the GPU memory its server takes at its smallest context."""
        return min([self.vram_mib, *(vram for _, vram in self.fallbacks)])

    def chat_template_kwargs(self, effort: str | None, think: bool = True) -> dict[str, Any]:
        """Return `template_kwargs` with `{effort}` filled in, leaving out the ones that need an effort when none is set.
        Without `think` the model thinks as little as it can: at its lowest effort, and with the template's switch for
        thinking off, which a template without one ignores. A template may refuse a switch off next to a higher effort.
        """
        if not think and effort is not None:
            effort = self.efforts[0]
        kwargs: dict[str, Any] = {}
        for key, value in self.template_kwargs.items():
            if isinstance(value, str) and "{effort}" in value:
                if effort is None:
                    continue
                value = value.replace("{effort}", effort)
            kwargs[str(key)] = value
        if not think:
            kwargs["enable_thinking"] = False
        return kwargs

    def command(self, binary: str, cache_ram_mib: int | None = None) -> list[str]:
        """Return the server command line: its own binary, else `binary`, with `{model}`, `{port}` and `{name}` filled
        in; with `cache_ram_mib` of prompt caches in RAM instead of its own --cache-ram, when given, for llama.cpp's
        server: the server section's, or a build of its own whose args take --cache-ram, not another program.
        """
        command = [self.binary or binary]
        for arg in self.args:
            # str.replace, not str.format: arguments may contain JSON braces.
            arg = arg.replace("{model}", self.file).replace("{port}", str(self.port))
            command.append(arg.replace("{name}", self.name))
        flags = [index for index, arg in enumerate(command) if arg in ("--cache-ram", "-cram")]
        if cache_ram_mib is not None and (flags or not self.binary):
            if flags and flags[-1] + 1 < len(command):
                command[flags[-1] + 1] = str(cache_ram_mib)
            else:
                command += ["--cache-ram", str(cache_ram_mib)]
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
    power_w: float | None = None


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
    swarm: bool = False  # a model server of F9 AI, whoever started it


@dataclass
class ServerState:
    """What a probe found about one model server of a host."""

    healthy: bool = False  # the server answers /health
    model: str | None = None  # the id the server reports, an alias or the model file
    connections: int = 0  # clients connected to the server
    clients: list[str] = field(default_factory=list)  # the user behind each connection
    supervised: bool = False  # a supervisor of F9 AI runs it, whoever started it, so it stops when idle
    supervisor: str | None = None  # the user whose supervisor that is
    server_pid: int | None = None  # of your own supervisor's server
    missing: list[str] = field(default_factory=list)  # server files that do not exist on the host
    slots: list[SlotState] | None = None  # None when the server is down or has no /slots endpoint
    log: list[str] = field(default_factory=list)  # end of your server log, from `Host.probe(with_log=True)`
    # Its counters since it started, from llama.cpp's /metrics, with the `time` they were read; None without
    # --metrics in its args.
    metrics: dict[str, float] | None = None
    # How fast it worked between two probes, the latest two in which it did, by `speeds.speed_between`: the daemon's
    # alone, as it keeps the probes before.
    speed: dict[str, float | None] | None = None

    @classmethod
    def from_probe(cls, data: dict[str, Any]) -> Self:
        """Build the state from one server of the JSON printed by `remote.py probe`."""
        slots = None
        if data["slots"] is not None:
            slots = []
            for slot in data["slots"]:
                slots.append(SlotState(**slot))
        return cls(
            healthy=data["healthy"],
            model=data["model"],
            connections=data["connections"],
            clients=data["clients"],
            supervised=data["supervised"],
            supervisor=data["supervisor"],
            server_pid=data["server_pid"],
            missing=data["missing"],
            slots=slots,
            log=data.get("log", []),  # only `inspect` returns it
            metrics=data.get("metrics"),  # not from a remote.py before it read them
        )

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
        """Return who manages the server: your f9-ai or another user's, which stops it when idle, or none of yours."""
        if self.supervisor not in (None, getpass.getuser()):
            return f"managed by {self.supervisor}"
        return "managed by you" if self.supervised else "not managed by you"

    def serves(self, model: LocalModel) -> bool:
        """Return whether the server serves `model`: its alias or a file of the same name."""
        if self.model is None:
            return True  # the server does not say
        return self.model == model.name or os.path.basename(self.model) == os.path.basename(model.file)


@dataclass
class HostState:
    """What a probe found on a host."""

    servers: dict[str, ServerState] = field(default_factory=dict)  # by model name
    gpus: list[GpuInfo] = field(default_factory=list)
    processes: list[GpuProcess] = field(default_factory=list)
    logged_in: list[str] = field(default_factory=list)
    gpu_error: str | None = None
    error: str | None = None  # the probe itself failed
    others_max_mib: int = 0  # GPU memory the jobs of others may take, all together, and a server still start
    ram_available_mib: int | None = None  # RAM available for new programs, None when the probe could not tell
    min_ram_available_mib: int = 0  # RAM the pc keeps for its owner, next to a server that holds much of it

    @classmethod
    def from_probe(cls, data: dict[str, Any], others_max_mib: int = 0, min_ram_available_mib: int = 0) -> Self:
        """Build the state from the JSON printed by `remote.py probe`, for a host whose servers start next to
        the jobs of others that take at most `others_max_mib` of GPU memory together, and that keeps
        `min_ram_available_mib` of RAM for its owner.
        """
        servers = {}
        for name, server in data["servers"].items():
            servers[name] = ServerState.from_probe(server)
        gpus = []
        for gpu in data["gpus"]:
            gpus.append(GpuInfo(**gpu))
        processes = []
        for process in data["processes"]:
            processes.append(GpuProcess(**process))
        return cls(
            servers=servers,
            gpus=gpus,
            processes=processes,
            logged_in=data["logged_in"],
            gpu_error=data["gpu_error"],
            others_max_mib=others_max_mib,
            ram_available_mib=data["ram_available_mib"],
            min_ram_available_mib=min_ram_available_mib,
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

    def others(self) -> list[GpuProcess]:
        """Return the GPU processes that are not model servers of F9 AI: someone else's jobs."""
        others = []
        for process in self.processes:
            if not process.swarm:
                others.append(process)
        return others

    @property
    def crowded(self) -> bool:
        """Return whether the jobs of others take more GPU memory than a server may start next to: more than
        `others_max_mib` together, or an amount the driver does not report.
        """
        used = 0
        for process in self.others():
            if process.used_mib == 0:
                return True  # "[N/A]": it could be anything
            used += process.used_mib
        return used > self.others_max_mib

    def can_start(self, model: LocalModel, max_used_mib: int) -> bool:
        """Return whether the GPU has room for a server of `model`, and the jobs of others leave it to us."""
        if self.gpu_error is not None or self.crowded:
            return False
        if model.ram_mib and (self.ram_available_mib or 0) < model.ram_mib + self.min_ram_available_mib:
            return False  # it would stop at once, leaving the pc's owner too little: it starts where they leave more
        if model.vram_mib == 0:
            return self.gpu_used_mib <= max_used_mib
        return self.gpu_total_mib - self.gpu_used_mib >= model.least_vram_mib  # at a smaller context, if need be

    def loading(self, model: LocalModel, coming: Collection[str] = ()) -> str | None:
        """Return the other model whose server loads on this GPU, or is about to: one F9 AI started that does not
        answer yet, or one of `coming`, the models runs of yours were placed on here. Its memory is not all
        taken yet, so the free memory does not tell whether `model` fits next to it. None when there is none.
        """
        for name, server in self.servers.items():
            if name != model.name and not server.healthy and (server.supervised or name in coming):
                return name
        return None

    def rank(self, model: LocalModel, max_used_mib: int, reserved: int = 0, coming: Collection[str] = ()) -> int | None:
        """Return how good the host is for a new run of `model`, lower is better, or None when it cannot serve.

        `reserved` counts your runs already placed on this server. They hold a place even between two turns,
        when they have no connection open: a slot takes the model's agents_per_slot runs, which take turns on it.
        `coming` are the models of your runs placed on the host's other servers: one that does not answer yet loads
        first.
        """
        server = self.servers.get(model.name)
        if self.error is not None or server is None:
            return None
        if server.healthy:
            if not server.serves(model):
                return None  # another model answers on this port
            places = server.capacity * model.agents_per_slot
            used = min(max(server.in_use, reserved), places)
            if used == 0:
                return IDLE
            if used < server.capacity:
                return SHARED
            return TURNS if used < places else BUSY  # a free GPU comes first: a run alone on a slot is faster
        if reserved:
            return BUSY  # one of your runs is starting a server here, whose slots are not known yet
        if server.supervised:
            return STARTING
        if server.missing or self.loading(model, coming) or not self.can_start(model, max_used_mib):
            return None
        return STARTABLE

    def why_not(self, model: LocalModel, max_used_mib: int, coming: Collection[str] = ()) -> str:
        """Return why the host cannot take a new run of `model`, in a few words."""
        loading = self.loading(model, coming)
        if loading:
            return f"{loading} loads there"
        needed = model.ram_mib + self.min_ram_available_mib
        if model.ram_mib and self.error is None and (self.ram_available_mib or 0) < needed:
            return f"{(self.ram_available_mib or 0) / 1000:.0f} GB of RAM available, {model.name} needs {needed / 1000:.0f} GB"
        return self.describe(max_used_mib)

    def _memory(self) -> str:
        return f"{self.gpu_used_mib}/{self.gpu_total_mib} MiB used"

    def _users(self) -> str:
        users = []
        for process in self.others():
            users.append(f"{process.user} ({process.name}, {process.used_mib} MiB)")
        return ", ".join(users)

    def describe(self, max_used_mib: int) -> str:
        """Return a short human-readable summary: each server that runs, then the GPU."""
        if self.error is not None:
            return f"unreachable: {self.error}"
        parts = []
        for name, server in self.servers.items():
            if server.healthy:
                parts.append(f"{name} up ({server.owner}), {server.in_use} of {server.capacity} slot(s) in use")
            elif server.supervised:
                parts.append(f"{name} starting")
            elif server.missing:
                parts.append(f"{name} missing {', '.join(server.missing)}")
        if self.gpu_error is not None:
            parts.append(self.gpu_error)
        elif self.others() and parts:
            parts.append(f"GPU also used by {self._users()}")
        elif self.crowded:
            parts.append(f"GPU busy, {self._memory()} by {self._users()}")
        elif self.others():
            parts.append(f"servers stopped, GPU free enough ({self._memory()}, by {self._users()})")
        elif not parts and self.gpu_used_mib > max_used_mib:
            # Memory no job of others holds, such as a desktop's: a model that fits next to it still starts.
            parts.append(f"servers stopped, GPU free for models that fit ({self._memory()}, by no job of others)")
        elif not parts:
            parts.append(f"servers stopped, GPU free ({self._memory()})")
        return ", ".join(parts)

    def details(self, models: list[LocalModel], max_used_mib: int) -> list[str]:
        """Return the lines of a full report: servers, GPUs, GPU processes, logged-in users and the verdicts."""
        if self.error is not None:
            return [f"unreachable    {self.error}"]
        lines = []
        for model in models:
            server = self.servers.get(model.name, ServerState())
            if server.healthy:
                status = f"up, {server.owner}, {server.in_use} of {server.capacity} slot(s) in use"
            elif server.supervised:
                status = f"starting, {server.owner}"
            else:
                status = "stopped"
            lines.append(f"{model.name:<14} {status}")
            if server.clients:
                counts = []
                for user, count in sorted(Counter(server.clients).items()):
                    counts.append(user if count == 1 else f"{user} ({count})")
                lines.append(f"  clients      {', '.join(counts)}")
            for slot in server.slots or []:
                lines.append(f"  slot {slot.id}       {slot.describe()}")
            if server.healthy and server.metrics:
                lines.append(f"  speed        {since_start(server.metrics)}")
            if server.missing:
                lines.append(f"  missing      {', '.join(server.missing)}")
        if self.gpu_error is not None:
            lines.append(f"gpu            {self.gpu_error}")
        for gpu in self.gpus:
            busy = "" if gpu.utilization is None else f", {gpu.utilization} % busy"
            power = "" if gpu.power_w is None else f", {gpu.power_w:.0f} W"
            lines.append(f"gpu {gpu.index}          {gpu.name}, {gpu.used_mib}/{gpu.total_mib} MiB used{busy}{power}")
        for process in self.processes:
            server_note = " (a swarm server)" if process.swarm else ""
            name = os.path.basename(process.name)
            lines.append(
                f"gpu process    {process.user}, pid {process.pid}, {process.used_mib} MiB, {name}{server_note}"
            )
        if not self.processes and self.gpu_error is None:
            lines.append("gpu process    none")
        lines.append(f"logged in      {', '.join(self.logged_in) or 'nobody'}")
        for model in models:
            lines.append(f"verdict        {model.name}: {VERDICTS[self.rank(model, max_used_mib)]}")
        return lines


def _last_line(text: bytes) -> str:
    lines = text.decode(errors="replace").strip().splitlines()
    return lines[-1] if lines else "no error output"


class Host:
    """A GPU host reached over ssh, with one model server per model it may serve."""

    def __init__(self, config: HostConfig, models: list[LocalModel], ssh_options: list[str], state_dir: Path) -> None:
        self.config = config
        self.name = config.name
        self.settings = config.server
        self.ssh_options = ssh_options
        self.remote_dir = config.server.remote_dir.replace("{user}", getpass.getuser())
        self.servers: dict[str, Server] = {}
        for model in models:
            self.servers[model.name] = Server(self, model, state_dir)

    @property
    def models(self) -> list[LocalModel]:
        """Return the models this host may serve."""
        models = []
        for server in self.servers.values():
            models.append(server.model)
        return models

    def payload(self, servers: list["Server"]) -> str:
        """Return the `remote.py` payload for `servers`."""
        settings = []
        for server in servers:
            settings.append(server.settings())
        # The programs of F9 AI's servers, whoever started them: their processes on a GPU are no one else's job.
        programs = [self.settings.binary]
        for model in self.models:
            programs.extend(program for program in (model.binary, model.gpu_process) if program)
        return remote.encode({"remote_dir": self.remote_dir, "programs": programs, "servers": settings})

    def ssh(self, command: str, stdin: bytes = b"") -> str:
        """Run `command` on the host and return its output, over your connection to it, kept open."""
        try:
            result = subprocess.run(
                ["ssh", *self.ssh_options, *kept_connection(), self.config.ssh, command],
                input=stdin,
                capture_output=True,
                timeout=SSH_TIMEOUT,
            )
        except subprocess.TimeoutExpired as e:
            raise HostUnavailable(f"ssh to {self.config.ssh} timed out after {SSH_TIMEOUT:.0f} s.") from e
        if result.returncode != 0:
            raise HostUnavailable(f"ssh to {self.config.ssh} failed: {_last_line(result.stderr)}")
        return result.stdout.decode()

    def remote(self, command: str, servers: list["Server"]) -> str:
        """Run `remote.py command` on the host for `servers`, with the script sent over stdin."""
        arguments = [self.settings.python, "-", command, self.payload(servers)]
        return self.ssh(shlex.join(arguments), stdin=REMOTE_SCRIPT)

    def probe(self, with_log: bool = False) -> HostState:
        """Return the state of the host, with the end of your server logs there if `with_log`."""
        try:
            output = self.remote("inspect" if with_log else "probe", list(self.servers.values()))
            return HostState.from_probe(
                json.loads(output), self.settings.others_max_mib, self.settings.min_ram_available_mib
            )
        except (HostUnavailable, json.JSONDecodeError) as e:
            return HostState(error=str(e))


class Server:
    """The server of one model on one host, with the tunnel to it."""

    def __init__(self, host: Host, model: LocalModel, state_dir: Path) -> None:
        self.host = host
        self.model = model
        self.name = model.name
        name = f"{host.name}-{model.port}"
        self.tunnel = Tunnel(host.config.ssh, host.ssh_options, model.port, state_dir, name)

    def settings(self) -> dict[str, Any]:
        """Return what `remote.py` needs to know about this server."""
        config = self.host.settings
        return {
            "name": self.name,
            "port": self.model.port,
            "command": self.model.command(config.binary, config.cache_ram_mib),
            "env": config.env,
            "idle_timeout": self.idle_timeout(),
            "poll_interval": config.poll_interval,
            "yield_to_others": config.yield_to_others,
            "others_max_mib": config.others_max_mib,
            # The pc's owner needs the RAM back from a server that holds much of it: one of a model with a ram_mib.
            "min_ram_available_mib": config.min_ram_available_mib if self.model.ram_mib else 0,
            # The contexts to choose from by the free GPU memory, largest first, with what each takes.
            "contexts": [[self.model.context, self.model.vram_mib], *self.model.fallbacks]
            if self.model.fallbacks
            else [],
            "paths": [self.model.binary or config.binary, self.model.file],
        }

    def idle_timeout(self) -> float | None:
        """Return the seconds without a client before the server stops: its model's, else the server section's,
        and at most YIELD_IDLE on another model's only pc; None when it never stops for that.
        """
        own = self.model.idle_timeout
        idle = self.host.settings.idle_timeout if own is None else own
        if idle == 0:
            return None
        return min(idle, YIELD_IDLE) if self.yields() else idle

    def yields(self) -> bool:
        """Return whether the server holds another model's only pc while its own model may run on other pcs: it gives
        the pc up soon when idle, or that model would wait as long as it is used now and then.
        """
        return len(self.model.hosts) > 1 and any(
            other.hosts == [self.host.name] for other in self.host.models if other.name != self.model.name
        )

    @property
    def root(self) -> str:
        """Return the local URL of the server, through the tunnel."""
        return self.tunnel.root

    def slot_for(self, last: tuple[int, int] | None) -> int | None:
        """Return the slot that a conversation's next request asks for by id_slot: that of its `last` request, as
        `slot_served` told it, while it is idle and served no other request since, as it caches the conversation's
        transcript then. Left to choose, llama.cpp moves a conversation to another idle slot whenever its prompt
        matches its own less than by --slot-prompt-similarity, as after a long tool result, and reads it all again
        there. None when the slot is busy, as a request that asks for it would wait, or served another, or the server
        does not say: llama.cpp chooses then.
        """
        if last is None:
            return None
        slot, task = last
        found = self.idle_slots().get(slot)
        return slot if found is not None and found[0] == task else None

    def slot_served(self, prompt_tokens: int, completion_tokens: int) -> tuple[int, int] | None:
        """Return the slot that served the request that just ended, and its task there, by the request's usage: the
        idle slot that holds the `prompt_tokens` it read and up to the `completion_tokens` it wrote, nearest to all of
        them, as llama.cpp keeps them but the last; of the task that came last if two are as near. None when none
        holds them, or the server does not say.
        """
        if prompt_tokens <= 0:
            return None
        written = prompt_tokens + completion_tokens
        served, best = None, (written + 1, 0)
        for slot, (task, tokens) in self.idle_slots().items():
            if prompt_tokens <= tokens <= written and (written - tokens, -task) < best:
                served, best = (slot, task), (written - tokens, -task)
        return served

    def idle_slots(self) -> dict[int, tuple[int, int]]:
        """Return the slots that no request is processing, each with the id of the last task it served, which llama.cpp
        numbers in the order their requests come, and the tokens it holds: -1 and 0 for none. Empty when the server
        does not say.
        """
        try:
            found = httpx.get(f"{self.root}/slots", timeout=SLOTS_SECONDS).json()
        except (httpx.HTTPError, ValueError):
            return {}
        idle = {}
        for slot in found if isinstance(found, list) else []:
            if isinstance(slot, dict) and isinstance(slot.get("id"), int) and not slot.get("is_processing"):
                task, tokens = slot.get("id_task"), slot.get("n_prompt_tokens")
                idle[slot["id"]] = (task if isinstance(task, int) else -1, tokens if isinstance(tokens, int) else 0)
        return idle

    def start(self) -> None:
        """Launch the supervised server in a detached screen session on the host."""
        directory = shlex.quote(self.host.remote_dir)
        script = f"{self.host.remote_dir}/remote.py"
        python = self.host.settings.python
        session = f"f9-ai-{self.model.port}"
        launch = shlex.join(["screen", "-dmS", session, python, script, "supervise", self.host.payload([self])])
        # `test -O` refuses a directory that another user created in a shared /tmp.
        setup = f"mkdir -p -m 700 {directory} && test -O {directory} && cat > {shlex.quote(script)}"
        self.host.ssh(f"{setup} && {launch}", stdin=REMOTE_SCRIPT)

    def stop(self) -> str:
        """Stop the managed server and the tunnel, and return what happened."""
        result = self.host.remote("stop", [self]).strip()
        self.tunnel.close()
        return result

    def keep(self) -> None:
        """Keep the server from stopping as idle while a run placed on it waits on a long tool call: its supervisor
        counts a keep file touched in the last few minutes as a client. Without a folder of yours on the pc, no
        supervisor of yours runs there, and nothing is touched.
        """
        keep = shlex.quote(f"{self.host.remote_dir}/server-{self.model.port}.keep")
        self.host.ssh(f"touch {keep} 2>/dev/null || true")

    def log_tail(self, lines: int = 5) -> str:
        """Return the last lines of the server log on the host."""
        log = shlex.quote(f"{self.host.remote_dir}/server-{self.model.port}.log")
        return self.host.ssh(f"tail -n {lines} {log}").strip()

    def ensure(
        self, state: HostState | None = None, abort: Callable[[], bool] | None = None, start: bool = True
    ) -> None:
        """Make the server reachable through the tunnel, starting it when the GPU has room if `start`, else raise
        HostUnavailable when it does not answer now, for work that waits for no start. While it loads, `abort` is
        asked now and then whether the run still needs it.
        """
        host = self.host.name
        try:
            self.tunnel.open()
        except RuntimeError as e:
            raise HostUnavailable(f"{host}: {e}") from e
        if self.tunnel.healthy():
            return
        if not start:
            raise HostUnavailable(f"{self.name} does not answer on {host} now.")
        state = state or self.host.probe()
        if state.error is not None:
            raise HostUnavailable(f"{host} is unreachable: {state.error}")
        server = state.servers[self.name]
        if server.healthy:
            if not server.serves(self.model):
                raise HostUnavailable(f"{host}: port {self.model.port} serves {server.model}, not {self.name}.")
            # The server answers on the host, so the forward is broken.
            self.tunnel.close()
            self.tunnel.open()
        elif not server.supervised:
            if state.rank(self.model, self.host.settings.max_gpu_used_mib) is None:
                why = state.why_not(self.model, self.host.settings.max_gpu_used_mib)  # the RAM too, not the GPU alone
                raise HostUnavailable(f"{host} cannot start {self.name}: {why}.")
            logger.info(f"Starting {self.name} on {host}")
            self.start()
        self._wait_until_healthy(abort)

    def _wait_until_healthy(self, abort: Callable[[], bool] | None = None) -> None:
        host = self.host.name
        timeout = self.host.settings.startup_timeout
        start = time.monotonic()
        next_probe = start + PROBE_EVERY
        logger.info(f"Waiting for {self.name} to load on {host}")
        while time.monotonic() - start < timeout:
            if self.tunnel.healthy(timeout=2):
                logger.info(f"{self.name} on {host} is up after {time.monotonic() - start:.0f} s")
                return
            if time.monotonic() > next_probe:
                if abort is not None and abort():
                    raise Aborted(f"Stopped waiting for {self.name} on {host}: the run no longer needs it.")
                state = self.host.probe()
                server = state.servers.get(self.name, ServerState())
                if state.error is None and not server.healthy and not server.supervised:
                    raise HostUnavailable(f"{self.name} on {host} stopped while starting: {self.log_tail()}")
                next_probe = time.monotonic() + PROBE_EVERY
            time.sleep(1)
        raise HostUnavailable(f"{self.name} on {host} did not answer within {timeout:.0f} s.")


def model_power(states: list[HostState]) -> dict[str, float]:
    """Return what a GPU of each model's servers draws, in watts, on average: of the GPUs with a slot of the model in
    use, or of all of them when the probe saw none in use. Which pc a slot is on is its runner's to know, so a slot
    of a model takes the share of what its GPUs draw on average.
    """
    drawn: dict[str, tuple[list[float], list[float]]] = {}  # by model: the power of busy GPUs, of all of them
    for state in states:
        power = state.gpus[0].power_w if state.gpus else None  # none when the probe failed
        if power is None:
            continue
        for name, server in state.servers.items():
            if server.healthy:
                busy, every = drawn.setdefault(name, ([], []))
                every.append(power)
                if server.in_use:
                    busy.append(power)
    return {name: sum(busy or every) / len(busy or every) for name, (busy, every) in drawn.items()}


def host_report(hosts: list[Host], states: list[HostState]) -> list[dict[str, Any]]:
    """Return the probe results as JSON-ready dicts: each host with its servers, GPU and verdicts."""
    report = []
    for host, state in zip(hosts, states, strict=True):
        max_used = host.settings.max_gpu_used_mib
        servers = []
        for server in host.servers.values():
            found = state.servers.get(server.name, ServerState())
            running = server.tunnel.running()
            servers.append(
                {
                    **dataclasses.asdict(found),
                    "name": server.name,
                    "kind": server.model.kind,
                    "port": server.model.port,
                    "tunnel_port": running[1] if running else None,
                    "usable": state.rank(server.model, max_used) is not None,
                    "slot_activity": [slot.describe() for slot in found.slots or []],
                    "capacity": found.capacity,
                    "in_use": found.in_use,
                }
            )
        entry = {
            "name": host.name,
            "ssh": host.config.ssh,
            "status": state.describe(max_used),
            "usable": any(server["usable"] for server in servers),
            "gpus": [dataclasses.asdict(gpu) for gpu in state.gpus],
            "processes": [dataclasses.asdict(process) for process in state.processes],
            "logged_in": state.logged_in,
            "ram_available_mib": state.ram_available_mib,
            "gpu_error": state.gpu_error,
            "error": state.error,
        }
        report.append({**entry, "servers": servers})
    return report


def kept_connection() -> list[str]:
    """Return the ssh options that send a command to a pc over your one connection to it, opened by the first and kept
    open KEEP_SSH_SECONDS after the last: a probe or a start then logs in on the pc no more. No options when the folder
    of its socket is not yours alone, where a socket of another user could take the commands: each logs in then.
    """
    folder = Path(CONTROL_DIR.format(user=getpass.getuser()))
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        found = folder.lstat()
    except OSError:
        return []
    if found.st_uid != os.getuid() or stat.S_IMODE(found.st_mode) != 0o700:
        return []  # another user's, or open to others; a link too, whose own mode is 0777
    return [
        "-o", "ControlMaster=auto", "-o", f"ControlPath={folder}/%C", "-o", f"ControlPersist={KEEP_SSH_SECONDS}",
        "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
    ]  # fmt: skip


def probe_all(hosts: list[Host]) -> list[HostState]:
    """Probe every host at once and return their states in order."""
    if not hosts:
        return []
    with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
        return list(pool.map(Host.probe, hosts))


def choose_server(
    hosts: list[Host],
    model: LocalModel,
    run: Run,
    store: RunStore,
    abort: Callable[[], bool] | None = None,
    join: bool = False,
) -> Server:
    """Pick the best server of `model` for `run`, record it in the run, start it if needed, and return it.

    Of pcs equally good, a server that answers comes before one that loads, then the one with the fewest of your
    runs, then the model's first choice: its `hosts` list them best first. Your runs pick one at a
    time, under a lock, and count your runs already placed on a server as taking a slot there, so runs started
    together spread over the free slots. The lock covers the probe and the
    pick, not the server start, which can take minutes. A resumed run goes back to its previous host
    unless that server is busy, so the server can reuse the prompt it has cached. While a server loads, `abort`
    is asked now and then whether the run still needs it. With `join`, for a single request that holds no place,
    such as one for a chat's title, it is not recorded, and starts no server while one answers or loads for you.
    """
    preferred = run.host if run.model == model.name else None
    failed: set[str] = set()
    reasons: list[str] = []
    while True:
        remaining = []
        for host in hosts:
            if model.name in host.servers and host.name not in failed:
                remaining.append(host)
        if not remaining:
            raise HostUnavailable(f"No host can serve {model.name}. {'; '.join(reasons)}")
        with store.placement():
            placed = store.placed(exclude=run.id)
            candidates = []
            for host, state in zip(remaining, probe_all(remaining), strict=True):
                max_used = host.settings.max_gpu_used_mib
                reserved = placed.get((host.name, model.name), 0)
                coming = {name for (where, name), count in placed.items() if where == host.name and count}
                logger.debug(f"{host.name}: {state.describe(max_used)}, {reserved} of your runs on {model.name}")
                rank = state.rank(model, max_used, reserved, coming)
                if rank is None:
                    reasons.append(f"{host.name}: {state.why_not(model, max_used, coming)}")
                    continue
                if join and rank == STARTABLE:
                    rank = BUSY + 1  # a slot to share for a moment, or a server that loads anyway, comes first
                if host.name == preferred and rank < BUSY:
                    rank = -1
                # A server to start goes to a pc that is no other model's only one, when one has room: else that
                # model would wait there until this server goes idle.
                confined = rank == STARTABLE and any(
                    other.hosts == [host.name] for other in host.models if other.name != model.name
                )
                # Where every slot is taken, a server that answers lets the run start now, as one that loads would
                # not: the run moves to a slot of its own later, see free_slot.
                loads = not state.servers[model.name].healthy
                candidates.append((rank, confined, loads, reserved, model.hosts.index(host.name), host, state))
            if not candidates:
                raise HostUnavailable(f"No host can serve {model.name}. {'; '.join(reasons)}")
            *_, host, state = min(candidates, key=lambda candidate: candidate[:5])
            run.host = host.name
            run.model = model.name
            if not join:
                store.save(run)  # from here on, the other runs count this one on its server
        server = host.servers[model.name]
        try:
            server.ensure(state, abort)
        except HostUnavailable as e:
            logger.warning(str(e))
            reasons.append(str(e))
            failed.add(host.name)
            continue
        logger.info(f"Using {model.name} on {host.name} ({state.describe(host.settings.max_gpu_used_mib)})")
        return server


def free_slot(hosts: list[Host], model: LocalModel, run: Run, store: RunStore, server: Server) -> tuple[Server, bool]:
    """Return the server `run` goes on on at its next turn, and whether it takes turns there with your other runs.

    That is `server` while it has a slot for the run, or no other pc has a free one; else the server of `model` on
    another pc with a free slot, where the run moves, recorded in it. A server that loads has no free slot yet: the
    run would wait for it there. Moving costs the run one read of its transcript on the new server, whose cache does
    not hold it yet.
    """
    with store.placement():
        placed = store.placed(exclude=run.id)
        if not placed.get((server.host.name, model.name)):
            return server, False  # no other run of yours shares its server
        crowded = True  # until its server's probe says it has a slot for the run
        candidates = []
        serving = [host for host in hosts if model.name in host.servers]
        for host, state in zip(serving, probe_all(serving), strict=True):
            found = state.servers.get(model.name)
            if found is None or not found.healthy:
                continue
            reserved = placed.get((host.name, model.name), 0)
            if host.name == server.host.name:
                crowded = reserved >= found.capacity  # your other runs hold its slots
                continue
            rank = state.rank(model, host.settings.max_gpu_used_mib, reserved)
            if rank in (IDLE, SHARED):
                candidates.append((rank, reserved, model.hosts.index(host.name), host, state))
        if not crowded or not candidates:
            return server, crowded
        *_, host, state = min(candidates, key=lambda candidate: candidate[:3])
        moved = host.servers[model.name]
        try:
            moved.ensure(state, start=False)
        except HostUnavailable as e:
            logger.info(f"The run stays on {server.host.name}: {e}")
            return server, True
        logger.info(
            f"{model.name} on {server.host.name} holds more of your runs than its slots: the run goes on on "
            f"{host.name}, where one is free"
        )
        run.host = host.name
        store.save(run)  # from here on, the other runs count this one there
        return moved, False
