"""Command line entry point `local-agent`."""

import argparse
import json
import logging
import os
import signal
import sys
from pathlib import Path
from types import FrameType

from local_agents.agent import Agent, system_prompt
from local_agents.endpoint import Endpoint
from local_agents.log import logger, setup_logging
from local_agents.model import ModelClient
from local_agents.runs import Run
from local_agents.settings import LOCAL_PORT, RUNS_DIR
from local_agents.tools import MODE_TOOLS, Tools

EPILOG = """examples:
  local-agent "Summarise what src/foo.py does"               read-only (default mode)
  local-agent -m write -C ~/proj "Add docstrings to utils.py"
  local-agent -m full -C ~/proj -f task.md                    may also run bash commands
  local-agent -m none "Explain the difference between X and Y"
  local-agent --resume 20261104-1102 "Now also add type hints"
  local-agent --list
  local-agent --tunnel status

The final report goes to stdout (or a JSON object with --json), progress to stderr.
Exit codes: 0 done, 1 error, 2 step limit reached, 130 interrupted."""

RESULT_FIELDS = ("id", "status", "mode", "workdir", "steps", "tool_calls", "files_changed", "elapsed_s", "final")


def build_parser() -> argparse.ArgumentParser:
    """Return the argument parser of `local-agent`."""
    parser = argparse.ArgumentParser(
        prog="local-agent",
        description="Run the locally served model as a tool-using agent.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("task", nargs="?", help="task text, '-' reads it from stdin")
    parser.add_argument("-f", "--task-file", help="read the task from a file, combined with TASK if both are given")
    parser.add_argument("-m", "--mode", choices=list(MODE_TOOLS), help="tool permissions (default: read)")
    parser.add_argument("-C", "--workdir", help="working directory of the tools (default: cwd)")
    parser.add_argument("--resume", metavar="RUN", help="continue a run, given by id, id prefix or path")
    parser.add_argument("--max-steps", type=int, default=40, help="max model turns (default: 40)")
    parser.add_argument("--max-tokens", type=int, default=32768, help="max output tokens per turn (default: 32768)")
    parser.add_argument("--effort", choices=["low", "medium", "high"], help="reasoning effort (default: server's)")
    parser.add_argument("--temperature", type=float, help="sampling temperature (default: server's)")
    parser.add_argument("--allow-outside", action="store_true", help="allow edits outside the working directory")
    parser.add_argument("--no-guard", action="store_true", help="disable the bash command guard")
    parser.add_argument("--base-url", help="talk to this server directly instead of through the ssh tunnel")
    parser.add_argument("--json", action="store_true", help="print a JSON result object instead of the report")
    parser.add_argument("-v", "--verbose", action="store_true", help="stream the model output to stderr")
    parser.add_argument("-q", "--quiet", action="store_true", help="print only warnings and errors to stderr")
    parser.add_argument("--list", action="store_true", help="list recent runs and exit")
    parser.add_argument("--tunnel", choices=["status", "start", "stop"], help="manage the ssh tunnel and exit")
    return parser


def tunnel_command(endpoint: Endpoint, action: str) -> None:
    """Show, start or stop the ssh tunnel."""
    if action == "start":
        endpoint.ensure()
        sys.stdout.write(f"{endpoint.root}\n")
    elif action == "stop":
        pid = endpoint.stop_tunnel()
        sys.stdout.write(f"Stopped tunnel (pid {pid}).\n" if pid else "No tunnel started by local-agent runs.\n")
    else:
        running = endpoint.tunnel_pid() or "-"
        sys.stdout.write(
            f"tunnel pid: {running}   port {LOCAL_PORT} open: {endpoint.port_open()}   healthy: {endpoint.healthy()}\n"
        )


def list_runs(limit: int = 20) -> None:
    """Print the most recent runs, oldest first."""
    for path in sorted(RUNS_DIR.glob("*.json"))[-limit:]:
        run = Run.load(str(path))
        first_line = run.task.splitlines()[0][:60] if run.task else ""
        sys.stdout.write(f"{run.id:<42} {run.status:<12} {run.mode:<5} steps={run.steps:<3} {first_line}\n")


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


def prepare_run(args: argparse.Namespace, task: str) -> Run:
    """Start a new run for `task`, or append `task` to the run being resumed."""
    if args.resume is None:
        mode = args.mode or "read"
        workdir = Path(args.workdir or os.getcwd()).expanduser().resolve()
        if not workdir.is_dir():
            raise ValueError(f"Working directory {workdir} does not exist.")
        return Run.new(task, mode, workdir, system_prompt(workdir, mode))
    run = Run.load(args.resume)
    mode = args.mode or run.mode
    workdir = Path(args.workdir or run.workdir).expanduser().resolve()
    if mode != run.mode or str(workdir) != run.workdir:
        run.messages[0] = {"role": "system", "content": system_prompt(workdir, mode)}
    run.messages.append({"role": "user", "content": task})
    run.mode = mode
    run.workdir = str(workdir)
    run.status = "running"
    return run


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

    endpoint = Endpoint(args.base_url)
    if args.tunnel:
        tunnel_command(endpoint, args.tunnel)
        return 0
    if args.list:
        list_runs()
        return 0
    task = read_task(args)
    if not task:
        parser.error("no task given")
    try:
        run = prepare_run(args, task)
    except ValueError as e:
        parser.error(str(e))

    signal.signal(signal.SIGTERM, _interrupt)
    try:
        model = ModelClient(endpoint, args.max_tokens, args.effort, args.temperature)
        run.model = model.model
        tools = Tools(Path(run.workdir), run.mode, args.allow_outside, guard=not args.no_guard)
        logger.info(f"run {run.id}  mode={run.mode}  workdir={run.workdir}  model={Path(model.model).name}")
        final = Agent(run, model, tools, args.max_steps).execute()
    except KeyboardInterrupt:
        run.status = "interrupted"
        run.save()
        logger.warning(f"Interrupted, transcript saved to {RUNS_DIR / run.id}.json")
        return 130
    except Exception as e:  # noqa: BLE001  the transcript is saved whatever failed
        run.status = "error"
        run.error = f"{type(e).__name__}: {e}"
        run.save()
        logger.error(f"Run failed: {run.error}")
        return 1

    changed = f", files changed: {', '.join(run.files_changed)}" if run.files_changed else ""
    logger.info(
        f"{run.status}: run {run.id}, {run.steps} steps, {run.tool_calls} tool calls, {run.elapsed_s:.0f}s{changed}"
    )
    if args.json:
        result = {}
        for name in RESULT_FIELDS:
            result[name] = getattr(run, name)
        sys.stdout.write(f"{json.dumps(result, indent=1, ensure_ascii=False)}\n")
    else:
        sys.stdout.write(f"{final}\n")
    return 0 if run.status == "done" else 2
