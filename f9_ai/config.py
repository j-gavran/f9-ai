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
from f9_ai.swarm.lifecycle import SWARM_FILES, SwarmConfig
from f9_ai.swarm.link import DaemonConfig
from f9_ai.swarm.powers import PowersConfig
from f9_ai.swarm.reputation import ReputationConfig
from f9_ai.swarm.roles import CrewFile, CrewModel, DeskModels, Role, Skill, Specialist

DEFAULT_PATH = Path(__file__).resolve().parents[1] / "config.yaml"
TOP_LEVEL_KEYS = {
    "server", "ssh", "models", "hosts", "agent", "tools", "claude", "cern", "swarm", "powers", "reputation",
    "roles", "crew", "specialists", "skills", "state_dir", "daemon", "atlas", "indico", "gitlab", "cds",
    "docling", "optimize",
}  # fmt: skip
CREW_KEYS = {"admin", "models"}
DEFAULT_STATE_DIR = "~/.local/state/f9-ai"  # per user, the config may be shared
DEFAULT_SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "GSSAPIAuthentication=yes", "-o", "ConnectTimeout=10"]
BACKENDS: dict[str, type[LocalModel] | type[ClaudeModel] | type[CernModel]] = {
    "local": LocalModel, "claude": ClaudeModel, "cern": CernModel,
}  # fmt: skip

Model = LocalModel | ClaudeModel | CernModel


@dataclass
class PromptsFile:
    """The prompts of a version of the prompt optimization that a subforum runs with, by the path of their file as
    the versions keep them: admin.md, roles/<role>.md, specialists/<name>.md, skills/<name>.md. The config's stand
    where it has none.
    """

    version: str = "config"
    files: dict[str, str] = dataclasses.field(default_factory=dict)

    def text(self, path: str) -> str:
        """Return the prompt at `path` of the version, "" for none."""
        return self.files.get(path, "").strip()


def load_prompts(path: Path) -> PromptsFile:
    """Read the prompts file at `path`, as the daemon writes it for a subforum: its version and its files."""
    data = _mapping(yaml.safe_load(path.read_text()), str(path))
    files = _mapping(data.get("files"), "files")
    if not str(data.get("version") or ""):
        raise ValueError("A prompts file names its version.")
    return PromptsFile(str(data["version"]), {str(name): str(text) for name, text in files.items()})


@dataclass
class OptimizeConfig:
    """The defaults of the prompt optimization, which F9 AI's masters change on its page: the model that distills
    the board into prompts, its effort, its dollars a pass, and the words a prompt may have.
    """

    distill_model: str = ""  # reads the corpus of the board and writes better prompts
    distill_effort: str = "high"
    pass_usd: float = 20.0  # the dollars of one pass of the distillation, at most
    role_words: int = 1500  # the words of a role's or a specialist's prompt, at most
    admin_words: int = 3000  # the words of the Admin's manual, at most
    skill_words: int = 5000  # the words of a skill's know-how, at most: swarm-architect has some 4000

    def check(self, models: dict[str, "Model"]) -> None:
        """Check that the models named are chat models of `models`, and the numbers."""
        for key in ("distill_model",):
            name = getattr(self, key)
            model = models.get(name)
            if name and (model is None or (isinstance(model, LocalModel) and model.kind != "chat")):
                raise ValueError(f"optimize.{key} names {name}, which is not a chat model of models.")
        for key in ("distill_effort",):
            if getattr(self, key) not in EFFORTS:
                raise ValueError(f"optimize.{key} is one of {', '.join(EFFORTS)}, not {getattr(self, key)}.")
        for key in ("pass_usd", "role_words", "admin_words", "skill_words"):
            if not isinstance(getattr(self, key), (int, float)) or getattr(self, key) <= 0:
                raise ValueError(f"optimize.{key} must be a number above 0, not {getattr(self, key)!r}.")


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
    powers: PowersConfig
    reputation: ReputationConfig
    roles: dict[str, Role]  # what the Admin may hire agents for, by name
    crew: CrewFile  # who decides, who helps, and the models the Admin may hire agents on
    specialists: dict[str, Specialist]  # roles for jobs that recur, which the Admin hires by name
    skills: dict[str, Skill]  # know-how for the agents of given roles and specialists, by name
    files: dict[str, Path]  # the crew, specialists and skills files, by name: a swarm keeps a copy of each
    state_dir: Path
    daemon: DaemonConfig = dataclasses.field(default_factory=DaemonConfig)  # the F9 AI daemon, if any
    atlas: AtlasConfig = dataclasses.field(default_factory=AtlasConfig)  # ATLAS Search, for its users' agents
    indico: IndicoConfig = dataclasses.field(default_factory=IndicoConfig)  # Indico, protected events too, the same
    gitlab: GitLabConfig = dataclasses.field(default_factory=GitLabConfig)  # GitLab's merge requests, read only
    cds: CdsConfig = dataclasses.field(default_factory=CdsConfig)  # CDS, ATLAS's internal notes too, the same
    docling: DoclingConfig = dataclasses.field(default_factory=DoclingConfig)  # PDFs read by a model, for the base
    optimize: OptimizeConfig = dataclasses.field(default_factory=OptimizeConfig)  # the prompt optimization's defaults
    prompts: PromptsFile = dataclasses.field(default_factory=PromptsFile)  # a subforum's version of the prompts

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
            for host_name in model.hosts:
                if host_name not in names:
                    raise ValueError(f"models.{name}.hosts names {host_name}, which is not in hosts.")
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


def _desk(entry: Any, where: str, models: dict[str, Model]) -> DeskModels | None:
    """Build the models of the Admin: any models agents run on, of Claude, of CERN or local."""
    if entry is None:
        return None
    desk = _build(DeskModels, _mapping(entry, where), where)
    for model in desk.models:
        if model not in models:
            raise ValueError(f"{where}.models names {model}, which is not in models.")
        found = models[model]
        if isinstance(found, LocalModel) and found.kind != "chat":
            raise ValueError(f"{where} runs on models agents run on, and {model} is not one.")
    check_effort(desk.effort, desk.models, models, where)
    for model, effort in desk.efforts.items():
        check_effort(effort, [model], models, f"{where}.efforts")
    return desk


def load_crew(path: Path, models: dict[str, Model]) -> CrewFile:
    """Read and validate the crew file at `path`, of a swarm of your own: see `parse_crew`."""
    return parse_crew(_mapping(yaml.safe_load(path.read_text()), str(path)), models)


def parse_crew(data: dict[str, Any], models: dict[str, Model]) -> CrewFile:
    """Validate the crew `data`: the models of the Admin, and the models the Admin may hire agents on.

    `local` in its models stands for every local chat model of the config, and `all` for every model an agent runs
    on, the Claude and CERN models too, unless an entry of its own names it.
    """
    data = _mapping(data, "crew")
    if "helper" in data:
        raise ValueError("helper: F9 AI has no helpers any more; remove the entry.")
    unknown = sorted(set(data) - CREW_KEYS)
    if unknown:
        raise ValueError(f"Unknown key(s) {', '.join(unknown)} at the top.")
    entries = data.get("models") or []
    if not isinstance(entries, list):
        raise ValueError(f"models of the crew file must be a list of models the Admin may hire on, got {entries!r}.")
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
    return CrewFile(
        admin=_desk(data.get("admin"), "admin", models),
        models=crew_models,
    )


def load_specialists(path: Path, roles: dict[str, Role], models: dict[str, Model]) -> dict[str, Specialist]:
    """Read and validate the specialists file at `path`: the specialists the Admin may hire, by name.

    `local` in the models of a specialist stands for every local chat model of the config, and no models for every
    model an agent runs on.
    """
    found = {}
    for name, entry in _mapping(yaml.safe_load(path.read_text()), str(path)).items():
        specialist = _build(Specialist, {**_mapping(entry, str(name)), "name": name}, str(name))
        if specialist.name in roles:
            raise ValueError(f"Specialist {specialist.name} has the name of a role of the config.")
        if specialist.like not in roles:
            raise ValueError(f"{specialist.name}.like names {specialist.like}, which is not a role of the config.")
        allowed: list[str] = []
        if not specialist.models:
            for model_name, candidate in models.items():
                if not isinstance(candidate, LocalModel) or candidate.kind == "chat":
                    allowed.append(model_name)
        for model in specialist.models:
            if model == "local":
                for local in models.values():
                    if isinstance(local, LocalModel) and local.kind == "chat" and local.name not in allowed:
                        allowed.append(local.name)
                continue
            found_model = models.get(model)
            if found_model is None:
                raise ValueError(f"{specialist.name}.models names {model}, which is not in models.")
            if isinstance(found_model, LocalModel) and found_model.kind != "chat":
                raise ValueError(
                    f"{specialist.name}.models names {model}, an {found_model.kind} model, which no agent runs on."
                )
            if model not in allowed:
                allowed.append(model)
        specialist.models = allowed
        found[specialist.name] = specialist
    return found


def load_skills(path: Path, roles: dict[str, Role], specialists: dict[str, Specialist]) -> dict[str, Skill]:
    """Read and validate the skills file at `path`: know-how for the agents of the roles and specialists each names,
    and for the Admin, when it names admin.
    """
    found = {}
    for name, entry in _mapping(yaml.safe_load(path.read_text()), str(path)).items():
        skill = _build(Skill, {**_mapping(entry, str(name)), "name": name}, str(name))
        for agent in skill.agents:
            if agent not in roles and agent not in specialists and agent != "admin":
                raise ValueError(
                    f"{skill.name}.agents names {agent}, which is neither a role of the config, nor a specialist, "
                    "nor admin."
                )
        found[skill.name] = skill
    return found


def _roles(data: dict[str, Any]) -> dict[str, Role]:
    """Build the roles of the config, by name."""
    roles = {}
    for name, entry in data.items():
        roles[str(name)] = _build(Role, {**_mapping(entry, f"roles.{name}"), "name": name}, f"roles.{name}")
    return roles


def load_config(path: Path, files: dict[str, Path] | None = None) -> Config:
    """Read and validate the config at `path`, with the crew, specialists and skills files it names, or those of
    `files` instead.
    """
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
    roles = _roles(_mapping(data.get("roles"), "roles"))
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
    specialists: dict[str, Specialist] = {}
    skills: dict[str, Skill] = {}
    prompts = PromptsFile()
    for name, file in found.items():  # in the order of SWARM_FILES: skills name specialists
        if not file.is_file():
            raise ValueError(f"The {name} file {file} does not exist.")
        try:
            if name == "crew":
                crew = load_crew(file, models)
            elif name == "specialists":
                specialists = load_specialists(file, roles, models)
            elif name == "skills":
                skills = load_skills(file, roles, specialists)
            else:
                prompts = load_prompts(file)
        except (ValueError, yaml.YAMLError) as e:
            raise ValueError(f"In the {name} file {file}: {e}") from e
    # A version of the optimized prompts stands for the prompts of the roles and the specialists it has.
    for name, role in list(roles.items()):
        if prompts.text(f"roles/{name}.md"):
            roles[name] = dataclasses.replace(role, prompt=prompts.text(f"roles/{name}.md"))
    for name, specialist in list(specialists.items()):
        if prompts.text(f"specialists/{name}.md"):
            specialists[name] = dataclasses.replace(specialist, prompt=prompts.text(f"specialists/{name}.md"))
    for name, skill in list(skills.items()):
        if prompts.text(f"skills/{name}.md"):
            skills[name] = dataclasses.replace(skill, instructions=prompts.text(f"skills/{name}.md"))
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
    optimize = _build(OptimizeConfig, _mapping(data.get("optimize"), "optimize"), "optimize")
    optimize.check(models)
    return Config(
        hosts=hosts,
        models=models,
        ssh_options=[str(option) for option in options],
        agent=agent,
        tools=_build(ToolsConfig, _mapping(data.get("tools"), "tools"), "tools"),
        claude=_build(ClaudeConfig, _mapping(data.get("claude"), "claude"), "claude"),
        cern=cern,
        swarm=swarm,
        powers=_build(PowersConfig, _mapping(data.get("powers"), "powers"), "powers"),
        reputation=_build(ReputationConfig, _mapping(data.get("reputation"), "reputation"), "reputation"),
        roles=roles,
        crew=crew,
        specialists=specialists,
        skills=skills,
        files=found,
        state_dir=state_dir,
        daemon=_build(DaemonConfig, _mapping(data.get("daemon"), "daemon"), "daemon"),
        atlas=_build(AtlasConfig, _mapping(data.get("atlas"), "atlas"), "atlas"),
        indico=_build(IndicoConfig, _mapping(data.get("indico"), "indico"), "indico"),
        gitlab=_build(GitLabConfig, _mapping(data.get("gitlab"), "gitlab"), "gitlab"),
        cds=_build(CdsConfig, _mapping(data.get("cds"), "cds"), "cds"),
        docling=docling,
        optimize=optimize,
        prompts=prompts,
    )
