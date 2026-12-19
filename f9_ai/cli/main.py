"""Command line entry point `f9-ai`."""

import argparse
import dataclasses
import datetime as dt
import json
import logging
import os
import signal
import socket
import sys
from pathlib import Path
from types import FrameType
from typing import Any

import yaml

from f9_ai.agents.agent import Agent, AgentConfig, system_prompt
from f9_ai.agents.claude import ClaudeModel, ClaudeSession
from f9_ai.agents.model import ChatModel, ModelClient
from f9_ai.agents.runs import Run, RunStore
from f9_ai.agents.tools import MODE_TOOLS
from f9_ai.cern import cli as cern_commands
from f9_ai.cern.gateway import CernClient, CernModel
from f9_ai.cli import benchmark as benchmark_commands
from f9_ai.cli import chat as chat_commands
from f9_ai.cli import code as code_commands
from f9_ai.cli import complain as complain_commands
from f9_ai.cli import daemon as daemon_commands
from f9_ai.cli import knowledge as knowledge_commands
from f9_ai.cli import master as master_commands
from f9_ai.cli import swarm as commands
from f9_ai.cli import tool_list
from f9_ai.compute.hosts import Host, HostUnavailable, LocalModel, Server, choose_server, host_report, probe_all
from f9_ai.config import Config, Model, check_effort, config_path, load_config
from f9_ai.gitlab import gitlab_tools
from f9_ai.log import logger, setup_logging
from f9_ai.swarm.allocations import taken_out, why_out
from f9_ai.swarm.board import client_name
from f9_ai.swarm.cds import cds_tools
from f9_ai.swarm.client import HubError
from f9_ai.swarm.copies import CopyError
from f9_ai.swarm.endpoint import EndpointClient, endpoint_of
from f9_ai.swarm.indico import indico_tools
from f9_ai.swarm.link import DaemonLink, LinkedClient, token_path
from f9_ai.swarm.mcp import BoardServer, Session
from f9_ai.swarm.resources import AssistantTools, ResourceTools, atlas_tools, user_client
from f9_ai.swarm.runner import claude_login

EPILOG = """examples:
  f9-ai run "Summarise what src/foo.py does"                   read-only (default mode)
  f9-ai run -m write -C ~/proj "Add docstrings to utils.py"
  f9-ai run -m full -C ~/proj -f task.md                       may also run bash commands
  f9-ai run -m none "Explain the difference between X and Y"
  f9-ai run --resume 20261104-1102 "Now also add type hints"
  f9-ai run --model claude-haiku-5.5 "Review the diff of this branch"  run on a Claude model instead
  f9-ai run --model cern-glm-5.3-flash "Explain fit.py"        or on the CERN AI Gateway, see `f9-ai cern`
  f9-ai runs                                                   your recent runs
  f9-ai hosts                                                  which GPU hosts are up, free or busy
  f9-ai check                                                  full report: GPU use, who uses it, who is logged in
  f9-ai server start PC                                        start the servers of PC, a pc of hosts, and print their URLs
  f9-ai benchmark MODEL [MODEL ...]                            measure models on free GPU pcs and print a table
  f9-ai complain --pc 12                                       keep F9 AI off pc12's GPU for 30 minutes from now
  f9-ai code add https://gitlab.cern.ch/GROUP/REPO             add a repository to the code base, which agents read
  f9-ai list-all-tools                                         every tool of the agents, as their models see it
  f9-ai list-all-mcp-tools                                     every tool of F9 AI's MCP servers, as Claude gets it
  f9-ai board                                                  your link to F9 AI's website, where subforums open
  f9-ai status --swarm NAME                                    the state of a subforum: goal, spend, tasks, inbox
  f9-ai talk NAME "Look at the pT cut first"                   message the Admin of a subforum that allows it

`run` prints the final report to stdout (or a JSON object with --json), progress to stderr.
Exit codes of `run`: 0 done, 1 error, 2 turn limit reached, 130 interrupted."""

RESULT_FIELDS = (
    "id", "status", "host", "model", "mode", "workdir", "turns", "tool_calls", "files_changed", "elapsed_s", "cost_usd",
)  # fmt: skip
OVERRIDES = ("max_turns", "max_tokens")  # flags that override the agent config
# The subforum commands: they read a subforum, and talk to its Admin; a subforum opens and is steered on the website.
SWARM_COMMANDS = {
    "status", "board", "tasks", "agents", "diff", "read", "search", "inbox", "brief", "report", "talk",
}  # fmt: skip


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser of `f9-ai`."""
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", help="YAML config (default: $F9_AI_CONFIG, then config.yaml in the repo)")
    common.add_argument("-v", "--verbose", action="store_true", help="stream the model output to stderr")
    common.add_argument("-q", "--quiet", action="store_true", help="print only warnings and errors to stderr")
    parser = argparse.ArgumentParser(
        prog="f9-ai",
        description="F9 AI: agents on the models of the F9 GPU pcs, Claude and the CERN AI Gateway, the group's "
        "sources, and swarms of agents for a goal.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subcommands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    run = subcommands.add_parser("run", parents=[common], help="run one agent on a task and print its report")
    run.add_argument("task", nargs="?", help="task text, '-' reads it from stdin")
    run.add_argument("-f", "--task-file", help="read the task from a file, combined with TASK if both are given")
    run.add_argument("-m", "--mode", choices=list(MODE_TOOLS), help="tool permissions (default: from the config)")
    run.add_argument("-C", "--workdir", help="working directory of the tools (default: cwd)")
    run.add_argument("--resume", metavar="RUN", help="continue a run, given by id, id prefix or path")
    run.add_argument("--model", help="model of the run, a name from the config (default: agent.models)")
    run.add_argument("--host", help="run on this host only (default: the best available one)")
    run.add_argument("--max-turns", type=int, help="max model turns per run")
    run.add_argument("--max-tokens", type=int, help="max output tokens per turn")
    run.add_argument(
        "--effort",
        help="reasoning effort, one of the model's: low to max on Claude, those of its config on a local or CERN "
        "model (default: the model's)",
    )
    run.add_argument("--allow-outside", action="store_true", help="allow edits outside the working directory")
    run.add_argument("--no-guard", action="store_true", help="disable the bash command guard")
    run.add_argument("--json", action="store_true", help="print the result as JSON")

    mcp = subcommands.add_parser(
        "mcp",
        parents=[common],
        help="serve F9 AI's models and shared sources to your own Claude Code, as an MCP server over stdio",
    )
    mcp.add_argument("-C", "--workdir", help="the default working directory of the agents it starts (default: cwd)")
    subcommands.add_parser("runs", parents=[common], help="list your recent runs")
    subcommands.add_parser("hosts", parents=[common], help="show the state of every host, one line each")
    check = subcommands.add_parser(
        "check", parents=[common], help="report GPU use, its users and the servers of every host"
    )
    check.add_argument("--json", action="store_true", help="print the report as JSON")
    server = subcommands.add_parser("server", parents=[common], help="start or stop the model servers of a host")
    server.add_argument("action", choices=["start", "stop"])
    server.add_argument("host", help="a host name from the config")
    server.add_argument("--model", help="only the server of this model (default: every model of the host)")
    commands.add_commands(subcommands, common)
    chat_commands.add_commands(subcommands, common)
    cern_commands.add_commands(subcommands, common)
    daemon_commands.add_commands(subcommands, common)
    knowledge_commands.add_commands(subcommands, common)
    master_commands.add_commands(subcommands, common)
    complain_commands.add_commands(subcommands, common)
    code_commands.add_commands(subcommands, common)
    tool_list.add_commands(subcommands, common)
    benchmark_commands.add_commands(subcommands, common)
    return parser


def show_hosts(hosts: list[Host]) -> None:
    """Print one line per host: its ssh name, the tunnel and what the probe found."""
    for host, state in zip(hosts, probe_all(hosts), strict=True):
        models = ",".join(host.servers)
        sys.stdout.write(
            f"{host.name:<6} {host.config.ssh:<15} {models:<20} {state.describe(host.settings.max_gpu_used_mib)}\n"
        )


def check_hosts(hosts: list[Host], as_json: bool) -> None:
    """Print a full report of every host: the server, GPU use, who uses the GPU and who is logged in."""
    states = probe_all(hosts)
    if as_json:
        sys.stdout.write(f"{json.dumps(host_report(hosts, states), indent=1)}\n")
        return
    sys.stdout.write(f"GPU hosts at {dt.datetime.now().astimezone():%Y-%m-%d %H:%M:%S %Z}\n")
    for host, state in zip(hosts, states, strict=True):
        tunnels = []
        for server in host.servers.values():
            running = server.tunnel.running()
            if running:
                tunnels.append(f"{server.name} on local port {running[1]}")
        tunnel = f", tunnel to {', '.join(tunnels)}" if tunnels else ""
        sys.stdout.write(f"\n{host.name} ({host.config.ssh}{tunnel})\n")
        for line in state.details(host.models, host.settings.max_gpu_used_mib):
            sys.stdout.write(f"  {line}\n")


def list_runs(store: RunStore, limit: int = 20) -> None:
    """Print the most recent runs, oldest first."""
    for run in store.recent(limit):
        first_line = run.task.splitlines()[0][:60] if run.task else ""
        sys.stdout.write(
            f"{run.id:<42} {run.status:<12} {run.host:<6} {run.model:<10} {run.mode:<5} turns={run.turns:<3} {first_line}\n"
        )


def find_host(hosts: list[Host], name: str) -> Host:
    """Return the host called `name`."""
    for host in hosts:
        if host.name == name:
            return host
    names = []
    for host in hosts:
        names.append(host.name)
    raise ValueError(f"Host '{name}' is not in the config, which has {', '.join(names)}.")


def host_servers(host: Host, model: str | None) -> list[Server]:
    """Return the servers of `host`, or only that of `model`."""
    if model is None:
        return list(host.servers.values())
    if model not in host.servers:
        raise ValueError(f"Host {host.name} does not serve {model}, it serves {', '.join(host.servers) or 'nothing'}.")
    return [host.servers[model]]


def read_task(args: argparse.Namespace) -> str:
    """Return the task text from the task file, stdin or the positional argument."""
    parts = []
    if args.task_file:
        parts.append(Path(args.task_file).read_text().strip())
    if args.task == "-":
        parts.append(sys.stdin.read().strip())
    elif args.task:
        parts.append(args.task.strip())
    return "\n\n".join(parts).strip()


def prepare_run(args: argparse.Namespace, task: str, store: RunStore, default_mode: str) -> Run:
    """Start a new run for `task`, or append `task` to the run being resumed."""
    if args.resume is None:
        mode = args.mode or default_mode
        workdir = Path(args.workdir or os.getcwd()).expanduser().resolve()
        if not workdir.is_dir():
            raise ValueError(f"Working directory {workdir} does not exist.")
        return Run.new(task, mode, workdir, system_prompt(workdir, mode))
    run = store.load(args.resume)
    mode = args.mode or run.mode
    workdir = Path(args.workdir or run.workdir).expanduser().resolve()
    if mode != run.mode or str(workdir) != run.workdir:
        run.messages[0] = {"role": "system", "content": system_prompt(workdir, mode)}
    run.messages.append({"role": "user", "content": task})
    run.mode = mode
    run.workdir = str(workdir)
    run.status = "running"
    return run


def agent_config(args: argparse.Namespace, base: AgentConfig) -> AgentConfig:
    """Return `base` with the values given on the command line."""
    changes = {}
    for name in OVERRIDES:
        value = getattr(args, name)
        if value is not None:
            changes[name] = value
    return dataclasses.replace(base, **changes)


def _interrupt(signum: int, frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def run_models(args: argparse.Namespace, config: Config, resumed: Run | None) -> list[Model]:
    """Return the models to try for a run: the one asked for, the one a resumed run used, or `agent.models`.

    Claude models cost money, and CERN models need eduVPN: a run uses one only when it is named with --model.
    """
    if args.model:
        return [config.model(args.model)]
    if resumed is not None:
        return [config.model(resumed.model)]
    if not config.agent.models:
        raise ValueError("agent.models of the config is empty: name a model with --model.")
    models: list[Model] = []
    for name in config.agent.models:
        models.append(config.model(name))
    return models


def execute(
    run: Run,
    models: list[Model],
    hosts: list[Host],
    store: RunStore,
    config: Config,
    settings: AgentConfig,
    args: argparse.Namespace,
    endpoint: dict[str, Any] | None = None,
) -> str:
    """Run the agent of `run` on the first of `models` that can serve, and return its report: a local or CERN model
    through your runner's `endpoint`, when it serves one, in your fair share and from the whole pool, on the pc you
    name if you do, under the masters' allocations, else directly; Claude on your own login.
    """
    first = models[0]
    if isinstance(first, ClaudeModel):
        run.host = "claude"
        run.model = first.name
        store.save(run)
        logger.info(f"run {run.id}  model={first.name}  mode={run.mode}  workdir={run.workdir}")
        return ClaudeSession(config.claude, first, args.effort or first.effort).execute(run, store)
    client: ChatModel
    if endpoint is not None:
        run.host = "pool"
        run.model = first.name
        effort = args.effort or first.effort
        client = EndpointClient(endpoint, first, settings.max_tokens, effort, settings.request_timeout, args.host or "")
    elif isinstance(first, CernModel):
        run.host = "cern"
        run.model = first.name
        client = CernClient(config.cern, first, settings.max_tokens, args.effort or first.effort)
    else:
        reasons = []
        server = None
        for candidate in models:
            if not isinstance(candidate, LocalModel):
                continue
            try:
                server = choose_server(hosts, candidate, run, store)
                break
            except HostUnavailable as e:
                logger.info(f"{candidate.name}: {e}")
                reasons.append(str(e))
        if server is None:
            raise HostUnavailable(" ".join(reasons))
        effort = args.effort or server.model.effort
        client = ModelClient(server, settings.max_tokens, effort, settings.request_timeout)
    tools_config = dataclasses.replace(config.tools, guard=False) if args.no_guard else config.tools
    # The shared sources too, the knowledge base and arXiv when you are logged in, and ATLAS Search when you added it.
    tools = ResourceTools(
        Path(run.workdir), run.mode, tools_config, user_client(config), atlas_tools(config), args.allow_outside
    )
    tools.indico = indico_tools(config.indico, config.cern.private())  # yours, with your own token
    tools.gitlab = gitlab_tools(config.gitlab, config.cern.private())  # yours too, read only
    tools.cds = cds_tools(config.cds, config.cern)  # yours, with the ticket of your CERN account
    logger.info(f"run {run.id}  host={run.host}  model={run.model}  mode={run.mode}  workdir={run.workdir}")
    return Agent(run, client, tools, store, settings).execute()


def cmd_run(args: argparse.Namespace, config: Config, parser: argparse.ArgumentParser) -> int:
    """Run one agent on the task of `args` and print its report."""
    settings = agent_config(args, config.agent)
    store = RunStore(config.state_dir / "runs")
    hosts = config.make_hosts()
    task = read_task(args)
    if not task:
        parser.error("no task given")
    try:
        run = prepare_run(args, task, store, settings.mode)
        models = run_models(args, config, run if args.resume else None)
        check_effort(args.effort, [model.name for model in models], config.models, "run")
        if isinstance(models[0], ClaudeModel) and args.resume:
            raise ValueError("A run on a Claude model cannot be resumed, start a new one.")
        run.client = socket.gethostname()  # with the pid, tells a run whose process died
        run.pid = os.getpid()
        candidates = [find_host(hosts, args.host)] if args.host else hosts
        if args.host and not isinstance(models[0], LocalModel):
            raise ValueError("--host names a GPU pc, where a local model runs.")
        endpoint = endpoint_of(config)  # a run on a pc you name too: the masters' allocations hold for every run
        if config.daemon.login_first and user_client(config) is None:
            raise ValueError(chat_commands.LOG_IN)
        claude = isinstance(models[0], ClaudeModel)  # on your login, or whole on a pledge: no endpoint
        if config.daemon.login_first and endpoint is None and not claude:
            raise ValueError(
                "Your runner shares F9 AI's models with your runs, and it does not run here: start it with "
                "`f9-ai runner start`."
            )
    except ValueError as e:
        parser.error(str(e))

    signal.signal(signal.SIGTERM, _interrupt)
    if claude and claude_login(config.claude.command) is not None:
        # No Claude login of yours here: the agent runs whole on a pledge of the model, as a board's agent does.
        client = user_client(config)
        if client is None:
            parser.error(chat_commands.LOG_IN)
        try:
            return chat_commands.pool_run(config, client, run, models[0], args.effort, args.json)
        except (HubError, CopyError) as e:
            logger.error(f"Run failed: {e}")
            return 1
    try:
        final = execute(run, models, candidates, store, config, settings, args, endpoint)
    except KeyboardInterrupt:
        run.status = "interrupted"
        store.save(run)
        logger.warning(f"Interrupted, transcript saved to {store.directory / run.id}.json")
        return 130
    except Exception as e:  # noqa: BLE001  the transcript is saved whatever failed
        run.status = "error"
        run.error = f"{type(e).__name__}: {e}"
        store.save(run)
        logger.error(f"Run failed: {run.error}")
        return 1

    changed = f", files changed: {', '.join(run.files_changed)}" if run.files_changed else ""
    logger.info(
        f"{run.status}: run {run.id} on {run.host}, {run.turns} turns, {run.tool_calls} tool calls, {run.elapsed_s:.0f}s{changed}"
    )
    if args.json:
        result = {}
        for name in RESULT_FIELDS:
            result[name] = getattr(run, name)
        result["final"] = final
        sys.stdout.write(f"{json.dumps(result, indent=1, ensure_ascii=False)}\n")
    else:
        sys.stdout.write(f"{final}\n")
    return 0 if run.status == "done" else 2


def cmd_server(args: argparse.Namespace, config: Config, parser: argparse.ArgumentParser) -> int:
    """Start or stop the model servers of a host: none of a model the host is out of now, by the masters'
    allocations, as the daemon says.
    """
    try:
        servers = host_servers(find_host(config.make_hosts(), args.host), args.model)
    except ValueError as e:
        parser.error(str(e))
    found: dict[str, Any] = {}  # the pcs out of models now
    if args.action == "start":
        client = user_client(config)
        if client is not None:
            try:
                found = client.get("/api/out")
            except HubError as e:
                parser.error(f"The F9 AI daemon says which pcs are out of models now, and does not answer: {e}")
        elif config.daemon.login_first:
            parser.error(f"{chat_commands.LOG_IN} The F9 AI daemon says which pcs are out of models now.")
    failed = False
    for server in servers:
        if args.action == "start" and taken_out(found.get("out") or {}, server.host.name, server.name):
            logger.error(
                f"{server.host.name} {server.name}: not started: {why_out(found, server.host.name, server.name)}"
            )
            failed = True
            continue
        try:
            if args.action == "start":
                server.ensure()
                sys.stdout.write(f"{server.host.name} {server.name}: {server.root}\n")
            else:
                sys.stdout.write(f"{server.host.name} {server.name}: {server.stop()}\n")
        except HostUnavailable as e:
            logger.error(str(e))
            failed = True
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    """Run `f9-ai` and return its exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.quiet:
        setup_logging(logging.WARNING)
    elif args.verbose:
        setup_logging(logging.DEBUG)
    else:
        setup_logging(logging.INFO)

    path = config_path(args.config)
    try:
        config = load_config(path)
    except (OSError, ValueError, yaml.YAMLError) as e:
        parser.error(f"bad config {path}: {e}")
    if args.command in SWARM_COMMANDS:
        try:
            if args.command == "talk":
                return commands.talk(args, config)
            if args.command == "board":
                return commands.board(config)
            if args.command == "report" and args.swarm is None and not commands.has_current(config):
                return commands.last_report(config)
            directory = commands.find_swarm(config, args.swarm)
            if args.command == "status":
                return commands.status(config, directory)
            if args.command == "report":
                return commands.report(config, directory)
            return commands.show(args, config, directory)
        except HubError as e:
            logger.error(str(e))
            return 1
    if args.command == "cern":
        return cern_commands.main(args, config)
    if args.command == "knowledge":
        return knowledge_commands.main(args, config)
    if args.command == "master":
        return master_commands.main(args, config)
    if args.command == "complain":
        return complain_commands.main(args, config)
    if args.command == "code":
        return code_commands.main(args, config)
    if args.command == "list-all-tools":
        return tool_list.main(args, config)
    if args.command == "list-all-mcp-tools":
        return tool_list.mcp_main(args, config)
    if args.command in ("login", "daemon", "runner"):
        return daemon_commands.main(args, config, path.resolve())
    if args.command == "run":
        return cmd_run(args, config, parser)
    if args.command == "chat":
        try:
            return chat_commands.chat(args, config, path.resolve())
        except (ValueError, EOFError) as e:
            parser.error(str(e))
    if args.command == "endpoint":
        try:
            return chat_commands.endpoint(args, config)
        except ValueError as e:
            sys.stderr.write(f"{e}\n")
            return 1
    if args.command == "mcp":
        # Answers from the start, logged in or not: it opens its tunnel at the first call, and again once it broke.
        client = LinkedClient(DaemonLink.of(config), token_path(config))
        workdir = Path(args.workdir).expanduser().resolve() if args.workdir else None
        tools = AssistantTools(config, path.resolve(), client, atlas_tools(config), workdir)
        tools.indico = indico_tools(config.indico, config.cern.private())  # your own Indico API token
        tools.gitlab = gitlab_tools(config.gitlab, config.cern.private())  # your own GitLab token, read only
        tools.cds = cds_tools(config.cds, config.cern)  # the ticket of your own CERN account
        server = BoardServer(tools, parallel=True)  # its tools hold no order: a search need not wait for a hire
        tools.roots = server.roots  # VS Code's workspace folders, for the agents' default folder
        tools.asker = lambda: client_name(server.client_name)  # what starts the agents, for the front page
        tools.cancelled = server.cancelled  # a wait for agents ends once its call is cancelled
        server.session = Session(client)  # the daemon hears of it, for the front page
        server.serve(sys.stdin, sys.stdout)
        return 0
    if args.command == "server":
        return cmd_server(args, config, parser)
    if args.command == "benchmark":
        try:
            return benchmark_commands.main(args, config)
        except ValueError as e:
            parser.error(str(e))
    if args.command == "runs":
        list_runs(RunStore(config.state_dir / "runs"))
    elif args.command == "hosts":
        show_hosts(config.make_hosts())
    elif args.command == "check":
        check_hosts(config.make_hosts(), args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
