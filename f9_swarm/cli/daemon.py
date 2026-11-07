"""The commands of the swarm's daemon and of your runner: `f9-swarm login`, `daemon` and `runner`."""

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from f9_swarm.config import Config
from f9_swarm.swarm.client import HubError
from f9_swarm.swarm.link import CHECK_SECONDS, DaemonConfig, DaemonLink, sign_in, token_path, user_token
from f9_swarm.swarm.runner import load_pledge, state_file

SCREEN = "f9-swarm"  # the screen session of the daemon on its machine
START_SECONDS = 60.0  # for the daemon or a runner to start


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add `login`, `daemon` and `runner` to `commands`."""
    commands.add_parser(
        "login", parents=[common], help="sign in to the swarm, once: its daemon knows you by your user on its machine"
    )
    daemon = commands.add_parser("daemon", parents=[common], help="the swarm's daemon, which runs on its machine")
    daemon.add_argument(
        "daemon_command",
        choices=["run", "start", "stop", "status", "ensure"],
        help="run: in the foreground; start: in screen; stop; status; ensure: start it unless it runs, for cron",
    )
    runner = commands.add_parser(
        "runner", parents=[common], help="your runner, which gives the swarm what you pledge and runs its work"
    )
    runner.add_argument(
        "runner_command",
        choices=["run", "start", "stop", "status"],
        help="run: in the foreground; start: in the background; stop; status",
    )
    runner.add_argument("--pledge", help="your pledge file (default: the config's pledge)")


def main(args: argparse.Namespace, config: Config, config_file: Path) -> int:
    """Run `login`, `daemon` or `runner`, and return the exit code."""
    try:
        if args.command == "login":
            user, _ = sign_in(config)
            _print(f"Signed in to the swarm as {user}; your token is in {token_path(config)}, yours alone.")
            return 0
        if args.command == "daemon":
            return daemon(args.daemon_command, config, config_file)
        return runner(args.runner_command, config, config_file, args.pledge)
    except (HubError, ValueError) as e:
        sys.stderr.write(f"{e}\n")
        return 1


def _print(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def daemon_pid(settings: DaemonConfig) -> int | None:
    """Return the pid of the daemon on this machine, if it runs."""
    try:
        pid = int(json.loads((Path(settings.dir) / "daemon.json").read_text())["pid"])
        os.kill(pid, 0)
    except (OSError, ValueError, KeyError):
        return None
    return pid


def daemon(action: str, config: Config, config_file: Path) -> int:
    """Run, start, stop, check or keep the swarm's daemon: on its machine, or there over ssh."""
    settings = config.daemon
    if not settings.host:
        raise HubError("The config names no daemon of the swarm (daemon.host).")
    if action == "status":
        found = DaemonLink.of(config).call("GET", "/health", "", retry=CHECK_SECONDS)
        _print(
            f"The swarm's daemon on {settings.host} runs: {found['forums']} open subforum(s), {found['runners']} runner(s)."
        )
        return 0
    if not settings.here():
        command = Path(sys.executable).with_name("f9-swarm")
        done = subprocess.run(
            ["ssh", *config.ssh_options, settings.host, str(command), "daemon", action, "--config", str(config_file)],
            check=False,
        )  # fmt: skip
        return done.returncode
    if action == "run":
        from f9_swarm.swarm.daemon import main as run_daemon

        return run_daemon([str(config_file)])
    pid = daemon_pid(settings)
    if action == "stop":
        if pid is None:
            _print("The swarm's daemon does not run.")
            return 0
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + START_SECONDS
        while daemon_pid(settings) is not None and time.monotonic() < deadline:
            time.sleep(0.5)
        _print("The swarm's daemon stopped; its subforums go on when it starts again.")
        return 0
    if pid is not None:
        if action == "start":
            _print(f"The swarm's daemon runs already, pid {pid}.")
        return 0
    Path(settings.dir).mkdir(parents=True, exist_ok=True)
    log = Path(settings.dir) / "daemon.log"
    subprocess.run(
        ["screen", "-dmS", SCREEN, "-L", "-Logfile", str(log), sys.executable, "-m", "f9_swarm.swarm.daemon",
         str(config_file)],
        check=True,
    )  # fmt: skip
    deadline = time.monotonic() + START_SECONDS
    while daemon_pid(settings) is None:
        if time.monotonic() > deadline:
            raise HubError(f"The swarm's daemon did not start, see {log}.")
        time.sleep(0.5)
    _print(f"The swarm's daemon runs in screen {SCREEN} on {settings.host}, its log in {log}.")
    return 0


def runner_pid(config: Config) -> int | None:
    """Return the pid of your runner on this machine, if it runs."""
    try:
        pid = int(json.loads(state_file(config).read_text())["pid"])
        os.kill(pid, 0)
    except (OSError, ValueError, KeyError):
        return None
    return pid


def start_runner(config: Config, config_file: Path, pledge: str | None = None) -> bool:
    """Start your runner in the background unless it runs, and return whether it was started now."""
    if runner_pid(config) is not None:
        return False
    load_pledge(Path(pledge) if pledge else config.pledge, config)  # a bad pledge is told here, not in a log
    user_token(config)  # signed in before it runs on its own
    state = state_file(config)
    state.parent.mkdir(parents=True, exist_ok=True)
    log = state.with_suffix(".log")
    command = [sys.executable, "-m", "f9_swarm.swarm.runner", str(config_file), *([pledge] if pledge else [])]
    with log.open("ab") as output:
        # A new session keeps the runner running after this command, and after the terminal, exits.
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True
        )
    deadline = time.monotonic() + START_SECONDS
    while runner_pid(config) is None:
        if process.poll() is not None:
            tail = log.read_text(errors="replace").strip().splitlines()[-1:] or ["no output"]
            raise HubError(f"The runner exited with code {process.returncode}: {tail[0]}")
        if time.monotonic() > deadline:
            raise HubError(f"The runner did not start, see {log}.")
        time.sleep(0.5)
    return True


def runner(action: str, config: Config, config_file: Path, pledge: str | None) -> int:
    """Run, start, stop or check your runner on this machine."""
    if not config.daemon.host:
        raise HubError("The config names no daemon of the swarm (daemon.host).")
    if action == "run":
        from f9_swarm.swarm.runner import main as run_runner

        return run_runner([str(config_file), *([pledge] if pledge else [])])
    if action == "start":
        started = start_runner(config, config_file, pledge)
        _print("Your runner started." if started else "Your runner runs already.")
        _print(f"Its log: {state_file(config).with_suffix('.log')}")
        return 0
    pid = runner_pid(config)
    if action == "stop":
        if pid is None:
            _print("Your runner does not run here.")
            return 0
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + START_SECONDS
        while runner_pid(config) is not None and time.monotonic() < deadline:
            time.sleep(0.5)
        _print("Your runner stopped: the processes it ran are over, and their tasks go on elsewhere.")
        return 0
    _print(f"Your runner here: {'pid ' + str(pid) if pid else 'not running'}.")
    with contextlib.suppress(HubError):
        front = DaemonLink.of(config).call("GET", "/api/front", user_token(config, sign=False))
        for found in front["runners"]:
            pledged = ", ".join(f"{name} x{count}" for name, count in found["pledge"].items()) or "the GPU pcs alone"
            _print(f"- {found['user']} on {found['host']}: {pledged}; {found['running']} process(es) run")
    return 0
