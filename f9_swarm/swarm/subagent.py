"""The process of a user's subagent, on the runner the daemon's pool picked for it, by its whole pledge:

    python -m f9_swarm.swarm.subagent AGENT MODEL MODE FOLDER EFFORT

with its token and the URL of the API in its environment, as every process of a runner has them, and its task
there too, which other users do not see, as they would its arguments. A dash stands for no folder, or no effort.

It runs the agent as `f9-swarm run` does, on the runner's resources: a local model on the GPU pcs, a CERN one on
the runner's key, Claude on the runner's login; or, when the daemon says so, its model through the runner's endpoint,
from the pledges of others, for an agent with files on a model that its user's own pledge lacks. Its tools are those of its mode in its folder, and the shared sources
with its own token: the knowledge base and arXiv, and ATLAS Search when the runner's user added it. Its report goes to
the daemon, where its user reads it.
"""

import json
import logging
import os
import socket
import sys
import tempfile
from pathlib import Path

from f9_swarm.agents.agent import Agent, system_prompt
from f9_swarm.agents.claude import ClaudeModel, ClaudeSession, SessionOptions
from f9_swarm.agents.model import ChatModel, ModelClient
from f9_swarm.agents.runs import Run, RunStore
from f9_swarm.atlas.search import SERVER, claude_server
from f9_swarm.cern.gateway import CernClient, CernModel
from f9_swarm.compute.hosts import HostUnavailable, LocalModel, choose_server
from f9_swarm.config import Config, config_path, load_config
from f9_swarm.log import logger, setup_logging
from f9_swarm.swarm.client import API_VARIABLE, HubClient, HubError
from f9_swarm.swarm.endpoint import EndpointClient, endpoint_of, use_endpoint
from f9_swarm.swarm.resources import SOURCE_SPECS, ResourceTools, atlas_tools
from f9_swarm.swarm.subagents import POOLED_VARIABLE, TASK_VARIABLE


def sources_config(config: Config, folder: Path) -> Path:
    """Write the MCP config of a Claude subagent, its owner's alone: the shared sources with its token, and ATLAS
    Search with the runner's user's token when they added it; return its file.
    """
    server = {
        "command": sys.executable,
        "args": ["-m", "f9_swarm.swarm.mcp", "sources"],
        "env": {name: os.environ[name] for name in ("F9_SWARM_TOKEN", API_VARIABLE)},
    }
    servers = {"f9-swarm": server}
    token = config.atlas.token(config.cern.private())
    if token is not None:
        servers[SERVER] = claude_server(config.atlas, token)
    path = folder / "subagent-mcp.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(json.dumps({"mcpServers": servers}))
    return path


def work(
    config: Config, client: HubClient, model_name: str, mode: str, folder: Path, effort: str | None, task: str
) -> tuple[Run, str]:
    """Run the agent, and return its run and its report."""
    store = RunStore(config.state_dir / "runs")
    run = Run.new(task, mode, folder, system_prompt(folder, mode))
    run.client = socket.gethostname()
    run.pid = os.getpid()
    model = config.model(model_name)
    endpoint = None
    if os.environ.get(POOLED_VARIABLE):
        endpoint = endpoint_of(config)
        if endpoint is None:
            raise HostUnavailable("the runner serves no endpoint, through which the pledges of others answer")
        if isinstance(model, ClaudeModel):
            use_endpoint(endpoint)
    if isinstance(model, ClaudeModel):
        run.host, run.model = "claude", model.name
        store.save(run)
        scratch = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
        allowed = [f"mcp__f9-swarm__{name}" for name in SOURCE_SPECS]
        if config.atlas.token(config.cern.private()) is not None:
            allowed += [f"mcp__{SERVER}__{name}" for name in config.atlas.tools]
        options = SessionOptions(
            mcp_config=sources_config(config, scratch), mcp_tools=allowed, write_dirs=[str(scratch)]
        )
        return run, ClaudeSession(config.claude, model, effort or model.effort, options).execute(run, store)
    chat: ChatModel
    if endpoint is not None:
        run.host, run.model = "pool", model.name
        chat = EndpointClient(
            endpoint, model, config.agent.max_tokens, effort or model.effort, config.agent.request_timeout
        )
    elif isinstance(model, CernModel):
        run.host, run.model = "cern", model.name
        chat = CernClient(config.cern, model, config.agent.max_tokens, effort or model.effort)
    elif isinstance(model, LocalModel):
        hosts = [host for host in config.make_hosts() if host.name not in config.swarm.skip_hosts]
        server = choose_server(hosts, model, run, store)
        chat = ModelClient(server, config.agent.max_tokens, effort or model.effort, config.agent.request_timeout)
    else:
        raise ValueError(f"{model_name} is no chat model.")
    tools = ResourceTools(folder, mode, config.tools, client, atlas_tools(config))
    return run, Agent(run, chat, tools, store, config.agent).execute()


def main(argv: list[str]) -> int:
    """Run the subagent of `argv`, and send its report to the daemon."""
    setup_logging(logging.INFO)
    agent, model_name, mode, workdir, effort = argv[:5]
    config = load_config(config_path(None))
    client = HubClient(0, os.environ["F9_SWARM_TOKEN"], base=os.environ[API_VARIABLE])
    folder = Path(workdir) if workdir != "-" else Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    run: Run | None = None
    try:
        run, final = work(
            config, client, model_name, mode, folder, None if effort == "-" else effort, os.environ[TASK_VARIABLE]
        )
        status = run.status
    except Exception as e:  # noqa: BLE001  its user hears of whatever failed
        logger.error(f"Subagent {agent} failed: {e}")
        status, final = "error", f"{type(e).__name__}: {e}"
    report = {
        "id": run.id if run is not None else "", "status": status, "model": model_name,
        "host": run.host if run is not None else "", "files_changed": run.files_changed if run is not None else [],
        "cost_usd": run.cost_usd if run is not None else 0.0, "final": final,
    }  # fmt: skip
    try:
        client.post("/api/subagents/report", report)
    except HubError as e:
        logger.error(f"The report of subagent {agent} did not reach the daemon: {e}")
        return 1
    return 0 if status == "done" else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
