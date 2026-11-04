"""Command line entry point `local-agent`."""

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

import yaml

from local_agents.agent import Agent, AgentConfig, system_prompt
from local_agents.config import config_path, load_config
from local_agents.hosts import Host, HostUnavailable, choose_host, host_report, probe_all
from local_agents.log import logger, setup_logging
from local_agents.model import ModelClient
from local_agents.monitor import Monitor
from local_agents.runs import Run, RunStore
from local_agents.tools import MODE_TOOLS, Tools

EPILOG = """examples:
  local-agent "Summarise what src/foo.py does"               read-only (default mode)
  local-agent -m write -C ~/proj "Add docstrings to utils.py"
  local-agent -m full -C ~/proj -f task.md                    may also run bash commands
  local-agent -m none "Explain the difference between X and Y"
  local-agent --resume 20261104-1102 "Now also add type hints"
  local-agent --hosts                                         which GPU hosts are up, free or busy
  local-agent --check                                         full report: GPU use, who uses it, who is logged in
  local-agent --monitor                                       live web page of the hosts and your runs
  local-agent --start pc13                                    start the server there and print its URL

The final report goes to stdout (or a JSON object with --json), progress to stderr.
Exit codes: 0 done, 1 error, 2 turn limit reached, 130 interrupted."""

RESULT_FIELDS = ("id", "status", "host", "mode", "workdir", "turns", "tool_calls", "files_changed", "elapsed_s")
OVERRIDES = ("max_turns", "max_tokens", "effort", "temperature")  # flags that override the agent config


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser of `local-agent`."""
    parser = argparse.ArgumentParser(
        prog="local-agent",
        description="Run a locally served model as a tool-using agent on the first free GPU host.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("task", nargs="?", help="task text, '-' reads it from stdin")
    parser.add_argument("-f", "--task-file", help="read the task from a file, combined with TASK if both are given")
    parser.add_argument("-m", "--mode", choices=list(MODE_TOOLS), help="tool permissions (default: from the config)")
    parser.add_argument("-C", "--workdir", help="working directory of the tools (default: cwd)")
    parser.add_argument("--resume", metavar="RUN", help="continue a run, given by id, id prefix or path")
    parser.add_argument("--host", help="run on this host only (default: the best available one)")
    # --max-steps is the old name, kept for scripts and other assistants that still use it.
    parser.add_argument("--max-turns", "--max-steps", dest="max_turns", type=int, help="max model turns per run")
    parser.add_argument("--max-tokens", type=int, help="max output tokens per turn")
    parser.add_argument(
        "--effort", help="reasoning effort for the chat template: low, medium, high (default: from the config)"
    )
    parser.add_argument("--temperature", type=float, help="sampling temperature")
    parser.add_argument("--allow-outside", action="store_true", help="allow edits outside the working directory")
    parser.add_argument("--no-guard", action="store_true", help="disable the bash command guard")
    parser.add_argument("--json", action="store_true", help="print JSON instead of text, for a run or --check")
    parser.add_argument("-v", "--verbose", action="store_true", help="stream the model output to stderr")
    parser.add_argument("-q", "--quiet", action="store_true", help="print only warnings and errors to stderr")
    parser.add_argument("--config", help="YAML config (default: $LOCAL_AGENT_CONFIG, then config.yaml in the repo)")
    parser.add_argument("--list", action="store_true", help="list your recent runs and exit")
    parser.add_argument("--hosts", action="store_true", help="show the state of every host, one line each, and exit")
    parser.add_argument("--check", action="store_true", help="report GPU use, its users and the server on every host")
    parser.add_argument("--monitor", action="store_true", help="serve a live web page of the hosts and your runs")
    parser.add_argument("--start", metavar="HOST", help="start the model server on HOST, print its URL and exit")
    parser.add_argument("--stop", metavar="HOST", help="stop the model server you started on HOST and exit")
    return parser


def show_hosts(hosts: list[Host]) -> None:
    """Print one line per host: its ssh name, the tunnel and what the probe found."""
    for host, state in zip(hosts, probe_all(hosts), strict=True):
        running = host.tunnel.running()
        tunnel = f"tunnel :{running[1]}" if running else "no tunnel"
        sys.stdout.write(
            f"{host.name:<8} {host.config.ssh:<16} {tunnel:<15} {state.describe(host.server.max_gpu_used_mib)}\n"
        )


def check_hosts(hosts: list[Host], as_json: bool) -> None:
    """Print a full report of every host: the server, GPU use, who uses the GPU and who is logged in."""
    states = probe_all(hosts)
    if as_json:
        sys.stdout.write(f"{json.dumps(host_report(hosts, states), indent=1)}\n")
        return
    sys.stdout.write(f"GPU hosts at {dt.datetime.now().astimezone():%Y-%m-%d %H:%M:%S %Z}\n")
    for host, state in zip(hosts, states, strict=True):
        running = host.tunnel.running()
        tunnel = f", tunnel on local port {running[1]}" if running else ""
        sys.stdout.write(f"\n{host.name} ({host.config.ssh}{tunnel})\n")
        for line in state.details(host.server.max_gpu_used_mib):
            sys.stdout.write(f"  {line}\n")


def list_runs(store: RunStore, limit: int = 20) -> None:
    """Print the most recent runs, oldest first."""
    for run in store.recent(limit):
        first_line = run.task.splitlines()[0][:60] if run.task else ""
        sys.stdout.write(
            f"{run.id:<42} {run.status:<12} {run.host:<6} {run.mode:<5} turns={run.turns:<3} {first_line}\n"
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


def main(argv: list[str] | None = None) -> int:
    """Run `local-agent` and return its exit code."""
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
        settings = agent_config(args, config.agent)
    except (OSError, ValueError, yaml.YAMLError) as e:
        parser.error(f"bad config {path}: {e}")
    hosts = []
    for host_config in config.hosts:
        hosts.append(Host(host_config, config.ssh_options, config.state_dir))
    store = RunStore(config.state_dir / "runs")

    if args.hosts:
        show_hosts(hosts)
        return 0
    if args.check:
        check_hosts(hosts, args.json)
        return 0
    if args.monitor:
        try:
            Monitor(hosts, store, config.monitor).serve()
        except KeyboardInterrupt:
            pass  # Ctrl-C is how the monitor is meant to stop
        return 0
    if args.list:
        list_runs(store)
        return 0
    if args.start or args.stop:
        try:
            host = find_host(hosts, args.start or args.stop)
        except ValueError as e:
            parser.error(str(e))
        try:
            if args.start:
                host.ensure()
                sys.stdout.write(f"{host.name}: {host.root}\n")
            else:
                sys.stdout.write(f"{host.name}: {host.stop()}\n")
        except HostUnavailable as e:
            logger.error(str(e))
            return 1
        return 0

    task = read_task(args)
    if not task:
        parser.error("no task given")
    try:
        run = prepare_run(args, task, store, settings.mode)
        run.client = socket.gethostname()  # with the pid, lets the monitor spot a run whose process died
        run.pid = os.getpid()
        candidates = [find_host(hosts, args.host)] if args.host else hosts
    except ValueError as e:
        parser.error(str(e))
    tools_config = dataclasses.replace(config.tools, guard=False) if args.no_guard else config.tools

    signal.signal(signal.SIGTERM, _interrupt)
    try:
        host = choose_host(candidates, preferred=run.host or None)
        run.host = host.name
        model = ModelClient(host, settings.max_tokens, settings.effort, settings.temperature, settings.request_timeout)
        run.model = model.model
        tools = Tools(Path(run.workdir), run.mode, tools_config, args.allow_outside)
        logger.info(f"run {run.id}  host={host.name}  mode={run.mode}  workdir={run.workdir}")
        final = Agent(run, model, tools, store, settings).execute()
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
