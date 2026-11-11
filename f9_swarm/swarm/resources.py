"""The swarm's resources without a board: its models, its knowledge base, arXiv and ATLAS Search, used the classical
way, by one agent of `f9-swarm run`, by your own Claude Code through `f9-swarm mcp`, and by `f9-swarm chat`.

Nothing here is a subforum: no Admin, no crew, no reviews. The tools read the shared sources as you, with the token
of your login, and an agent you start here runs as `f9-swarm run` does, on a model of the GPU pcs, of the CERN AI
Gateway or of Claude.
"""

import json
import os
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from f9_swarm.agents.claude import ClaudeModel
from f9_swarm.agents.tools import MODE_TOOLS, ToolError, Tools, ToolsConfig
from f9_swarm.atlas.search import AtlasTools, McpError
from f9_swarm.cern.gateway import CernModel, ready
from f9_swarm.compute.hosts import LocalModel
from f9_swarm.config import Config
from f9_swarm.log import logger
from f9_swarm.swarm.client import HubClient, HubError
from f9_swarm.swarm.link import DaemonLink, token_path
from f9_swarm.swarm.tools import SKILL_SPECS, SPECS, SourceTools

# The shared sources, described for an agent that has no board.
SOURCE_SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "knowledge_search": (
        "Search the F9 knowledge base, by meaning and by words: the external sources that the group keeps, such as "
        "arXiv papers with their TeX and summaries, PDFs, web pages and forum threads. Returns each document's id, "
        "year, kind, title, topics and the passage that matches best. When you need what a paper, a manual or another "
        "outside source says, search it before you look elsewhere, and read a document with knowledge_read.",
        SPECS["knowledge_search"][1],
        SPECS["knowledge_search"][2],
    ),
    "knowledge_read": SPECS["knowledge_read"],
    "arxiv_search": SKILL_SPECS["arxiv_search"],
}
AGENT_STATES = ("running", "done", "failed", "stopped")
WAIT_MAX = 600.0  # seconds that agent_status waits at most for agents to end
POLL = 2.0  # seconds between looks at the agents it waits for


def user_client(config: Config) -> HubClient | None:
    """Return a client of the daemon as you, when you are logged in with `f9-swarm login`; None otherwise."""
    try:
        token = token_path(config).read_text().strip()
    except OSError:
        return None
    if not token:
        return None
    try:
        return DaemonLink.of(config).client(token)
    except HubError as e:
        logger.warning(f"The swarm's daemon is out of reach, the shared sources with it: {e}")
        return None


def atlas_tools(config: Config) -> AtlasTools | None:
    """Return the tools of ATLAS Search with your token, when you added it; None otherwise, or when it is down."""
    token = config.atlas.token(config.cern.private())
    if token is None:
        return None
    try:
        return AtlasTools.connect(config.atlas, token)
    except McpError as e:
        logger.warning(f"ATLAS Search does not answer, its tools are left out: {e}")
        return None


def tool_schema(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    """Return an OpenAI tool definition."""
    return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}


class ResourceTools(SourceTools, Tools):
    """The file tools of `mode`, and the shared sources: the knowledge base and arXiv through `client`, a client of
    the daemon as you, if you are logged in, and ATLAS Search through `atlas`, if you added it.
    """

    def __init__(
        self,
        workdir: Path,
        mode: str,
        config: ToolsConfig | None,
        client: HubClient | None,
        atlas: AtlasTools | None = None,
        allow_outside: bool = False,
    ) -> None:
        super().__init__(workdir, mode, config, allow_outside)
        self.client = client
        self.atlas = atlas

    def sources(self) -> dict[str, tuple[str, dict[str, Any], list[str]]]:
        """Return the specs of the shared sources it has: none when you are not logged in."""
        return SOURCE_SPECS if self.client is not None else {}

    def schemas(self) -> list[dict[str, Any]]:
        """Return the OpenAI tool definitions of the file tools and of the shared sources."""
        schemas = super().schemas()
        for name, (description, properties, required) in self.sources().items():
            schemas.append(
                tool_schema(name, description, {"type": "object", "properties": properties, "required": required})
            )
        for name, (description, schema) in (self.atlas.specs if self.atlas is not None else {}).items():
            schemas.append(tool_schema(name, description, schema))
        return schemas

    def call(self, name: str, arguments: str) -> str:
        """Run tool `name`: of ATLAS Search on its server, of the shared sources at the daemon, or a file tool."""
        if self.atlas is not None and name in self.atlas.specs:
            return self._atlas(name, arguments)
        if name not in self.sources():
            return super().call(name, arguments)
        try:
            kwargs = json.loads(arguments or "{}")
        except json.JSONDecodeError as e:
            return f"Error: arguments are not valid JSON ({e}): {arguments[:500]}"
        if not isinstance(kwargs, dict):
            return "Error: arguments must be a JSON object."
        try:
            return str(getattr(self, f"_{name}")(**kwargs))
        except (HubError, ToolError) as e:
            return f"Error: {e}"
        except TypeError as e:
            return f"Error: wrong arguments for {name}: {e}"


ASSISTANT_SPECS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "models": (
        "List the models of the F9 swarm that agents may run on: the local ones on the group's GPU pcs, free and in "
        "the F9 network, which start on a free GPU when an agent needs them; those of the CERN AI Gateway, free, "
        "whose data goes to CERN; and Claude's, which cost money.",
        {},
        [],
    ),
    "start_agent": (
        "Start an agent of the F9 swarm on a task, in the background, and return its id at once: a subagent that "
        "runs on a model of the swarm, local by default, with the tools of its mode in a working directory, and "
        "the knowledge base, arXiv and ATLAS Search. Start several to work side by side, then wait for them with "
        "agent_status. The agent sees only the task text and the files it reads: name the files, say what done "
        "means and how to check it, and what must not change. One goal per task. A local model is slower and "
        "weaker than you, and a task that fails costs only time: check every result.",
        {
            "task": {"type": "string", "description": "The whole task"},
            "model": {"type": "string", "description": "A model that models lists; empty for the default local one"},
            "mode": {
                "type": "string",
                "enum": list(MODE_TOOLS),
                "description": "none, read (the default: read-only), write (edits in workdir) or full (also bash)",
            },
            "workdir": {"type": "string", "description": "The working directory of its tools, by its full path"},
            "effort": {
                "type": "string",
                "description": "Its reasoning effort, such as low or high; empty for the model's",
            },
        },
        ["task"],
    ),
    "agent_status": (
        "Show the agents you started: each one running, or its report once it is over, with its status, the files "
        "it changed and its cost. With wait, it waits up to that many seconds, at most 600, until those of ids are "
        "all over.",
        {
            "ids": {"type": "array", "items": {"type": "string"}, "description": "The agents; empty for all"},
            "wait": {"type": "number", "description": "Seconds to wait for them to end, 0 by default"},
        },
        [],
    ),
    "stop_agent": (
        "Stop an agent you started: it ends at once, and keeps its transcript.",
        {"id": {"type": "string"}},
        ["id"],
    ),
}


class AssistantTools(ResourceTools):
    """The tools that `f9-swarm mcp` gives your own Claude Code: the shared sources, and agents of the swarm on its
    models, which it starts, waits for and stops, as `f9-swarm run` runs one. They need no board.
    """

    def __init__(
        self,
        config: Config,
        config_file: Path,
        client: HubClient | None,
        atlas: AtlasTools | None = None,
        workdir: Path | None = None,
    ) -> None:
        super().__init__(workdir or Path.cwd(), "none", config.tools, client, atlas)
        self.swarm = config
        self.config_file = config_file
        self.directory = config.state_dir / "agents"  # each agent's task, its output and its log
        self.run_command = [sys.executable, "-m", "f9_swarm.cli.main", "run"]  # an agent is a run of its own

    def schemas(self) -> list[dict[str, Any]]:
        """Return the shared sources, and the tools of the agents."""
        schemas = super().schemas()
        for name, (description, properties, required) in ASSISTANT_SPECS.items():
            schemas.append(
                tool_schema(name, description, {"type": "object", "properties": properties, "required": required})
            )
        return schemas

    def call(self, name: str, arguments: str) -> str:
        """Run tool `name`: of the agents here, else a shared source."""
        if name not in ASSISTANT_SPECS:
            return super().call(name, arguments)
        try:
            kwargs = json.loads(arguments or "{}")
        except json.JSONDecodeError as e:
            return f"Error: arguments are not valid JSON ({e}): {arguments[:500]}"
        if not isinstance(kwargs, dict):
            return "Error: arguments must be a JSON object."
        try:
            return str(getattr(self, f"_{name}")(**kwargs))
        except (ToolError, ValueError, OSError) as e:
            return f"Error: {e}"
        except TypeError as e:
            return f"Error: wrong arguments for {name}: {e}"

    def _models(self) -> str:
        return models_text(self.swarm)

    def _start_agent(self, task: str, model: str = "", mode: str = "read", workdir: str = "", effort: str = "") -> str:
        if not task.strip():
            raise ToolError("Give the agent its task.")
        if mode not in MODE_TOOLS:
            raise ToolError(f"The mode is one of {', '.join(MODE_TOOLS)}, not {mode}.")
        if model and model not in self.swarm.models:
            raise ToolError(f"There is no model {model}: models lists them.")
        where = Path(workdir or self.workdir).expanduser().resolve()
        if not where.is_dir():
            raise ToolError(f"The working directory {where} does not exist.")
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        agent = secrets.token_hex(4)
        task_file = self.directory / f"{agent}.task"
        task_file.write_text(task)
        task_file.chmod(0o600)
        command = [
            *self.run_command, "--config", str(self.config_file), "--json", "-m", mode, "-C", str(where),
            "-f", str(task_file), *(["--model", model] if model else []), *(["--effort", effort] if effort else []),
        ]  # fmt: skip
        output = self.directory / f"{agent}.json"
        log = self.directory / f"{agent}.log"
        with open(output, "wb") as out, open(log, "wb") as err:
            process = subprocess.Popen(
                command, stdout=out, stderr=err, stdin=subprocess.DEVNULL, start_new_session=True
            )
        about = {"id": agent, "pid": process.pid, "model": model or "default", "mode": mode, "workdir": str(where),
                 "started": time.time(), "task": task[:200]}  # fmt: skip
        (self.directory / f"{agent}.agent").write_text(json.dumps(about))
        return f"Started agent {agent} on {about['model']}, mode {mode}, in {where}. agent_status shows it."

    def _agent_status(self, ids: list[str] | None = None, wait: float = 0) -> str:
        chosen = [str(agent) for agent in ids or []] or sorted(
            (path.stem for path in self.directory.glob("*.agent")), key=lambda name: self.started(name)
        )
        if not chosen:
            return "You started no agent."
        deadline = time.time() + min(max(float(wait), 0.0), WAIT_MAX)
        while time.time() < deadline and any(self.state(agent)["status"] == "running" for agent in chosen):
            time.sleep(POLL)
        return "\n\n".join(self.describe(agent) for agent in chosen)

    def _stop_agent(self, id: str) -> str:  # noqa: A002  the name the model sees
        about = self.about(id)
        if self.state(id)["status"] != "running":
            return f"Agent {id} is over already."
        try:
            os.killpg(int(about["pid"]), signal.SIGTERM)
        except ProcessLookupError:
            pass
        (self.directory / f"{id}.stopped").touch()
        return f"Agent {id} stops: its transcript stays."

    def about(self, agent: str) -> dict[str, Any]:
        """Return what was started as agent `agent`."""
        try:
            return dict(json.loads((self.directory / f"{agent}.agent").read_text()))
        except (OSError, ValueError) as e:
            raise ToolError(f"There is no agent {agent} of yours.") from e

    def started(self, agent: str) -> float:
        """Return when agent `agent` started, 0 when it is unknown."""
        try:
            return float(self.about(agent)["started"])
        except (ToolError, KeyError, ValueError):
            return 0.0

    def state(self, agent: str) -> dict[str, Any]:
        """Return the state of agent `agent`: running while its process lives, else its result, as `run --json`
        printed it.
        """
        about = self.about(agent)
        if alive(int(about["pid"])):
            return {"status": "running"}
        try:
            result = json.loads((self.directory / f"{agent}.json").read_text())
        except (OSError, ValueError):
            result = {}
        if (self.directory / f"{agent}.stopped").exists():
            return {**result, "status": "stopped"}
        if not result:
            log = (self.directory / f"{agent}.log").read_text(errors="replace").strip().splitlines()
            return {"status": "failed", "final": log[-1] if log else "it ended with no report"}
        return result

    def describe(self, agent: str) -> str:
        """Return agent `agent` as agent_status shows it: running, or its report."""
        about = self.about(agent)
        found = self.state(agent)
        head = f"Agent {agent} on {found.get('model') or about['model']}, mode {about['mode']}, in {about['workdir']}"
        if found["status"] == "running":
            minutes = (time.time() - float(about["started"])) / 60
            return f"{head}: running for {minutes:.0f} minutes. Task: {about['task']}"
        files = ", ".join(found.get("files_changed") or []) or "none"
        cost = f", ${float(found['cost_usd']):.3f}" if found.get("cost_usd") else ""
        run = f", run {found['id']}" if found.get("id") else ""
        return f"{head}: {found['status']}{run}{cost}. Files changed: {files}.\n{found.get('final') or ''}".rstrip()


def alive(pid: int) -> bool:
    """Return whether process `pid` still runs: not a zombie of ours, which is reaped here."""
    try:
        done, _ = os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:  # not ours: another server started it
        done = 0
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True
    return done == 0


def models_text(config: Config) -> str:
    """Return the models of the swarm, a line each: where each runs, and what it costs."""
    lines = []
    for model in config.models.values():
        if isinstance(model, LocalModel) and model.kind == "chat":
            hosts = ", ".join(model.hosts)
            lines.append(f"- {model.name} (local, free, family {model.family}): starts on a free GPU of {hosts}")
        elif isinstance(model, CernModel):
            why = ready(config.cern, model)
            state = f", unusable now: {why}" if why else ""
            lines.append(f"- {model.name} (CERN AI Gateway, free, family {model.family}{state})")
        elif isinstance(model, ClaudeModel):
            lines.append(
                f"- {model.name} (Claude, ${model.input_usd:g} and ${model.output_usd:g} per million tokens in and out)"
            )
    default = config.agent.models[0] if config.agent.models else "none"
    return "\n".join([*lines, f"The default of an agent: {default}."])
