"""Load the YAML config that sets up the hosts, the models, the agent and its tools."""

import dataclasses
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from f9_swarm.agents.agent import AgentConfig
from f9_swarm.agents.claude import EFFORTS, ClaudeConfig, ClaudeModel
from f9_swarm.agents.tools import ToolsConfig
from f9_swarm.compute.hosts import LOCAL_EFFORTS, Host, HostConfig, LocalModel, ServerConfig
from f9_swarm.swarm.lifecycle import SwarmConfig
from f9_swarm.swarm.powers import PowersConfig
from f9_swarm.swarm.roles import CrewAgent, RoleConfig
from f9_swarm.web.monitor import MonitorConfig

DEFAULT_PATH = Path(__file__).resolve().parents[1] / "config.yaml"
TOP_LEVEL_KEYS = {
    "server", "ssh", "models", "hosts", "agent", "tools", "claude", "monitor", "swarm", "powers", "crew", "state_dir",
}  # fmt: skip
DEFAULT_STATE_DIR = "~/.local/state/f9-swarm"  # per user, the config may be shared
DEFAULT_SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "GSSAPIAuthentication=yes", "-o", "ConnectTimeout=10"]
BACKENDS: dict[str, type[LocalModel] | type[ClaudeModel]] = {"local": LocalModel, "claude": ClaudeModel}

Model = LocalModel | ClaudeModel


@dataclass
class Config:
    """The whole configuration."""

    hosts: list[HostConfig]
    models: dict[str, Model]
    ssh_options: list[str]
    agent: AgentConfig
    tools: ToolsConfig
    claude: ClaudeConfig
    monitor: MonitorConfig
    swarm: SwarmConfig
    powers: PowersConfig
    roles: dict[str, RoleConfig]  # from the crew file
    agents: list[CrewAgent]  # the crew a swarm starts with
    crew_file: Path | None
    state_dir: Path

    def model(self, name: str) -> Model:
        """Return the model called `name`."""
        if name not in self.models:
            raise ValueError(f"Model '{name}' is not in the config, which has {', '.join(self.models)}.")
        return self.models[name]

    def local_models(self) -> list[LocalModel]:
        """Return the models served on the GPU hosts."""
        models = []
        for model in self.models.values():
            if isinstance(model, LocalModel):
                models.append(model)
        return models

    def make_hosts(self) -> list[Host]:
        """Return a `Host` for every host of the config, with the servers of the models it may serve."""
        hosts = []
        for host in self.hosts:
            served = []
            for model in self.local_models():
                if host.name in model.hosts:
                    served.append(model)
            hosts.append(Host(host, served, self.ssh_options, self.state_dir))
        return hosts


def config_path(explicit: str | None) -> Path:
    """Return the config file to use: `explicit`, then `$F9_SWARM_CONFIG`, then the one in the repo."""
    if explicit:
        return Path(explicit)
    from_env = os.environ.get("F9_SWARM_CONFIG")
    return Path(from_env) if from_env else DEFAULT_PATH


def _mapping(value: Any, where: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be a mapping, got {type(value).__name__}.")
    return value


def _build[T](cls: type[T], data: dict[str, Any], where: str) -> T:
    """Build dataclass `cls` from `data`, rejecting unknown and missing keys."""
    known = set()
    for item in dataclasses.fields(cls):  # type: ignore[arg-type]
        known.add(item.name)
    unknown = sorted(set(data) - known)
    if unknown:
        raise ValueError(f"Unknown key(s) {', '.join(unknown)} in {where}.")
    try:
        return cls(**data)
    except TypeError as e:
        raise ValueError(f"Invalid {where}: {e}.") from e


def _models(data: dict[str, Any], hosts: list[HostConfig]) -> dict[str, Model]:
    """Build the models, and check that each local one names known hosts and a port free on each of them."""
    names = set()
    for host in hosts:
        names.add(host.name)
    models: dict[str, Model] = {}
    ports: dict[tuple[str, int], str] = {}
    for name, entry in data.items():
        entry = _mapping(entry, f"models.{name}")
        backend = str(entry.get("backend", "local"))
        if backend not in BACKENDS:
            raise ValueError(f"models.{name}.backend '{backend}' is not one of {', '.join(BACKENDS)}.")
        model = _build(BACKENDS[backend], {**entry, "name": name}, f"models.{name}")
        if isinstance(model, LocalModel):
            for host_name in model.hosts:
                if host_name not in names:
                    raise ValueError(f"models.{name}.hosts names {host_name}, which is not in hosts.")
                taken = ports.get((host_name, model.port))
                if taken is not None:
                    raise ValueError(f"models.{name} and models.{taken} both use port {model.port} on {host_name}.")
                ports[(host_name, model.port)] = name
        models[str(name)] = model
    return models


def check_effort(effort: str | None, names: list[str], models: dict[str, Model], where: str) -> None:
    """Raise unless every model of `names` takes `effort`: Claude ones any of `EFFORTS`, local ones fewer."""
    if effort is None:
        return
    for name in names:
        allowed = EFFORTS if isinstance(models[name], ClaudeModel) else LOCAL_EFFORTS
        if effort not in allowed:
            raise ValueError(f"{where}.effort '{effort}' does not suit {name}, which takes {', '.join(allowed)}.")


def load_crew(path: Path, models: dict[str, Model]) -> tuple[dict[str, RoleConfig], list[CrewAgent]]:
    """Read and validate the crew file at `path`: its roles, and its agents by name."""
    data = _mapping(yaml.safe_load(path.read_text()), str(path))
    unknown = sorted(set(data) - {"roles", "agents"})
    if unknown:
        raise ValueError(f"Unknown key(s) {', '.join(unknown)} at the top of the crew file {path}.")
    roles = {}
    for name, entry in _mapping(data.get("roles"), "roles").items():
        role = _build(RoleConfig, {**_mapping(entry, f"roles.{name}"), "name": name}, f"roles.{name}")
        for model in role.models:
            if model not in models:
                raise ValueError(f"roles.{name}.models names {model}, which is not in models.")
            if role.kind in ("admin", "helper") and not isinstance(models[model], ClaudeModel):
                raise ValueError(f"roles.{name} runs on Claude models only, and {model} is not one.")
        check_effort(role.effort, role.models, models, f"roles.{name}")
        roles[str(name)] = role
    admins = [role.name for role in roles.values() if role.kind == "admin"]
    if len(admins) > 1:
        raise ValueError(f"Only one role is the Admin, not {', '.join(admins)}.")
    entries = data.get("agents") or []
    if not isinstance(entries, list):
        raise ValueError(f"agents must be a list of agents, each with a name and a role, got {entries!r}.")
    agents: list[CrewAgent] = []
    for index, entry in enumerate(entries):
        agent = _build(CrewAgent, _mapping(entry, f"agents[{index}]"), f"agents[{index}]")
        if agent.role not in roles:
            raise ValueError(f"Agent {agent.name} plays {agent.role}, which is not in roles.")
        if roles[agent.role].kind in ("admin", "helper"):
            raise ValueError(
                f"Agent {agent.name} plays {agent.role}: the Admin and the helpers are no agents of the crew."
            )
        for model in agent.models:
            if model not in models:
                raise ValueError(f"Agent {agent.name} names model {model}, which is not in models.")
        check_effort(agent.effort, agent.models or roles[agent.role].models, models, f"agents.{agent.name}")
        if any(other.name == agent.name for other in agents):
            raise ValueError(f"Two agents are called {agent.name}.")
        agents.append(agent)
    return roles, agents


def load_config(path: Path, crew: Path | None = None) -> Config:
    """Read and validate the config at `path`, with its crew file, or with `crew` instead."""
    data = _mapping(yaml.safe_load(path.read_text()), str(path))
    unknown = sorted(set(data) - TOP_LEVEL_KEYS)
    if unknown:
        raise ValueError(f"Unknown key(s) {', '.join(unknown)} at the top of the config.")
    server = _mapping(data.get("server"), "server")
    ssh = _mapping(data.get("ssh"), "ssh")
    if set(ssh) - {"options"}:
        raise ValueError(f"Unknown key(s) {', '.join(sorted(set(ssh) - {'options'}))} in ssh.")
    entries = data.get("hosts") or []
    if not isinstance(entries, list) or not entries:
        raise ValueError("hosts must be a non-empty list.")

    hosts: list[HostConfig] = []
    for index, entry in enumerate(entries):
        where = f"hosts[{index}]"
        entry = _mapping(entry, where)
        # Each host may override any key of the shared server section.
        merged = {**server, **_mapping(entry.get("server"), f"{where}.server")}
        host_server = _build(ServerConfig, merged, f"{where}.server")
        hosts.append(_build(HostConfig, {**entry, "server": host_server}, where))
    names = set()
    for host in hosts:
        if host.name in names:
            raise ValueError(f"Host name {host.name} appears twice.")
        names.add(host.name)
    models = _models(_mapping(data.get("models"), "models"), hosts)
    if not models:
        raise ValueError("models must name at least one model.")

    state_dir = Path(str(data.get("state_dir", DEFAULT_STATE_DIR))).expanduser()
    if not state_dir.is_absolute():
        state_dir = path.resolve().parent / state_dir
    options = ssh.get("options", DEFAULT_SSH_OPTIONS)
    if not isinstance(options, list):
        raise ValueError(f"ssh.options must be a list, got {options!r}.")
    agent = _build(AgentConfig, _mapping(data.get("agent"), "agent"), "agent")
    swarm = _build(SwarmConfig, _mapping(data.get("swarm"), "swarm"), "swarm")
    for name in swarm.skip_hosts:
        if name not in names:
            raise ValueError(f"swarm.skip_hosts names {name}, which is not in hosts.")
    if crew is None and data.get("crew"):
        crew = Path(str(data["crew"])).expanduser()
        if not crew.is_absolute():
            crew = path.resolve().parent / crew
    roles: dict[str, RoleConfig] = {}
    agents: list[CrewAgent] = []
    if crew is not None:
        roles, agents = load_crew(crew, models)
    return Config(
        hosts=hosts,
        models=models,
        ssh_options=[str(option) for option in options],
        agent=agent,
        tools=_build(ToolsConfig, _mapping(data.get("tools"), "tools"), "tools"),
        claude=_build(ClaudeConfig, _mapping(data.get("claude"), "claude"), "claude"),
        monitor=_build(MonitorConfig, _mapping(data.get("monitor"), "monitor"), "monitor"),
        swarm=swarm,
        powers=_build(PowersConfig, _mapping(data.get("powers"), "powers"), "powers"),
        roles=roles,
        agents=agents,
        crew_file=crew,
        state_dir=state_dir,
    )
