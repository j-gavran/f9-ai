"""The commands of the F9 AI daemon and of your runner: `f9-ai login`, `daemon` and `runner`."""

import argparse
import contextlib
import getpass
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from f9_ai.agents.claude import ClaudeModel
from f9_ai.atlas.search import AtlasTools, McpError
from f9_ai.cds import forget, has_ticket, principal, principal_of
from f9_ai.cds import sign_in as kinit
from f9_ai.cern import vpn
from f9_ai.cern.gateway import CernModel, proxy_url
from f9_ai.config import Config
from f9_ai.gitlab import GitLabError
from f9_ai.gitlab import whoami as gitlab_whoami
from f9_ai.swarm.cds import CdsError, CdsSession
from f9_ai.swarm.client import HubError
from f9_ai.swarm.indico import IndicoError, whoami
from f9_ai.swarm.link import CHECK_SECONDS, DaemonConfig, DaemonLink, sign_in, token_path, user_token
from f9_ai.swarm.pool import pledge_text
from f9_ai.swarm.runner import drop_state, readiness, state_file

SCREEN = "f9-ai"  # the screen session of the daemon on its machine
START_SECONDS = 60.0  # for the daemon or a runner to start
WEBSITE = "click your name at the top of the website (`f9-ai board` prints your link)"
NO_CLAUDE = (
    "You pledge {share:g}% of your Claude week, but Claude Code is not installed here: no `{command}` command. "
    "Install it with `curl -fsSL https://claude.ai/install.sh | bash`, log in once with `claude` and /login, and run "
    "`f9-ai login` again; or pledge 0. Your pledge stays as it was."
)


def add_commands(commands: Any, common: argparse.ArgumentParser) -> None:
    """Add `login`, `daemon` and `runner` to `commands`."""
    commands.add_parser(
        "login",
        parents=[common],
        help="sign in to F9 AI, pledge your Claude account and CERN models to it, and start your runner",
    )
    daemon = commands.add_parser("daemon", parents=[common], help="the F9 AI daemon, which runs on its machine")
    daemon.add_argument(
        "daemon_command",
        choices=["run", "start", "stop", "status", "ensure"],
        help="run: in the foreground; start: in screen; stop; status; ensure: start it unless it runs, for cron",
    )
    runner = commands.add_parser(
        "runner", parents=[common], help="your runner, which gives F9 AI your pledge and runs its work"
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
    """Sign in to F9 AI; ask what you pledge it, your Claude account and your CERN models, and whether your agents
    read ATLAS Search, when a person answers `ask`, the terminal's by default, with `secret` for a token; and start
    your runner, which gives F9 AI your pledge and runs its work.
    """
    _print("\033[1mF9 AI\033[0m" if sys.stdout.isatty() else "F9 AI")  # its name first, in bold
    user, token = sign_in(config)
    _print(f"Signed in to F9 AI as {user}; your token is in {token_path(config)}, yours alone.")
    if ask is None and sys.stdin.isatty():
        ask = input
    if ask is None:
        _print(f"To pledge your Claude account and CERN models: {WEBSITE}.")
        _print(
            "To have your agents read ATLAS Search, Indico's protected events, GitLab's merge requests or CDS's "
            "internal notes: run `f9-ai login` in a terminal."
        )
    else:
        try:
            pledge = ask_pledge(config, token, ask)
        except (EOFError, KeyboardInterrupt):
            _print("")
            _print(f"Nothing pledged now. To pledge later: {WEBSITE}.")
            return 1
        _print(f"You pledge {pledge_text(pledge)}. To change it: {WEBSITE}.")
        try:
            _print(ask_atlas(config, ask, secret))
        except (EOFError, KeyboardInterrupt):
            _print("")
            _print("ATLAS Search as it was: `f9-ai login` asks again.")
        try:
            _print(ask_indico(config, ask, secret))
        except (EOFError, KeyboardInterrupt):
            _print("")
            _print("Indico as it was: `f9-ai login` asks again.")
        try:
            _print(ask_gitlab(config, ask, secret))
        except (EOFError, KeyboardInterrupt):
            _print("")
            _print("GitLab as it was: `f9-ai login` asks again.")
        try:
            _print(ask_cds(config, ask))
        except (EOFError, KeyboardInterrupt):
            _print("")
            _print("CDS as it was: `f9-ai login` asks again.")
    started = start_runner(config, config_file)
    _print("Your runner started: it gives F9 AI your pledge and runs its work." if started else "Your runner runs.")
    return 0


def ask_pledge(config: Config, token: str, ask: Callable[[str], str]) -> dict[str, Any]:
    """Ask what you pledge F9 AI: a share of the week of your Claude subscription, 0 for none, and your CERN AI
    Gateway models or not; send it to the daemon, and return your pledge. Each answer is what you pledged before, none
    at first; F9 AI's masters say how many agents of each model run, and F9 AI pays nothing beyond your
    subscription. A share above 0 needs Claude Code installed here, where your runner runs it: without it, ValueError
    says how to install it, and nothing is sent.
    """
    link = DaemonLink.of(config)
    old = link.call("GET", "/api/pledge", token, retry=CHECK_SECONDS)["pledge"]
    why = readiness(config)
    claude = [model.name for model in config.models.values() if isinstance(model, ClaudeModel)]
    cern = [model.name for model in config.models.values() if isinstance(model, CernModel)]
    missing = bool(claude) and shutil.which(config.claude.command) is None  # no Claude Code here: said if pledged
    for reason in sorted({str(why[name]) for name in (cern if missing else claude + cern) if why.get(name)}):
        _print(f"Not usable from here yet: {reason.rstrip('.')}. A pledge of it waits for that.")
    share, given = float(old["quota_pct"]), bool(old["cern"])
    if claude:
        question = (
            "How much of the week of your Claude subscription do you pledge to F9 AI, in percent? Its agents then "
            "work on every user's subforums. 0 for none"
        )
        share = percent(ask, question, share)
        if share > 0 and missing:
            raise ValueError(NO_CLAUDE.format(share=share, command=config.claude.command))
    if cern:
        given = yes(ask, "Pledge your CERN AI Gateway models to F9 AI, on your key and tunnel?", given)
    answer = link.call("POST", "/api/pledge", token, {"quota_pct": share, "cern": given})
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
        question = "Add ATLAS Search, the ATLAS OpenSearch knowledge base, for ATLAS members alone?"
    if not yes(ask, question, had):
        if not had:
            return "ATLAS Search is not added; `f9-ai login` asks again."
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
        f"ATLAS Search is added, with your token in {path}: your agents get {', '.join(found.specs)} on your runner, "
        f"with your token alone{lacks}. Your runner tells F9 AI within two minutes."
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
        question = "Add your Indico API token, for the protected Indico events you can see?"
    if not yes(ask, question, had):
        if not had:
            return "Indico is not added; `f9-ai login` asks again."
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
        f"Indico is added, with your API token in {path}: Indico knows it as {name}. Your agents read the protected "
        "events you can see, on your runner, with your token alone, and the knowledge base takes the protected pages "
        "you add. Your runner tells F9 AI within two minutes."
    )


def ask_cds(config: Config, ask: Callable[[str], str]) -> str:
    """Ask whether your agents and the knowledge base read CDS as you, ATLAS's internal notes too; keep, add or
    remove the Kerberos ticket of your CERN account, whose password kinit asks for, unseen; and return what holds
    now, in a line.
    """
    settings = config.cds
    path = settings.ticket_path(config.cern.private())
    had, holds = path.is_file(), has_ticket(path)
    if holds:
        question = f"Keep your CERN login for CDS, a Kerberos ticket of {principal_of(path)} in {path}?"
    elif had:
        question = "Your CERN login for CDS ended: sign in again, for the CDS records you can see?"
    else:
        question = "Add your CERN login, for the CDS records you can see, such as ATLAS's internal notes?"
    if not yes(ask, question, holds):
        if not had:
            return "CDS is not added; `f9-ai login` asks again."
        forget(path)
        return "CDS is removed: the ticket of your CERN account is gone, and your agents read no CDS record."
    if holds:
        return "Your agents and the knowledge base read CDS as you."
    known = principal_of(path).partition("@")[0]  # the user name of your last ticket: never your name here
    while True:
        default = f" [{known}]" if known else ""
        account = ask(f"Your CERN user name, the one for lxplus, not your email{default}: ").strip() or known
        try:
            principal(settings, account)
        except ValueError as e:
            _print(str(e))
        else:
            break
    _print(
        "kinit asks for its password, which goes to CERN alone: F9 AI keeps the ticket it gives, renewable for "
        f"{settings.renewable}, which your runner renews every hour; after that, `f9-ai login` asks again."
    )
    vpn.private_dir(config.cern)  # yours alone, on AFS too
    why = kinit(settings, config.cern.private(), account)
    if why is not None:
        return f"CDS is not added: {why}."
    try:  # signed in to CDS once, the way to CERN of this machine
        CdsSession(settings, path, lambda: proxy_url(config.cern)).sign_in()
    except CdsError as e:
        signed = f" Signing in to CDS from here failed, which your runner tries again: {e}"
    else:
        signed = " It signs in to CDS."
    return (
        f"CDS is added, with a Kerberos ticket of {principal_of(path)} in {path}.{signed} Your agents read the CDS "
        "records you can see, on your runner, with your ticket alone, and the knowledge base takes the restricted "
        "records you add. Your runner tells F9 AI within two minutes."
    )


def ask_gitlab(config: Config, ask: Callable[[str], str], secret: Callable[[str], str]) -> str:
    """Ask whether your agents read CERN's GitLab as you, read only: the merge requests you can see; keep, add or
    remove your GitLab token, which `secret` asks for, unseen, once GitLab takes it and it reads alone; and return
    what holds now, in a line.
    """
    settings = config.gitlab
    path = settings.token_path(config.cern.private())
    had = settings.token(config.cern.private()) is not None
    if had:
        question = f"Keep your GitLab token, in {path}, for your agents to read merge requests?"
    else:
        question = "Add a GitLab token, for your agents to read the merge requests you can see, read only?"
    if not yes(ask, question, had):
        if not had:
            return "GitLab is not added; `f9-ai login` asks again."
        path.unlink()
        return "GitLab is removed: your token is gone, and your agents read no merge request."
    if had:
        return "Your agents read GitLab's merge requests as you, read only."
    _print(
        f"Make a personal access token at {settings.tokens}, signed in with your CERN account: click Generate "
        "legacy token, tick read_api alone, which reads and changes nothing, give it an expiry date, and paste the "
        "token here."
    )
    token = secret("Your GitLab token (not shown): ").strip()
    if not token:
        return "No token: GitLab is not added."
    try:
        name = gitlab_whoami(settings, token)
    except GitLabError as e:
        return f"GitLab is not added: {e}"
    vpn.write_private(config.cern, settings.token_file, f"{token}\n")
    return (
        f"GitLab is added, with your token in {path}: GitLab knows it as {name}, and it reads alone. Your agents "
        "read the merge requests you can see, on your runner, with your token alone, and post nothing to GitLab. "
        "Your runner tells F9 AI within two minutes."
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


def percent(ask: Callable[[str], str], question: str, default: float) -> float:
    """Return the answer to `question`, a percent from 0 to 100, `default` without one."""
    while True:
        answer = ask(f"{question} [{default:g}]: ").strip().rstrip("%")
        if not answer:
            return default
        try:
            value = float(answer)
        except ValueError:
            value = -1.0  # no number: asked again
        if 0 <= value <= 100:
            return value
        _print("Give a percent from 0, for none, to 100.")


def daemon_pid(settings: DaemonConfig) -> int | None:
    """Return the pid of the daemon on this machine, if it runs."""
    try:
        pid = int(json.loads((Path(settings.dir) / "daemon.json").read_text())["pid"])
        os.kill(pid, 0)
    except (OSError, ValueError, KeyError):
        return None
    return pid


def daemon(action: str, config: Config, config_file: Path) -> int:
    """Run, start, stop, check or keep the F9 AI daemon: on its machine, or there over ssh."""
    settings = config.daemon
    if not settings.host:
        raise HubError("The config names no daemon of F9 AI (daemon.host).")
    if action == "status":
        found = DaemonLink.of(config).call("GET", "/health", "", retry=CHECK_SECONDS)
        _print(
            f"The F9 AI daemon on {settings.host} runs: {found['forums']} open subforum(s), {found['runners']} runner(s)."
        )
        return 0
    if not settings.here():
        command = Path(sys.executable).with_name("f9-ai")
        done = subprocess.run(
            ["ssh", *config.ssh_options, settings.host, str(command), "daemon", action, "--config", str(config_file)],
            check=False,
        )  # fmt: skip
        return done.returncode
    if action == "run":
        from f9_ai.swarm.daemon import main as run_daemon

        return run_daemon([str(config_file)])
    pid = daemon_pid(settings)
    if action == "stop":
        if pid is None:
            _print("The F9 AI daemon does not run.")
            return 0
        os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + START_SECONDS
        while daemon_pid(settings) is not None and time.monotonic() < deadline:
            time.sleep(0.5)
        _print("The F9 AI daemon stopped; its subforums go on when it starts again.")
        return 0
    if pid is not None:
        if action == "start":
            _print(f"The F9 AI daemon runs already, pid {pid}.")
        return 0
    Path(settings.dir).mkdir(parents=True, exist_ok=True)
    log = Path(settings.dir) / "daemon.log"
    subprocess.run(
        ["screen", "-dmS", SCREEN, "-L", "-Logfile", str(log), sys.executable, "-m", "f9_ai.swarm.daemon",
         str(config_file)],
        check=True,
    )  # fmt: skip
    deadline = time.monotonic() + START_SECONDS
    while daemon_pid(settings) is None:
        if time.monotonic() > deadline:
            raise HubError(f"The F9 AI daemon did not start, see {log}.")
        time.sleep(0.5)
    _print(f"The F9 AI daemon runs in screen {SCREEN} on {settings.host}, its log in {log}.")
    return 0


def runner_pid(config: Config) -> int | None:
    """Return the pid of your runner on this machine, if it runs."""
    try:
        pid = int(json.loads(state_file(config).read_text())["pid"])
        os.kill(pid, 0)
    except (OSError, ValueError, KeyError):
        return None
    return pid


def alive(pid: int) -> bool:
    """Return whether process `pid` runs."""
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def start_runner(config: Config, config_file: Path) -> bool:
    """Start your runner in the background unless it runs, and return whether it was started now."""
    if runner_pid(config) is not None:
        return False
    user_token(config)  # signed in before it runs on its own
    state = state_file(config)
    state.parent.mkdir(parents=True, exist_ok=True)
    log = state.with_suffix(".log")
    command = [sys.executable, "-m", "f9_ai.swarm.runner", str(config_file)]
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
        raise HubError("The config names no daemon of F9 AI (daemon.host).")
    if action == "run":
        from f9_ai.swarm.runner import main as run_runner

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
        while alive(pid) and time.monotonic() < deadline:  # the process itself: its state file goes before it ends
            time.sleep(0.5)
        drop_state(state_file(config), pid)
        if alive(pid):
            os.kill(pid, signal.SIGKILL)
            _print(
                f"Your runner did not stop within {START_SECONDS:g} s, so it was killed: processes it ran may go on."
            )
            return 0
        _print("Your runner stopped: the processes it ran are over, and their tasks go on elsewhere.")
        return 0
    _print(f"Your runner here: {'pid ' + str(pid) if pid else 'not running'}.")
    with contextlib.suppress(HubError):
        link, token = DaemonLink.of(config), user_token(config, sign=False)
        _print(
            f"Your pledge: {pledge_text(link.call('GET', '/api/pledge', token)['pledge'])}. To change it: {WEBSITE}."
        )
        front = link.call("GET", "/api/front", token)
        for found in front["runners"]:
            _print(f"- {found['user']} on {found['host']}: {pledge_text(found)}; {found['running']} process(es) run")
    return 0
