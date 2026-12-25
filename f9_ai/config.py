"""Load the YAML config that sets up the hosts, the models, the agent and its tools."""

import dataclasses
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from f9_ai.agents.agent import AgentConfig
from f9_ai.agents.claude import EFFORTS, ClaudeConfig, ClaudeModel
from f9_ai.agents.tools import ToolsConfig
from f9_ai.atlas.search import AtlasConfig
from f9_ai.cds import CdsConfig
from f9_ai.cern.gateway import CernConfig, CernModel
from f9_ai.compute.docling import DoclingConfig
from f9_ai.compute.hosts import Host, HostConfig, LocalModel, ServerConfig
from f9_ai.gitlab import GitLabConfig
from f9_ai.indico import IndicoConfig
from f9_ai.review.settings import ReviewConfig
from f9_ai.swarm.lifecycle import SWARM_FILES, SwarmConfig
from f9_ai.swarm.link import DaemonConfig
from f9_ai.swarm.specs import AdminModel, CrewFile, CrewModel

DEFAULT_PATH = Path(__file__).resolve().parents[1] / "config.yaml"
TOP_LEVEL_KEYS = {
    "server", "ssh", "models", "hosts", "agent", "tools", "claude", "cern", "swarm", "crew", "state_dir",
    "daemon", "atlas", "indico", "gitlab", "cds", "docling", "review",
}  # fmt: skip
CREW_KEYS = {"admin", "models"}
DEFAULT_STATE_DIR = "~/.local/state/f9-ai"  # per user, the config may be shared
DEFAULT_SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "GSSAPIAuthentication=yes", "-o", "ConnectTimeout=10"]
BACKENDS: dict[str, type[LocalModel] | type[ClaudeModel] | type[CernModel]] = {
    "local": LocalModel, "claude": ClaudeModel, "cern": CernModel,
}  # fmt: skip

Model = LocalModel | ClaudeModel | CernModel


@dataclass
class Config:
    """The whole configuration."""

    hosts: list[HostConfig]
    models: dict[str, Model]
    ssh_options: list[str]
    agent: AgentConfig
    tools: ToolsConfig
    claude: ClaudeConfig
    cern: CernConfig
    swarm: SwarmConfig
    crew: CrewFile  # the Admin's model, and the models of the pool it starts agents on
    files: dict[str, Path]  # the crew file, by name, if the config names one: a swarm keeps a copy
    state_dir: Path
    daemon: DaemonConfig = dataclasses.field(default_factory=DaemonConfig)  # the F9 AI daemon, if any
    atlas: AtlasConfig = dataclasses.field(default_factory=AtlasConfig)  # ATLAS Search, for its users' agents
    indico: IndicoConfig = dataclasses.field(default_factory=IndicoConfig)  # Indico, protected events too, the same
    gitlab: GitLabConfig = dataclasses.field(default_factory=GitLabConfig)  # GitLab's merge requests, read only
    cds: CdsConfig = dataclasses.field(default_factory=CdsConfig)  # CDS, ATLAS's internal notes too, the same
    docling: DoclingConfig = dataclasses.field(default_factory=DoclingConfig)  # PDFs read by a model, for the base
    review: ReviewConfig = dataclasses.field(default_factory=ReviewConfig)  # of the merge requests of the code base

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
    """Return the config file to use: `explicit`, then `$F9_AI_CONFIG`, then the one in the repo."""
    if explicit:
        return Path(explicit)
    from_env = os.environ.get("F9_AI_CONFIG")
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
            for host_name in [*model.hosts, *model.bulk_hosts]:
                if host_name not in names:
                    raise ValueError(f"models.{name} names {host_name}, which is not in hosts.")
                taken = ports.get((host_name, model.port))
                if taken is not None:
                    raise ValueError(f"models.{name} and models.{taken} both use port {model.port} on {host_name}.")
                ports[(host_name, model.port)] = name
        models[str(name)] = model
    return models


def nearest_effort(efforts: list[str], asked: str) -> str:
    """Return the effort of `efforts`, a model's own, nearest to `asked`, one of Claude's `EFFORTS` as Claude Code
    sends it: `asked` itself when the model takes it, else the one nearest on Claude's scale, the higher of two as
    near. An effort the scale lacks, such as off or none, which turn thinking off, ranks below low.
    """
    if asked in efforts:
        return asked

    def rank(effort: str) -> int:
        return EFFORTS.index(effort) if effort in EFFORTS else -1

    return min(efforts, key=lambda effort: (abs(rank(effort) - rank(asked)), -rank(effort)))


def check_effort(effort: str | None, names: list[str], models: dict[str, Model], where: str) -> None:
    """Raise unless every model of `names` takes `effort`: Claude ones any of `EFFORTS`, local and CERN ones those
    of their config.
    """
    if effort is None:
        return
    for name in names:
        model = models[name]
        if isinstance(model, ClaudeModel):
            allowed: tuple[str, ...] | list[str] = EFFORTS
        else:
            allowed = model.efforts
        if effort not in allowed:
            takes = ", ".join(allowed) or "no effort levels"
            raise ValueError(f"{where}.effort '{effort}' does not suit {name}, which takes {takes}.")


def can_be_admin(model: Model) -> bool:
    """Return whether the Admin's session, Claude Code, runs on `model`: a Claude one, or a local chat model or a CERN
    one, which it reaches through its runner's endpoint.
    """
    if isinstance(model, LocalModel):
        return model.kind == "chat"
    return isinstance(model, (ClaudeModel, CernModel))


def _admin(entry: Any, where: str, models: dict[str, Model]) -> AdminModel | None:
    """Build the Admin's model, one Claude Code runs on, see `can_be_admin`, and its effort."""
    if entry is None:
        return None
    admin = _build(AdminModel, _mapping(entry, where), where)
    if admin.model not in models:
        raise ValueError(f"{where}.model names {admin.model}, which is not in models.")
    if not can_be_admin(models[admin.model]):
        raise ValueError(f"{where}.model names {admin.model}: the Admin runs on a Claude, local chat or CERN model.")
    check_effort(admin.effort, [admin.model], models, where)
    if admin.effort is not None and admin.effort not in EFFORTS:  # Claude Code asks for it, on Claude's scale
        raise ValueError(f"{where}.effort '{admin.effort}' is none of Claude Code's efforts, {', '.join(EFFORTS)}.")
    return admin


def load_crew(path: Path, models: dict[str, Model]) -> CrewFile:
    """Read and validate the crew file at `path`, of a swarm of your own: see `parse_crew`."""
    return parse_crew(_mapping(yaml.safe_load(path.read_text()), str(path)), models)


def parse_crew(data: dict[str, Any], models: dict[str, Model]) -> CrewFile:
    """Validate the crew `data`: the Admin's model, and the models of the pool the Admin starts agents on.

    `local` in its models stands for every local chat model of the config, and `all` for every model an agent runs
    on, the Claude and CERN models too, unless an entry of its own names it.
    """
    data = _mapping(data, "crew")
    unknown = sorted(set(data) - CREW_KEYS)
    if unknown:
        raise ValueError(f"Unknown key(s) {', '.join(unknown)} at the top.")
    entries = data.get("models") or []
    if not isinstance(entries, list):
        raise ValueError(
            f"models of the crew must be a list of the models the Admin starts agents on, not {entries!r}."
        )
    given: dict[str, list[CrewModel]] = {}
    order: list[CrewModel | str] = []  # a str stands for `local` or `all`
    for index, entry in enumerate(entries):
        where = f"models[{index}]"
        if entry in ("local", "all"):
            order.append(entry)
            continue
        offer = _build(CrewModel, {"model": entry} if isinstance(entry, str) else _mapping(entry, where), where)
        model = models.get(offer.model)
        if model is None:
            raise ValueError(f"{where} names {offer.model}, which is not in models.")
        if isinstance(model, LocalModel) and model.kind != "chat":
            raise ValueError(f"{where} names {offer.model}, an {model.kind} model, which no agent runs on.")
        check_effort(offer.effort, [offer.model], models, where)
        given.setdefault(offer.model, []).append(offer)
        order.append(offer)
    for name, offers in given.items():
        efforts = set()
        for offer in offers:
            efforts.add(offer.effort)
        if len(offers) > 1 and (None in efforts or len(efforts) < len(offers)):
            raise ValueError(f"{name} is in the crew's models {len(offers)} times: give each entry its own effort.")
    crew_models: list[CrewModel] = []
    grouped: set[str] = set()  # the models `local` or `all` brought in, once each
    for item in order:
        if isinstance(item, CrewModel):
            crew_models.append(item)
            continue
        for model in models.values():
            if isinstance(model, LocalModel) and model.kind != "chat":
                continue
            if item == "local" and not isinstance(model, LocalModel):
                continue
            if model.name not in given and model.name not in grouped:
                grouped.add(model.name)
                crew_models.append(CrewModel(model.name))
    return CrewFile(admin=_admin(data.get("admin"), "admin", models), models=crew_models)


def load_config(path: Path, files: dict[str, Path] | None = None) -> Config:
    """Read and validate the config at `path`, with the crew file it names, or that of `files` instead."""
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
    swarm = _build(SwarmConfig, _mapping(data.get("swarm"), "swarm"), "swarm")
    for name in swarm.skip_hosts:
        if name not in names:
            raise ValueError(f"swarm.skip_hosts names {name}, which is not in hosts.")
    found: dict[str, Path] = {}
    for name in SWARM_FILES:
        file = (files or {}).get(name)
        if file is None and data.get(name):
            file = Path(str(data[name])).expanduser()
            if not file.is_absolute():
                file = path.resolve().parent / file
        if file is not None:
            found[name] = file
    crew = CrewFile(None, [])
    for name, file in found.items():
        if not file.is_file():
            raise ValueError(f"The {name} file {file} does not exist.")
        try:
            crew = load_crew(file, models)
        except (ValueError, yaml.YAMLError) as e:
            raise ValueError(f"In the {name} file {file}: {e}") from e
    agent = _build(AgentConfig, _mapping(data.get("agent"), "agent"), "agent")
    cern = _build(CernConfig, _mapping(data.get("cern"), "cern"), "cern")
    if "/" in cern.wireproxy:  # a path, which may be relative to the config, as the swarm files are
        wireproxy = Path(cern.wireproxy).expanduser()
        cern.wireproxy = str(wireproxy if wireproxy.is_absolute() else path.resolve().parent / wireproxy)
    for name in agent.models:
        model = models.get(name)
        if not isinstance(model, LocalModel) or model.kind != "chat":
            raise ValueError(f"agent.models names {name}, which is not a local chat model of models.")
    docling = _build(DoclingConfig, _mapping(data.get("docling"), "docling"), "docling")
    reader = models.get(docling.model)
    if docling.enabled and (not isinstance(reader, LocalModel) or reader.kind != "document"):
        raise ValueError(f"docling.model names {docling.model}, which is not a local model of kind document.")
    if docling.enabled and not docling.preset:
        raise ValueError("docling.preset names none of Docling's presets, which says how docling.model is asked.")
    daemon = _build(DaemonConfig, _mapping(data.get("daemon"), "daemon"), "daemon")
    for name, model in models.items():
        if isinstance(model, LocalModel) and daemon.endpoint_port and model.port == daemon.endpoint_port:
            raise ValueError(
                f"models.{name} uses port {model.port}, daemon.endpoint_port: a runner's endpoint holds it on its pc."
            )
    return Config(
        hosts=hosts,
        models=models,
        ssh_options=[str(option) for option in options],
        agent=agent,
        tools=_build(ToolsConfig, _mapping(data.get("tools"), "tools"), "tools"),
        claude=_build(ClaudeConfig, _mapping(data.get("claude"), "claude"), "claude"),
        cern=cern,
        swarm=swarm,
        crew=crew,
        files=found,
        state_dir=state_dir,
        daemon=daemon,
        atlas=_build(AtlasConfig, _mapping(data.get("atlas"), "atlas"), "atlas"),
        indico=_build(IndicoConfig, _mapping(data.get("indico"), "indico"), "indico"),
        gitlab=_build(GitLabConfig, _mapping(data.get("gitlab"), "gitlab"), "gitlab"),
        cds=_build(CdsConfig, _mapping(data.get("cds"), "cds"), "cds"),
        docling=docling,
        review=_build(ReviewConfig, _mapping(data.get("review"), "review"), "review"),
    )
