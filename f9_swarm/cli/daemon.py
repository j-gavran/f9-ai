"""The commands of the swarm's daemon and of your runner: `f9-swarm login`, `daemon` and `runner`."""

import argparse
import contextlib
import getpass
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from f9_swarm.agents.claude import ClaudeModel
from f9_swarm.atlas.search import AtlasTools, McpError
from f9_swarm.cern import vpn
from f9_swarm.config import Config
from f9_swarm.swarm.client import HubError
from f9_swarm.swarm.indico import IndicoError, whoami
from f9_swarm.swarm.link import CHECK_SECONDS, DaemonConfig, DaemonLink, sign_in, token_path, user_token
from f9_swarm.swarm.runner import readiness, state_file

SCREEN = "f9-swarm"  # the screen session of the daemon on its machine
START_SECONDS = 60.0  # for the daemon or a runner to start
WEBSITE = "click your name at the top of the website (`f9-swarm board` prints your link)"


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add `login`, `daemon` and `runner` to `commands`."""
    commands.add_parser(
        "login",
        parents=[common],
        help="sign in to the swarm, pledge your Claude account and CERN models to it, and start your runner",
    )
    daemon = commands.add_parser("daemon", parents=[common], help="the swarm's daemon, which runs on its machine")
    daemon.add_argument(
        "daemon_command",
        choices=["run", "start", "stop", "status", "ensure"],
        help="run: in the foreground; start: in screen; stop; status; ensure: start it unless it runs, for cron",
    )
    runner = commands.add_parser(
        "runner", parents=[common], help="your runner, which gives the swarm your pledge and runs its work"
    )
    runner.add_argument(
        "runner_command",
        choices=["run", "start", "stop", "status"],
        help="run: in the foreground; start: in the background; stop; status",
    )


def main(args: argparse.Namespace, config: Config, config_file: Path) -> int:
    """Run `login`, `daemon` or `runner`, and return the exit code."""
    try:
        if args.command == "login":
            return login(config, config_file)
        if args.command == "daemon":
            return daemon(args.daemon_command, config, config_file)
        return runner(args.runner_command, config, config_file)
    except (HubError, ValueError) as e:
        sys.stderr.write(f"{e}\n")
        return 1


def _print(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def login(
    config: Config,
    config_file: Path,
    ask: Callable[[str], str] | None = None,
    secret: Callable[[str], str] = getpass.getpass,
) -> int:
    """Sign in to the swarm; ask what you pledge it, your Claude account and your CERN models, and whether your agents
    read ATLAS Search, when a person answers `ask`, the terminal's by default, with `secret` for a token; and start
    your runner, which gives the swarm your pledge and runs its work.
    """
    user, token = sign_in(config)
    _print(f"Signed in to the swarm as {user}; your token is in {token_path(config)}, yours alone.")
    if ask is None and sys.stdin.isatty():
        ask = input
    if ask is None:
        _print(f"To pledge your Claude account and CERN models: {WEBSITE}.")
        _print(
            "To have your agents read ATLAS Search or Indico's protected events: run `f9-swarm login` in a terminal."
        )
    else:
        try:
            pledge = ask_pledge(config, token, ask)
        except (EOFError, KeyboardInterrupt):
            _print("")
            _print(f"Nothing pledged now. To pledge later: {WEBSITE}.")
            return 1
        _print(f"You pledge {pledge_text(pledge, config)}. To change it: {WEBSITE}.")
        try:
            _print(ask_atlas(config, ask, secret))
        except (EOFError, KeyboardInterrupt):
            _print("")
            _print("ATLAS Search as it was: `f9-swarm login` asks again.")
        try:
            _print(ask_indico(config, ask, secret))
        except (EOFError, KeyboardInterrupt):
            _print("")
            _print("Indico as it was: `f9-swarm login` asks again.")
    started = start_runner(config, config_file)
    _print("Your runner started: it gives the swarm your pledge and runs its work." if started else "Your runner runs.")
    return 0


def ask_pledge(config: Config, token: str, ask: Callable[[str], str]) -> dict[str, Any]:
    """Ask what you pledge the swarm: agents at once on each model of your Claude account and of your CERN models;
    the share of the week of your Claude subscription they may use, and the dollars a day of extra usage they may
    spend once it is spent; send it to the daemon, and return your pledge. Nothing is pledged unless you say so: each
    answer is no, and each count 0, until you pledged it before.
    """
    link = DaemonLink.of(config)
    found = link.call("GET", "/api/pledge", token, retry=CHECK_SECONDS)
    old = found["pledge"]
    why = readiness(config)
    models: dict[str, int] = {}
    for backend, account in (("claude", "your Claude account"), ("cern", "your CERN AI Gateway models")):
        offered = [model for model in found["models"] if model["backend"] == backend]
        if not offered:
            continue
        reasons = sorted({str(why[model["name"]]) for model in offered if why.get(model["name"])})
        for reason in reasons:
            _print(f"Not usable from here yet: {reason}. A pledge of it waits for that.")
        had = any(old["models"].get(model["name"]) for model in offered)
        question = f"Pledge {account} to the swarm? Its agents then work on every user's subforums."
        if not yes(ask, question, had):
            continue
        least = int(found["min_claude"]) if backend == "claude" else 0
        while True:
            for model in offered:
                default = int(old["models"].get(model["name"], 0))
                models[model["name"]] = number(
                    ask, f"  {model['name']}, agents at once", default, int(found["max_agents"])
                )
            given = sum(models[model["name"]] for model in offered)
            if not 0 < given < least:
                break
            _print(
                f"A pledge of your Claude account is at least {least} agents at once in all, not {given}: give more."
            )
    share, extra = float(old["quota_pct"]), float(old["extra_usd"])  # none at first: Anthropic bills it by the token
    if any(models.get(model["name"]) for model in found["models"] if model["backend"] == "claude"):
        question = "At most what percent of the week of your Claude subscription may it use?"
        share = percent(ask, question, share)
        question = "Once your subscription is spent, at most how many dollars a day of extra usage? 0 for none"
        extra = dollars(ask, question, extra)
    answer = link.call("POST", "/api/pledge", token, {"models": models, "extra_usd": extra, "quota_pct": share})
    return dict(answer["pledge"])


def ask_atlas(config: Config, ask: Callable[[str], str], secret: Callable[[str], str]) -> str:
    """Ask whether your agents read ATLAS Search, through the MCP server of `atlas.url`; keep, add or remove your
    token of it, which `secret` asks for, unseen; and return what holds now, in a line.
    """
    settings = config.atlas
    path = settings.token_path(config.cern.private())
    had = settings.token(config.cern.private()) is not None
    if had:
        question = f"Keep ATLAS Search for your agents, with your token in {path}?"
    else:
        question = (
            "Add ATLAS Search, the ATLAS OpenSearch knowledge base, for ATLAS members alone? The agents of your "
            "subforums then read it when they run on the runner of a user who added it too, and what they read goes "
            "into their posts, which every user of the swarm reads."
        )
    if not yes(ask, question, had):
        if not had:
            return "ATLAS Search is not added; `f9-swarm login` asks again."
        path.unlink()
        return "ATLAS Search is removed: your token is gone, and your agents no longer read it."
    if had:
        return "Your agents read ATLAS Search."
    _print(f"Mint a personal access token at {settings.tokens}, signed in with your CERN account, and paste it here.")
    token = secret("Your personal access token of ATLAS Search (not shown): ").strip()
    if not token:
        return "No token: ATLAS Search is not added."
    try:
        found = AtlasTools.connect(settings, token)
    except McpError as e:
        return f"ATLAS Search is not added: {e}"
    if not found.specs:
        return f"ATLAS Search is not added: the server offers your token none of {', '.join(settings.tools)}."
    vpn.write_private(config.cern, settings.token_file, f"{token}\n")
    missing = [name for name in settings.tools if name not in found.specs]
    lacks = f"; the server lacks {', '.join(missing)}" if missing else ""
    return (
        f"ATLAS Search is added, with your token in {path}: your agents get {', '.join(found.specs)}{lacks}. Your "
        "runner tells the swarm within two minutes."
    )


def ask_indico(config: Config, ask: Callable[[str], str], secret: Callable[[str], str]) -> str:
    """Ask whether your agents and the knowledge base read Indico as you, its protected events too; keep, add or
    remove your Indico API token, which `secret` asks for, unseen, once Indico takes it; and return what holds now, in
    a line.
    """
    settings = config.indico
    path = settings.token_path(config.cern.private())
    had = settings.token(config.cern.private()) is not None
    if had:
        question = f"Keep your Indico API token, in {path}, for your agents and the knowledge base?"
    else:
        question = (
            "Add your Indico API token, to read the protected events of Indico that you can see, such as your group's "
            "meetings? The agents of your subforums then read them when they run on the runner of a user who added "
            "one too, and the knowledge base takes the protected pages and slides you add; what the agents read goes "
            "into their posts, which every user of the swarm reads."
        )
    if not yes(ask, question, had):
        if not had:
            return "Indico is not added; `f9-swarm login` asks again."
        path.unlink()
        return "Indico is removed: your API token is gone, and your agents read only Indico's public events."
    if had:
        return "Your agents and the knowledge base read Indico as you."
    _print(
        f"Get an Indico API token at {settings.tokens}, signed in with your CERN account: create one with the scope "
        "Everything (only GET), which reads and changes nothing, and paste it here."
    )
    token = secret("Your Indico API token (not shown): ").strip()
    if not token:
        return "No token: Indico is not added."
    try:
        name = whoami(settings, token)
    except IndicoError as e:
        return f"Indico is not added: {e}"
    vpn.write_private(config.cern, settings.token_file, f"{token}\n")
    return (
        f"Indico is added, with your API token in {path}: Indico knows it as {name}. Your agents read its protected "
        "events with indico_event and indico_read, and the knowledge base takes the protected pages you add. Your "
        "runner tells the swarm within two minutes."
    )


def yes(ask: Callable[[str], str], question: str, default: bool) -> bool:
    """Return the answer to a yes-or-no `question`, `default` without one."""
    while True:
        answer = ask(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
        if not answer:
            return default
        if answer in ("y", "yes", "n", "no"):
            return answer.startswith("y")
        _print("Answer y or n.")


def number(ask: Callable[[str], str], question: str, default: int, most: int) -> int:
    """Return the answer to `question`, a number from 0 to `most`, `default` without one."""
    while True:
        answer = ask(f"{question} [{default}]: ").strip()
        if not answer:
            return default
        if answer.isdigit() and int(answer) <= most:
            return int(answer)
        _print(f"Give a number from 0 to {most}.")


def dollars(ask: Callable[[str], str], question: str, default: float) -> float:
    """Return the answer to `question`, dollars of 0 or more, `default` without one."""
    while True:
        answer = ask(f"{question} [{default:g}]: ").strip().lstrip("$")
        if not answer:
            return default
        try:
            value = float(answer)
        except ValueError:
            value = -1.0
        if 0 <= value < float("inf"):
            return value
        _print("Give 0, for none, or more dollars.")


def percent(ask: Callable[[str], str], question: str, default: float) -> float:
    """Return the answer to `question`, a percent from 1 to 100, `default` without one."""
    while True:
        answer = ask(f"{question} [{default:g}]: ").strip().rstrip("%")
        if not answer:
            return default
        try:
            value = float(answer)
        except ValueError:
            value = 0.0
        if 1 <= value <= 100:
            return value
        _print("Give a percent from 1 to 100.")


def pledge_text(pledge: dict[str, Any], config: Config) -> str:
    """Return what `pledge` gives the swarm, in a line: of a Claude model, the share of the week of the subscription
    and the extra usage too.
    """
    given = ", ".join(f"{name} x{count}" for name, count in pledge["models"].items())
    if not given:
        return "nothing but the GPU pcs, which are everyone's"
    if not any(isinstance(config.models.get(name), ClaudeModel) for name in pledge["models"]):
        return given
    extra = (
        f"${pledge['extra_usd']:g} a day of extra usage once it is spent" if pledge["extra_usd"] else "no extra usage"
    )
    return f"{given}, up to {pledge['quota_pct']:g}% of the week of your Claude subscription and {extra}"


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


def start_runner(config: Config, config_file: Path) -> bool:
    """Start your runner in the background unless it runs, and return whether it was started now."""
    if runner_pid(config) is not None:
        return False
    user_token(config)  # signed in before it runs on its own
    state = state_file(config)
    state.parent.mkdir(parents=True, exist_ok=True)
    log = state.with_suffix(".log")
    command = [sys.executable, "-m", "f9_swarm.swarm.runner", str(config_file)]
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


def runner(action: str, config: Config, config_file: Path) -> int:
    """Run, start, stop or check your runner on this machine."""
    if not config.daemon.host:
        raise HubError("The config names no daemon of the swarm (daemon.host).")
    if action == "run":
        from f9_swarm.swarm.runner import main as run_runner

        return run_runner([str(config_file)])
    if action == "start":
        started = start_runner(config, config_file)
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
        link, token = DaemonLink.of(config), user_token(config, sign=False)
        _print(
            f"Your pledge: {pledge_text(link.call('GET', '/api/pledge', token)['pledge'], config)}. To change it: "
            f"{WEBSITE}."
        )
        front = link.call("GET", "/api/front", token)
        for found in front["runners"]:
            pledged = ", ".join(f"{name} x{count}" for name, count in found["pledge"].items()) or "the GPU pcs alone"
            _print(f"- {found['user']} on {found['host']}: {pledged}; {found['running']} process(es) run")
    return 0
